"""Regression: importing the app module must not touch the database, create directories, or reach Home Assistant."""
import base64
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(code, data_dir):
    env = {**os.environ,
           'FLEET_MANAGER_DATA_DIR': str(data_dir),
           'MASTER_ENCRYPTION_KEY': base64.urlsafe_b64encode(b'1' * 32).decode(),
           'FLEET_ADMIN_PASSWORD': 'import-test-password', 'PYTHONPATH': str(ROOT)}
    env.pop('DATABASE_URL', None)
    return subprocess.run([sys.executable, '-c', textwrap.dedent(code)], env=env, cwd=str(ROOT),
                          capture_output=True, text=True, timeout=60)


def test_importing_app_creates_no_directory_database_or_admin(tmp_path):
    data_dir = tmp_path / 'fresh-data'
    r = _run('import fleet_manager.app', data_dir)
    assert r.returncode == 0, r.stderr[-800:]
    assert not data_dir.exists(), f'import created the data directory: {list(data_dir.iterdir()) if data_dir.exists() else ""}'


def test_importing_app_never_runs_startup_reconcile(tmp_path):
    r = _run('''
        import fleet_manager.services.reliability as rel
        calls = []
        rel.reconcile_startup = lambda *a, **k: calls.append(1)
        import fleet_manager.app
        print('CALLS', len(calls))
    ''', tmp_path / 'fresh-data2')
    assert r.returncode == 0, r.stderr[-800:]
    assert 'CALLS 0' in r.stdout, r.stdout


def test_startup_init_still_initialises_when_called_explicitly(tmp_path):
    data_dir = tmp_path / 'fresh-data3'
    r = _run('''
        import fleet_manager.app as app
        app.startup_init()
        from fleet_manager.db import SessionLocal
        from fleet_manager.models import User
        with SessionLocal() as db:
            print('USERS', db.query(User).count())
    ''', data_dir)
    assert r.returncode == 0, r.stderr[-800:]
    assert 'USERS 1' in r.stdout, r.stdout
    assert (data_dir / 'fleet_manager.db').exists()


def test_app_startup_runs_startup_init(monkeypatch):
    """Behaviour, not mechanism: starting the app must run startup_init exactly once (via lifespan or
    on_event). Guards against a lifespan handler silently replacing the startup hook."""
    from fastapi.testclient import TestClient
    from fleet_manager import app as appmod
    calls = []
    monkeypatch.setattr(appmod, 'startup_init', lambda: calls.append(1))
    async def idle():
        import asyncio
        await asyncio.sleep(3600)
    monkeypatch.setattr(appmod, 'schedule_loop', idle)
    with TestClient(appmod.app):
        assert calls == [1], calls
