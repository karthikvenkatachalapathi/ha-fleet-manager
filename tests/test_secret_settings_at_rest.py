"""Regression: notification credentials must be encrypted in policy_settings,
still work through every loader, migrate from legacy plaintext, and bind to their key/field."""
import json

import pytest

from fleet_manager.db import SessionLocal
from fleet_manager.models import PolicySetting

PLAIN = {'notification_settings': {'ntfy_token': 'NTFY-TOKEN-222', 'smtp_password': 'SMTP-PASS-333',
                                    'pushover_app_token': 'PUSH-444', 'pushover_user_key': 'PUSHUSER-666',
                                    'telegram_bot_token': 'TG-555'}}


@pytest.fixture
def db():
    from fleet_manager.app import startup_init
    startup_init()
    d = SessionLocal()
    saved = {k: (r.value_json) for k in PLAIN for r in [d.query(PolicySetting).filter_by(key=k).one()]}
    yield d
    for k, v in saved.items():
        d.query(PolicySetting).filter_by(key=k).one().value_json = v
    d.commit(); d.close()


def _raw(db, key):
    db.expire_all()
    return db.query(PolicySetting).filter_by(key=key).one().value_json


def _all_plain_values(key):
    return list(PLAIN[key].values())


@pytest.mark.parametrize('key', list(PLAIN))
def test_save_encrypts_secret_fields_in_the_database(db, key):
    from fleet_manager.app import load_json_setting, save_json_setting
    value = {**load_json_setting(db, key, {}), **PLAIN[key]}
    save_json_setting(db, key, value, 'x'); db.commit()
    raw = _raw(db, key)
    for secret in _all_plain_values(key):
        assert secret not in raw, f'{secret} stored in clear'
    assert json.loads(raw)[next(iter(PLAIN[key]))].startswith('enc:v1:')


@pytest.mark.parametrize('key', list(PLAIN))
def test_both_loaders_return_the_plaintext(db, key):
    from fleet_manager.app import load_json_setting, save_json_setting
    from fleet_manager.services import automation
    save_json_setting(db, key, {**load_json_setting(db, key, {}), **PLAIN[key]}, 'x'); db.commit()
    assert all(load_json_setting(db, key, {}).get(f) == v for f, v in PLAIN[key].items())
    if key == 'notification_settings':
        cfg = automation.load_notification_settings(db)
        assert all(cfg.get(f) == v for f, v in PLAIN[key].items())


def test_legacy_plaintext_rows_still_load_and_are_migrated_at_startup(db):
    from fleet_manager.app import load_json_setting
    from fleet_manager.services.secret_settings import encrypt_existing_secret_settings
    for key, secrets in PLAIN.items():
        row = db.query(PolicySetting).filter_by(key=key).one()
        row.value_json = json.dumps({**json.loads(row.value_json), **secrets})
    db.commit()
    assert load_json_setting(db, 'notification_settings', {})['smtp_password'] == 'SMTP-PASS-333'
    assert encrypt_existing_secret_settings(db) >= 1; db.commit()
    for key in PLAIN:
        for s in _all_plain_values(key):
            assert s not in _raw(db, key)
        assert all(load_json_setting(db, key, {}).get(f) == v for f, v in PLAIN[key].items())
    assert encrypt_existing_secret_settings(db) == 0, 'migration must be idempotent'


def test_empty_secrets_stay_empty_and_unencrypted(db):
    from fleet_manager.app import load_json_setting, save_json_setting
    save_json_setting(db, 'notification_settings', {**load_json_setting(db, 'notification_settings', {}), 'smtp_password': ''}, 'x'); db.commit()
    assert json.loads(_raw(db, 'notification_settings'))['smtp_password'] == ''


def test_ciphertext_is_bound_to_its_key_and_field(db):
    """Swapping one encrypted value into another field must not decrypt (AAD binding)."""
    from fleet_manager.app import load_json_setting, save_json_setting
    save_json_setting(db, 'notification_settings', {**load_json_setting(db, 'notification_settings', {}), **PLAIN['notification_settings']}, 'x'); db.commit()
    v = json.loads(_raw(db, 'notification_settings'))
    v['smtp_password'] = v['ntfy_token']
    row = db.query(PolicySetting).filter_by(key='notification_settings').one(); row.value_json = json.dumps(v); db.commit()
    assert load_json_setting(db, 'notification_settings', {})['smtp_password'] == ''


def test_tampered_ciphertext_fails_closed_to_empty(db):
    from fleet_manager.app import load_json_setting, save_json_setting
    save_json_setting(db, 'notification_settings', {**load_json_setting(db, 'notification_settings', {}), 'smtp_password': 'SMTP-PASS-333'}, 'x'); db.commit()
    v = json.loads(_raw(db, 'notification_settings')); v['smtp_password'] = v['smtp_password'][:-4] + 'AAAA'
    db.query(PolicySetting).filter_by(key='notification_settings').one().value_json = json.dumps(v); db.commit()
    assert load_json_setting(db, 'notification_settings', {})['smtp_password'] == ''


def test_non_secret_keys_are_untouched(db):
    from fleet_manager.app import load_json_setting, save_json_setting
    save_json_setting(db, 'auto_update_policy', load_json_setting(db, 'auto_update_policy', {}), 'x'); db.commit()
    assert 'enc:v1:' not in _raw(db, 'auto_update_policy')


def test_oidc_client_secret_stored_encrypted_by_an_earlier_build_is_decrypted_for_the_token_exchange():
    """Regression: a database whose oidc_settings.client_secret was already encrypted must still load the
    plaintext, otherwise the ciphertext is sent to the identity provider and the token exchange gets HTTP 400."""
    from fleet_manager.app import startup_init, load_json_setting, save_json_setting
    from fleet_manager.services.secret_settings import encrypt_value, is_encrypted
    startup_init()
    d = SessionLocal()
    row = d.query(PolicySetting).filter_by(key='oidc_settings').one_or_none()
    saved = row.value_json if row else None
    try:
        stored = {'enabled': True, 'issuer_url': 'https://idp.example/', 'client_id': 'cid',
                  'client_secret': encrypt_value('oidc_settings', 'client_secret', 'REAL-SECRET-777')}
        assert is_encrypted(stored['client_secret'])
        if row is None:
            from fleet_manager.models import PolicySetting as P
            row = P(key='oidc_settings', value_json='{}'); d.add(row)
        row.value_json = json.dumps(stored); d.commit()
        loaded = load_json_setting(d, 'oidc_settings', {})
        assert loaded['client_secret'] == 'REAL-SECRET-777'
        save_json_setting(d, 'oidc_settings', {**loaded, 'client_secret': 'NEW-SECRET-888'}, "oidc"); d.commit()
        assert load_json_setting(d, 'oidc_settings', {})['client_secret'] == 'NEW-SECRET-888'
    finally:
        r = d.query(PolicySetting).filter_by(key='oidc_settings').one_or_none()
        if r is not None and saved is not None:
            r.value_json = saved; d.commit()
        d.close()
