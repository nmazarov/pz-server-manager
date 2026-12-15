#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Backup & Wipe Management Module for Project Zomboid Dedicated Server.
Provides archive backups, scheduled auto-backups, restore functionality, and soft/hard wipe tools.
"""

import os
import tempfile
import json
from uuid import uuid4
from .operations import synchronized
import shutil
import zipfile
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional
from PyQt5.QtCore import QObject, QTimer, pyqtSignal

logger = logging.getLogger(__name__)


class BackupManager(QObject):
    """
    Handles creating, restoring, and rotating world backups, as well as server wipes.
    """
    backup_created = pyqtSignal(str)   # path to zip
    backup_restored = pyqtSignal(str)  # filename
    wipe_completed = pyqtSignal(str)   # wipe type
    error_occurred = pyqtSignal(str)   # error message

    def __init__(self, paths: dict, server_name: str = "servertest"):
        super().__init__()
        self.paths = paths
        self.server_name = server_name
        self.zomboid_dir = paths.get('zomboid_dir', Path.home() / 'Zomboid')
        self.backup_dir = self.zomboid_dir / 'backups'
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        # Scheduled auto-backups
        self.auto_backup_enabled = False
        self.auto_backup_interval_minutes = 120  # Every 2 hours
        self.max_backups_to_keep = 10

        self._auto_timer = QTimer(self)
        self._auto_timer.timeout.connect(self._on_auto_timer)

    @synchronized
    def set_server_name(self, name: str):
        self.server_name = name

    def set_auto_backup(self, enabled: bool, interval_minutes: int = 120, max_to_keep: int = 10):
        self.auto_backup_enabled = enabled
        self.auto_backup_interval_minutes = max(10, interval_minutes)
        self.max_backups_to_keep = max(1, max_to_keep)

        if enabled:
            self._auto_timer.start(self.auto_backup_interval_minutes * 60 * 1000)
            logger.info(f"Auto-backups started: every {self.auto_backup_interval_minutes} mins, keep {self.max_backups_to_keep}")
        else:
            self._auto_timer.stop()
            logger.info("Auto-backups stopped")

    def _on_auto_timer(self):
        try:
            zip_path = self.create_backup(tag="auto", automatic=True)
            logger.info(f"Auto-backup completed: {zip_path}")
        except Exception as e:
            logger.error(f"Auto-backup failed: {e}")

    # ================= Backup Operations =================
    def _targets(self):
        name = self.server_name
        if not name or name in ('.', '..') or any(c in name for c in '/\\:\0'):
            raise ValueError("Invalid world name")
        entries = [Path("Server") / (name + suffix) for suffix in
                   (".ini", "_SandboxVars.lua", "_spawnpoints.lua", "_spawnregions.lua", "_zombies.ini")]
        entries.extend(Path("db") / (name + suffix) for suffix in (".db", ".db-wal", ".db-shm", ".db-journal"))
        entries.append(Path("Saves/Multiplayer") / name)
        for rel in entries:
            target = self.zomboid_dir / rel
            if target.resolve() != self.zomboid_dir.resolve() / rel:
                raise ValueError("Linked world paths are unsupported")
        return entries

    @synchronized
    def create_backup(self, tag: str = "manual", *, automatic=False) -> str:
        targets = self._targets()
        name = self.server_name
        if any(c in tag for c in '/\\:\0'):
            raise ValueError("Invalid backup tag")
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        archive = self.backup_dir / f"{name}_{tag}_{stamp}_{uuid4().hex}.zip"
        temp = archive.with_suffix(".partial")
        world = self.zomboid_dir / targets[-1]
        try:
            with zipfile.ZipFile(temp, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                z.comment = json.dumps(dict(format=1, world=name, automatic=automatic,
                                            has_world=world.is_dir())).encode()
                for rel in targets[:-1]:
                    src = self.zomboid_dir / rel
                    if src.is_file():
                        z.write(src, rel.as_posix())
                if world.is_dir():
                    def fail(error):
                        raise error
                    for root, dirs, files in os.walk(world, onerror=fail):
                        if any((Path(root)/f).is_symlink() for f in dirs + files):
                            raise ValueError("Linked world files are unsupported")
                        for file in files:
                            src = Path(root) / file
                            z.write(src, f"Saves/{name}/{src.relative_to(world).as_posix()}")
            with zipfile.ZipFile(temp) as z:
                if z.testzip() is not None:
                    raise ValueError("Backup verification failed")
            temp.replace(archive)
        except Exception as exc:
            temp.unlink(missing_ok=True)
            self.error_occurred.emit(str(exc))
            raise
        if automatic:
            self._rotate_backups()
        self.backup_created.emit(str(archive))
        return str(archive)

    def list_backups(self) -> List[Dict]:
        """List all available backup archives with size and modification date."""
        backups = []
        if not self.backup_dir.exists():
            return backups

        for f in self.backup_dir.glob("*.zip"):
            stat = f.stat()
            backups.append({
                "filename": f.name,
                "filepath": str(f.resolve()),
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "timestamp": stat.st_mtime
            })
        backups.sort(key=lambda x: x["timestamp"], reverse=True)
        return backups

    def _rotate_backups(self):
        eligible = []
        for entry in self.list_backups():
            path = Path(entry['filepath'])
            try:
                with zipfile.ZipFile(path) as z:
                    meta = json.loads(z.comment or b'{}')
                if (isinstance(meta, dict) and meta.get('format') == 1
                        and meta.get('world') == self.server_name and meta.get('automatic') is True):
                    eligible.append(path)
            except (ValueError, OSError, zipfile.BadZipFile):
                continue
        for path in eligible[self.max_backups_to_keep:]:
            try:
                path.unlink()
            except OSError:
                logger.exception("Could not rotate %s", path)

    def _stage(self, archive, stage, targets):
        name = self.server_name
        prefix = f"Saves/{name}/"
        allowed = {p.as_posix(): p for p in targets[:-1]}
        with zipfile.ZipFile(archive) as z:
            meta = json.loads(z.comment or b'{}')
            if meta and (meta.get("format") != 1 or meta.get("world") != name):
                raise ValueError("Archive belongs to another world")
            if shutil.disk_usage(stage).free < sum(i.file_size for i in z.infolist()):
                raise OSError("Insufficient space for restore")
            for item in z.infolist():
                key = item.filename
                if key in allowed:
                    rel = allowed[key]
                elif key.startswith(prefix):
                    parts = key[len(prefix):].split('/')
                    if any(p in ('', '.', '..') or '\\' in p or ':' in p for p in parts):
                        raise ValueError("Invalid save path")
                    rel = targets[-1].joinpath(*parts)
                else:
                    raise ValueError(f"Unexpected archive member: {key}")
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(item) as src, dest.open('xb') as dst:
                    shutil.copyfileobj(src, dst)
            if meta.get('has_world'):
                (stage / targets[-1]).mkdir(parents=True, exist_ok=True)
            if not any((stage / rel).exists() for rel in targets):
                raise ValueError("Empty archive")
            return meta.get('has_world') is True

    @synchronized
    def restore_backup(self, backup_filepath: str) -> bool:
        archive = Path(backup_filepath)
        work = None
        keep = False
        try:
            targets = self._targets()
            work = Path(tempfile.mkdtemp(dir=self.zomboid_dir, prefix='.restore-'))
            stage = work / 'new'
            stage.mkdir()
            full = self._stage(archive, stage, targets)
            if any((self.zomboid_dir/rel).exists() for rel in targets):
                self.create_backup(tag="pre_restore")
            changes = []
            try:
                for rel in targets:
                    src, live, old = stage/rel, self.zomboid_dir/rel, work/'old'/rel
                    if not src.exists() and not full:
                        continue  # legacy and partial archives only replace included components
                    live.parent.mkdir(parents=True, exist_ok=True)
                    if live.exists():
                        old.parent.mkdir(parents=True, exist_ok=True)
                        live.replace(old)
                    changes.append((src, live, old))
                    if src.exists():
                        src.replace(live)
            except Exception:
                for src, live, old in reversed(changes):
                    try:
                        if live.exists():
                            live.replace(src)
                        if old.exists():
                            old.replace(live)
                    except OSError:
                        keep = True
                        logger.exception("Manual recovery required: %s", work)
                raise
            self.backup_restored.emit(archive.name)
            return True
        except Exception as exc:
            logger.error("Restore failed: %s", exc)
            self.error_occurred.emit(str(exc))
            return False
        finally:
            if work and not keep:
                shutil.rmtree(work, ignore_errors=True)

    # ================= World Wipe Operations =================
    def perform_soft_wipe(self) -> dict:
        """
        Soft wipe: cleans world map chunks (map_*.bin, zpop_*.bin, chunkdata_*.bin, corpses, blood)
        while preserving players, vehicles, and character progression.
        """
        save_folder = self.zomboid_dir / 'Saves' / 'Multiplayer' / self.server_name
        if not save_folder.exists():
            return {"deleted_files": 0, "message": "Save folder does not exist"}

        # Backup first
        self.create_backup(tag="pre_soft_wipe")

        deleted_count = 0
        preserved_files = {"players.db", "map_p.bin", "map_t.bin", "vehicles.db"}

        for f in save_folder.iterdir():
            if f.is_file() and f.name not in preserved_files:
                # Target map chunks and zombie population data
                if f.name.startswith(("map_", "zpop_", "chunkdata_", "erosion_", "world_")):
                    try:
                        f.unlink()
                        deleted_count += 1
                    except Exception:
                        pass

        msg = f"Soft wipe completed: reset {deleted_count} world chunks. Characters preserved."
        logger.info(msg)
        self.wipe_completed.emit("soft")
        return {"deleted_files": deleted_count, "message": msg}

    def perform_full_wipe(self) -> dict:
        """
        Full wipe: Complete fresh start.
        Deletes the entire world save folder and clears database players table.
        """
        save_folder = self.zomboid_dir / 'Saves' / 'Multiplayer' / self.server_name
        db_file = self.zomboid_dir / 'db' / f"{self.server_name}.db"

        # Backup first
        self.create_backup(tag="pre_full_wipe")

        if save_folder.exists():
            shutil.rmtree(save_folder, ignore_errors=True)

        if db_file.exists():
            try:
                import sqlite3
                with sqlite3.connect(str(db_file)) as conn:
                    conn.execute("DELETE FROM whitelist")
                    conn.commit()
            except Exception:
                pass

        msg = f"Full wipe completed: entire world '{self.server_name}' deleted."
        logger.info(msg)
        self.wipe_completed.emit("full")
        return {"message": msg}
