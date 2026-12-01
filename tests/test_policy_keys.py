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


# ---- the update policy itself must be validated: a bad save must not break the automation loop ----

@pytest.mark.parametrize('bad', [
    {'excluded_categories': 5},
    {'excluded_categories': 'Core'},
    {'excluded_stacks': {'a': 1}},
    {'safe_categories': [['Add-on']]},
    {'auto_execute_enabled': 'yes'},
    {'block_on_breaking_or_action_required': 0},
    {'core_haos_manual_only': None},
    {'surprise_key': True},
])
def test_put_rejects_a_malformed_update_policy_and_stores_nothing(ctx, bad):
    c, db, auth = ctx
    before = db.query(PolicySetting).filter_by(key='auto_update_policy').one().value_json
    r = c.put('/api/policies/auto_update_policy', json={'value': bad}, **auth)
    assert r.status_code == 422, f'{bad} was accepted with {r.status_code}'
    db.expire_all()
    assert db.query(PolicySetting).filter_by(key='auto_update_policy').one().value_json == before


def test_a_partial_valid_policy_is_still_accepted(ctx):
    c, db, auth = ctx
    before = json.loads(db.query(PolicySetting).filter_by(key='auto_update_policy').one().value_json)
    r = c.put('/api/policies/auto_update_policy', json={'value': {'auto_execute_enabled': False, 'excluded_stacks': ['router']}}, **auth)
    assert r.status_code == 200, r.text
    c.put('/api/policies/auto_update_policy', json={'value': before}, **auth)


@pytest.mark.parametrize('stored', [{'excluded_categories': 5}, {'excluded_stacks': {'a': 1}}, {'safe_categories': 7}, {'excluded_categories': 'Core'}])
def test_an_already_stored_bad_policy_cannot_crash_or_weaken_the_loop(stored):
    """Rows written before validation existed must degrade to the safe defaults for that field, never raise."""
    from fleet_manager.services.automation import DEFAULT_AUTO_POLICY, normalized_policy
    out = normalized_policy(stored)
    for key in stored:
        assert out[key] == DEFAULT_AUTO_POLICY[key], f'{key} became {out[key]!r}'
