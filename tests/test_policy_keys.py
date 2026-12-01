"""Regression: the generic /api/policies routes must not leak secrets or write keys other routes own."""
import json
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import PolicySetting, User

SECRETS = {'client_secret': 'OIDC-SECRET-111', 'ntfy_token': 'NTFY-TOKEN-222', 'smtp_password': 'SMTP-PASS-333',
           'pushover_app_token': 'PUSH-444', 'telegram_bot_token': 'TG-555'}


@pytest.fixture
def ctx():
    from fleet_manager.app import create_session, startup_init
    startup_init()
    db = SessionLocal()
    user = User(email='pol-admin@example.local', username='pol-admin', password_hash='x', role='admin')
    db.add(user); db.flush()
    for key, extra in (('oidc_settings', {'client_secret': SECRETS['client_secret'], 'enabled': False}),
                       ('notification_settings', {k: v for k, v in SECRETS.items() if k != 'client_secret'})):
        row = db.query(PolicySetting).filter_by(key=key).one_or_none() or PolicySetting(key=key)
        row.value_json = json.dumps(extra); db.add(row)
    sess = create_session(db, user); db.commit()
    from fleet_manager.app import app
    yield TestClient(app), db, {'cookies': {'hafm_session': sess.id}, 'headers': {'x-csrf-token': sess.csrf_token}}
    db.query(PolicySetting).filter(PolicySetting.key.like('zz_%')).delete(synchronize_session=False)
    db.query(User).filter_by(email='pol-admin@example.local').delete()
    db.commit(); db.close()


def test_get_policies_does_not_return_secrets(ctx):
    c, db, auth = ctx
    r = c.get('/api/policies', **auth)
    assert r.status_code == 200
    for name, secret in SECRETS.items():
        assert secret not in r.text, f'{name} returned in clear by GET /api/policies'


def test_get_policies_still_returns_the_update_policy(ctx):
    c, db, auth = ctx
    keys = {p['key'] for p in c.get('/api/policies', **auth).json()}
    assert 'auto_update_policy' in keys


@pytest.mark.parametrize('key', ['oidc_settings', 'notification_settings'])
def test_put_cannot_overwrite_keys_owned_by_dedicated_routes(ctx, key):
    c, db, auth = ctx
    r = c.put(f'/api/policies/{key}', json={'value': {'enabled': True, 'issuer_url': 'http://evil.example'}}, **auth)
    assert r.status_code in (403, 404, 422), r.status_code
    db.expire_all()
    assert 'evil.example' not in db.query(PolicySetting).filter_by(key=key).one().value_json


def test_put_cannot_create_arbitrary_keys(ctx):
    c, db, auth = ctx
    r = c.put('/api/policies/zz_invented', json={'value': {'x': 1}}, **auth)
    assert r.status_code in (403, 404, 422), r.status_code
    assert db.query(PolicySetting).filter_by(key='zz_invented').count() == 0


def test_put_still_updates_the_auto_update_policy(ctx):
    c, db, auth = ctx
    before = json.loads(db.query(PolicySetting).filter_by(key='auto_update_policy').one().value_json)
    r = c.put('/api/policies/auto_update_policy', json={'value': {**before, 'auto_execute_enabled': False}}, **auth)
    assert r.status_code == 200, r.text
    c.put('/api/policies/auto_update_policy', json={'value': before}, **auth)
