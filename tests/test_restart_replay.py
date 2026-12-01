"""Regression: restart/repair dispatch must be durable before send and must never replay."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, Operation, User
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import migrate_operation_columns


def _setup(email, name):
    from fleet_manager.app import create_session
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    db = SessionLocal()
    user = User(email=email, username=email.split('@')[0], password_hash='x', role='admin')
    inst = Instance(friendly_name=name, url=f'http://{name.lower()}.local', connectivity_state='online', health_state='healthy')
    db.add_all([user, inst]); db.flush()
    CredentialService().set_instance_token(db, inst.id, 'synthetic-token')
    sess = create_session(db, user); db.commit()
    return db, inst.id, sess


def _hdr(sess):
    return {'cookies': {'hafm_session': sess.id}, 'headers': {'x-csrf-token': sess.csrf_token}}


def _fake_adapter(monkeypatch, posts, on_post=None):
    class FakeAdapter:
        def __init__(self, instance, token): pass
        def post(self, path, payload):
            posts.append(path)
            if on_post: on_post()
            return {'ok': True}
        def trigger_shutdown_automations(self, reason): return {'ok': True}
        def host_reboot(self): posts.append('host_reboot'); return {'endpoint': 'x', 'attempts': []}
    monkeypatch.setattr('fleet_manager.app.HomeAssistantAdapter', FakeAdapter)
    monkeypatch.setattr('fleet_manager.app.time.sleep', lambda *_: None)


@pytest.mark.parametrize('status', ['queued', 'restarting', 'accepted', 'verification_pending'])
def test_repeat_restart_with_unresolved_operation_does_not_redispatch(monkeypatch, status):
    from fleet_manager.app import app
    db, inst_id, sess = _setup(f'replay-{status}@example.local', f'Replay{status}')
    from fleet_manager.services.reliability import create_operation
    inst = db.get(Instance, inst_id)
    op = create_operation(db, kind='restart', instance=inst, idempotency_key=f'restart:{inst_id}')
    op.status = status; op.state = status; db.commit()
    posts = []
    _fake_adapter(monkeypatch, posts)
    r = TestClient(app).post(f'/api/instances/{inst_id}/restart', **_hdr(sess))
    assert posts == [], f'restart re-sent to HA while operation was {status}'
    assert r.status_code == 409
    assert 'already in progress' in r.json().get('detail', ''), 'UI reads `detail`; the reason must be there'
    db.close()


def test_restart_intent_is_committed_before_send(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('durable-restart@example.local', 'DurableRestart')
    seen = {}
    other = sessionmaker(bind=engine)()
    def check():
        seen['ops'] = other.query(Operation).filter(Operation.instance_id == inst_id, Operation.kind == 'restart').count()
    posts = []
    _fake_adapter(monkeypatch, posts, on_post=check)
    TestClient(app).post(f'/api/instances/{inst_id}/restart', **_hdr(sess))
    other.close(); db.close()
    assert posts, 'restart was not dispatched'
    assert seen['ops'] == 1, 'operation intent was not visible to another connection at send time (not durable)'


@pytest.mark.parametrize('action,issue', [('ha_restart', 'restart_required'), ('host_reboot', 'system_reboot_required')])
def test_repair_intent_is_committed_before_send(monkeypatch, action, issue):
    from fleet_manager.app import app
    db, inst_id, sess = _setup(f'durable-{action}@example.local', f'Durable{action}')
    seen = {}
    other = sessionmaker(bind=engine)()
    def check():
        seen['ops'] = other.query(Operation).filter(Operation.instance_id == inst_id, Operation.kind.like('repair_%')).count()
    posts = []
    _fake_adapter(monkeypatch, posts, on_post=check)
    if action == 'host_reboot':
        # host_reboot has no on_post hook; patch the check in
        orig = posts.append
        class P(list):
            def append(self, x):
                check(); super().append(x)
        posts = P()
        _fake_adapter(monkeypatch, posts)
    TestClient(app).post('/api/repairs/fix', json={'instance_id': inst_id, 'domain': 'hassio', 'issue_id': issue, 'action': action}, **_hdr(sess))
    other.close(); db.close()
    assert posts, 'repair was not dispatched'
    assert seen['ops'] == 1, 'repair operation intent not durable at send time'
