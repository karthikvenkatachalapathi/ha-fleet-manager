"""Operator action to clear an unresolved operation hold: admin-only, noted, audited, never contacts HA."""
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import AuditEvent, Instance, InstanceCredential, Operation, User
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import create_operation, migrate_operation_columns


@pytest.fixture(autouse=True)
def _leave_no_rows():
    yield
    db = SessionLocal()
    try:
        db.query(Operation).delete(); db.query(InstanceCredential).delete()
        db.query(Instance).filter(Instance.friendly_name.like('Clr%')).delete(synchronize_session=False)
        db.query(User).filter(User.email.like('clr-%@example.local')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _setup(tag, role='admin', status='outcome_unknown'):
    from fleet_manager.app import create_session
    Base.metadata.create_all(engine); migrate_operation_columns(engine)
    db = SessionLocal()
    user = User(email=f'clr-{tag}@example.local', username=f'clr-{tag}', password_hash='x', role=role)
    inst = Instance(friendly_name=f'Clr{tag}', url=f'http://clr{tag}.local', connectivity_state='online', health_state='healthy')
    db.add_all([user, inst]); db.flush()
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token')
    op = create_operation(db, kind='restart', instance=inst, idempotency_key=f'restart:{inst.id}:held', details={'dispatch_protocol': 2})
    op.status = status; op.state = status
    sess = create_session(db, user); db.commit()
    return db, inst.id, op.id, sess


def _post(sess, op_id, body):
    from fleet_manager.app import app
    return TestClient(app).post(f'/api/operations/{op_id}/resolve', json=body,
                                cookies={'hafm_session': sess.id}, headers={'x-csrf-token': sess.csrf_token})


def test_admin_clears_hold_with_note_and_it_is_audited_and_unblocks(monkeypatch):
    db, inst_id, op_id, sess = _setup('ok')
    posts = []
    class Boom:
        def __init__(self, *a, **k): posts.append('adapter-constructed')
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', Boom)
    r = _post(sess, op_id, {'resolution': 'verified_succeeded', 'note': 'Checked HA uptime, restart completed'})
    assert r.status_code == 200, r.text
    assert posts == [], 'resolving a hold must not contact Home Assistant'
    db.expire_all()
    op = db.get(Operation, op_id)
    assert op.status == 'succeeded' and op.ended_at is not None
    assert db.query(AuditEvent).filter(AuditEvent.action == 'operation_hold_resolved', AuditEvent.resource_id == str(op_id)).count() == 1
    from fleet_manager.services.reliability import create_operation as co
    co(db, kind='backup_create', instance=db.get(Instance, inst_id), idempotency_key='backup_create:new')  # no longer held
    db.close()


@pytest.mark.parametrize('resolution,expected', [('verified_failed', 'failed'), ('dismissed', 'failed')])
def test_other_resolutions_close_the_operation(resolution, expected):
    db, _, op_id, sess = _setup(f'res-{resolution}')
    assert _post(sess, op_id, {'resolution': resolution, 'note': 'operator verified'}).status_code == 200
    db.expire_all(); assert db.get(Operation, op_id).status == expected; db.close()


def test_maintainer_cannot_clear_a_hold():
    db, _, op_id, sess = _setup('maint', role='maintainer')
    assert _post(sess, op_id, {'resolution': 'verified_failed', 'note': 'x'}).status_code == 403
    db.expire_all(); assert db.get(Operation, op_id).status == 'outcome_unknown'; db.close()


def test_note_is_required():
    db, _, op_id, sess = _setup('nonote')
    assert _post(sess, op_id, {'resolution': 'verified_failed', 'note': '   '}).status_code == 422
    assert _post(sess, op_id, {'resolution': 'bogus', 'note': 'x'}).status_code == 422
    db.expire_all(); assert db.get(Operation, op_id).status == 'outcome_unknown'; db.close()


@pytest.mark.parametrize('status', ['running', 'succeeded', 'failed', 'restarting'])
def test_only_held_operations_can_be_cleared(status):
    db, _, op_id, sess = _setup(f'st-{status}', status=status)
    assert _post(sess, op_id, {'resolution': 'verified_failed', 'note': 'x'}).status_code == 409
    db.expire_all(); assert db.get(Operation, op_id).status == status; db.close()
