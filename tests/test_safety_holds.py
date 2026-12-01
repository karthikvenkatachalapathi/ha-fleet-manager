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
        for model in (BackupRecord, Operation, InstanceCredential):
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
