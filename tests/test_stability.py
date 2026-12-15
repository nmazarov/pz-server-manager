"""Release gates for world isolation. No host process or game data is touched."""
from pathlib import Path
import os
import zipfile
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from core.backup_manager import BackupManager
from core.server_process import ServerProcess
from web.auth import AuthManager
from web.server import create_app


@pytest.fixture
def paths(tmp_path):
    paths = dict(zomboid_dir=tmp_path, server_dir=tmp_path/'game',
                 server_config_dir=tmp_path/'Server', steamcmd_dir=tmp_path/'steam')
    for path in paths.values():
        path.mkdir(exist_ok=True)
    return paths


@pytest.fixture
def panel(paths):
    auth = AuthManager(paths['zomboid_dir']/'test.json')
    process = ServerProcess(paths)
    process.find_running_server_pids = Mock(return_value=[])
    process.start = Mock()
    client = TestClient(create_app(paths, auth_manager=auth, server_process=process))
    client.headers['Authorization'] = 'Bearer ' + auth.create_session()
    return client, process


def test_scope_and_same_second(paths):
    b = BackupManager(paths, 'Camp')
    folder = paths['server_config_dir']
    for name in ('Camp.ini', 'Camp2.ini', 'Camp_extra.ini', 'Camp_SandboxVars.lua'):
        (folder/name).write_text('old')
    with patch('core.backup_manager.datetime') as clock:
        clock.now.return_value.strftime.return_value = 'same'
        a = b.create_backup()
        (folder/'Camp.ini').write_text('new')
        c = b.create_backup()
    assert a != c
    with zipfile.ZipFile(a) as z:
        assert set(z.namelist()) == {'Server/Camp.ini', 'Server/Camp_SandboxVars.lua'}
        assert z.read('Server/Camp.ini') == b'old'


def test_rotation_preserves_manual_legacy_and_other_world(paths):
    b = BackupManager(paths, 'Camp')
    old = b.backup_dir/'old.zip'
    with zipfile.ZipFile(old, 'w') as z:
        z.writestr('Saves/Camp/region', b'world')
    manual = Path(b.create_backup(tag='auto'))
    for world in ['Camp', 'Camp2']:
        b.set_server_name(world)
        for _ in range(12):
            b.create_backup('launch', automatic=True)
    assert manual.exists() and old.exists()
    assert len(list(b.backup_dir.glob('Camp_launch_*.zip'))) == 10
    assert len(list(b.backup_dir.glob('Camp2_launch_*.zip'))) == 10
    assert not b.restore_backup(old)
    b.set_server_name('Camp')
    assert b.restore_backup(old)


def test_replace_and_rollback(paths, monkeypatch):
    base = paths['zomboid_dir']
    b = BackupManager(paths,'Camp')
    world = base/'Saves'/'Multiplayer'/'Camp'
    world.mkdir(parents=True)
    (base/'db').mkdir()
    files = [world/'region', base/'Server'/'Camp.ini', base/'db'/'Camp.db']
    for path in files:
        path.write_bytes(b'archive')
    archive = b.create_backup()
    for path in files:
        path.write_bytes(b'live')
    extra = world/'extra'
    extra.write_bytes(b'live')
    original = Path.replace

    def fail_last(src, dest):
        if dest == world and 'new' in src.parts:
            raise OSError("simulated swap failure")
        return original(src, dest)

    with monkeypatch.context() as context:
        context.setattr(Path, 'replace', fail_last)
        assert not b.restore_backup(archive)
    assert all(p.read_bytes() == b'live' for p in files + [extra])
    assert b.restore_backup(archive)
    assert not extra.exists()
    assert all(p.read_bytes() == b'archive' for p in files)


def test_failed_write_does_not_publish_or_rotate(paths):
    b = BackupManager(paths,'Camp')
    (paths['server_config_dir']/'Camp.ini').write_text('value')
    before = b.create_backup()
    with patch.object(zipfile.ZipFile, 'write', side_effect=OSError('full')), pytest.raises(OSError):
        b.create_backup(automatic=True)
    assert list(b.backup_dir.iterdir()) == [Path(before)]


def test_no_global_kill_or_pid_reuse(paths):
    process = ServerProcess(paths)
    process.find_running_server_pids = Mock(return_value=[101,202])
    with patch('os.kill', create=True) as kill, patch('subprocess.run') as run:
        assert process.detect_and_attach_running_server() is None
        assert process.stop()
        process._attached_pid, process._attached_at = 101, 1
        process._identity = Mock(return_value=1)
        assert not process.stop()
        process._identity.return_value = 2
        assert not process.is_running()
        kill.assert_not_called()
        run.assert_not_called()


def test_stop_targets_managed_console_only(paths):
    process = ServerProcess(paths)
    child = Mock()
    child.poll.return_value = None
    process.process = child
    process.find_running_server_pids = Mock(side_effect=AssertionError("unrelated process scan"))
    assert process.stop()
    child.stdin.write.assert_called_once_with('quit\n')
    child.wait.assert_called_once()


def test_backup_failure_cancels_launch(panel):
    client, process = panel
    with patch.object(BackupManager, 'create_backup', side_effect=OSError('disk full')):
        for action in ('start','restart'):
            reply = client.post('/api/server/'+action,json={}).json()
            assert not reply['success'] and 'disk full' in reply['message']
    process.start.assert_not_called()


def test_offline_commands(panel):
    client, _ = panel
    for route, data in [('quick-action',dict(action='save')),('command',dict(command='save'))]:
        assert client.post('/api/server/'+route,json=data).status_code == 409


@pytest.mark.parametrize('section,key', [('settings','PublicName'), ('sandbox','SpeedLimit')])
def test_world_and_revision_conflicts(panel, paths, section, key):
    client, _ = panel
    url = '/api/'+section
    def switch(name):
        assert client.post('/api/preferences',json={'last_server_name':name}).json()['success']
        return client.get(url).headers['etag']
    a, b = switch('A'), switch('B')
    assert a != b
    payload = {key:'draft' if section=='settings' else 71}
    folder = paths['server_config_dir']
    before = {p:p.read_bytes() for p in folder.iterdir() if p.is_file()}
    for headers in [{}, {'If-Match':a}]:
        assert client.post(url,headers=headers,json=payload).status_code == 409
    assert all(p.read_bytes()==data for p,data in before.items())
    saved = client.post(url, headers={'If-Match':b}, json=payload)
    assert saved.json()['success'] and saved.headers['etag'] != b
    assert client.post(url,headers={'If-Match':b},json=payload).status_code == 409


@pytest.mark.skipif(os.name == 'nt', reason='Unix server launcher')
def test_real_child_shutdown_only(paths):
    """Launch two harmless stdin readers under the same directory, without Steam."""
    import subprocess
    script = paths['server_dir']/'start-server.sh'
    script.write_text('while read -r line; do echo "$line" >> "$2.log"; '
                      'if [ "$line" = quit ]; then exit 0; fi; done\n')
    proc = ServerProcess(paths)
    other = subprocess.Popen(['bash',str(script),'-servername','B'], cwd=paths['server_dir'],
                             stdin=subprocess.PIPE, text=True)
    try:
        proc.start('A')
        assert proc.send_command('save')
        assert proc.stop(timeout=5)
        assert (paths['server_dir']/'A.log').read_text().splitlines() == ['save','quit']
        assert other.poll() is None
    finally:
        if proc.process is not None:
            proc.process.terminate()
            proc.process.wait(5)
        other.communicate('quit\n', timeout=5)


def test_partial_or_mixed_archive_leaves_live_files_unchanged(paths):
    b = BackupManager(paths,'Camp')
    live = paths['server_config_dir']/'Camp.ini'
    live.write_bytes(b'original')
    archive = b.backup_dir/'mixed.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('Server/Camp.ini', b'modified')
        z.writestr('Saves/Other/region', b'wrong world')
    assert not b.restore_backup(archive)
    assert live.read_bytes() == b'original'
    archive.write_bytes(b'incomplete')
    assert not b.restore_backup(archive)
    assert live.read_bytes() == b'original'
