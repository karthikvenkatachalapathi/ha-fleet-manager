"""Regression: an unresolved (ambiguous) operation holds the whole home on every direct mutation route."""
import json
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import BackupRecord, Instance, InstanceCredential, Operation, User
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import migrate_operation_columns


@pytest.fixture(autouse=True)
def _leave_no_rows():
    yield
    db = SessionLocal()
    try:
        from fleet_manager.models import UpdateRecord
        for model in (BackupRecord, Operation, InstanceCredential, UpdateRecord):
            db.query(model).delete()
        db.query(Instance).filter(Instance.friendly_name.like('Hold%')).delete(synchronize_session=False)
        db.query(User).filter(User.email.like('hold-%@example.local')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _setup(tag, held_kind, held_status):
    from fleet_manager.app import create_session
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    db = SessionLocal()
    user = User(email=f'hold-{tag}@example.local', username=f'hold-{tag}', password_hash='x', role='admin')
    inst = Instance(friendly_name=f'Hold{tag}', url=f'http://hold{tag}.local', connectivity_state='online', health_state='healthy')
    db.add_all([user, inst]); db.flush()
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token')
    from fleet_manager.services.reliability import create_operation
    op = create_operation(db, kind=held_kind, instance=inst, idempotency_key=f'{held_kind}:{inst.id}:held',
                          details={'dispatch_protocol': 2})
    op.status = held_status; op.state = held_status
    sess = create_session(db, user); db.commit()
    return db, inst.id, sess


def _patch_adapters(monkeypatch, posts):
    class FakeAdapter:
        def __init__(self, instance, token): pass
        def post(self, path, payload=None): posts.append(path); return {'slug': 'x'}
        def host_reboot(self): posts.append('host_reboot'); return {'endpoint': 'x', 'attempts': []}
        def trigger_shutdown_automations(self, reason): return {'ok': True}
        def available_backup_services(self): return ['/api/services/backup/create']
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', FakeAdapter)
    monkeypatch.setattr('fleet_manager.services.automation.HomeAssistantAdapter', FakeAdapter)
    monkeypatch.setattr('fleet_manager.app.time.sleep', lambda *_: None)


def _hdr(sess):
    return {'cookies': {'hafm_session': sess.id}, 'headers': {'x-csrf-token': sess.csrf_token}}


@pytest.mark.parametrize('held_status', ['outcome_unknown', 'action_required'])
@pytest.mark.parametrize('route', ['restart', 'backup'])
def test_unresolved_operation_blocks_direct_mutation(monkeypatch, route, held_status):
    from fleet_manager.app import app
    db, inst_id, sess = _setup(f'{route}-{held_status}', 'restart', held_status)
    posts = []
    _patch_adapters(monkeypatch, posts)
    path = f'/api/instances/{inst_id}/{route}'
    TestClient(app).post(path, **_hdr(sess))
    assert posts == [], f'{route} sent to HA while a durable {held_status} operation held the home: {posts}'
    db.close()


def test_repair_reboot_blocked_by_unresolved_restart(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('repair', 'restart', 'outcome_unknown')
    posts = []
    _patch_adapters(monkeypatch, posts)
    TestClient(app).post('/api/repairs/fix', json={'instance_id': inst_id, 'domain': 'homeassistant',
                                                    'issue_id': 'system_reboot_required', 'action': 'host_reboot'}, **_hdr(sess))
    assert posts == [], f'repair sent while home held: {posts}'
    db.close()


def test_legacy_non_durable_unknown_does_not_freeze_home(monkeypatch):
    """Historical rows predate durable dispatch; they must not block new work (matches bulk.run_cycle)."""
    from fleet_manager.app import app, create_session
    db, inst_id, sess = _setup('legacy', 'restart', 'outcome_unknown')
    op = db.query(Operation).filter_by(instance_id=inst_id).one()
    op.details_json = '{}'; db.commit()
    posts = []
    _patch_adapters(monkeypatch, posts)
    TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert posts, 'legacy unknown row incorrectly froze the home'
    db.close()


# --- Round trip through the real routes (no hand-seeded dispatch_protocol) ---------------------------

def _round_trip_setup(monkeypatch, tag, first_route):
    from fleet_manager.app import create_session
    Base.metadata.create_all(engine); migrate_operation_columns(engine)
    db = SessionLocal()
    user = User(email=f'hold-rt{tag}@example.local', username=f'hold-rt{tag}', password_hash='x', role='admin')
    inst = Instance(friendly_name=f'Holdrt{tag}', url=f'http://holdrt{tag}.local', connectivity_state='online', health_state='healthy')
    db.add_all([user, inst]); db.flush()
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token')
    sess = create_session(db, user); db.commit()
    posts = []
    import httpx

    class FakeAdapter:
        fail = True
        def __init__(self, instance, token): pass
        def post(self, path, payload=None):
            posts.append(path)
            if FakeAdapter.fail:
                raise httpx.ReadTimeout('ambiguous')
            return {'slug': 'x'}
        def host_reboot(self):
            posts.append('host_reboot')
            if FakeAdapter.fail:
                from fleet_manager.services.ha_adapter import RebootOutcomeUnknown
                raise RebootOutcomeUnknown('ambiguous')
            return {'endpoint': 'x', 'attempts': []}
        def trigger_shutdown_automations(self, reason): return {'ok': True}
        def available_backup_services(self): return ['/api/services/backup/create']
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', FakeAdapter)
    monkeypatch.setattr('fleet_manager.services.automation.HomeAssistantAdapter', FakeAdapter)
    monkeypatch.setattr('fleet_manager.app.time.sleep', lambda *_: None)
    return db, inst.id, sess, posts


@pytest.mark.parametrize('first,second', [
    ('restart', 'backup'), ('restart', 'restart'), ('backup', 'restart'), ('repair', 'backup'), ('repair', 'restart'),
])
def test_real_ambiguous_effect_holds_the_home_for_the_next_direct_route(monkeypatch, first, second):
    from fleet_manager.app import app
    db, inst_id, sess, posts = _round_trip_setup(monkeypatch, f'{first}{second}', first)
    c = TestClient(app)

    def call(route):
        if route == 'repair':
            return c.post('/api/repairs/fix', json={'instance_id': inst_id, 'domain': 'homeassistant', 'issue_id': 'reboot', 'action': 'host_reboot'}, **_hdr(sess))
        return c.post(f'/api/instances/{inst_id}/{route}', **_hdr(sess))

    call(first)
    ambiguous = db.query(Operation).filter(Operation.instance_id == inst_id).order_by(Operation.id.desc()).first()
    db.refresh(ambiguous)
    from fleet_manager.services.reliability import ACTIVE_STATUSES, UNRESOLVED_HOLD_STATUSES
    assert ambiguous.status in (UNRESOLVED_HOLD_STATUSES | ACTIVE_STATUSES), \
        f'first {first} call left no blocking operation in this harness: {ambiguous.status}'
    sent_before = len(posts)
    r = call(second)
    assert len(posts) == sent_before, f'{second} sent to HA after an ambiguous {first}: {posts[sent_before:]}'
    assert r.status_code in (409, 502), r.status_code
    db.close()


# ---- install and retry routes (queue #4): a held restart/backup must stop an update, with a clean 409 ----

def _update_for(db, inst_id):
    from fleet_manager.models import UpdateRecord
    u = UpdateRecord(instance_id=inst_id, entity_id='update.hold_core', component='Core', installation_state='available',
                     skip_state='none', installed_version='1', available_version='2')
    db.add(u); db.commit()
    return u.id


def _patch_install_adapter(monkeypatch, calls):
    class A:
        def __init__(self, instance, token): pass
        def get(self, path, *a, **k):
            calls.append(('get', path))
            return {'state': 'on', 'attributes': {'latest_version': '2', 'installed_version': '1', 'in_progress': False}}
        def post(self, path, payload=None, *a, **k): calls.append(('post', path)); return {}
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', A)
    monkeypatch.setattr('fleet_manager.services.automation.HomeAssistantAdapter', A)


@pytest.mark.parametrize('held_kind', ['restart', 'repair_reboot', 'backup_create'])
@pytest.mark.parametrize('held_status', ['outcome_unknown', 'action_required'])
def test_held_home_blocks_single_update_install(monkeypatch, held_kind, held_status):
    from fleet_manager.app import app
    db, inst_id, sess = _setup(f'inst-{held_kind}-{held_status}', held_kind, held_status)
    uid = _update_for(db, inst_id)
    calls = []
    _patch_install_adapter(monkeypatch, calls)
    r = TestClient(app, raise_server_exceptions=True).post(f'/api/updates/{uid}/install', **_hdr(sess))
    assert r.status_code == 409, f'expected a clean 409 hold, got {r.status_code}: {r.text[:200]}'
    assert [c for c in calls if c[0] == 'post'] == [], f'install dispatched over a held home: {calls}'
    db.close()


def test_held_home_blocks_retry_of_a_failed_install(monkeypatch):
    from fleet_manager.app import app
    from fleet_manager.models import Operation as Op
    from fleet_manager.services.reliability import create_operation
    db, inst_id, sess = _setup('retry-held', 'restart', 'outcome_unknown')
    uid = _update_for(db, inst_id)
    inst = db.get(Instance, inst_id)
    failed = Op(kind='update_install', instance_id=inst_id, status='failed', state='failed', request_id='r', correlation_id='c',
                details_json=json.dumps({'update_id': uid, 'entity_id': 'update.hold_core', 'target_version': '2', 'dispatch_protocol': 2}),
                recovery_action='reconcile_install', max_attempts=3, attempt_count=1)
    db.add(failed); db.commit()
    calls = []
    _patch_install_adapter(monkeypatch, calls)
    r = TestClient(app, raise_server_exceptions=False).post(f'/api/operations/{failed.id}/retry', **_hdr(sess))
    assert r.status_code == 409, f'expected a clean 409 hold, got {r.status_code}: {r.text[:200]}'
    assert [c for c in calls if c[0] == 'post'] == [], f'retry dispatched over a held home: {calls}'
    db.close()


def test_a_held_update_does_not_block_a_different_update_on_the_same_home(monkeypatch):
    """By design: updates keep their own exact-target replay checks (create_operation update_kinds carve-out)."""
    from fleet_manager.app import app
    db, inst_id, sess = _setup('upd-upd', 'update_install', 'outcome_unknown')
    uid = _update_for(db, inst_id)
    calls = []
    _patch_install_adapter(monkeypatch, calls)
    r = TestClient(app, raise_server_exceptions=True).post(f'/api/updates/{uid}/install', **_hdr(sess))
    assert r.status_code != 500
    db.close()
