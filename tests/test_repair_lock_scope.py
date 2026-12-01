"""Regression: fix_repair must not hold the database write lock while sleeping or calling the HA host reboot."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, Operation, User, InstanceCredential
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import migrate_operation_columns


@pytest.fixture(autouse=True)
def _leave_no_rows():
    yield
    db = SessionLocal()
    try:
        db.query(Operation).delete(); db.query(InstanceCredential).delete()
        db.query(Instance).filter(Instance.friendly_name.like('Lock%')).delete(synchronize_session=False)
        db.query(User).filter(User.email.like('lock-%@example.local')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _write_lock_is_free():
    """True if another connection can take the write lock immediately (no waiting)."""
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute('PRAGMA busy_timeout=0')
        try:
            cur.execute('BEGIN IMMEDIATE'); cur.execute('ROLLBACK')
            return True
        except Exception:
            return False
    finally:
        raw.close()


def test_write_lock_not_held_during_sleep_or_host_reboot(monkeypatch):
    from fleet_manager.app import app, create_session
    Base.metadata.create_all(engine); migrate_operation_columns(engine)
    db = SessionLocal()
    user = User(email='lock-a@example.local', username='lock-a', password_hash='x', role='admin')
    inst = Instance(friendly_name='Lockhome', url='http://lockhome.local', connectivity_state='online', health_state='healthy')
    db.add_all([user, inst]); db.flush()
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token')
    sess = create_session(db, user); db.commit(); inst_id = inst.id
    seen = {}

    class FakeAdapter:
        def __init__(self, instance, token): pass
        def trigger_shutdown_automations(self, reason): return {'ok': True}
        def host_reboot(self):
            seen['during_reboot'] = _write_lock_is_free()
            return {'endpoint': 'x', 'attempts': []}
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', FakeAdapter)
    monkeypatch.setattr('fleet_manager.app.time.sleep', lambda *_: seen.__setitem__('during_sleep', _write_lock_is_free()))
    r = TestClient(app).post('/api/repairs/fix', json={'instance_id': inst_id, 'domain': 'homeassistant', 'issue_id': 'reboot', 'action': 'host_reboot'},
                             cookies={'hafm_session': sess.id}, headers={'x-csrf-token': sess.csrf_token})
    assert r.status_code == 200, r.text
    assert seen.get('during_sleep') is True, 'database write lock was held across time.sleep'
    assert seen.get('during_reboot') is True, 'database write lock was held across the host reboot call'
    db.close()
