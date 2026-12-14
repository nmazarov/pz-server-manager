import os
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from core.backup_manager import BackupManager
from core.dashboard import snapshot
from core.server_installer import ServerInstaller
from core.server_process import ServerProcess
from web.auth import AuthManager
from web.server import create_app


@pytest.fixture
def panel(tmp_path, monkeypatch):
    paths = dict(zomboid_dir=tmp_path, server_dir=tmp_path/'game',
                 server_config_dir=tmp_path/'Server', steamcmd_dir=tmp_path/'steam')
    paths['server_dir'].mkdir()
    paths['server_config_dir'].mkdir()
    auth = AuthManager(tmp_path/'auth.json')
    monkeypatch.setattr(ServerProcess, 'detect_and_attach_running_server', lambda self: None)
    client = TestClient(create_app(paths, auth_manager=auth))
    client.headers['Authorization'] = 'Bearer ' + auth.create_session()
    return client


def test_metrics():
    data = snapshot(os.getpid())
    assert data['uptime'] >= 0
    assert data['server_ram_mb'] > 0
    assert snapshot(None)['uptime'] is None


def test_world_archive_roundtrip(tmp_path):
    manager = BackupManager({'zomboid_dir': tmp_path}, 'Example')
    save = tmp_path/'Saves'/'Multiplayer'/'Example'/'world.bin'
    save.parent.mkdir(parents=True)
    save.write_bytes(b'original')
    archive = manager.create_backup()
    save.write_bytes(b'new')
    assert manager.restore_backup(archive)
    assert save.read_bytes() == b'original'
    assert not (save.parent.parent/'world.bin').exists()


def test_preferences_and_moderation(panel):
    panel.post('/api/preferences', json={'watchdog_enabled':False})
    assert panel.get('/api/watchdog').json()['enabled'] is False
    result = panel.post('/api/players/action', json={'action':'kick', 'player':'left'})
    assert result.json()['success'] is False
    result = panel.post('/api/backups/create', json={'tag':'sample'}).json()
    assert result['success']
    assert panel.delete('/api/backups/'+result['file']).json()['success']


def test_installer_progress(panel, monkeypatch):
    def fake_install(self, beta_branch, beta_password, progress_callback, log_callback):
        assert beta_branch == ''
        progress_callback(37, 'Downloading')
        log_callback('test log')
    monkeypatch.setattr(ServerInstaller, 'install_or_update', fake_install)
    assert panel.post('/api/install/start', json={'branch':'public'}).json()['success']
    for _ in range(50):
        result = panel.get('/api/install/status').json()
        if not result['running']:
            break
        time.sleep(.02)
    assert result['progress'] == 100 and 'test log' in result['log']


@pytest.mark.skipif(not shutil.which('bash'), reason='Bash required')
def test_vps_menu(tmp_path):
    fake = tmp_path/'systemctl'
    fake.write_text('#!/bin/sh\necho "systemctl $*"\n')
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(tmp_path)+os.pathsep+os.environ['PATH'])
    result = subprocess.run(['bash','setup_vps.sh'], input='5\n0\n', text=True,
                            capture_output=True, check=True, env=env, timeout=10)
    assert 'systemctl status --no-pager pz-web-manager.service' in result.stdout
    assert 'game-install' not in result.stdout
    assert 'Установить / обновить' in result.stdout
