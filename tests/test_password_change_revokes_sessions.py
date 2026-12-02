"""Regression: changing the password must end the user's OTHER sessions (a stolen cookie must not
survive a password change), keep the current one, and never touch other users' sessions."""
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import Session as AppSession, User
from fleet_manager.services.auth import ph

OLD, NEW = 'old-password-123456', 'new-password-123456'


@pytest.fixture
def ctx():
    from fleet_manager.app import app, create_session, startup_init
    startup_init()
    db = SessionLocal()
    a = User(email='pwr-a@example.local', username='pwr-a', password_hash=ph.hash(OLD), role='admin')
    b = User(email='pwr-b@example.local', username='pwr-b', password_hash=ph.hash(OLD), role='admin')
    db.add_all([a, b]); db.flush()
    cur, stolen, other = create_session(db, a), create_session(db, a), create_session(db, b)
    db.commit()
    ids = (cur.id, cur.csrf_token, stolen.id, other.id)
    yield TestClient(app), db, ids
    db.query(AppSession).filter(AppSession.user_id.in_([a.id, b.id])).delete(synchronize_session=False)
    db.query(User).filter(User.email.like('pwr-%@example.local')).delete(synchronize_session=False)
    db.commit(); db.close()


def _change(c, ids, **body):
    cur, csrf, *_ = ids
    return c.patch('/api/user/settings', json=body, cookies={'hafm_session': cur}, headers={'x-csrf-token': csrf})


def _revoked(db, sid):
    db.expire_all()
    return db.get(AppSession, sid).revoked_at is not None


def test_password_change_revokes_other_sessions_of_the_same_user(ctx):
    c, db, ids = ctx
    assert _change(c, ids, current_password=OLD, new_password=NEW).status_code == 200
    assert _revoked(db, ids[2]), 'a second session (stolen cookie) survived the password change'
    r = c.get('/api/user/settings', cookies={'hafm_session': ids[2]})
    assert r.status_code == 401


def test_password_change_keeps_the_current_session(ctx):
    c, db, ids = ctx
    assert _change(c, ids, current_password=OLD, new_password=NEW).status_code == 200
    assert not _revoked(db, ids[0])
    assert c.get('/api/user/settings', cookies={'hafm_session': ids[0]}).status_code == 200


def test_password_change_does_not_touch_other_users(ctx):
    c, db, ids = ctx
    assert _change(c, ids, current_password=OLD, new_password=NEW).status_code == 200
    assert not _revoked(db, ids[3])


def test_failed_password_change_revokes_nothing(ctx):
    c, db, ids = ctx
    assert _change(c, ids, current_password='wrong-password-xx', new_password=NEW).status_code in (400, 401, 403)
    assert not _revoked(db, ids[2])


def test_non_password_edit_revokes_nothing(ctx):
    c, db, ids = ctx
    assert _change(c, ids, display_name='Renamed').status_code == 200
    assert not _revoked(db, ids[2])
