#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FastAPI Server & WebSockets Backend for PZ Server Manager Web Dashboard.
Exposes full server control, live console, settings, sandbox, and mod compatibility.
"""

import os
from urllib.parse import quote
import sys
import json
import re
import asyncio
import logging
import platform
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends, HTTPException, Query, Header, Request, status, Body
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.config_manager import ConfigManager
from core.server_process import ServerProcess, check_ports_in_use
from core.mod_manager import ModManager
from core.server_installer import (
    ServerInstaller, fetch_available_server_branches,
    get_installed_server_buildid, buildid_to_game_version,
    check_server_update_available
)
from core.backup_manager import BackupManager
from core.player_manager import PlayerManager
from core.watchdog_manager import WatchdogManager
from core.network_helper import NetworkHelper
from core.map_manager import MapManager
from web.auth import AuthManager
from core.dashboard import snapshot
from core.operations import synchronized, revision

logger = logging.getLogger("pz_web")

def _resolve_static_dir() -> Path:
    candidates = []
    if getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "web" / "static")
        candidates.append(exe_dir / "static")
        if hasattr(sys, '_MEIPASS'):
            meipass_dir = Path(sys._MEIPASS)
            candidates.append(meipass_dir / "web" / "static")
            candidates.append(meipass_dir / "static")
    candidates.append(Path(__file__).resolve().parent / "static")
    candidates.append(Path.cwd() / "web" / "static")
    for c in candidates:
        if c.exists() and (c / "index.html").exists():
            return c
    return candidates[0]

STATIC_DIR = _resolve_static_dir()


def create_app(
    paths: Dict[str, Path],
    auth_manager: Optional[AuthManager] = None,
    server_process: Optional[ServerProcess] = None,
    config_manager: Optional[ConfigManager] = None,
    mod_manager: Optional[ModManager] = None,
    installer: Optional[ServerInstaller] = None,
    player_manager: Optional[Any] = None,
) -> FastAPI:
    """Create and configure the FastAPI web application."""
    limiter = Limiter(key_func=get_remote_address)
    app = FastAPI(title="PZ Server Manager Web", version="2.0.1")
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"], # Restrict to dashboard origin
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if auth_manager is None:
        auth_manager = AuthManager()

    embedded = config_manager is not None
    if config_manager is None:
        config_manager = ConfigManager(paths)
    if server_process is None:
        server_process = ServerProcess(paths)
    if mod_manager is None:
        mod_manager = ModManager(paths)
    if installer is None:
        installer = ServerInstaller(paths)
    if player_manager is None:
        try:
            player_manager = PlayerManager(paths, "servertest")
        except Exception:
            player_manager = None

    map_manager = MapManager(paths, "servertest")
    from core.config_manager import AppPreferences
    saved = AppPreferences.load(paths)
    watchdog_enabled = [saved.get('watchdog_enabled', True)]
    current_srv_name = [saved.get('last_server_name', 'servertest')]
    current_srv_ram = [saved.get('last_ram_gb', 6)]

    def select_world(name):
        if not name or name in ('.', '..') or any(c in name for c in '/\\\0'):
            raise HTTPException(400, "Invalid server name")
        if embedded and name != config_manager._server_name:
            raise HTTPException(409, "Выберите мир в Desktop и обновите панель")
        current_srv_name[0] = name
        if not server_process.is_running():
            server_process._server_name = name
        for manager in (config_manager, mod_manager, player_manager):
            if manager is not None:
                manager.set_server_name(name)
        map_manager.server_name = name

    select_world(config_manager._server_name if embedded else current_srv_name[0])

    def active_world():
        return config_manager._server_name if embedded else current_srv_name[0]

    def launch_backup(name):
        if AppPreferences.load(paths).get("auto_backup", True):
            BackupManager(paths, name).create_backup(tag="launch", automatic=True)
            add_console_line(f"Создана копия мира {name}")

    def on_proc_exit(code: int):
        if watchdog_enabled[0] and code != 0 and not server_process.is_running():
            logger.warning(f"Watchdog: Server exited unexpectedly (code {code}), restarting in 5s...")
            add_console_line(f"🛡️ [Watchdog]: Обнаружен краш сервера (код {code}). Авто-перезапуск через 5 сек...")
            def do_restart():
                if watchdog_enabled[0] and not server_process.is_running():
                    try:
                        result = api_server_start(StartReq(server_name=active_world(), ram_gb=current_srv_ram[0]), token="")
                        if not result["success"]:
                            add_console_line(result["message"], True)
                    except Exception as exc:
                        add_console_line(str(exc), True)
            threading.Timer(5.0, do_restart).start()

    if not embedded and hasattr(server_process, 'process_exited'):
        try:
            server_process.process_exited.connect(on_proc_exit)
        except Exception:
            pass

    if player_manager:
        try:
            server_process.output_received.connect(player_manager.parse_console_line)
            server_process.server_stopped.connect(player_manager.clear_online_players)
        except Exception:
            pass

    # ── Console Log Buffer & Smart Filtering ───────────────────────
    console_history: List[str] = []
    MAX_HISTORY = 1000
    current_launch_stage = ["Сервер запущен и готов к игре!" if server_process.is_running() else "Сервер остановлен"]

    # ── Active WebSockets Manager ───────────────────────────────────
    class ConnectionManager:
        def __init__(self):
            self.active_connections: List[WebSocket] = []

        async def connect(self, websocket: WebSocket):
            await websocket.accept()
            self.active_connections.append(websocket)

        def disconnect(self, websocket: WebSocket):
            if websocket in self.active_connections:
                self.active_connections.remove(websocket)

        async def broadcast(self, data: dict):
            for conn in list(self.active_connections):
                try:
                    await conn.send_json(data)
                except Exception:
                    self.disconnect(conn)

    ws_manager = ConnectionManager()
    loop_holder = {"loop": None}

    def set_server_stage(stage: str):
        if current_launch_stage[0] != stage:
            current_launch_stage[0] = stage
            loop = loop_holder.get("loop")
            if loop and ws_manager.active_connections:
                asyncio.run_coroutine_threadsafe(
                    ws_manager.broadcast({"type": "stage", "stage": stage}),
                    loop
                )

    def filter_and_format_log(raw_line: str, is_error: bool = False) -> Optional[str]:
        if not raw_line:
            return None
        line = raw_line.strip()
        if not line:
            return None

        lower = line.lower()

        # Update launch stage milestones
        if "workshop: download" in lower or "workshop: downloadpending" in lower or "workshop: item state" in lower:
            set_server_stage("Проверка и загрузка модов мастерской Steam...")
        elif "loading: media/maps" in lower or "loading world" in lower or "worlddictionary" in lower or "spawnregions" in lower:
            set_server_stage("Загрузка карты и параметров мира...")
        elif "loading: media/lua" in lower or "loading lua script" in lower:
            set_server_stage("Загрузка скриптов модов (Lua)...")
        elif "*** server started ***" in lower or "server started" in lower:
            set_server_stage("Сервер запущен и готов к игре!")
        elif "shutdown handling started" in lower or "server exited" in lower:
            set_server_stage("Сервер остановлен")
        elif "exception in thread" in lower or "nullpointerexception" in lower or "fatal:" in lower:
            set_server_stage("Ошибка запуска сервера (см. консоль)!")

        # 1. Filter out repetitive / noisy spam
        if "workshop: downloadpending getitemstate()=" in lower or "workshop: download 0/0" in lower:
            return None
        if "no packet handler for type:" in lower:
            return None
        if "iclientugc::getitemstate took too long" in lower:
            return None
        if "contentupdatecontext.cpp" in lower:
            return None
        if "zombie.core.skinnedmodel.advancedanimation.animnode" in lower:
            return None
        if "zombie.asset.assetmanager.doload" in lower:
            return None

        # 2. Highlight and clean up important events
        if "workshop: item state downloadpending -> installed id=" in lower:
            m = re.search(r'ID=(\d+)', line)
            wid = m.group(1) if m else ""
            return f"📦 [Мастерская Steam] Мод проверен/установлен (ID: {wid})"

        if "workshop: onitemnotdownloaded" in lower or "workshop: item state downloadpending -> fail" in lower:
            m = re.search(r'ID=(\d+)', line, re.IGNORECASE)
            wid = m.group(1) if m else ""
            return f"❌ [Мастерская Steam] СБОЙ загрузки мода ID: {wid}!"

        if "*** server started ***" in lower or "server started" in lower:
            return "🟢 СЕРВЕР УСПЕШНО ЗАПУЩЕН! Игроки могут подключаться."

        if "connected new client" in lower:
            return f"👤 [Игроки] Подключился новый клиент"
        if "steam client" in lower and "is initiating a connection" in lower:
            return f"🔗 [Игроки] Входящее подключение Steam..."

        if "exception in thread" in lower or "nullpointerexception" in lower or is_error:
            return f"🚨 [ОШИБКА] {line}"

        # Clean off internal logger prefixes like "LOG  : General      f:0 st:13,879,520> "
        cleaned = re.sub(r'^(?:LOG|WARN)\s*:\s*[A-Za-z0-9_-]+\s+f:\d+\s+st:[\d,]+>\s*', '', line)
        return cleaned if cleaned else line

    def add_console_line(line: str, is_error: bool = False):
        formatted = filter_and_format_log(line, is_error=is_error)
        if not formatted:
            return
        ts = datetime.now().strftime('%H:%M:%S')
        entry = f"[{ts}] {formatted}"
        console_history.append(entry)
        if len(console_history) > MAX_HISTORY:
            console_history.pop(0)

        loop = loop_holder.get("loop")
        if loop and ws_manager.active_connections:
            asyncio.run_coroutine_threadsafe(
                ws_manager.broadcast({"type": "console", "line": entry}),
                loop
            )

    # Attach listeners cleanly without duplicates
    if hasattr(server_process, 'add_output_listener'):
        server_process.add_output_listener(lambda text: player_manager.parse_console_line(text))
        server_process.add_output_listener(lambda text: add_console_line(text, False))
    else:
        server_process.output_received.connect(lambda text: add_console_line(text, False))

    server_process.error_received.connect(lambda text: add_console_line(text, True))

    # ── Installation Worker State ───────────────────────────────────
    install_state = {
        "running": False,
        "progress": 0,
        "message": "Ready",
        "logs": []
    }

    # ── Auth Dependency ─────────────────────────────────────────────
    def get_token(
        authorization: Optional[str] = Header(None),
        token: Optional[str] = Query(None)
    ) -> str:
        t = token
        if not t and authorization:
            if authorization.startswith("Bearer "):
                t = authorization[7:]
            else:
                t = authorization
        if not auth_manager.validate_session(t):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired session token"
            )
        return t

    # ── System Metrics Helper ───────────────────────────────────────
    def get_system_metrics() -> dict:
        running = server_process.is_running()
        pid = server_process.get_pid() if running else None
        return dict(snapshot(pid), server_running=running, server_pid=pid)

    # ── Background Metrics Broadcast Task ───────────────────────────
    async def metrics_broadcaster():
        while True:
            await asyncio.sleep(2.0)
            if ws_manager.active_connections:
                metrics = get_system_metrics()
                await ws_manager.broadcast({"type": "metrics", "data": metrics})

    @app.on_event("startup")
    async def on_startup():
        loop_holder["loop"] = asyncio.get_event_loop()
        asyncio.create_task(metrics_broadcaster())

    # ── Models ──────────────────────────────────────────────────────
    class LoginReq(BaseModel):
        password: str

    class StartReq(BaseModel):
        server_name: Optional[str] = "servertest"
        ram_gb: Optional[int] = 6

    class CommandReq(BaseModel):
        command: str

    class QuickActionReq(BaseModel):
        action: str
        extra: Optional[str] = ""

    class ModReq(BaseModel):
        id_or_url: str

    class InstallReq(BaseModel):
        branch: Optional[str] = ""
        password: Optional[str] = ""

    # ── REST API Endpoints ──────────────────────────────────────────

    @app.post("/api/login")
    @limiter.limit("5/minute")
    def api_login(request: Request, body: LoginReq):
        if auth_manager.verify_password(body.password):
            token = auth_manager.create_session()
            return {"success": True, "token": token}
        raise HTTPException(status_code=400, detail="Invalid password")

    @app.post("/api/logout")
    def api_logout(token: str = Depends(get_token)):
        auth_manager.revoke_session(token)
        return {"success": True}

    @app.get("/api/metrics")
    def api_get_metrics(token: str = Depends(get_token)):
        return get_system_metrics()

    @app.get("/api/console/history")
    def api_console_history(token: str = Depends(get_token)):
        if len(console_history) == 0:
            log_file = paths.get('zomboid_dir', Path.home() / 'Zomboid') / 'server-console.txt'
            if log_file.exists():
                try:
                    with open(log_file, 'r', encoding='utf-8', errors='replace') as f:
                        lines = [line.rstrip('\r\n') for line in f.readlines()[-300:]]
                        for line in lines:
                            cleaned = filter_and_format_log(line)
                            if cleaned:
                                console_history.append(f"[{datetime.now().strftime('%H:%M:%S')}] {cleaned}")
                except Exception as e:
                    logger.debug(f"Could not seed console history: {e}")
        return {"lines": list(console_history)[-200:]}

    @app.get("/api/status")
    def api_status(token: str = Depends(get_token)):
        if not server_process.is_running():
            server_process.detect_and_attach_running_server()

        p = paths['server_dir']
        is_installed = any(
            (p / n).exists() for n in [
                'ProjectZomboid64.exe', 'StartServer64.bat',
                'start-server.sh', 'ProjectZomboid64'
            ]
        )
        target_version = 42
        try:
            bid = get_installed_server_buildid(p)
            if bid:
                v = buildid_to_game_version(bid)
                if v.startswith("41"):
                    target_version = 41
        except Exception:
            pass

        prefs = AppPreferences.load(paths)
        saved_server_name = active_world()
        try:
            saved_ram_gb = int(prefs.get('last_ram_gb', 6))
        except Exception:
            saved_ram_gb = 6

        pub_ip = NetworkHelper.get_public_ip(timeout=1.0) or NetworkHelper.get_local_ip()
        loc_ip = NetworkHelper.get_local_ip()
        game_port = 16261
        try:
            ini_data = config_manager.load_server_ini()
            game_port = int(ini_data.get('DefaultPort', 16261))
        except Exception:
            pass

        is_run = server_process.is_running()
        return {
            "installed": is_installed,
            "running": is_run,
            "is_running": is_run,
            "monitor_only": server_process.monitor_only,
            "pid": server_process.get_pid(),
            "target_version": target_version,
            "public_ip": pub_ip,
            "local_ip": loc_ip,
            "game_port": game_port,
            "server_name": saved_server_name,
            "ram_gb": saved_ram_gb,
            "auto_backup": prefs.get("auto_backup", True),
            "stage": current_launch_stage[0],
            "metrics": get_system_metrics()
        }

    @app.post("/api/server/start")
    @synchronized
    def api_server_start(req: StartReq, token: str = Depends(get_token)):
        if server_process.is_running():
            return {"success": False, "message": "Server is already running."}

        if install_state["running"]:
            return {"success": False, "message": "Дождитесь завершения установки"}
        name = (req.server_name or "").strip() or "servertest"
        select_world(name)
        ram_gb = int(req.ram_gb or 6)

        AppPreferences.save(paths, {
            'last_server_name': name,
            'last_ram_gb': ram_gb
        })
        current_srv_ram[0] = ram_gb
        try:
            launch_backup(name)
        except Exception as exc:
            error = f"Запуск отменён. Не создана копия {name}: {exc}"
            add_console_line(error, True)
            return {"success": False, "message": error}

        try:
            server_process.start(name, ram_gb=req.ram_gb)
            add_console_line(f"Starting server '{name}' with {req.ram_gb} GB RAM...")
            return {"success": True}
        except Exception as e:
            return {"success": False, "message": str(e)}



    @app.get("/api/translations")
    def api_get_translations():
        from core.translations import TRANSLATIONS
        return TRANSLATIONS

    @app.get("/api/preferences")
    def api_get_preferences(token: str = Depends(get_token)):
        return AppPreferences.load(paths)

    @app.post("/api/preferences")
    @synchronized
    def api_save_preferences(data: Dict[str, Any], token: str = Depends(get_token)):
        if data.get("last_server_name"):
            if server_process.is_running() and data["last_server_name"] != active_world():
                raise HTTPException(409, "Stop the server before changing worlds")
            select_world(data["last_server_name"])
        if "watchdog_enabled" in data:
            watchdog_enabled[0] = bool(data["watchdog_enabled"])
        AppPreferences.save(paths, data)
        return {"success": True}

    @app.post("/api/server/stop")
    @synchronized
    def api_server_stop(token: str = Depends(get_token)):
        if not server_process.is_running():
            return {"success": True, "message": "Сервер уже остановлен."}
        if not server_process.stop():
            return {"success": False, "message": "Остановка не подтверждена. Проверьте консоль владельца процесса."}
        add_console_line("Server stopped")
        return {"success": True}

    @app.post("/api/server/restart")
    @synchronized
    def api_server_restart(token: str = Depends(get_token)):
        if not server_process.stop():
            return {"success": False, "message": "Не удалось остановить сервер"}
        return api_server_start(StartReq(server_name=active_world(), ram_gb=current_srv_ram[0]), token)

    def submit(command):
        if not server_process.send_command(command):
            raise HTTPException(409, "Команда не отправлена. Проверьте процесс и доступность консоли.")

    @app.post("/api/server/command")
    def api_server_command(req: CommandReq, token: str = Depends(get_token)):
        cmd = req.command.strip()
        if not cmd:
            return {"success": False, "message": "Empty command"}
        submit(cmd)
        add_console_line(f"> {cmd}")
        return {"success": True}

    @app.post("/api/server/quick-action")
    def api_quick_action(req: QuickActionReq, token: str = Depends(get_token)):
        act = req.action.lower()
        if act == "save":
            submit("save")
            add_console_line("> [Admin Action]: save")
            return {"success": True, "message": "Save command sent"}
        elif act == "rain":
            cmd = "stoprain" if getattr(server_process, "_rain", False) else "startrain"
            submit(cmd)
            server_process._rain = not getattr(server_process, "_rain", False)
            add_console_line(f"> [Admin Action]: {cmd}")
            return {"success": True, "message": f"Rain command: {cmd}"}
        elif act == "chopper":
            submit("chopper")
            add_console_line("> [Admin Action]: chopper (Helicopter event triggered)")
            return {"success": True, "message": "Helicopter command sent"}
        elif act == "broadcast":
            msg = req.extra.strip().replace('"', "'")
            submit(f'servermsg "{msg}"')
            add_console_line(f'> [Admin Announcement]: servermsg "{msg}"')
            return {"success": True, "message": f"Broadcast sent: {msg}"}
        elif act == "gunshot":
            submit("gunshot")
            add_console_line("> [Admin Action]: gunshot (Ambient gunshot event)")
            return {"success": True, "message": "Gunshot event triggered"}
        return {"success": False, "message": "Unknown action"}

    # ── Live Player Dashboard & Watchdog ────────────────────────────

    class PlayerActionReq(BaseModel):
        action: str  # kick, ban, teleport, admin, whitelist_add, whitelist_remove, refresh
        player: Optional[str] = ""
        target: Optional[str] = ""
        reason: Optional[str] = "Action by Administrator"
        level: Optional[str] = "admin"

    @app.get("/api/players")
    def api_get_players(token: str = Depends(get_token)):
        online = player_manager.get_online_players()
        return {
            "players": online,
            "count": len(online)
        }

    @app.post("/api/players/action")
    def api_player_action(req: PlayerActionReq, token: str = Depends(get_token)):
        act = req.action.lower()
        if act in ("kick", "ban") and req.player not in player_manager.get_online_players():
            return {"success": False, "message": "Игрок уже вышел"}
        if act == "refresh":
            if server_process.is_running():
                submit("players")
            return {"success": True, "players": player_manager.get_online_players()}
        elif act == "kick":
            cmd = player_manager.cmd_kick(req.player, req.reason or "Kicked by Administrator")
        elif act == "ban":
            cmd = player_manager.cmd_ban(req.player, req.reason or "Banned by Administrator")
        elif act == "teleport":
            cmd = player_manager.cmd_teleport(req.player, req.target)
        elif act == "admin":
            cmd = player_manager.cmd_set_access(req.player, req.level or "admin")
        elif act == "whitelist_add":
            ok = player_manager.add_to_whitelist(req.player)
            return {"success": ok}
        elif act == "whitelist_remove":
            ok = player_manager.remove_from_whitelist(req.player)
            return {"success": ok}
        else:
            return {"success": False, "message": "Unknown action"}

        if cmd and server_process.is_running():
            if not server_process.send_command(cmd):
                return {"success": False, "message": "Консоль сервера недоступна"}
            add_console_line(f"> [Player Action]: {cmd}")
            return {"success": True, "command": cmd}
        elif not server_process.is_running():
            return {"success": False, "message": "Сервер не запущен"}
        return {"success": True}

    @app.get("/api/watchdog")
    def api_get_watchdog(token: str = Depends(get_token)):
        return {"enabled": watchdog_enabled[0]}

    @app.post("/api/watchdog/toggle")
    def api_toggle_watchdog(req: Dict[str, Any], token: str = Depends(get_token)):
        watchdog_enabled[0] = bool(req.get("enabled", True))
        return {"success": True, "enabled": watchdog_enabled[0]}

    # ── Settings & Sandbox ──────────────────────────────────────────

    def check_revision(path, expected):
        if not expected or expected != revision(path):
            raise HTTPException(409, "Изменился мир или файл. Скопируйте правки и обновите раздел перед сохранением.")

    @app.get("/api/settings")
    @synchronized
    def api_get_settings(response: Response, token: str = Depends(get_token)):
        config_manager.invalidate()
        data = config_manager.load_server_ini()
        response.headers["ETag"] = revision(config_manager.get_ini_path())
        response.headers["X-PZ-World"] = quote(active_world(), safe="")
        response.headers["Cache-Control"] = "no-store"
        return data

    @app.post("/api/settings")
    @synchronized
    def api_save_settings(data: Dict[str, Any], response: Response, if_match: Optional[str] = Header(None),
                         token: str = Depends(get_token)):
        check_revision(config_manager.get_ini_path(), if_match)
        config_manager.invalidate()
        try:
            current = config_manager.load_server_ini()
            current.update(data)
            config_manager.save_server_ini(current)
            response.headers["ETag"] = revision(config_manager.get_ini_path())
            return {"success": True}
        except Exception as e:
            return {"success": False, "message": str(e)}

    @app.get("/api/sandbox")
    @synchronized
    def api_get_sandbox(response: Response, token: str = Depends(get_token)):
        config_manager.invalidate()
        data = config_manager.load_sandbox_vars()
        response.headers["ETag"] = revision(config_manager.get_sandbox_path())
        response.headers["X-PZ-World"] = quote(active_world(), safe="")
        response.headers["Cache-Control"] = "no-store"
        return data

    @app.get("/api/sandbox/full")
    def api_get_sandbox_full(token: str = Depends(get_token)):
        try:
            sb, meta = config_manager.load_sandbox_vars_full()
            json_meta = {}
            if meta:
                for k, v in meta.items():
                    if isinstance(k, tuple) and len(k) == 2:
                        json_meta[f"{k[0]}.{k[1]}"] = str(v)
            return {"vars": sb, "meta": json_meta}
        except Exception as e:
            return {"vars": config_manager.load_sandbox_vars(), "meta": {}, "error": str(e)}

    @app.post("/api/sandbox")
    @synchronized
    def api_save_sandbox(data: Dict[str, Any], response: Response, if_match: Optional[str] = Header(None),
                         token: str = Depends(get_token)):
        check_revision(config_manager.get_sandbox_path(), if_match)
        config_manager.invalidate()
        try:
            current = config_manager.load_sandbox_vars()
            def deep_merge(target, src):
                for k, v in src.items():
                    if isinstance(v, dict) and isinstance(target.get(k), dict):
                        deep_merge(target[k], v)
                    else:
                        target[k] = v
            deep_merge(current, data)
            config_manager.save_sandbox_vars(current)
            response.headers["ETag"] = revision(config_manager.get_sandbox_path())
            return {"success": True}
        except Exception as e:
            return {"success": False, "message": str(e)}

    # ── Mods Management with Color Compatibility ───────────────────

    def get_target_build_version() -> int:
        try:
            bid = get_installed_server_buildid(paths['server_dir'])
            if bid:
                v = buildid_to_game_version(bid)
                if v.startswith("41"):
                    return 41
        except Exception:
            pass
        return 42

    class UpdateModReq(BaseModel):
        workshop_id: str
        name: Optional[str] = None
        mod_id: Optional[str] = None
        mod_ids: Optional[List[str]] = None
        map_folders: Optional[List[str]] = None

    @app.post("/api/mods/update")
    def api_update_mod(req: UpdateModReq, token: str = Depends(get_token)):
        wid = req.workshop_id.strip()
        for mod in mod_manager.mods:
            if str(mod.workshop_id) == wid:
                if req.name is not None:
                    mod.name = req.name.strip()
                if req.mod_id is not None:
                    mod.mod_id = req.mod_id.strip()
                if req.mod_ids is not None:
                    mod.mod_ids = [m.strip() for m in req.mod_ids if m.strip()]
                    if not mod.mod_id and mod.mod_ids:
                        mod.mod_id = mod.mod_ids[0]
                if req.map_folders is not None:
                    mod.map_folders = [m.strip() for m in req.map_folders if m.strip()]

                mod_manager._save_mods()
                try:
                    mod_manager.save_to_config()
                except Exception:
                    pass
                return {"success": True, "mod": mod.to_dict()}
        return {"success": False, "message": f"Mod {wid} not found"}

    @app.get("/api/mods")
    def api_get_mods(token: str = Depends(get_token)):
        target_version = get_target_build_version()
        is_installed = any((paths['server_dir'] / exe).exists() for exe in ["ProjectZomboid64.exe", "StartServer64.bat", "start-server.sh", "ProjectZomboid64"])
        bid = get_installed_server_buildid(paths['server_dir'])
        installed_version = buildid_to_game_version(bid) if bid else None

        mods_list = mod_manager.get_mods()
        from collections import Counter, defaultdict
        wid_counts = Counter(str(m.get("workshop_id")) for m in mods_list if m.get("workshop_id"))
        mod_to_wids = defaultdict(set)
        for m in mods_list:
            w_id = str(m.get("workshop_id") or "")
            raw_mids = m.get("mod_ids") or ([m.get("mod_id")] if m.get("mod_id") else [])
            for mid in raw_mids:
                if mid and mid.strip():
                    mod_to_wids[mid.strip()].add(w_id)

        mods_data = []
        for mod in mods_list:
            wid_str = str(mod.get("workshop_id", ""))
            status_code, reason = mod_manager.check_compatibility(mod, target_build=target_version)
            
            # Deduplicate internal mod_ids list
            raw_mids = mod.get("mod_ids") or ([mod.get("mod_id")] if mod.get("mod_id") else [])
            m_ids = list(dict.fromkeys(mid.strip() for mid in raw_mids if mid and mid.strip()))

            # Check duplicate Workshop ID (exact same workshop ID added multiple times)
            if wid_counts.get(wid_str, 0) > 1:
                status_code = "warning"
                reason = f"⚠️ Внимание: Workshop ID {wid_str} продублирован в списке!"
            
            # Check duplicate Mod IDs across DIFFERENT workshop items
            conflicting_mids = [mid for mid in m_ids if len(mod_to_wids.get(mid, set())) > 1]
            if conflicting_mids and status_code == "compatible":
                other_wids = set()
                for mid in conflicting_mids:
                    other_wids.update(mod_to_wids.get(mid, set()) - {wid_str})
                other_str = f" (моды: {', '.join(list(other_wids)[:3])})" if other_wids else ""
                status_code = "warning"
                reason = f"⚠️ Пересечение Mod ID ({', '.join(conflicting_mids)}) с другими модами{other_str}"

            mods_data.append({
                "workshop_id": wid_str,
                "name": mod.get("name", "Unknown"),
                "mod_id": m_ids[0] if m_ids else mod.get("mod_id", ""),
                "mod_ids": m_ids,
                "map_folders": mod.get("map_folders", []),
                "tags": mod.get("tags", []),
                "status": status_code,
                "reason": reason
            })
        return {
            "server_installed": is_installed,
            "installed_version": installed_version,
            "target_version": target_version,
            "mods": mods_data
        }

    @app.post("/api/mods/add")
    def api_add_mod(req: ModReq, token: str = Depends(get_token)):
        raw_input = req.id_or_url.strip()
        cid = mod_manager.parse_collection_id(raw_input)
        if not cid:
            return {"success": False, "message": "Неверный Workshop ID или ссылка на коллекцию"}

        is_collection_input = any(k in raw_input.lower() for k in ['collection', 'collections', 'browse'])

        # Check if it is a collection
        col = mod_manager.get_collection_mods(cid)
        if len(col) > 0:
            res = mod_manager.import_collection(cid)
            try:
                mod_manager.save_to_config()
            except Exception:
                pass
            return {
                "success": True,
                "is_collection": True,
                "added_count": res.get("added_count", 0),
                "total_items": res.get("total_items", len(col)),
                "message": f"Коллекция успешно импортирована: добавлено {res.get('added_count', 0)} модов (всего в коллекции {len(col)})."
            }

        if is_collection_input:
            return {
                "success": False,
                "message": "Это ссылка на коллекцию Steam, но в ней не найдено модов или она скрыта (Unlisted/Private/Friends-only). Сделайте коллекцию публичной (Public) в мастерской Steam для автоматического импорта всех модов."
            }

        try:
            info = mod_manager.add_mod(cid)
            try:
                mod_manager.save_to_config()
            except Exception:
                pass
            target_version = get_target_build_version()
            status_code, reason = mod_manager.check_compatibility(info, target_build=target_version)
            return {
                "success": True,
                "mod": info,
                "status": status_code,
                "reason": reason,
                "message": f"Мод {info.get('name', cid)} успешно добавлен."
            }
        except Exception as e:
            return {"success": False, "message": str(e)}

    @app.post("/api/mods/remove")
    def api_remove_mod(req: ModReq, token: str = Depends(get_token)):
        mod_manager.remove_mod(req.id_or_url.strip())
        try:
            mod_manager.save_to_config()
        except Exception:
            pass
        return {"success": True}

    @app.post("/api/mods/clear")
    def api_clear_mods(token: str = Depends(get_token)):
        mod_manager.clear_mods()
        try:
            mod_manager.save_to_config()
        except Exception:
            pass
        return {"success": True}

    @app.post("/api/mods/check")
    def api_check_mods(token: str = Depends(get_token)):
        target_version = get_target_build_version()
        report = mod_manager.check_all_mods_compatibility(target_build=target_version)
        return {
            "success": True,
            "total": report["total"],
            "compatible": len(report["compatible"]),
            "incompatible": len(report["incompatible"]),
            "warning": len(report["warning"]),
            "target_version": target_version
        }

    @app.post("/api/mods/preset")
    def api_apply_preset(req: QuickActionReq, token: str = Depends(get_token)):
        presets = {
            "vehicles": ["1510950729", "2642246942", "2618213077", "2386577907", "2788520752"],
            "weapons": ["2169435992", "2297098490", "2200145665", "2460154811"],
            "qol": ["2169435992", "2875848298", "2004998206", "2544353492", "2657661246", "2847184718"],
            "hardcore": ["2557792704", "2913137586", "2335368829", "2818577583"]
        }
        pack = presets.get(req.action.lower())
        if not pack:
            return {"success": False, "message": "Unknown preset pack"}

        added = 0
        for wid in pack:
            try:
                mod_manager.add_mod(wid)
                added += 1
            except Exception:
                pass
        return {"success": True, "added": added}

    @app.post("/api/mods/analyze")
    def api_analyze_mods(token: str = Depends(get_token)):
        report = mod_manager.analyze_and_order_mods()
        return {"success": True, "report": report}

    @app.post("/api/mods/save")
    @synchronized
    def api_save_mods(token: str = Depends(get_token)):
        try:
            mod_manager.save_to_config()
            return {"success": True}
        except Exception as e:
            return {"success": False, "message": str(e)}

    # ── Installer & Updates ─────────────────────────────────────────

    @app.get("/api/install/branches")
    def api_branches(token: str = Depends(get_token)):
        return fetch_available_server_branches()

    @app.get("/api/install/status")
    def api_install_status(token: str = Depends(get_token)):
        return {
            "running": install_state["running"],
            "in_progress": install_state["running"],
            "progress": install_state["progress"],
            "message": install_state["message"],
            "logs": install_state["logs"],
            "log": "\n".join(install_state["logs"][-150:])
        }

    @app.post("/api/install/start")
    @synchronized
    def api_install_start(req: InstallReq, token: str = Depends(get_token)):
        if server_process.is_running():
            return {"success": False, "message": "Сначала остановите игровой сервер"}
        if install_state["running"]:
            return {"success": False, "message": "Installation already in progress"}

        install_state["running"] = True
        install_state["progress"] = 0
        install_state["message"] = "Starting installation..."
        install_state["logs"] = []

        def worker():
            try:
                branch = req.branch.strip()
                if branch.lower() == 'public':
                    branch = ''
                pwd = (req.password or "").strip()
                installer.install_or_update(
                    beta_branch=branch,
                    beta_password=pwd,
                    progress_callback=lambda v, m: (
                        install_state.update({"progress": v, "message": m})
                    ),
                    log_callback=lambda l: (
                        install_state["logs"].append(l),
                        add_console_line(f"[Installer]: {l}")
                    )
                )
                install_state["progress"] = 100
                install_state["message"] = "Installation Complete!"
            except Exception as e:
                install_state["message"] = f"Failed: {e}"
            finally:
                install_state["running"] = False

        threading.Thread(target=worker, daemon=True).start()
        return {"success": True}

    @app.get("/api/install/check-update")
    def api_check_update(token: str = Depends(get_token)):
        return check_server_update_available(paths['server_dir'])

    # ── Backups ─────────────────────────────────────────────────────

    @app.get("/api/backups")
    def api_get_backups(token: str = Depends(get_token)):
        bm = BackupManager(paths, active_world())
        return bm.list_backups()

    class BackupCreateReq(BaseModel):
        tag: Optional[str] = "manual"

    @app.post("/api/backups/create")
    @synchronized
    def api_create_backup(req: Optional[BackupCreateReq] = None, token: str = Depends(get_token)):
        try:
            bm = BackupManager(paths, active_world())
            tag = req.tag if (req and req.tag) else "manual"
            b_path = bm.create_backup(tag=tag)
            return {"success": True, "file": Path(b_path).name}
        except Exception as e:
            return {"success": False, "message": str(e)}

    class BackupRestoreReq(BaseModel):
        filename: str

    @app.post("/api/backups/restore")
    @synchronized
    def api_restore_backup(req: BackupRestoreReq, token: str = Depends(get_token)):
        try:
            bm = BackupManager(paths, active_world())
            b_file = bm.backup_dir / req.filename
            if not b_file.exists():
                return {"success": False, "message": "Файл резервной копии не найден"}
            if server_process.is_running() or server_process.find_running_server_pids():
                return {"success": False, "message": "Сначала остановите сервер"}
            config_manager.invalidate()
            if b_file.name != req.filename or b_file.suffix != ".zip" or not bm.restore_backup(b_file):
                return {"success": False, "message": "Не удалось восстановить архив"}
            return {"success": True}
        except Exception as e:
            return {"success": False, "message": str(e)}

    @app.delete("/api/backups/{filename}")
    @synchronized
    def api_delete_backup(filename: str, token: str = Depends(get_token)):
        try:
            bm = BackupManager(paths, active_world())
            b_file = bm.backup_dir / filename
            if not b_file.exists():
                return {"success": False, "message": "Файл не найден"}
            if b_file.name != filename or b_file.suffix != ".zip":
                return {"success": False, "message": "Некорректное имя архива"}
            b_file.unlink()
            return {"success": True}
        except Exception as e:
            return {"success": False, "message": str(e)}

    # ── Interactive World Map Endpoints ──────────────────────────────
    @app.get("/api/map/info")
    def api_map_info(token: str = Depends(get_token)):
        return map_manager.get_info()

    @app.get("/api/map/tile/{level}/{x}/{y}.png")
    def api_map_tile(level: int, x: int, y: int):
        data = map_manager.get_tile(level, x, y)
        if data:
            return Response(content=data, media_type="image/png", headers={"Cache-Control": "public, max-age=86400, immutable"})
        return Response(status_code=404, content=b"")

    @app.get("/api/map/players")
    def api_map_players(token: str = Depends(get_token)):
        online_list = []
        if player_manager:
            try:
                online_list = [p.get("name") or p.get("username") for p in player_manager.get_online_players()]
            except Exception:
                pass
        return map_manager.get_players(online_list)

    @app.get("/api/map/pois")
    def api_map_pois(category: Optional[str] = None, token: str = Depends(get_token)):
        return {"ok": True, "pois": map_manager.get_pois(category)}

    @app.get("/api/map/buildings")
    def api_map_buildings(
        x0: float = Query(...),
        y0: float = Query(...),
        x1: float = Query(...),
        y1: float = Query(...),
        floor: Optional[int] = Query(None),
        category: Optional[str] = Query(None),
        token: str = Depends(get_token)
    ):
        buildings = map_manager.get_buildings_in_bounds(x0, y0, x1, y1, floor=floor, category=category)
        return {"ok": True, "buildings": buildings, "count": len(buildings)}

    @app.get("/api/map/building_at")
    def api_map_building_at(
        x: float = Query(...),
        y: float = Query(...),
        floor: Optional[int] = Query(None),
        token: str = Depends(get_token)
    ):
        b = map_manager.get_building_at(x, y, floor=floor)
        return {"ok": True, "building": b}

    @app.post("/api/map/teleport")
    def api_map_teleport(req: dict = Body(...), token: str = Depends(get_token)):
        username = req.get("username", "").strip()
        x = req.get("x")
        y = req.get("y")
        z = req.get("z", 0)
        if not username or x is None or y is None:
            return {"ok": False, "error": "Не указано имя игрока или координаты"}
        cmd = f'teleportto "{username}" {int(x)},{int(y)},{int(z)}'
        if not server_process.send_command(cmd):
            return {"ok": False, "error": "Команда не отправлена"}
        add_console_line(f"> {cmd}")
        return {"ok": True, "message": f"Команда телепортации отправлена: {cmd}"}

    @app.post("/api/map/save")
    def api_map_save(token: str = Depends(get_token)):
        if not server_process.send_command("save"):
            return {"ok": False, "error": "Команда не отправлена"}
        add_console_line("> save")
        return {"ok": True, "message": "Сервер сохраняет мир..."}

    # ── WebSocket for Live Console ──────────────────────────────────

    @app.websocket("/ws/console")
    async def websocket_console(websocket: WebSocket, token: Optional[str] = Query(None)):
        loop_holder["loop"] = asyncio.get_running_loop()
        if not auth_manager.validate_session(token):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await ws_manager.connect(websocket)

        # Send initial console history
        for line in console_history[-100:]:
            await websocket.send_json({"type": "console", "line": line})

        # Send initial metrics
        await websocket.send_json({"type": "metrics", "data": get_system_metrics()})

        try:
            while True:
                msg = await websocket.receive_json()
                m_type = msg.get("type")
                if m_type == "command":
                    cmd = msg.get("text", "").strip()
                    if cmd:
                        if server_process.send_command(cmd):
                            add_console_line(f"> {cmd}")
                        else:
                            await websocket.send_json({"type": "console", "line": "Команда не отправлена"})
        except WebSocketDisconnect:
            ws_manager.disconnect(websocket)
        except Exception:
            ws_manager.disconnect(websocket)

    # ── Static UI Mounting ──────────────────────────────────────────
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/")
        def serve_index():
            return FileResponse(STATIC_DIR / "index.html")

    return app
