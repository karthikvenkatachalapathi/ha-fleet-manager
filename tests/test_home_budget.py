"""Regression: one slow home must not consume unbounded time; the fleet loop moves on."""
import httpx
import pytest

from fleet_manager.services import ha_adapter
from fleet_manager.services.ha_adapter import HomeAssistantAdapter


class _Inst:
    url = 'http://ha.example.local:8123'
    id = 1


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(ha_adapter, '_monotonic', c, raising=False)
    monkeypatch.setattr(ha_adapter, 'resolve_host', lambda host: ['192.0.2.10'])
    return c


def _fake_client(clock, seen, cost):
    class FakeResp:
        status_code = 200
        text = '[]'
        def json(self): return []
        def raise_for_status(self): pass

    class FakeClient:
        def __init__(self, *a, timeout=None, **k): seen.append(timeout)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, *a, **k): clock.t += cost; return FakeResp()
    return FakeClient


def test_budget_clamps_each_request_timeout_to_remaining(monkeypatch, clock):
    seen = []
    monkeypatch.setattr(ha_adapter.httpx, 'Client', _fake_client(clock, seen, cost=10))
    a = HomeAssistantAdapter(_Inst(), 'synthetic-token')
    with ha_adapter.home_budget(25):
        a.get('/api/one'); a.get('/api/two')
        assert seen[0] == 20 and seen[1] == 15, f'timeouts should shrink with the budget: {seen}'


def test_exhausted_budget_raises_without_sending(monkeypatch, clock):
    seen = []
    monkeypatch.setattr(ha_adapter.httpx, 'Client', _fake_client(clock, seen, cost=30))
    a = HomeAssistantAdapter(_Inst(), 'synthetic-token')
    with ha_adapter.home_budget(25):
        a.get('/api/one')  # consumes 30s on the fake clock
        with pytest.raises(TimeoutError):
            a.get('/api/two')
    assert len(seen) == 1, 'a request was sent after the home budget was exhausted'


def test_no_budget_keeps_existing_behaviour(monkeypatch, clock):
    seen = []
    monkeypatch.setattr(ha_adapter.httpx, 'Client', _fake_client(clock, seen, cost=100))
    a = HomeAssistantAdapter(_Inst(), 'synthetic-token')
    a.get('/api/one'); a.get('/api/two')
    assert seen == [20, 20]


def test_budget_is_scoped_and_does_not_leak(monkeypatch, clock):
    seen = []
    monkeypatch.setattr(ha_adapter.httpx, 'Client', _fake_client(clock, seen, cost=1))
    a = HomeAssistantAdapter(_Inst(), 'synthetic-token')
    with ha_adapter.home_budget(5):
        pass
    clock.t += 1000
    a.get('/api/after')
    assert seen == [20]


def test_discovery_gives_each_home_its_own_budget_and_continues(monkeypatch, clock):
    from fleet_manager import app as appmod
    from fleet_manager.db import Base, SessionLocal, engine
    from fleet_manager.models import Instance, InstanceCredential, JobRun
    from fleet_manager.services.credentials import CredentialService
    Base.metadata.create_all(engine)
    db = SessionLocal()
    homes = [Instance(friendly_name=f'Budget{n}', url=f'http://budget{n}.local') for n in ('A', 'B')]
    db.add_all(homes); db.flush()
    for h in homes:
        CredentialService().set_instance_token(db, h.id, 'synthetic-token')
    db.commit(); ids = {h.friendly_name: h.id for h in homes}
    called = []

    def fake_health(db_, inst, token):
        called.append(inst.friendly_name)
        if inst.friendly_name == 'BudgetA':
            clock.t += 10_000  # the slow home eats far more than any sane budget
            HomeAssistantAdapter(inst, token).get('/api/states')  # must be refused by the budget
    monkeypatch.setattr(appmod, 'persist_instance_health', fake_health)
    monkeypatch.setattr(appmod, 'sync_updates', lambda db_, inst, token: 0)
    monkeypatch.setattr(ha_adapter.httpx, 'Client', _fake_client(clock, [], cost=0))
    try:
        summary = appmod.run_update_discovery(db, actor='test')
    finally:
        db.query(InstanceCredential).delete()
        db.query(Instance).filter(Instance.friendly_name.like('Budget%')).delete(synchronize_session=False)
        db.query(JobRun).filter_by(kind='update_discovery').delete()
        db.commit(); db.close()
    by_id = {r['instance_id']: r for r in summary['results']}
    assert by_id[ids['BudgetA']]['ok'] is False, 'slow home should be reported failed by its budget'
    assert by_id[ids['BudgetB']]['ok'] is True, 'the next home must still be synced'
