"""Regression: a due schedule must run once even when two scheduler loops (processes) overlap."""
import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Schedule


@pytest.fixture(autouse=True)
def _clean():
    Base.metadata.create_all(engine)
    db = SessionLocal(); db.query(Schedule).delete(); db.commit(); db.close()
    yield
    db = SessionLocal(); db.query(Schedule).delete(); db.commit(); db.close()


def _schedule(kind='update_discovery', cron='every 1h'):
    db = SessionLocal()
    sched = Schedule(name='claim-test', kind=kind, cron=cron, enabled=True, last_run_at=None)
    db.add(sched); db.commit(); sid = sched.id; db.close()
    return sid


def _stub_cycle_side_effects(monkeypatch, appmod):
    monkeypatch.setattr(appmod, 'reconcile_startup', lambda *a, **k: None)
    import fleet_manager.services.bulk as bulk
    monkeypatch.setattr(bulk, 'run_cycle', lambda *a, **k: None)


def test_overlapping_cycles_run_a_due_schedule_once(monkeypatch):
    from fleet_manager import app as appmod
    _stub_cycle_side_effects(monkeypatch, appmod)
    sid = _schedule()
    runs = []

    def fake_discovery(db, actor='scheduler'):
        runs.append(actor)
        if len(runs) == 1:
            appmod.run_schedule_cycle()  # a second process's loop fires while the first is still working
        return {}
    monkeypatch.setattr(appmod, 'run_update_discovery', fake_discovery)
    appmod.run_schedule_cycle()
    assert len(runs) == 1, f'due schedule ran {len(runs)} times for one interval'
    db = SessionLocal(); assert db.get(Schedule, sid).last_run_at is not None; db.close()


def test_failed_run_releases_the_claim_so_it_retries(monkeypatch):
    from fleet_manager import app as appmod
    _stub_cycle_side_effects(monkeypatch, appmod)
    sid = _schedule()
    def boom(db, actor='scheduler'): raise RuntimeError('ha down')
    monkeypatch.setattr(appmod, 'run_update_discovery', boom)
    appmod.run_schedule_cycle()
    db = SessionLocal(); assert db.get(Schedule, sid).last_run_at is None, 'failed run must not consume the interval'; db.close()
    calls = []
    monkeypatch.setattr(appmod, 'run_update_discovery', lambda db, actor='scheduler': calls.append(1) or {})
    appmod.run_schedule_cycle()
    assert calls == [1]


def test_not_due_schedule_does_not_run(monkeypatch):
    from fleet_manager import app as appmod
    _stub_cycle_side_effects(monkeypatch, appmod)
    sid = _schedule()
    calls = []
    monkeypatch.setattr(appmod, 'run_update_discovery', lambda db, actor='scheduler': calls.append(1) or {})
    appmod.run_schedule_cycle(); appmod.run_schedule_cycle()
    assert calls == [1]


def test_every_due_enabled_schedule_runs_not_just_the_first(monkeypatch):
    """The cycle used .first(): with a monitor_and_act row (id 1) enabled, the discovery schedule never ran."""
    from fleet_manager import app as appmod
    _stub_cycle_side_effects(monkeypatch, appmod)
    db = SessionLocal()
    db.add_all([Schedule(name='mon', kind='monitor_and_act', cron='every 6h', enabled=True),
                Schedule(name='disc', kind='update_discovery', cron='every 1h', enabled=True)])
    db.commit(); db.close()
    ran = []
    monkeypatch.setattr(appmod, 'monitor_and_act', lambda db, auto_execute=False, actor='scheduler': ran.append('monitor') or {})
    monkeypatch.setattr(appmod, 'run_update_discovery', lambda db, actor='scheduler': ran.append('discovery') or {})
    appmod.run_schedule_cycle()
    assert sorted(ran) == ['discovery', 'monitor'], f'only some due schedules ran: {ran}'
