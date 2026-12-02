"""Login throttle must key on the same normalised identity the lookup uses, and CSRF comparison must be constant-time."""
import inspect

import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import AuditEvent, User

EMAIL = 'throttle-target@example.local'


@pytest.fixture
def client():
    from fleet_manager import app as appmod
    appmod.startup_init()
    db = SessionLocal()
    db.query(User).filter_by(email=EMAIL).delete()
    db.add(User(email=EMAIL, username='throttle-target', password_hash=appmod.ph.hash('the-real-password-1'), role='read_only'))
    db.commit()
    appmod.LOGIN_FAILURES.clear()
    yield TestClient(appmod.app), appmod
    appmod.LOGIN_FAILURES.clear()
    db.query(AuditEvent).filter(AuditEvent.action.in_(['failed_login', 'login_rate_limited', 'login'])).delete(synchronize_session=False)
    db.query(User).filter_by(email=EMAIL).delete()
    db.commit()
    db.close()


def _try(c, identity, password='wrong-password-xx'):
    return c.post('/api/auth/login', json={'email': identity, 'password': password}).status_code


def test_padded_or_recased_identity_shares_one_counter(client):
    c, appmod = client
    variants = [EMAIL, f' {EMAIL}', f'{EMAIL} ', EMAIL.upper(), f'  {EMAIL}  ']
    codes = [_try(c, v) for v in variants]
    assert codes == [401] * 5
    # the sixth attempt, in yet another spelling, must already be throttled
    assert _try(c, f'   {EMAIL}', 'the-real-password-1') == 429, 'whitespace/case variants bypassed the throttle'


def test_username_spelling_variants_also_share_a_counter(client):
    c, appmod = client
    for v in ['throttle-target', ' throttle-target', 'throttle-target ', 'throttle-target  ', '  throttle-target']:
        assert _try(c, v) == 401
    assert _try(c, 'throttle-target', 'the-real-password-1') == 429


def test_normal_login_and_unrelated_users_are_unaffected(client):
    c, appmod = client
    for _ in range(5):
        _try(c, EMAIL)
    assert _try(c, 'someone-else@example.local') == 401          # a different identity is not throttled
    appmod.LOGIN_FAILURES.clear()
    assert _try(c, EMAIL, 'the-real-password-1') == 200


def test_success_clears_the_counter_for_every_spelling(client):
    c, appmod = client
    for _ in range(3):
        _try(c, f' {EMAIL}')
    assert _try(c, EMAIL, 'the-real-password-1') == 200
    for _ in range(4):
        assert _try(c, EMAIL.upper()) == 401                      # a fresh budget of 5, not 2 left over


def test_csrf_check_is_constant_time():
    from fleet_manager import app as appmod
    src = inspect.getsource(appmod)
    assert 'hmac.compare_digest' in src and 'request.headers.get(CSRF_HEADER) != s.csrf_token' not in src


def test_csrf_still_rejects_wrong_and_missing_tokens_and_accepts_right_one(client):
    from fleet_manager.app import create_session
    c, appmod = client
    db = SessionLocal()
    u = db.query(User).filter_by(email=EMAIL).one()
    u.role = 'admin'
    s = create_session(db, u)
    db.commit()
    sid, tok = s.id, s.csrf_token
    for hdr in ({}, {'x-csrf-token': 'wrong'}, {'x-csrf-token': tok[:-1]}, {'x-csrf-token': tok + 'x'}):
        assert c.patch('/api/users/99999999', json={'role': 'read_only'}, cookies={'hafm_session': sid}, headers=hdr).status_code in (401, 403)
    assert c.patch('/api/users/99999999', json={'role': 'read_only'}, cookies={'hafm_session': sid}, headers={'x-csrf-token': tok}).status_code == 404
    db.close()


def test_an_oversized_login_identity_is_rejected_before_it_is_stored(client):
    c, appmod = client
    r = c.post('/api/auth/login', json={'email': 'a' * 5000 + '@example.local', 'password': 'x' * 12})
    assert r.status_code == 422, r.status_code
    db = SessionLocal()
    try:
        biggest = max((len(e.metadata_json or '') for e in db.query(AuditEvent).filter(AuditEvent.action == 'failed_login')), default=0)
    finally:
        db.close()
    assert biggest < 1000, f'an attacker-sized value reached the audit table ({biggest} bytes)'


def test_throttle_memory_stays_bounded_under_many_distinct_identities(client, monkeypatch):
    c, appmod = client
    monkeypatch.setattr(appmod, 'LOGIN_MAX_KEYS', 40)
    for i in range(appmod.LOGIN_MAX_KEYS + 300):
        c.post('/api/auth/login', json={'email': f'ghost{i}@example.local', 'password': 'x' * 12})
    assert len(appmod.LOGIN_FAILURES) <= appmod.LOGIN_MAX_KEYS


def test_bounding_the_table_does_not_free_a_locked_out_identity(client, monkeypatch):
    c, appmod = client
    monkeypatch.setattr(appmod, 'LOGIN_MAX_KEYS', 40)
    for _ in range(appmod.LOGIN_MAX_FAILURES):
        _try(c, EMAIL)
    assert _try(c, EMAIL) == 429
    for i in range(appmod.LOGIN_MAX_KEYS + 50):
        c.post('/api/auth/login', json={'email': f'noise{i}@example.local', 'password': 'x' * 12})
    assert _try(c, EMAIL, password='the-real-password-1') == 429
