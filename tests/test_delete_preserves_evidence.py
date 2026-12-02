"""Regression: deleting an instance must leave a durable, secret-free record of what was done to it."""
import json
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import AuditEvent, BackupRecord, Instance, InstanceCredential, Operation, User
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import create_operation, migrate_operation_columns


@pytest.fixture(autouse=True)
def _clean():
    yield
    db = SessionLocal()
    try:
        from fleet_manager.models import DeletedInstanceArchive
        db.query(Operation).delete(); db.query(BackupRecord).delete(); db.query(InstanceCredential).delete()
        db.query(DeletedInstanceArchive).delete()   # deleting a home writes an archive row; leave none behind for other files
        db.query(AuditEvent).filter(AuditEvent.action == 'instance_deleted').delete()
        db.query(Instance).filter(Instance.friendly_name.like('Evid%')).delete(synchronize_session=False)
        db.query(User).filter(User.email.like('evid-%@example.local')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _setup():
    from fleet_manager.app import create_session
    Base.metadata.create_all(engine); migrate_operation_columns(engine)
    db = SessionLocal()
    user = User(email='evid-a@example.local', username='evid-a', password_hash='x', role='admin')
    inst = Instance(friendly_name='Evidhome', url='http://evidhome.local')
    db.add_all([user, inst]); db.flush()
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token-value')
    op = create_operation(db, kind='restart', instance=inst, details={'actor': 'a@example.local', 'access_token': 'LEAK-ME-12345'})
    op.status = 'outcome_unknown'; op.state = 'outcome_unknown'; op.error_code = 'ReadTimeout'
    db.add(BackupRecord(instance_id=inst.id, status='created', backup_id='bk-123', name='pre-update', details_json='{"password": "LEAK-ME-67890"}'))
    sess = create_session(db, user); db.commit()
    return db, inst.id, op.id, sess


def test_delete_snapshots_operations_and_backups_into_the_audit_event():
    from fleet_manager.app import app
    db, inst_id, op_id, sess = _setup()
    r = TestClient(app).delete(f'/api/instances/{inst_id}', cookies={'hafm_session': sess.id}, headers={'x-csrf-token': sess.csrf_token})
    assert r.status_code == 200, r.text
    db.expire_all()
    ev = db.query(AuditEvent).filter_by(action='instance_deleted', resource_id=str(inst_id)).one()
    raw = ev.metadata_json or '{}'
    meta = json.loads(raw)
    ops = meta.get('operations') or []
    assert [o['id'] for o in ops] == [op_id], f'operations not preserved in audit: {meta}'
    assert ops[0]['kind'] == 'restart' and ops[0]['status'] == 'outcome_unknown' and ops[0]['error_code'] == 'ReadTimeout'
    backups = meta.get('backups') or []
    assert len(backups) == 1 and backups[0]['backup_id'] == 'bk-123' and backups[0]['status'] == 'created'
    db.close()


def test_snapshot_contains_no_secrets():
    from fleet_manager.app import app
    db, inst_id, op_id, sess = _setup()
    TestClient(app).delete(f'/api/instances/{inst_id}', cookies={'hafm_session': sess.id}, headers={'x-csrf-token': sess.csrf_token})
    db.expire_all()
    ev = db.query(AuditEvent).filter_by(action='instance_deleted', resource_id=str(inst_id)).one()
    blob = (ev.metadata_json or '') + (ev.before_json if hasattr(ev, 'before_json') else '') + (ev.after_json if hasattr(ev, 'after_json') else '')
    for secret in ('LEAK-ME-12345', 'LEAK-ME-67890', 'synthetic-token-value'):
        assert secret not in blob, f'secret leaked into audit evidence: {secret}'
    db.close()


def test_snapshot_is_bounded_for_huge_histories():
    from fleet_manager.app import app, create_session
    db, inst_id, _, sess = _setup()
    for i in range(300):
        db.add(Operation(kind='restart', instance_id=inst_id, status='succeeded', state='ok'))
    db.commit()
    TestClient(app).delete(f'/api/instances/{inst_id}', cookies={'hafm_session': sess.id}, headers={'x-csrf-token': sess.csrf_token})
    db.expire_all()
    raw = db.query(AuditEvent).filter_by(action='instance_deleted', resource_id=str(inst_id)).one().metadata_json
    assert len(raw) < 4000, 'snapshot would be truncated by the audit size cap'
    meta = json.loads(raw)
    assert 1 <= len(meta['operations']) < 301 and meta['operations_total'] == 301, (len(meta['operations']), meta.get('operations_total'))
    assert meta['operations'][0]['id'] > meta['operations'][-1]['id'], 'newest first'
    assert meta['backups_total'] == 1
    db.close()
