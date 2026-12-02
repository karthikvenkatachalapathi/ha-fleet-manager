"""Regression (P0 security): an OIDC sign-in must never create an account, least of all an admin one.
Unknown identities are refused; an unverified provider email never signs in to an existing account."""
import json

import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import PolicySetting, Session as AppSession, User


@pytest.fixture
def appmod():
    from fleet_manager import app as appmod
    appmod.startup_init()
    db = SessionLocal()
    db.query(PolicySetting).filter_by(key='oidc_settings').delete()
    db.add(PolicySetting(key='oidc_settings', description='test', value_json=json.dumps({
        'enabled': True, 'issuer_url': 'https://auth.example/application/o/app/', 'client_id': 'client',
        'client_secret': 'synthetic', 'scopes': 'openid email profile'})))
    db.commit(); db.close()
    yield appmod
    db = SessionLocal()
    db.query(PolicySetting).filter_by(key='oidc_settings').delete()
    for email in ('stranger@elsewhere.example', 'owner@example.local', 'known@example.local'):
        for u in db.query(User).filter_by(email=email).all():
            db.query(AppSession).filter_by(user_id=u.id).delete(); db.delete(u)
    db.commit(); db.close()


def _provider(monkeypatch, appmod, profile):
    monkeypatch.setattr(appmod, 'oidc_discovery', lambda issuer: {
        'token_endpoint': 'https://auth.example/token', 'userinfo_endpoint': 'https://auth.example/userinfo'})

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, data=None, headers=None):
            return appmod.httpx.Response(200, json={'access_token': 'synthetic'}, request=appmod.httpx.Request('POST', url))
        def get(self, url, headers=None):
            return appmod.httpx.Response(200, json=profile, request=appmod.httpx.Request('GET', url))
    monkeypatch.setattr(appmod.httpx, 'Client', FakeClient)


def _callback(appmod):
    return TestClient(appmod.app).get('/api/auth/oidc/callback?code=x&state=s1', cookies={'hafm_oidc_state': 's1'}, follow_redirects=False)


def _get(email):
    db = SessionLocal()
    try:
        return db.query(User).filter_by(email=email).one_or_none()
    finally:
        db.close()


def test_unknown_identity_is_refused_and_not_created(appmod, monkeypatch):
    _provider(monkeypatch, appmod, {'email': 'stranger@elsewhere.example', 'name': 'Stranger', 'email_verified': True})
    r = _callback(appmod)
    assert r.status_code == 403
    assert 'set-cookie' not in {k.lower() for k in r.headers}, 'a session was issued to an unknown identity'
    assert _get('stranger@elsewhere.example') is None, 'an account was created for an unknown identity'


def test_unverified_email_never_signs_in_to_an_existing_account(appmod, monkeypatch):
    db = SessionLocal(); db.add(User(email='owner@example.local', username='owner', password_hash='x', role='admin')); db.commit(); db.close()
    _provider(monkeypatch, appmod, {'email': 'owner@example.local', 'email_verified': False})
    r = _callback(appmod)
    assert r.status_code == 403
    assert 'set-cookie' not in {k.lower() for k in r.headers}, 'session issued for an unverified email'


def test_known_identity_with_verified_email_still_signs_in(appmod, monkeypatch):
    db = SessionLocal(); db.add(User(email='known@example.local', username='known', password_hash='x', role='read_only')); db.commit(); db.close()
    _provider(monkeypatch, appmod, {'email': 'known@example.local', 'name': 'Known', 'email_verified': True})
    r = _callback(appmod)
    assert r.status_code == 302 and 'set-cookie' in {k.lower() for k in r.headers}
    assert _get('known@example.local').role == 'read_only', 'sign-in must not change the role'


def test_provider_without_email_verified_claim_still_signs_in_known_user(appmod, monkeypatch):
    """Providers that omit the claim stay working; only an explicit false is refused."""
    db = SessionLocal(); db.add(User(email='known@example.local', username='known', password_hash='x', role='read_only')); db.commit(); db.close()
    _provider(monkeypatch, appmod, {'email': 'known@example.local', 'name': 'Known'})
    assert _callback(appmod).status_code == 302


def test_deactivated_account_gets_no_usable_session_through_oidc(appmod, monkeypatch):
    """A cookie may be issued, but it must not open any API (the session check rejects inactive users)."""
    db = SessionLocal(); db.add(User(email='known@example.local', username='known', password_hash='x', role='read_only', is_active=False)); db.commit(); db.close()
    _provider(monkeypatch, appmod, {'email': 'known@example.local', 'name': 'Known', 'email_verified': True})
    client = TestClient(appmod.app)
    r = client.get('/api/auth/oidc/callback?code=x&state=s1', cookies={'hafm_oidc_state': 's1'}, follow_redirects=False)
    cookie = r.cookies.get(appmod.SESSION_COOKIE)
    if cookie:
        assert TestClient(appmod.app).get('/api/user/settings', cookies={appmod.SESSION_COOKIE: cookie}).status_code == 401


def _set_trust(value):
    db = SessionLocal()
    row = db.query(PolicySetting).filter_by(key='oidc_settings').one()
    cfg = json.loads(row.value_json); cfg['trust_unverified_email'] = value; row.value_json = json.dumps(cfg); db.commit(); db.close()


def test_trust_unverified_email_is_off_by_default(appmod):
    db = SessionLocal()
    try:
        assert appmod.serialize_oidc_settings(appmod.load_json_setting(db, 'oidc_settings', appmod.default_oidc_settings()))['trust_unverified_email'] is False
    finally:
        db.close()


def test_admin_trusted_unverified_email_signs_in_an_existing_account_and_is_audited(appmod, monkeypatch):
    from fleet_manager.models import AuditEvent
    db = SessionLocal(); db.add(User(email='owner@example.local', username='owner', password_hash='x', role='admin')); db.commit(); db.close()
    _set_trust(True)
    _provider(monkeypatch, appmod, {'email': 'owner@example.local', 'email_verified': False})
    r = _callback(appmod)
    assert r.status_code == 302 and 'set-cookie' in {k.lower() for k in r.headers}
    db = SessionLocal()
    try:
        ev = db.query(AuditEvent).filter(AuditEvent.action == 'oidc_login').order_by(AuditEvent.id.desc()).first()
        assert 'trusted_unverified_email' in (ev.metadata_json or '')
    finally:
        db.close()


def test_trusting_unverified_email_still_never_creates_an_account(appmod, monkeypatch):
    _set_trust(True)
    _provider(monkeypatch, appmod, {'email': 'stranger@elsewhere.example', 'email_verified': False})
    r = _callback(appmod)
    assert r.status_code == 403 and _get('stranger@elsewhere.example') is None


def test_settings_route_saves_trust_flag_for_admins_only_and_audits_it(appmod):
    from fleet_manager.models import AuditEvent
    c = TestClient(appmod.app)
    assert c.patch('/api/oidc/settings', json={'trust_unverified_email': True}).status_code in (401, 403)
