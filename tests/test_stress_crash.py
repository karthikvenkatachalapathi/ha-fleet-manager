"""Crash-in-the-middle tests: a process dying part way through must leave state that is safe to retry and never double-sends."""
import pytest
from test_auto_restart import RESTART, _iid, _run_to_hold, ha  # noqa: F401  (fixture)
from test_bulk_repair import lab  # noqa: F401  (fixture)
from test_stress_new_code import _admin, _client_call, _cleanup_users

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import AuditEvent, Instance, Operation
from fleet_manager.services import bulk
from fleet_manager.services.reliability import create_operation, reconcile_startup


def test_a_crash_part_way_through_a_bulk_clear_changes_nothing_and_a_retry_clears_each_hold_exactly_once(monkeypatch):
    Base.metadata.create_all(engine); sess = _admin('crash1')
    with SessionLocal() as db:
        inst = Instance(friendly_name='CrashHome', url='http://crash.local'); db.add(inst); db.flush()
        ids = []
        for n in range(6):
            op = create_operation(db, kind='update_install', instance=inst, idempotency_key=f'crash:{n}', details={'dispatch_protocol': 2})
            op.status = 'outcome_unknown'; ids.append(op.id); db.flush()
        # SQLite reuses ids, so earlier tests' audit rows can carry the same operation ids; start from a clean slate.
        db.query(AuditEvent).filter(AuditEvent.action == 'operation_hold_resolved', AuditEvent.resource_id.in_([str(i) for i in ids])).delete(synchronize_session=False)
        db.commit(); iid = inst.id
    try:
        import fleet_manager.app as appmod
        real, calls = appmod.audit, [0]

        def dying_audit(*a, **k):
            calls[0] += 1
            if calls[0] == 4:
                raise RuntimeError('simulated crash')
            return real(*a, **k)
        monkeypatch.setattr(appmod, 'audit', dying_audit)
        payload = {'operation_ids': ids, 'resolution': 'dismissed', 'note': 'crash test'}
        from fastapi.testclient import TestClient
        sid, csrf, _ = sess
        r = TestClient(appmod.app, raise_server_exceptions=False).post('/api/operations/resolve-bulk', json=payload, cookies={'hafm_session': sid}, headers={'x-csrf-token': csrf})
        assert r.status_code == 500
        with SessionLocal() as db:
            assert {o.status for o in db.query(Operation).filter(Operation.id.in_(ids)).all()} == {'outcome_unknown'}, 'a crash left a partial clear'
            assert db.query(AuditEvent).filter(AuditEvent.action == 'operation_hold_resolved', AuditEvent.resource_id.in_([str(i) for i in ids])).count() == 0
        monkeypatch.setattr(appmod, 'audit', real)
        r = _client_call(sess, 'POST', '/api/operations/resolve-bulk', json=payload)
        assert r.status_code == 200 and r.json()['cleared'] == 6 and r.json()['skipped'] == []
        r = _client_call(sess, 'POST', '/api/operations/resolve-bulk', json=payload)
        assert r.json()['cleared'] == 0 and len(r.json()['skipped']) == 6      # a replay clears nothing twice
        with SessionLocal() as db:
            assert db.query(AuditEvent).filter(AuditEvent.action == 'operation_hold_resolved', AuditEvent.resource_id.in_([str(i) for i in ids])).count() == 6
    finally:
        with SessionLocal() as db:
            db.query(AuditEvent).filter(AuditEvent.instance_id == iid).delete(synchronize_session=False)
            db.query(Operation).filter(Operation.instance_id == iid).delete(synchronize_session=False)
            db.query(Instance).filter(Instance.id == iid).delete(synchronize_session=False); db.commit()
        _cleanup_users('stress-crash1')


def test_a_crash_after_the_restart_intent_is_recorded_never_causes_a_second_restart(lab, ha):  # noqa: F811
    job = _run_to_hold(lab, ha)
    original = lab.Adapter.post

    def dies(self, path, payload):
        if path == '/api/services/homeassistant/restart':
            raise KeyboardInterrupt('process killed before the send')   # BaseException: nothing in the app can catch and tidy it
        return original(self, path, payload)
    lab.Adapter.post = dies
    try:
        with pytest.raises(KeyboardInterrupt):
            bulk.run_cycle(lab.factory)
    finally:
        lab.Adapter.post = original
    assert ha.restart == []
    with lab.factory() as db:
        op = db.query(Operation).filter(Operation.kind == 'repair_restart').one()
        assert op.status == 'queued'                                     # the intent survived the crash
    with lab.factory() as db:                                            # service comes back up
        reconcile_startup(db, queued_grace_seconds=0)
        assert db.query(Operation).filter(Operation.kind == 'repair_restart').one().status == 'outcome_unknown'
    # The dead worker's lease keeps every other worker out until it expires; then the queue must hold, not restart again.
    for _ in range(3):
        bulk.run_cycle(lab.factory)
    assert ha.restart == [] and len(lab.posts) == 1, 'something moved while the dead worker still held the lease'
    with lab.factory() as db:
        from fleet_manager.models import JobRun
        import json
        j = db.get(JobRun, job); d = json.loads(j.details_json); d['_lease']['until'] = '2000-01-01T00:00:00+00:00'; j.details_json = json.dumps(d); db.commit()
    for _ in range(4):
        bulk.run_cycle(lab.factory)
    assert ha.restart == [], 'restarted again after a crash that may already have sent it'
    assert len(lab.posts) == 1
    assert lab.summary(job)['results'][-1]['status'] == 'blocked'
