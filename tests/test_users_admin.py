"""Admin Users screen API: list users, change role, activate/deactivate. Admin only, audited, with guards."""
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import AuditEvent, Session as AppSession, User

PREFIX = 'uadm-'
PW = 'correct-horse-battery'


@pytest.fixture
def world():
    from fleet_manager.app import app, create_session, ph, startup_init
    startup_init()
    db = SessionLocal()

    def mk(name, role, active=True):
        u = User(email=f'{PREFIX}{name}@example.local', username=f'{PREFIX}{name}', password_hash=ph.hash(PW), role=role, is_active=active)
        db.add(u)
        db.flush()
        return u

    users = {'admin': mk('admin', 'admin'), 'maint': mk('maint', 'maintainer'), 'ro': mk('ro', 'read_only')}
    db.commit()

    def auth(u):
        s = create_session(db, u)
        db.commit()
        return {'cookies': {'hafm_session': s.id}, 'headers': {'x-csrf-token': s.csrf_token}}

    yield TestClient(app), users, auth, db
    ids = [u.id for u in db.query(User).filter(User.email.like(f'{PREFIX}%')).all()]
    db.query(AppSession).filter(AppSession.user_id.in_(ids)).delete(synchronize_session=False)
    db.query(AuditEvent).filter(AuditEvent.resource_type == 'user', AuditEvent.resource_id.in_([str(i) for i in ids])).delete(synchronize_session=False)
    db.query(User).filter(User.id.in_(ids)).delete(synchronize_session=False)
    db.commit()
    db.close()


def test_admin_lists_users_without_secrets(world):
    c, u, auth, db = world
    r = c.get('/api/users', **auth(u['admin']))
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x['email'] == u['maint'].email)
    assert row['role'] == 'maintainer' and row['is_active'] is True and row['id'] == u['maint'].id
    assert not any('password' in k or 'hash' in k for k in row), row.keys()


@pytest.mark.parametrize('who', ['maint', 'ro'])
def test_non_admins_cannot_list_or_change(world, who):
    c, u, auth, db = world
    a = auth(u[who])
    assert c.get('/api/users', **a).status_code == 403
    assert c.patch(f'/api/users/{u["ro"].id}', json={'role': 'admin'}, **a).status_code == 403
    db.expire_all()
    assert db.get(User, u['ro'].id).role == 'read_only'


def test_unauthenticated_is_refused(world):
    c, u, auth, db = world
    c.cookies.clear()
    assert c.get('/api/users').status_code == 401


def test_change_role_is_saved_and_audited_with_before_after(world):
    c, u, auth, db = world
    r = c.patch(f'/api/users/{u["ro"].id}', json={'role': 'maintainer'}, **auth(u['admin']))
    assert r.status_code == 200 and r.json()['role'] == 'maintainer'
    db.expire_all()
    assert db.get(User, u['ro'].id).role == 'maintainer'
    ev = db.query(AuditEvent).filter_by(action='user_role_changed', resource_id=str(u['ro'].id)).one()
    assert ev.actor_user_id == u['admin'].id
    assert 'read_only' in (ev.before_summary or '') and 'maintainer' in (ev.after_summary or '')


@pytest.mark.parametrize('bad', ['root', 'ADMIN', '', 'superuser', None, 5])
def test_unknown_role_is_rejected(world, bad):
    c, u, auth, db = world
    r = c.patch(f'/api/users/{u["ro"].id}', json={'role': bad}, **auth(u['admin']))
    assert r.status_code in (400, 422)
    db.expire_all()
    assert db.get(User, u['ro'].id).role == 'read_only'


def test_cannot_change_own_role_or_deactivate_self(world):
    c, u, auth, db = world
    a = auth(u['admin'])
    assert c.patch(f'/api/users/{u["admin"].id}', json={'role': 'read_only'}, **a).status_code == 409
    assert c.patch(f'/api/users/{u["admin"].id}', json={'is_active': False}, **a).status_code == 409
    db.expire_all()
    me = db.get(User, u['admin'].id)
    assert me.role == 'admin' and me.is_active


def test_last_active_admin_guard():
    """Defense in depth: no change may leave the system with zero active admins (reachable only by a non-session caller)."""
    from fleet_manager.app import would_remove_last_admin
    db = SessionLocal()
    try:
        keep = [u for u in db.query(User).filter(User.role == 'admin', User.is_active.is_(True)).all()]
        if len(keep) == 1:
            assert would_remove_last_admin(db, keep[0], new_role='read_only', new_active=None) is True
            assert would_remove_last_admin(db, keep[0], new_role=None, new_active=False) is True
            assert would_remove_last_admin(db, keep[0], new_role='admin', new_active=True) is False
        extra = User(email=f'{PREFIX}guard@example.local', password_hash='x', role='admin', is_active=True)
        db.add(extra)
        db.flush()
        try:
            assert would_remove_last_admin(db, extra, new_role='read_only', new_active=None) is (len(keep) == 0)
        finally:
            db.rollback()
    finally:
        db.close()


def test_deactivation_blocks_login_and_kills_existing_sessions(world):
    c, u, auth, db = world
    victim = auth(u['maint'])
    assert c.get('/api/session', **victim).status_code == 200
    assert c.patch(f'/api/users/{u["maint"].id}', json={'is_active': False}, **auth(u['admin'])).status_code == 200
    c.cookies.clear()
    assert c.get('/api/session', **victim).status_code == 401
    c.cookies.clear()
    r = c.post('/api/auth/login', json={'email': u['maint'].email, 'password': PW})
    assert r.status_code == 401 and 'hafm_session' not in r.headers.get('set-cookie', '')
    db.expire_all()
    assert db.query(AppSession).filter(AppSession.user_id == u['maint'].id, AppSession.revoked_at.is_(None)).count() == 0
    assert db.query(AuditEvent).filter_by(action='user_deactivated', resource_id=str(u['maint'].id)).count() == 1


def test_reactivation_restores_login(world):
    c, u, auth, db = world
    a = auth(u['admin'])
    c.patch(f'/api/users/{u["ro"].id}', json={'is_active': False}, **a)
    assert c.patch(f'/api/users/{u["ro"].id}', json={'is_active': True}, **a).status_code == 200
    c.cookies.clear()
    assert c.post('/api/auth/login', json={'email': u['ro'].email, 'password': PW}).status_code == 200


def test_unknown_user_is_404_and_empty_patch_is_rejected(world):
    c, u, auth, db = world
    a = auth(u['admin'])
    assert c.patch('/api/users/99999999', json={'role': 'read_only'}, **a).status_code == 404
    assert c.patch(f'/api/users/{u["ro"].id}', json={}, **a).status_code == 422


def test_no_op_change_writes_no_audit_event(world):
    c, u, auth, db = world
    c.patch(f'/api/users/{u["ro"].id}', json={'role': 'read_only'}, **auth(u['admin']))
    assert db.query(AuditEvent).filter(AuditEvent.resource_id == str(u['ro'].id), AuditEvent.action.like('user_%')).count() == 0


def test_state_changing_call_needs_csrf(world):
    c, u, auth, db = world
    a = auth(u['admin'])
    a['headers'] = {}
    assert c.patch(f'/api/users/{u["ro"].id}', json={'role': 'maintainer'}, **a).status_code in (401, 403)


# ---- create user and admin password reset ----
def _create(c, a, **body):
    return c.post('/api/users', json=body, **a)


def test_admin_creates_a_password_user_who_can_log_in_and_it_is_audited(world):
    c, u, auth, db = world
    r = _create(c, auth(u['admin']), email=f'{PREFIX}New@Example.local', username=f'{PREFIX}new', display_name='New Person', role='maintainer', password='a-long-enough-pass')
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['email'] == f'{PREFIX}new@example.local' and body['role'] == 'maintainer' and body['is_active'] is True
    assert not any('password' in k or 'hash' in k for k in body)
    login = c.post('/api/auth/login', json={'email': f'{PREFIX}new@example.local', 'password': 'a-long-enough-pass'})
    assert login.status_code == 200, login.text
    ev = db.query(AuditEvent).filter(AuditEvent.action == 'user_created', AuditEvent.resource_id == str(body['id'])).one()
    assert 'a-long-enough-pass' not in (ev.after_summary or '') + (ev.metadata_json or '')


def test_admin_creates_an_sso_only_user_with_no_usable_password(world):
    c, u, auth, db = world
    r = _create(c, auth(u['admin']), email=f'{PREFIX}sso@example.local', role='read_only')
    assert r.status_code == 200, r.text
    row = db.get(User, r.json()['id'])
    assert row.password_hash and row.role == 'read_only' and row.is_active is True
    assert c.post('/api/auth/login', json={'email': f'{PREFIX}sso@example.local', 'password': ''}).status_code in (400, 401, 422)


@pytest.mark.parametrize('who', ['maint', 'ro'])
def test_non_admins_cannot_create_users(world, who):
    c, u, auth, db = world
    assert _create(c, auth(u[who]), email=f'{PREFIX}x@example.local', role='read_only').status_code == 403
    assert db.query(User).filter(User.email == f'{PREFIX}x@example.local').count() == 0


@pytest.mark.parametrize('body', [
    {'email': 'not-an-email', 'role': 'read_only'},
    {'email': f'{PREFIX}y@example.local', 'role': 'root'},
    {'email': f'{PREFIX}y@example.local', 'role': 'read_only', 'password': 'short'},
])
def test_create_user_rejects_bad_input(world, body):
    c, u, auth, db = world
    assert _create(c, auth(u['admin']), **body).status_code in (400, 422)
    assert db.query(User).filter(User.email == f'{PREFIX}y@example.local').count() == 0


def test_create_user_refuses_a_duplicate_email_or_username(world):
    c, u, auth, db = world
    a = auth(u['admin'])
    assert _create(c, a, email=u['ro'].email.upper(), role='read_only').status_code == 409
    assert _create(c, a, email=f'{PREFIX}z@example.local', username=u['ro'].username, role='read_only').status_code == 409


def test_admin_resets_a_password_and_it_ends_that_users_sessions_and_is_audited(world):
    c, u, auth, db = world
    victim = auth(u['maint'])
    assert c.get('/api/session', **victim).status_code == 200
    r = c.post(f"/api/users/{u['maint'].id}/password", json={'password': 'brand-new-password-1'}, **auth(u['admin']))
    assert r.status_code == 200, r.text
    assert c.get('/api/session', **victim).status_code == 401
    assert c.post('/api/auth/login', json={'email': u['maint'].email, 'password': 'brand-new-password-1'}).status_code == 200
    ev = db.query(AuditEvent).filter(AuditEvent.action == 'user_password_reset', AuditEvent.resource_id == str(u['maint'].id)).one()
    assert 'brand-new-password-1' not in (ev.after_summary or '') + (ev.metadata_json or '')


def test_password_reset_needs_admin_and_12_chars(world):
    c, u, auth, db = world
    assert c.post(f"/api/users/{u['ro'].id}/password", json={'password': 'long-enough-pass-1'}, **auth(u['maint'])).status_code == 403
    assert c.post(f"/api/users/{u['ro'].id}/password", json={'password': 'short'}, **auth(u['admin'])).status_code in (400, 422)
