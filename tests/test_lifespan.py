"""Regression: scheduler startup uses a lifespan handler (on_event is deprecated), starts exactly one
scheduler task on startup, and cancels it on shutdown."""
import asyncio
import warnings

from fastapi.testclient import TestClient


def test_no_deprecated_on_event_handlers_remain():
    from fleet_manager.app import app
    assert app.router.on_startup == [] and app.router.on_shutdown == []


def test_importing_app_emits_no_on_event_deprecation():
    import importlib, sys
    sys.modules.pop('fleet_manager.app', None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        importlib.import_module('fleet_manager.app')
    assert not [w for w in caught if 'on_event' in str(w.message)], [str(w.message)[:80] for w in caught]


def test_scheduler_task_starts_and_is_cancelled_on_shutdown(monkeypatch):
    import fleet_manager.app as appmod
    seen = {'started': 0, 'cancelled': 0}

    async def fake_loop():
        seen['started'] += 1
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            seen['cancelled'] += 1
            raise

    monkeypatch.setattr(appmod, 'schedule_loop', fake_loop)
    with TestClient(appmod.app) as c:
        assert c.get('/health/ready').status_code in (200, 503)
        assert seen['started'] == 1
    assert seen['cancelled'] == 1, 'scheduler task was not cancelled on shutdown'
