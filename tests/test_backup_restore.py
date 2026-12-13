import os
import tempfile
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtCore import QCoreApplication
from core.backup_manager import BackupManager


class BackupRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = BackupManager({"zomboid_dir": self.root}, "testworld")
        self.config = self.root / "Server" / "testworld.ini"
        self.config.parent.mkdir()
        self.config.write_text("original")

    def archive(self, entries):
        path = self.root / "input.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, value in entries:
                info = zipfile.ZipInfo(name.replace('\\', '/'))
                # Preserve raw hostile names on Windows, where ZipInfo normalizes separators.
                info.filename = name
                archive.writestr(info, value)
        return str(path)

    def test_round_trip(self):
        save = self.root / "Saves" / "Multiplayer" / "testworld" / "map.bin"
        save.parent.mkdir(parents=True)
        save.write_bytes(b"world")
        path = self.manager.create_backup()
        self.config.write_text("changed")
        save.unlink()
        self.assertTrue(self.manager.restore_backup(path))
        self.assertEqual(self.config.read_text(), "original")
        self.assertEqual(save.read_bytes(), b"world")

    def test_rejects_invalid_members_before_writing(self):
        for member in ("../escape", "Server/other.ini", "Saves/other/map.bin",
                       "Saves/testworld/../escape", "Saves/testworld/a\\b",
                       "/absolute", "db/other.db"):
            with self.subTest(member=member):
                self.config.write_text("original")
                path = self.archive([("Server/testworld.ini", "changed"), (member, "bad")])
                self.assertFalse(self.manager.restore_backup(path))
                self.assertEqual(self.config.read_text(), "original")

    def test_rejects_empty_archive(self):
        self.assertFalse(self.manager.restore_backup(self.archive([])))

    def test_rejects_duplicate_destination(self):
        path = self.archive([("Server/testworld.ini", "first"),
                             ("Server/testworld.ini", "second")])
        self.assertFalse(self.manager.restore_backup(path))
        self.assertEqual(self.config.read_text(), "original")

    def test_rejects_symlink_outside_root(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "target"
            target.write_text("untouched")
            self.config.unlink()
            try:
                self.config.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            path = self.archive([("Server/testworld.ini", "changed")])
            self.assertFalse(self.manager.restore_backup(path))
            self.assertEqual(target.read_text(), "untouched")


if __name__ == "__main__":
    unittest.main()
