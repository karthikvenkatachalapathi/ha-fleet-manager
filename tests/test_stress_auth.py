"""Stress tests for the login throttle and the SSO callback under concurrent load."""
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from sqlalchemy import text

from fleet_manager import app as appmod
from fleet_manager.db import SessionLocal
from test_stress_new_code import PW, _admin, _cleanup_users


def _login(email, password, host='10.9.9.9'):
    c = TestClient(appmod.app, client=(host, 5555))
    return c.post('/api/auth/login', json={'email': email, 'password': password}).status_code


def _fresh(prefix):
    appmod.startup_init(); _cleanup_users(prefix); appmod.LOGIN_FAILURES.clear()
    _admin(prefix.replace('stress-', ''))
    return f'{prefix}@example.local'


def test_a_burst_of_parallel_wrong_guesses_cannot_exceed_the_failure_limit():
    email = _fresh('stress-thr1')
    try:
        with ThreadPoolExecutor(40) as ex:
            codes = list(ex.map(lambda _: _login(email, 'wrong-password'), range(40)))
        verified = codes.count(401)
        assert verified <= appmod.LOGIN_MAX_FAILURES, (verified, codes.count(429), codes)
        assert _login(email, PW) == 429          # the right password is refused while locked out
    finally:
        _cleanup_users('stress-thr1'); appmod.LOGIN_FAILURES.clear()


def test_a_flood_of_made_up_identities_never_unlocks_a_locked_out_one_and_keeps_memory_bounded(monkeypatch):
    email = _fresh('stress-thr2')
    monkeypatch.setattr(appmod, 'LOGIN_MAX_KEYS', 60)
    try:
        for _ in range(appmod.LOGIN_MAX_FAILURES):
            _login(email, 'wrong-password')
        assert _login(email, PW) == 429
        with ThreadPoolExecutor(16) as ex:
            list(ex.map(lambda i: _login(f'nobody{i}@example.local', 'x', host=f'10.8.{i % 250}.1'), range(400)))
        assert len(appmod.LOGIN_FAILURES) <= 60 + 16, len(appmod.LOGIN_FAILURES)
        assert _login(email, PW) == 429, 'flood evicted the locked-out identity'
    finally:
        _cleanup_users('stress-thr2'); appmod.LOGIN_FAILURES.clear()


def test_parallel_correct_logins_all_succeed_and_get_separate_sessions():
    email = _fresh('stress-thr3')
    try:
        with ThreadPoolExecutor(12) as ex:
            res = list(ex.map(lambda _: TestClient(appmod.app, client=('10.7.7.7', 1)).post('/api/auth/login', json={'email': email, 'password': PW}), range(12)))
        assert [r.status_code for r in res] == [200] * 12, [r.status_code for r in res]
        assert len({r.cookies.get('hafm_session') for r in res}) == 12
    finally:
        _cleanup_users('stress-thr3'); appmod.LOGIN_FAILURES.clear()


def test_an_sso_callback_flood_with_bad_or_missing_state_is_always_rejected_cleanly():
    appmod.startup_init()

    def hit(i):
        c = TestClient(appmod.app, client=('10.6.6.6', 1), raise_server_exceptions=False)
        kind = i % 4
        if kind == 0: return c.get('/api/auth/oidc/callback').status_code
        if kind == 1: return c.get('/api/auth/oidc/callback?code=x&state=y').status_code
        if kind == 2: return c.get('/api/auth/oidc/callback', params={'code': 'x' * 5000, 'state': 'y' * 5000}, cookies={'hafm_oidc_state': 'z'}).status_code
        return c.get('/api/auth/oidc/callback?code=x&state=%00%ff', cookies={'hafm_oidc_state': 'q'}).status_code
    with ThreadPoolExecutor(24) as ex:
        codes = list(ex.map(hit, range(300)))
    assert set(codes) <= {400, 404, 422}, sorted(set(codes))
    with SessionLocal() as db:
        assert db.execute(text("select count(*) from sessions where user_id is null")).scalar() == 0
