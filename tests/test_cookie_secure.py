"""Regression: the session cookie must be Secure whenever the client reached us over HTTPS, including
through a TLS-terminating proxy (X-Forwarded-Proto) where the backend itself sees plain http."""
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import SessionLocal
from fleet_manager.models import Session as AppSession, User
from fleet_manager.services.auth import ph

PW = 'cookie-test-password-1'


@pytest.fixture
def client():
    from fleet_manager.app import app, startup_init
    startup_init()
    db = SessionLocal()
    u = User(email='ck@example.local', username='ck', password_hash=ph.hash(PW), role='admin')
    db.add(u); db.commit()
    yield TestClient(app)
    db.query(AppSession).filter_by(user_id=u.id).delete(); db.query(User).filter_by(id=u.id).delete()
    db.commit(); db.close()


def _login(c, headers=None):
    return c.post('/api/auth/login', json={'email': 'ck@example.local', 'password': PW}, headers=headers or {})


def _flags(resp):
    return resp.headers.get('set-cookie', '').lower()


def test_plain_http_login_cookie_is_not_secure(client):
    r = _login(client)
    assert r.status_code == 200
    assert 'secure' not in _flags(r).replace('samesite', '')


@pytest.mark.parametrize('proto', ['https', 'HTTPS', 'https, http'])
def test_proxy_terminated_https_login_cookie_is_secure(client, proto):
    r = _login(client, {'x-forwarded-proto': proto})
    assert r.status_code == 200
    assert '; secure' in _flags(r), _flags(r)
    assert 'httponly' in _flags(r) and 'samesite=lax' in _flags(r)


def test_forwarded_http_is_not_secure(client):
    r = _login(client, {'x-forwarded-proto': 'http'})
    assert '; secure' not in _flags(r)


def test_helper_is_used_for_oidc_cookies_too():
    import inspect
    import fleet_manager.app as appmod
    src = inspect.getsource(appmod)
    assert "secure=request.url.scheme == 'https'" not in src
    assert 'secure=False' not in src
