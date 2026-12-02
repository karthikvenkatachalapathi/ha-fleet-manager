"""Encrypt secret fields inside policy_settings JSON (notification credentials).

AES-256-GCM with the same master key as instance tokens. Each value is bound to its setting key and
field name via AAD, so a ciphertext copied into another field does not decrypt. Legacy plaintext rows
keep loading and are encrypted at startup. A value that fails to decrypt (tampering, wrong key) loads
as '' (fails closed: the feature reads as unconfigured) rather than raising or leaking."""
from __future__ import annotations

import base64
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.orm import Session

from ..models import PolicySetting
from ..settings import get_master_key

PREFIX = 'enc:v1:'
SECRET_FIELDS: dict[str, frozenset[str]] = {
    'notification_settings': frozenset({'ntfy_token', 'pushover_user_key', 'pushover_app_token',
                                         'smtp_password', 'telegram_bot_token'}),
}


def _aad(key: str, field: str) -> bytes:
    return f'setting:{key}:{field}'.encode()


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_value(key: str, field: str, plaintext: str) -> str:
    if not plaintext or is_encrypted(plaintext):
        return plaintext
    nonce = os.urandom(12)
    sealed = AESGCM(get_master_key()).encrypt(nonce, plaintext.encode(), _aad(key, field))
    return PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode()


def decrypt_value(key: str, field: str, stored: str) -> str:
    if not is_encrypted(stored):
        return stored  # legacy plaintext
    try:
        raw = base64.urlsafe_b64decode(stored[len(PREFIX):].encode())
        return AESGCM(get_master_key()).decrypt(raw[:12], raw[12:], _aad(key, field)).decode()
    except (InvalidTag, ValueError):
        return ''


def encrypt_secret_fields(key: str, value: dict) -> dict:
    fields = SECRET_FIELDS.get(key)
    if not fields:
        return value
    return {k: (encrypt_value(key, k, v) if k in fields and isinstance(v, str) else v) for k, v in value.items()}


# Read-only legacy: an earlier build encrypted oidc_settings.client_secret. This build does not encrypt it
# (OIDC encryption is a separate decision) but must still read what is already stored, otherwise the
# ciphertext is sent to the identity provider as the client secret and the token exchange fails with HTTP 400.
DECRYPT_ONLY_FIELDS: dict[str, frozenset[str]] = {'oidc_settings': frozenset({'client_secret'})}


def decrypt_secret_fields(key: str, value: dict) -> dict:
    fields = SECRET_FIELDS.get(key, frozenset()) | DECRYPT_ONLY_FIELDS.get(key, frozenset())
    if not fields:
        return value
    return {k: (decrypt_value(key, k, v) if k in fields and isinstance(v, str) else v) for k, v in value.items()}


def encrypt_existing_secret_settings(db: Session) -> int:
    """Encrypt legacy plaintext secrets in place. Idempotent; returns the number of rows changed."""
    changed = 0
    for key in SECRET_FIELDS:
        row = db.query(PolicySetting).filter_by(key=key).one_or_none()
        if not row:
            continue
        try:
            value = json.loads(row.value_json or '{}')
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        new = encrypt_secret_fields(key, value)
        if new != value:
            row.value_json = json.dumps(new)
            changed += 1
    return changed
