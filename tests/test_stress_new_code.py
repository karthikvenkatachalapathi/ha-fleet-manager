"""Concurrency / volume tests for the new admin code. Real threads, real routes, real SQLite (WAL).
Each test asserts an invariant (exactly one winner, no duplicate audit rows, no second send), not timing luck."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import AuditEvent, BackupRecord, Instance, Operation, Session as AppSession, User
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import create_operation, migrate_instance_columns, migrate_operation_columns

PW = 'correct-horse-battery'


def _admin(tag):
    from fleet_manager.app import create_session, ph, startup_init
    startup_init()
    db = SessionLocal()
    u = User(email=f'stress-{tag}@example.local', username=f'stress-{tag}', password_hash=ph.hash(PW), role='admin')
    db.add(u); db.flush(); s = create_session(db, u); db.commit()
    out = (s.id, s.csrf_token, u.id); db.close(); return out


def _client_call(sess, method, url, **kw):
    from fleet_manager.app import app
    sid, csrf, _ = sess
    return TestClient(app).request(method, url, cookies={'hafm_session': sid}, headers={'x-csrf-token': csrf}, **kw)


def _cleanup_users(prefix):
    db = SessionLocal()
    ids = [u.id for u in db.query(User).filter(User.email.like(f'{prefix}%')).all()]
    db.query(AppSession).filter(AppSession.user_id.in_(ids)).delete(synchronize_session=False)
    db.query(AuditEvent).filter(AuditEvent.resource_type == 'user', AuditEvent.resource_id.in_([str(i) for i in ids])).delete(synchronize_session=False)
    db.query(User).filter(User.id.in_(ids)).delete(synchronize_session=False)
    db.commit(); db.close()


def test_20_simultaneous_creates_of_the_same_email_yield_one_account_and_only_clean_409s():
    sess = _admin('mk')
    body = {'email': 'stress-dup@example.local', 'username': 'stress-dup', 'password': PW, 'role': 'read_only'}
    try:
        start = threading.Barrier(20)
        def go(_):
            start.wait()
            try:
                return _client_call(sess, 'POST', '/api/users', json=body).status_code
            except Exception as exc:  # an unhandled error surfaces as a raised error in TestClient
                return f'{type(exc).__name__}: {str(exc)[:90]}'
        with ThreadPoolExecutor(20) as ex:
            codes = list(ex.map(go, range(20)))
        db = SessionLocal()
        try:
            assert db.query(User).filter(User.email == body['email']).count() == 1
            assert db.query(AuditEvent).filter(AuditEvent.action == 'user_created', AuditEvent.metadata_json.like('%sso_only%') | AuditEvent.metadata_json.like('%password%')).count() >= 1
        finally:
            db.close()
        assert codes.count(200) == 1, codes
        # Losers get a clean 409 (already exists) or, if SQLite was momentarily busy, a retryable 503. Never an unhandled 500.
        assert set(codes) <= {200, 409, 503}, codes
    finally:
        _cleanup_users('stress-')


def _holds(n, tag):
    Base.metadata.create_all(engine); migrate_operation_columns(engine); migrate_instance_columns(engine)
    db = SessionLocal(); ids = []
    inst = Instance(friendly_name=f'Stress{tag}', url=f'http://stress{tag}.local', connectivity_state='online', health_state='healthy')
    db.add(inst); db.flush()
    ops = [Operation(instance_id=inst.id, kind='restart', status='outcome_unknown', state='outcome_unknown') for _ in range(n)]
    db.add_all(ops); db.flush(); ids = [o.id for o in ops]
    db.commit(); inst_id = inst.id; db.close(); return inst_id, ids


def _drop_holds(inst_id):
    db = SessionLocal()
    db.query(AuditEvent).filter(AuditEvent.instance_id == inst_id).delete(synchronize_session=False)
    db.query(Operation).filter(Operation.instance_id == inst_id).delete(synchronize_session=False)
    db.query(Instance).filter(Instance.id == inst_id).delete(synchronize_session=False)
    db.commit(); db.close()


def test_bulk_clear_of_500_holds_finishes_quickly_with_exactly_one_audit_row_each(monkeypatch):
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', lambda *a, **k: (_ for _ in ()).throw(AssertionError('HA contacted')))
    sess = _admin('b500'); inst_id, ids = _holds(500, 'b500')
    try:
        t0 = time.monotonic()
        r = _client_call(sess, 'POST', '/api/operations/resolve-bulk', json={'operation_ids': ids, 'resolution': 'dismissed', 'note': 'stress'})
        took = time.monotonic() - t0
        assert r.status_code == 200 and r.json()['cleared'] == 500 and r.json()['skipped'] == []
        assert took < 30, took
        db = SessionLocal()
        try:
            assert db.query(Operation).filter(Operation.id.in_(ids), Operation.status == 'failed').count() == 500
            assert db.query(AuditEvent).filter(AuditEvent.action == 'operation_hold_resolved', AuditEvent.instance_id == inst_id).count() == 500
        finally:
            db.close()
    finally:
        _drop_holds(inst_id); _cleanup_users('stress-')


def test_two_admins_bulk_clearing_the_same_200_holds_at_once_clear_each_exactly_once():
    a, b = _admin('ba'), _admin('bb'); inst_id, ids = _holds(200, 'race')
    try:
        start = threading.Barrier(2)
        def go(sess):
            start.wait()
            return _client_call(sess, 'POST', '/api/operations/resolve-bulk', json={'operation_ids': ids, 'resolution': 'dismissed', 'note': 'race'})
        with ThreadPoolExecutor(2) as ex:
            ra, rb = list(ex.map(go, [a, b]))
        # A busy database is allowed to refuse one whole request (503, nothing written); the other must then clear all 200.
        assert {ra.status_code, rb.status_code} <= {200, 503}, (ra.status_code, rb.status_code)
        cleared = sum(r.json()['cleared'] for r in (ra, rb) if r.status_code == 200)
        assert cleared == 200 or any(r.status_code == 503 for r in (ra, rb)), cleared
        if cleared != 200:
            retry = _client_call(a, 'POST', '/api/operations/resolve-bulk', json={'operation_ids': ids, 'resolution': 'dismissed', 'note': 'retry'})
            assert retry.status_code == 200 and cleared + retry.json()['cleared'] == 200
        db = SessionLocal()
        try:
            assert db.query(AuditEvent).filter(AuditEvent.action == 'operation_hold_resolved', AuditEvent.instance_id == inst_id).count() == 200
        finally:
            db.close()
    finally:
        _drop_holds(inst_id); _cleanup_users('stress-')


def test_ten_rapid_backup_clicks_on_one_home_never_overlap_two_backup_sends(monkeypatch):
    Base.metadata.create_all(engine); migrate_operation_columns(engine); migrate_instance_columns(engine)
    sess = _admin('bk')
    db = SessionLocal()
    inst = Instance(friendly_name='StressBk', url='http://stressbk.local', connectivity_state='online', health_state='healthy')
    db.add(inst); db.flush()
    # SQLite reuses row ids after a delete, so operations left behind by an earlier test for a since-deleted home can attach to this
    # new home and (correctly) block every backup. Record what we inherit so a failure says so, then start from a clean slate.
    from sqlalchemy import or_
    stale = or_(Operation.instance_id == inst.id, Operation.idempotency_key.like(f'%:{inst.id}'), Operation.idempotency_key.like(f'%:{inst.id}:%'))
    inherited = [(o.id, o.kind, o.status, o.instance_id, o.idempotency_key) for o in db.query(Operation).filter(stale).all()]
    db.query(Operation).filter(stale).delete(synchronize_session=False)
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token'); db.commit(); inst_id = inst.id; db.close()
    print('inherited stale operations:', inherited)
    sends = []; gate = threading.Lock(); live = [0]; peak = [0]
    bodies = []
    class FakeHA:
        def __init__(self, *a, **k): pass
        def available_backup_services(self): return ['/api/services/backup/create']
        def post(self, path, payload=None):
            with gate:
                sends.append(path); live[0] += 1; peak[0] = max(peak[0], live[0])
            time.sleep(0.4)
            with gate: live[0] -= 1
            return {'slug': 'abc12345'}
    monkeypatch.setattr('fleet_manager.services.automation.HomeAssistantAdapter', FakeHA)
    try:
        start = threading.Barrier(10)
        def go(_):
            start.wait()
            try:
                r = _client_call(sess, 'POST', f'/api/instances/{inst_id}/backup'); bodies.append(r.text[:200]); return r.status_code
            except Exception as exc:
                return f'{type(exc).__name__}: {str(exc)[:80]}'
        with ThreadPoolExecutor(10) as ex:
            codes = list(ex.map(go, range(10)))
                # The safety property: two backups are never in flight at once, and every 200 corresponds to exactly one send.
        # It is NOT guaranteed that one click wins: if the first click loses SQLite's writer race (503) after recording its
        # intent, later clicks are correctly refused (409) until that unresolved operation is reconciled.
        assert peak[0] <= 1, (peak[0], len(sends), codes)
        assert codes.count(200) == len(sends), (len(sends), codes)
        assert set(codes) <= {200, 409, 503}, codes
    finally:
        db = SessionLocal()
        db.query(BackupRecord).filter(BackupRecord.instance_id == inst_id).delete(synchronize_session=False)
        db.query(AuditEvent).filter(AuditEvent.instance_id == inst_id).delete(synchronize_session=False)
        db.query(Operation).filter(Operation.instance_id == inst_id).delete(synchronize_session=False)
        db.query(Instance).filter(Instance.id == inst_id).delete(synchronize_session=False)
        db.commit(); db.close(); _cleanup_users('stress-')


def test_a_hung_backup_capability_lookup_cannot_stall_the_health_check_past_its_bound(monkeypatch):
    from fleet_manager.services import ha_adapter
    class A:
        def __init__(self, *a, **k): pass
        def test_connection(self): return {'config': {'version': '1', 'location_name': 'x'}, 'state_count': 1}
        def available_backup_services(self): raise TimeoutError('bounded by the HTTP wall-clock cap')
    monkeypatch.setattr(ha_adapter, 'HomeAssistantAdapter', A)
    inst = Instance(friendly_name='h', url='http://h.local'); inst.backup_availability = 'not_configured'
    t0 = time.monotonic(); ha_adapter.persist_instance_health(None, inst, 't')
    assert time.monotonic() - t0 < 1 and inst.backup_availability == 'not_configured' and inst.connectivity_state == 'online'


def test_a_locked_database_answers_503_with_retry_after_not_a_500_and_other_db_errors_still_surface():
    from sqlalchemy.exc import OperationalError
    from fleet_manager.app import app
    from fastapi import APIRouter
    r = APIRouter()
    @r.get('/__locked')
    def _locked(): raise OperationalError('INSERT', {}, Exception('database is locked'))
    @r.get('/__broken')
    def _broken(): raise OperationalError('SELECT', {}, Exception('no such table: nope'))
    app.include_router(r)
    try:
        c = TestClient(app, raise_server_exceptions=False)
        locked = c.get('/__locked')
        assert locked.status_code == 503 and locked.headers.get('retry-after') == '2'
        assert c.get('/__broken').status_code == 500
    finally:
        app.router.routes[:] = [x for x in app.router.routes if getattr(x, 'path', '') not in ('/__locked', '/__broken')]
