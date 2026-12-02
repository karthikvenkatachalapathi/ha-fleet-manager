"""Every response carries the browser-hardening headers. The UI is never embedded (Karthik, 2026-12-02), so framing is denied.
No script-src on purpose: the UI uses inline handlers, and a script policy would break it."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from fleet_manager import app as appmod
    appmod.startup_init()
    return TestClient(appmod.app)


@pytest.mark.parametrize('path', ['/', '/health/ready', '/api/instances', '/assets/sw.js'])
def test_hardening_headers_on_every_kind_of_response(client, path):
    r = client.get(path)
    h = {k.lower(): v for k, v in r.headers.items()}
    assert h.get('x-content-type-options') == 'nosniff', (path, r.status_code)
    assert h.get('x-frame-options') == 'DENY', path
    assert h.get('referrer-policy') == 'same-origin', path
    csp = h.get('content-security-policy', '')
    for part in ("frame-ancestors 'none'", "base-uri 'self'", "form-action 'self'", "object-src 'none'"):
        assert part in csp, (path, csp)
    assert 'script-src' not in csp, 'a script policy would block the inline handlers the UI relies on'


def test_api_responses_are_never_cached(client):
    assert 'no-store' in client.get('/api/instances').headers.get('cache-control', '')
    assert 'no-store' in client.get('/api/no-such-route').headers.get('cache-control', '')


def test_static_assets_keep_their_own_cache_policy(client):
    cc = client.get('/assets/sw.js').headers.get('cache-control', '')
    assert 'no-store' not in cc or 'no-cache' in cc


def test_error_responses_also_carry_the_headers(client):
    r = client.get('/api/no-such-route')
    assert r.status_code == 404
    assert r.headers.get('x-content-type-options') == 'nosniff'
