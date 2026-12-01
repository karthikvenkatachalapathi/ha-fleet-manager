"""Regression: backup dispatch must not replay or fall through after an ambiguous outcome."""
import httpx
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import BackupRecord, Instance, InstanceCredential, Operation, User
from fleet_manager.services.credentials import CredentialService
from fleet_manager.services.reliability import create_operation, migrate_operation_columns


@pytest.fixture(autouse=True)
def _leave_no_rows():
    """Other tests count rows in shared tables; remove everything this file creates."""
    yield
    db = SessionLocal()
    try:
        for model in (BackupRecord, Operation, InstanceCredential):
            db.query(model).delete()
        db.query(Instance).filter(Instance.friendly_name.like('Bk%')).delete(synchronize_session=False)
        db.query(User).filter(User.email.like('bk-%@example.local')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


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


def _adapter(monkeypatch, posts, behaviours=None, on_post=None):
    class FakeAdapter:
        def __init__(self, instance, token): pass
        def post(self, path, payload):
            posts.append(path)
            if on_post: on_post()
            b = (behaviours or [])[len(posts) - 1] if len(posts) <= len(behaviours or []) else {'slug': 'abc123'}
            if isinstance(b, Exception): raise b
            return b
    monkeypatch.setattr('fleet_manager.services.automation.HomeAssistantAdapter', FakeAdapter)


def _status_error(code, text=''):
    req = httpx.Request('POST', 'http://x')
    return httpx.HTTPStatusError(text or str(code), request=req, response=httpx.Response(code, request=req, text=text))


def test_second_request_while_backup_running_does_not_send_again(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('bk-running@example.local', 'Bkrunning')
    inst = db.get(Instance, inst_id)
    op = create_operation(db, kind='backup_create', instance=inst, idempotency_key=f'backup_create:{inst_id}',
                          recovery_action='verify_backup', deadline_seconds=900)
    op.status = 'running'; op.state = 'running'
    db.add(BackupRecord(instance_id=inst_id, provider='home_assistant', status='running', name='x',
                        details_json='{"operation_id": %d}' % op.id)); db.commit()
    posts = []
    _adapter(monkeypatch, posts)
    TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert posts == [], f'backup re-sent while an earlier backup operation was still running: {posts}'
    db.close()


def test_server_error_mentioning_not_found_is_still_ambiguous(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('bk-5xx@example.local', 'Bk5xx')
    posts = []
    _adapter(monkeypatch, posts, behaviours=[_status_error(502, 'upstream service not found')])
    TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert len(posts) == 1, f'backup re-sent to another service after a 502 whose body said "not found": {posts}'
    db.close()


def test_backup_intent_is_committed_before_send(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('bk-intent@example.local', 'Bkintent')
    seen = {}

    def check():
        other = SessionLocal()
        try:
            seen['op'] = other.query(Operation).filter_by(kind='backup_create', instance_id=inst_id).first() is not None
        finally:
            other.close()
    posts = []
    _adapter(monkeypatch, posts, on_post=check)
    TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert posts, 'no backup was sent'
    assert seen.get('op') is True, 'operation intent was not visible to other connections when the backup was sent'
    db.close()


def test_definite_unsupported_may_try_next_service(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('bk-404@example.local', 'Bk404')
    posts = []
    _adapter(monkeypatch, posts, behaviours=[_status_error(404)])
    r = TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert len(posts) == 2 and r.json()['status'] in ('completed', 'verification_pending')
    db.close()


def test_crashed_queued_intent_without_a_record_is_not_re_sent(monkeypatch):
    """Intent committed, process died before any BackupRecord/send was confirmed: a new request must not send."""
    from fleet_manager.app import app
    db, inst_id, sess = _setup('bk-crash@example.local', 'Bkcrash')
    inst = db.get(Instance, inst_id)
    create_operation(db, kind='backup_create', instance=inst, idempotency_key=f'backup_create:{inst_id}',
                     recovery_action='verify_backup', details={'dispatch_protocol': 2}, deadline_seconds=900)
    db.commit()                                   # status 'queued', no BackupRecord
    posts = []
    _adapter(monkeypatch, posts)
    r = TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert posts == [], f'a second backup was sent over an unconfirmed earlier intent: {posts}'
    assert r.status_code in (200, 409)
    db.close()


def test_backup_still_sends_when_nothing_is_pending(monkeypatch):
    from fleet_manager.app import app
    db, inst_id, sess = _setup('bk-clean@example.local', 'Bkclean')
    posts = []
    _adapter(monkeypatch, posts)
    r = TestClient(app).post(f'/api/instances/{inst_id}/backup', **_hdr(sess))
    assert r.status_code == 200 and len(posts) == 1
    db.close()
