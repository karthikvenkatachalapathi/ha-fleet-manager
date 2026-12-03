from __future__ import annotations

import json
import re
import secrets
import smtplib
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
import os
from urllib.parse import urlparse

import httpx
from sqlalchemy import event, update as sql_update
from sqlalchemy.orm import Session

from ..models import (
    Approval,
    AuditEvent,
    BackupRecord,
    Instance,
    JobRun,
    Notification,
    NotificationOutbox,
    Operation,
    PolicySetting,
    UpdateRecord,
    now,
)
from ..settings import APP_TIMEZONE
from .audit import audit
from .credentials import CredentialService
from .ha_adapter import HomeAssistantAdapter, persist_instance_health, sync_updates, _wall_clock
from .release_parser import parse_breaking_sections, BREAKING_PATTERN
from .secret_settings import decrypt_secret_fields
from .reliability import create_operation, safe_append_diagnostic, safe_exception_message, OperationBlocked

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

VAULT_NOTE = Path(os.environ.get('FLEET_MANAGER_VAULT_NOTE', 'docs/home-assistant-update-automation.md'))
AUTO_EXCLUDED_CATEGORIES = {'Core', 'OS', 'Supervisor', 'Firmware'}
AUTO_EXCLUDED_ENTITY_IDS = {'update.home_assistant_core_update', 'update.home_assistant_operating_system_update'}
SAFE_AUTO_CATEGORIES = {'Add-on', 'HACS', 'Update Entity'}
DEFAULT_AUTO_POLICY = {
    'auto_execute_enabled': True,
    'excluded_categories': sorted(AUTO_EXCLUDED_CATEGORIES),
    'excluded_stacks': ['router', 'zigbee', 'z-wave', 'matter', 'thread'],
    'safe_categories': sorted(SAFE_AUTO_CATEGORIES),
    'requires_public_release_notes': True,
    'block_on_breaking_or_action_required': True,
    'core_haos_manual_only': True,
}
MAX_RELEASE_BYTES = 250_000
BREAKING_RE = re.compile(rf'({BREAKING_PATTERN})', re.I)
UPDATE_FEATURE_BACKUP = 8
DEFAULT_NOTIFICATION_SETTINGS = {
    'ntfy_enabled': False,
    'ntfy_url': '',
    'ntfy_topic': '',
    'ntfy_token': '',
    'pushover_enabled': False,
    'pushover_user_key': '',
    'pushover_app_token': '',
    'email_enabled': False,
    'email_to': '',
    'email_from': '',
    'smtp_host': '',
    'smtp_port': 587,
    'smtp_username': '',
    'smtp_password': '',
    'telegram_enabled': False,
    'telegram_bot_token': '',
    'telegram_chat_id': '',
}



def normalized_policy(policy: dict | None = None) -> dict:
    merged = {**DEFAULT_AUTO_POLICY, **(policy or {})}
    # A stored row can predate validation. A wrongly-typed field falls back to the SAFE DEFAULT for that field
    # (never to an empty list, which would silently drop exclusions) instead of raising or splitting a string.
    for key in ('excluded_categories', 'excluded_stacks', 'safe_categories'):
        value = merged.get(key)
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            merged[key] = list(DEFAULT_AUTO_POLICY[key])
        else:
            merged[key] = [x.strip() for x in value if x.strip()]
    for key in ('auto_execute_enabled', 'requires_public_release_notes', 'block_on_breaking_or_action_required', 'core_haos_manual_only'):
        if not isinstance(merged.get(key), bool):
            merged[key] = DEFAULT_AUTO_POLICY[key]
    return merged


def load_auto_policy(db: Session) -> dict:
    row = db.query(PolicySetting).filter_by(key='auto_update_policy').one_or_none()
    if not row:
        return normalized_policy()
    try:
        return normalized_policy(json.loads(row.value_json or '{}'))
    except json.JSONDecodeError:
        return normalized_policy()


def _load_json_setting(db: Session, key: str, default: dict) -> dict:
    row = db.query(PolicySetting).filter_by(key=key).one_or_none()
    if not row:
        return dict(default)
    try:
        value = json.loads(row.value_json or '{}')
    except json.JSONDecodeError:
        return dict(default)
    if not isinstance(value, dict):
        return dict(default)
    return {**default, **decrypt_secret_fields(key, value)}


def load_notification_settings(db: Session) -> dict:
    return _load_json_setting(db, 'notification_settings', DEFAULT_NOTIFICATION_SETTINGS)


NOTIFY_SEND_TOTAL_SECONDS = 20   # whole send; httpx/smtplib timeouts are per read, so a trickling endpoint evades them


def _send_ntfy(cfg: dict, title: str, body: str) -> None:
    url = (cfg.get('ntfy_url') or 'https://ntfy.sh').rstrip('/')
    topic = (cfg.get('ntfy_topic') or '').strip('/')
    if not topic:
        raise ValueError('ntfy topic is required')
    headers = {'Title': title}
    if cfg.get('ntfy_token'):
        headers['Authorization'] = f"Bearer {cfg['ntfy_token']}"
    with httpx.Client(timeout=15, trust_env=False) as client, _wall_clock(client, NOTIFY_SEND_TOTAL_SECONDS):
        client.post(f'{url}/{topic}', content=body.encode(), headers=headers).raise_for_status()


def _send_pushover(cfg: dict, title: str, body: str) -> None:
    if not cfg.get('pushover_user_key') or not cfg.get('pushover_app_token'):
        raise ValueError('Pushover user key and application token are required')
    with httpx.Client(timeout=15, trust_env=False) as client, _wall_clock(client, NOTIFY_SEND_TOTAL_SECONDS):
        client.post(
            'https://api.pushover.net/1/messages.json',
            data={'token': cfg['pushover_app_token'], 'user': cfg['pushover_user_key'], 'title': title, 'message': body},
        ).raise_for_status()


def _send_telegram(cfg: dict, title: str, body: str) -> None:
    if not cfg.get('telegram_bot_token') or not cfg.get('telegram_chat_id'):
        raise ValueError('Telegram bot token and chat ID are required')
    url = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage"
    with httpx.Client(timeout=15, trust_env=False) as client, _wall_clock(client, NOTIFY_SEND_TOTAL_SECONDS):
        client.post(url, json={'chat_id': cfg['telegram_chat_id'], 'text': f'{title}\n\n{body}'}).raise_for_status()


def _send_email(cfg: dict, title: str, body: str) -> None:
    for key in ['email_to', 'email_from', 'smtp_host']:
        if not cfg.get(key):
            raise ValueError(f'{key} is required')
    msg = EmailMessage()
    msg['Subject'] = title
    msg['From'] = cfg['email_from']
    msg['To'] = cfg['email_to']
    msg.set_content(body)
    with smtplib.SMTP(cfg['smtp_host'], int(cfg.get('smtp_port') or 587), timeout=15) as smtp:
        def _cut():
            try:
                if smtp.sock is not None:
                    smtp.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
        watchdog = threading.Timer(NOTIFY_SEND_TOTAL_SECONDS, _cut); watchdog.daemon = True; watchdog.start()
        try:
            _send_email_session(smtp, cfg, msg)
        finally:
            watchdog.cancel()


def _send_email_session(smtp, cfg: dict, msg) -> None:
    smtp.starttls()
    if cfg.get('smtp_username') or cfg.get('smtp_password'):
        smtp.login(cfg.get('smtp_username') or '', cfg.get('smtp_password') or '')
    smtp.send_message(msg)


OUTBOX_MAX_ATTEMPTS = 6          # failed deliveries per alert before it is parked as 'failed'
OUTBOX_CLAIM_TIMEOUT_S = 600     # a 'sending' row older than this was abandoned by a crashed process
OUTBOX_SENT_RETENTION_DAYS = 7
OUTBOX_FAILED_RETENTION_DAYS = 30


def dispatch_notification(db: Session, notification: Notification) -> None:
    """Record an outbound alert in the outbox, in the caller's transaction.

    The row commits or rolls back together with the action, so a rolled-back action sends nothing and a
    crash after commit cannot lose the alert (drain_outbox picks it up). An immediate send is attempted right
    after the commit; its failure never reaches the caller. Delivery is at-least-once.
    """
    if notification.id is None:
        db.flush()
    rows = db.info.setdefault('outbox_rows', {})
    row = rows.get(notification.id)
    if row is None:
        row = NotificationOutbox(notification_id=notification.id, instance_id=notification.instance_id,
                                 title=notification.title, body=notification.body)
        db.add(row)
        rows[notification.id] = row
    else:  # same notification re-dispatched inside one transaction: send its latest text once
        row.title, row.body = notification.title, notification.body
    db.flush()
    if not db.info.get('notification_hooks_installed'):
        db.info['notification_hooks_installed'] = True
        event.listen(db, 'after_commit', _flush_pending_notifications)
        event.listen(db, 'after_rollback', _discard_pending_notifications)


def _discard_pending_notifications(session) -> None:
    session.info.pop('outbox_rows', None)


def _flush_pending_notifications(session) -> None:
    rows = session.info.pop('outbox_rows', None)
    if not rows:
        return
    ids = [r.id for r in rows.values() if r.id is not None]
    try:
        drain_outbox(only_ids=ids)
    except Exception:
        pass  # the primary already committed; the scheduled drain retries


def _backoff_seconds(attempts: int) -> int:
    return min(3600, 60 * (2 ** max(0, attempts - 1)))


def drain_outbox(*, only_ids: list[int] | None = None, limit: int = 25) -> int:
    """Send due outbox rows. Safe to call from several processes: each row is claimed with a compare-and-set,
    and channels already delivered are never re-sent. Returns the number of rows fully delivered."""
    from datetime import timedelta
    from ..db import SessionLocal
    done = 0
    with SessionLocal() as db:
        t = now()
        q = db.query(NotificationOutbox.id)
        if only_ids is not None:
            q = q.filter(NotificationOutbox.id.in_(only_ids), NotificationOutbox.status == 'pending')
        else:
            q = q.filter(
                ((NotificationOutbox.status == 'pending') & (NotificationOutbox.next_attempt_at <= t)) |
                ((NotificationOutbox.status == 'sending') & (NotificationOutbox.claimed_at <= t - timedelta(seconds=OUTBOX_CLAIM_TIMEOUT_S))))
        ids = [r[0] for r in q.order_by(NotificationOutbox.id).limit(limit).all()]
    for oid in ids:
        with SessionLocal() as db:
            row = db.get(NotificationOutbox, oid)
            if not row or row.status not in ('pending', 'sending'):
                continue
            prior = row.status
            claimed = db.execute(sql_update(NotificationOutbox).where(
                NotificationOutbox.id == oid, NotificationOutbox.status == prior,
                NotificationOutbox.claimed_at.is_(None) if row.claimed_at is None else NotificationOutbox.claimed_at == row.claimed_at)
                .values(status='sending', claimed_at=now()).execution_options(synchronize_session=False)).rowcount
            db.commit()
            if not claimed:
                continue
            db.expire_all()
            row = db.get(NotificationOutbox, oid)
            delivered = set(json.loads(row.delivered_json or '[]'))
            item = _PendingNotification({'id': row.notification_id, 'title': row.title, 'body': row.body,
                                         'instance_id': row.instance_id})
            def progress(channel: str, _row=row, _db=db, _delivered=delivered):
                _delivered.add(channel)
                _row.delivered_json = json.dumps(sorted(_delivered))
                _db.commit()   # a crash after this point never re-sends this channel
            try:
                results = _deliver(db, item, skip=delivered, progress=progress)
            except Exception as exc:
                results = {'_': f'failed:{type(exc).__name__}'}
            failed = {c: r for c, r in results.items() if r.startswith('failed')}
            row = db.get(NotificationOutbox, oid)
            if not failed:
                row.status, row.sent_at, row.claimed_at, row.last_error = 'sent', now(), None, None
                done += 1
            else:
                row.attempts = (row.attempts or 0) + 1
                row.last_error = ', '.join(f'{c}:{r}' for c, r in failed.items())[:300]
                row.claimed_at = None
                if row.attempts >= OUTBOX_MAX_ATTEMPTS:
                    row.status = 'failed'
                else:
                    row.status = 'pending'
                    row.next_attempt_at = now() + timedelta(seconds=_backoff_seconds(row.attempts))
            db.commit()
    with SessionLocal() as db:   # retention
        t = now()
        db.query(NotificationOutbox).filter(NotificationOutbox.status == 'sent',
            NotificationOutbox.sent_at < t - timedelta(days=OUTBOX_SENT_RETENTION_DAYS)).delete(synchronize_session=False)
        db.query(NotificationOutbox).filter(NotificationOutbox.status == 'failed',
            NotificationOutbox.created_at < t - timedelta(days=OUTBOX_FAILED_RETENTION_DAYS)).delete(synchronize_session=False)
        db.commit()
    return done


class _PendingNotification:
    def __init__(self, item):
        self.id, self.title, self.body, self.instance_id = item['id'], item['title'], item['body'], item['instance_id']


def _audit_quietly(db, **kwargs) -> None:
    """Audit a delivery outcome; a failing audit write must never abort delivery to other channels."""
    try:
        audit(db, **kwargs)
    except Exception:
        db.rollback()


def _deliver(db: Session, notification, skip=(), progress=None) -> dict[str, str]:
    """Send a notification through every enabled outbound channel (immediate).

    Dispatch failures are audited but never prevent the dashboard notification
    from being created. Secrets are intentionally excluded from audit metadata.
    """
    cfg = load_notification_settings(db)
    senders = {
        'ntfy': ('ntfy_enabled', _send_ntfy),
        'pushover': ('pushover_enabled', _send_pushover),
        'email': ('email_enabled', _send_email),
        'telegram': ('telegram_enabled', _send_telegram),
    }
    results: dict[str, str] = {}
    for channel, (enabled_key, sender) in senders.items():
        if not cfg.get(enabled_key) or channel in skip:
            continue
        try:
            sender(cfg, notification.title, notification.body)
        except Exception as exc:
            results[channel] = f'failed:{type(exc).__name__}'
            _audit_quietly(
                db,
                action='notification_dispatch_failed',
                resource_type='notification',
                resource_id=notification.id,
                instance_id=notification.instance_id,
                result='failed',
                metadata={'channel': channel, 'error': type(exc).__name__, 'message': safe_exception_message(exc)},
            )
        else:
            results[channel] = 'sent'
            if progress:
                progress(channel)
            _audit_quietly(
                db,
                action='notification_dispatch_sent',
                resource_type='notification',
                resource_id=notification.id,
                instance_id=notification.instance_id,
                result='success',
                metadata={'channel': channel},
            )
    return results


def update_matches_stack(update: UpdateRecord, stacks: list[str]) -> str | None:
    haystack = f'{update.component} {update.category} {update.entity_id}'.lower()
    for stack in stacks:
        token = stack.lower().strip()
        if token and token in haystack:
            return stack
    return None


def ct_now() -> str:
    if ZoneInfo:
        return datetime.now(ZoneInfo(APP_TIMEZONE)).isoformat(timespec='seconds')
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def append_vault_update_log(title: str, lines: list[str]) -> None:
    VAULT_NOTE.parent.mkdir(parents=True, exist_ok=True)
    if not VAULT_NOTE.exists():
        VAULT_NOTE.write_text('# Home Assistant Update Automation\n\n', encoding='utf-8')
    entry = '\n'.join(['', '---', '', f'## {title}', '', *lines, ''])
    with VAULT_NOTE.open('a', encoding='utf-8') as f:
        f.write(entry)


RELEASE_MAX_REDIRECTS = 4
RELEASE_FETCH_TOTAL_SECONDS = 20   # whole fetch, all hops; httpx timeouts are per read and a trickle evades them
RELEASE_ALLOWED_PORTS = {80, 443}


def _public_release_url(url: str | None) -> bool:
    """True only for http(s) URLs whose host resolves exclusively to globally routable addresses.
    The URL comes from HA state attributes, so a compromised or misconfigured home must not be able to
    aim this fetch (and the stored/returned body) at loopback, LAN, link-local or metadata services."""
    import ipaddress
    import socket
    if not url:
        return False
    try:
        p = urlparse(url)
        host = (p.hostname or '').lower()
        if p.scheme not in {'http', 'https'} or not host or p.username or p.password:
            return False
        if p.port not in (None, *RELEASE_ALLOWED_PORTS):
            return False
        if host == 'localhost' or host.endswith(('.local', '.localhost', '.internal', '.lan')):
            return False
        try:
            addrs = [ipaddress.ip_address(host)]
        except ValueError:
            addrs = [ipaddress.ip_address(info[4][0].split('%')[0])
                     for info in socket.getaddrinfo(host, p.port or (443 if p.scheme == 'https' else 80), proto=socket.IPPROTO_TCP)]
        return bool(addrs) and all(a.is_global for a in addrs)
    except (ValueError, OSError):
        return False


def fetch_release_notes(url: str | None) -> tuple[str | None, str | None]:
    """Fetch release notes with every hop validated: redirects are followed manually (so each Location is
    re-checked), the hop count is bounded, and the body is streamed and cut at MAX_RELEASE_BYTES.
    Known limit: DNS is resolved again by the HTTP client at connect time, so a rebinding DNS server can
    still answer differently; closing that needs connecting to the validated IP."""
    from urllib.parse import urljoin
    if not _public_release_url(url):
        return None, 'missing_or_non_public_release_url'
    try:
        current = url
        with httpx.Client(follow_redirects=False, timeout=20, trust_env=False, headers={'User-Agent': 'HomeAssistantFleetManager/automation'}) as client, \
                _wall_clock(client, RELEASE_FETCH_TOTAL_SECONDS):
            for _hop in range(RELEASE_MAX_REDIRECTS + 1):
                assert current is not None
                with client.stream('GET', current) as r:
                    if r.is_redirect and r.headers.get('location'):
                        current = urljoin(current, r.headers['location'])
                        if not _public_release_url(current):
                            return None, 'missing_or_non_public_release_url'
                        continue
                    r.raise_for_status()
                    raw = bytearray()
                    for chunk in r.iter_bytes():
                        raw += chunk
                        if len(raw) >= MAX_RELEASE_BYTES:
                            break
                    text = bytes(raw[:MAX_RELEASE_BYTES]).decode(r.encoding or 'utf-8', errors='replace')
                text = re.sub(r'<(script|style|iframe|object|embed)[\s\S]*?</\1>', '', text, flags=re.I)
                text = re.sub(r'<[^>]+>', ' ', text)
                text = re.sub(r'\s+', ' ', text).strip()
                return text[:50000], None
            return None, 'release_fetch_failed:TooManyRedirects'
    except Exception as exc:
        return None, f'release_fetch_failed:{type(exc).__name__}'


def review_update_for_auto(update: UpdateRecord, policy: dict | None = None) -> tuple[bool, list[str], str | None]:
    policy = normalized_policy(policy)
    reasons: list[str] = []
    if not policy.get('auto_execute_enabled', True):
        reasons.append('automatic_updates_disabled_by_policy')
    if update.installation_state != 'available':
        reasons.append('not_available')
    if update.entity_id in AUTO_EXCLUDED_ENTITY_IDS and policy.get('core_haos_manual_only', True):
        reasons.append('core_or_haos_excluded')
    if update.category in set(policy.get('excluded_categories') or []):
        reasons.append(f'category_excluded:{update.category}')
    stack = update_matches_stack(update, policy.get('excluded_stacks') or [])
    if stack:
        reasons.append(f'infrastructure_stack_manual:{stack}')
    if update.category not in set(policy.get('safe_categories') or []):
        reasons.append(f'category_not_auto_safe:{update.category}')
    if update.approval_state == 'required' or update.critical_state or update.risk_level in {'high', 'critical'}:
        reasons.append('approval_or_high_risk_required')
    if not update.available_version:
        reasons.append('missing_target_version')

    notes, fetch_error = fetch_release_notes(update.release_url)
    if fetch_error and policy.get('requires_public_release_notes', True):
        reasons.append(fetch_error)
    if notes:
        breaking, excerpt = parse_breaking_sections(notes)
        update.release_notes = notes
        update.breaking_state = breaking
        update.breaking_excerpt = excerpt
        if policy.get('block_on_breaking_or_action_required', True) and (breaking or BREAKING_RE.search(notes[:20000])):
            reasons.append('breaking_or_action_required_detected')
    elif policy.get('requires_public_release_notes', True):
        reasons.append('no_release_notes_verified')

    return not reasons, reasons, notes


def create_notification(db: Session, *, severity: str, title: str, body: str, instance_id: int | None = None, update_id: int | None = None) -> Notification:
    n = Notification(severity=severity, title=title, body=body, instance_id=instance_id, update_record_id=update_id)
    db.add(n)
    db.flush()
    dispatch_notification(db, n)
    return n


def create_or_update_consolidated_notification(db: Session, *, severity: str, title: str, body: str) -> bool:
    """Maintain one open fleet-wide alert and dispatch only when its body changes."""
    existing = db.query(Notification).filter_by(title=title, status='open', instance_id=None, update_record_id=None).one_or_none()
    if existing:
        if existing.severity == severity and existing.body == body:
            return False
        existing.severity = severity
        existing.body = body
        dispatch_notification(db, existing)
        return True
    create_notification(db, severity=severity, title=title, body=body, instance_id=None, update_id=None)
    return True


def resolve_consolidated_notification(db: Session, *, title: str) -> bool:
    """Close the dashboard alert silently when the fresh scan has nothing actionable."""
    existing = db.query(Notification).filter_by(title=title, status='open', instance_id=None, update_record_id=None).one_or_none()
    if not existing:
        return False
    existing.status = 'resolved'
    existing.acknowledged_at = now()
    return True


def current_approval_for(db: Session, update: UpdateRecord) -> Approval | None:
    return db.query(Approval).filter_by(update_record_id=update.id, target_version=update.available_version, status='approved').one_or_none()


def mark_manual_notifications(db: Session, inst: Instance, update: UpdateRecord) -> bool:
    return mark_manual_update_notifications(db, inst, [update])


def _manual_update_line(update: UpdateRecord) -> str:
    return f'- {update.component}: {update.installed_version or "unknown"} → {update.available_version or "unknown"} ({update.category})'


def _simple_update_line(inst: Instance, update: UpdateRecord, risk: str | None = None) -> str:
    risk_category = risk or update.risk_level or update.category or 'unknown'
    return f'{inst.friendly_name} | {update.component} | {update.installed_version or "unknown"} → {update.available_version or "unknown"} | {risk_category}'


def _is_actionable_update(update: UpdateRecord) -> bool:
    """Reject stale rows and HA entities whose installed/latest versions already match."""
    if update.installation_state != 'available' or update.skip_state == 'skipped':
        return False
    return not (
        update.installed_version
        and update.available_version
        and update.installed_version == update.available_version
    )


def mark_review_update_notification(db: Session, inst: Instance, update: UpdateRecord, reasons: list[str] | None = None) -> bool:
    """Notify once for an available update that needs user visibility/review."""
    if not _is_actionable_update(update):
        return False
    title = f'Home Assistant update available: {inst.friendly_name} / {update.component}'
    body = f'{update.component} {update.installed_version or "unknown"} → {update.available_version or "unknown"} is available on {inst.friendly_name} ({update.category}).'
    clean_reasons = [r for r in (reasons or []) if r and r != 'dry_run_candidate']
    if clean_reasons:
        body += '\nReview reason: ' + ', '.join(clean_reasons[:5])
    exists = db.query(Notification).filter_by(title=title, status='open', update_record_id=update.id).one_or_none()
    if exists:
        if exists.body != body:
            exists.body = body
            dispatch_notification(db, exists)
            return True
        return False
    create_notification(db, severity='info', title=title, body=body, instance_id=inst.id, update_id=update.id)
    return True


def mark_manual_update_notifications(db: Session, inst: Instance, updates: list[UpdateRecord]) -> bool:
    pending = [u for u in updates if _is_actionable_update(u)]
    if not pending:
        return False
    if len(pending) == 1:
        update = pending[0]
        title = f'Manual Home Assistant update required: {inst.friendly_name} / {update.component}'
        body = f'{update.component} {update.installed_version or "unknown"} → {update.available_version or "unknown"} is {update.category}; Core/HAOS/Supervisor/Firmware policy requires human handling.'
        exists = db.query(Notification).filter_by(title=title, status='open', update_record_id=update.id).one_or_none()
        if not exists:
            create_notification(db, severity='warning', title=title, body=body, instance_id=inst.id, update_id=update.id)
            return True
        return False

    title = f'Manual Home Assistant updates required: {inst.friendly_name}'
    body = f'{len(pending)} updates require human handling on {inst.friendly_name}:\n' + '\n'.join(_manual_update_line(u) for u in pending[:12])
    if len(pending) > 12:
        body += f'\n- … {len(pending) - 12} more'
    exists = db.query(Notification).filter_by(title=title, status='open', instance_id=inst.id, update_record_id=None).one_or_none()
    if exists:
        if exists.body != body:
            exists.body = body
            return True
        return False

    # Collapse any older per-update manual notices for this instance once there is a group notice.
    prefix = f'Manual Home Assistant update required: {inst.friendly_name} /'
    for old in db.query(Notification).filter(Notification.status == 'open', Notification.instance_id == inst.id).all():
        if old.title.startswith(prefix):
            old.status = 'superseded'
            old.acknowledged_at = now()
    create_notification(db, severity='warning', title=title, body=body, instance_id=inst.id, update_id=None)
    return True


def _poll_update_install_result(adapter: HomeAssistantAdapter, entity_id: str, target_version: str | None, *, attempts: int = 10, delay: float = 3.0) -> tuple[bool, dict, dict, list[dict]]:
    observations: list[dict] = []
    after: dict = {'state': 'unknown'}
    after_attrs: dict = {}
    for attempt in range(attempts):
        try:
            after = adapter.get(f'/api/states/{entity_id}')
            after_attrs = after.get('attributes') or {}
            observations.append({'attempt': attempt, 'state': after.get('state'), 'installed_version': after_attrs.get('installed_version'), 'latest_version': after_attrs.get('latest_version'), 'in_progress': after_attrs.get('in_progress'), 'update_percentage': after_attrs.get('update_percentage')})
            in_progress = bool(after_attrs.get('in_progress')) or after.get('state') in {'installing', 'updating'}
            if target_version and after_attrs.get('installed_version') == target_version and not in_progress:
                return True, after, after_attrs, observations
            if not target_version and after.get('state') != 'on' and not in_progress:
                return True, after, after_attrs, observations
        except Exception as exc:
            observations.append({'attempt': attempt, 'error_type': type(exc).__name__, 'error': safe_exception_message(exc)})
        if attempt < attempts - 1:
            time.sleep(delay)
    return False, after, after_attrs, observations




# Updates of these categories can themselves require a restart/reboot, so they never get a baseline: every flag counts.
RESTART_CAPABLE_CATEGORIES = {'Core', 'OS', 'Supervisor'}


def _repair_key(issue: dict) -> str:
    return f"{issue.get('domain')}:{issue.get('issue_id')}"


def split_restart_repairs(repairs: list[dict], details: dict) -> tuple[list[dict], list[dict]]:
    """(new, preexisting). Flags already raised before the install was dispatched are preexisting and do not hold the
    home for this install. With no recorded baseline (unreadable evidence, Core/OS/Supervisor, legacy rows) all count as new."""
    baseline = details.get('restart_baseline') if isinstance(details, dict) else None
    if not isinstance(baseline, list):
        return list(repairs), []
    known = set(baseline)
    return [r for r in repairs if _repair_key(r) not in known], [r for r in repairs if _repair_key(r) in known]


def _restart_repair_issues(adapter: HomeAssistantAdapter) -> list[dict] | None:
    """Return active HA repair issues that mean the install is not fully complete yet."""
    issues: list[dict] = []
    try:
        raw_issues = adapter.list_repairs()
    except Exception:
        return None  # unavailable evidence is not a verified empty repair list
    if not isinstance(raw_issues, list) or any(not isinstance(i, dict) for i in raw_issues):
        return None
    for issue in raw_issues:
        if not isinstance(issue.get('domain'), str) or not issue['domain'] or not isinstance(issue.get('issue_id'), str) or not issue['issue_id']:
            return None
        placeholders = issue.get('translation_placeholders')
        if placeholders is None:
            placeholders = {}
        if not isinstance(placeholders, dict):
            return None
        text = ' '.join(str(x or '') for x in [
            issue.get('domain'),
            issue.get('issue_id'),
            issue.get('translation_key'),
            placeholders.get('name'),
            placeholders.get('addon'),
            placeholders.get('integration'),
        ]).lower().replace('_', ' ').replace('-', ' ')
        if 'restart required' in text or 'reboot required' in text or 'system_reboot_required' in text:
            issues.append({
                'domain': issue.get('domain'),
                'issue_id': issue.get('issue_id'),
                'translation_key': issue.get('translation_key'),
                'title': placeholders.get('name') or issue.get('translation_key') or issue.get('issue_id'),
                'severity': issue.get('severity') or 'warning',
            })
    return issues

# --- Automatic restart of a "restart required" hold --------------------------------------------------------------------
# A bulk queue that is waiting behind an install that needs a restart clears that hold itself instead of waiting for a human
# to open Repairs. Home Assistant Core restarts need no opt-in; a HOST reboot only happens on homes with auto_host_reboot on.
# Safety rules, each pinned by tests/test_auto_restart.py:
#   * one restart/reboot per hold, ever: the idempotency key includes the hold id and is checked across ALL statuses
#   * the intent is committed before anything is sent; an unclear outcome is never retried
#   * unreadable or empty Repairs evidence never triggers a restart
#   * if a restart that verifiably happened did not clear the hold, the queue is blocked for a human, not restarted again
HOST_REBOOT_SETTLE_SECONDS = 3
RESTART_CLEAR_GRACE_SECONDS = 180
AUTO_RESTART_ENABLED = os.environ.get('FLEET_MANAGER_AUTO_RESTART', '1') not in {'0', 'false', 'off', 'no'}


def _needs_host_reboot(repairs: list[dict]) -> bool:
    return any(str(r.get('domain')) == 'hassio' and 'reboot' in (str(r.get('issue_id', '')) + ' ' + str(r.get('translation_key', ''))).lower() for r in repairs)


def auto_clear_restart_hold(db: Session, inst: Instance, hold: Operation, *, actor_email: str | None = None):
    """Try to clear one restart-required hold. Returns (item_status, reason, sent). Never raises for HA/network problems."""
    if not AUTO_RESTART_ENABLED:
        return 'waiting_verification', f'waiting_for_restart:{hold.id}', False
    token = CredentialService().get_instance_token(db, inst.id)
    adapter = HomeAssistantAdapter(inst, token)
    db.commit()  # no transaction held across the Home Assistant read
    repairs = _restart_repair_issues(adapter)
    if repairs is None:
        return 'waiting_verification', 'restart_evidence_unavailable', False
    if not repairs:
        return 'waiting_verification', 'waiting_for_restart_clearance', False  # hold is stale; its own reconcile releases it
    action = 'host_reboot' if _needs_host_reboot(repairs) else 'ha_restart'
    if action == 'host_reboot' and not inst.auto_host_reboot:
        return 'waiting_verification', 'waiting_for_host_reboot_approval', False
    kind = 'repair_reboot' if action == 'host_reboot' else 'repair_restart'
    key = f'{kind}:{inst.id}:auto:{hold.id}'
    prior = db.query(Operation).filter(Operation.idempotency_key == key).order_by(Operation.id.desc()).first()
    if prior is not None:
        if prior.status != 'succeeded':
            return 'blocked', 'restart_outcome_unknown', False          # never resend after an unclear or failed attempt
        ended = prior.ended_at
        waited = (now() - ended.replace(tzinfo=ended.tzinfo or timezone.utc)).total_seconds() if ended else 0
        if waited >= RESTART_CLEAR_GRACE_SECONDS:
            return 'blocked', 'restart_did_not_clear_hold', False
        return 'waiting_verification', 'waiting_for_restart_clearance', False
    request_id = secrets.token_urlsafe(12)
    try:
        op = create_operation(db, kind=kind, instance=inst, request_id=request_id, idempotency_key=key, recovery_action='retry_restart',
                              details={'dispatch_protocol': 2, 'auto': True, 'hold_operation_id': hold.id, 'actor': actor_email or 'automation',
                                       'repairs': [r.get('issue_id') for r in repairs][:5]})
    except ValueError:
        return 'waiting_verification', 'waiting_for_concurrent_operation', False
    if op.request_id != request_id:
        return 'waiting_verification', 'waiting_for_concurrent_operation', False
    db.commit()  # persist intent before any effect is sent
    try:
        if action == 'host_reboot':
            adapter.trigger_shutdown_automations('host_reboot')
            inst.connectivity_state = 'restarting'; inst.health_state = 'restarting'; inst.last_failed_connection = now()
            db.commit()  # release the SQLite writer; never held across the settle sleep or the reboot call
            time.sleep(HOST_REBOOT_SETTLE_SECONDS)
            adapter.host_reboot()
        else:
            adapter.post('/api/services/homeassistant/restart', {})
            inst.connectivity_state = 'restarting'; inst.health_state = 'restarting'; inst.last_failed_connection = now()
        op.status = 'restarting'; op.state = 'restarting'; op.started_at = now(); op.attempt_count = (op.attempt_count or 0) + 1
        audit(db, action='auto_restart_requested', resource_type='instance', resource_id=inst.id, instance_id=inst.id, request_id=op.request_id,
              metadata={'action': action, 'hold_operation_id': hold.id, 'operation_id': op.id, 'queued_work_waiting': True})
        db.commit()
        return 'waiting_verification', f'restarting_to_continue:{action}', True
    except Exception as exc:
        db.rollback()
        op = db.get(Operation, op.id)
        op.status = 'outcome_unknown'; op.state = 'outcome_unknown'; op.error_code = type(exc).__name__
        op.error_message = safe_exception_message(exc); op.ended_at = now()
        audit(db, action='auto_restart_failed', resource_type='instance', resource_id=inst.id, instance_id=inst.id, result='failed',
              metadata={'action': action, 'hold_operation_id': hold.id, 'operation_id': op.id, 'error': type(exc).__name__})
        db.commit()
        return 'blocked', 'restart_outcome_unknown', True


def install_update(db: Session, inst: Instance, update: UpdateRecord, *, actor: str = 'automation', batch_id=None, dispatch_guard=None) -> Operation:
    """Reserve and commit before I/O; exactly one version-pinned POST per intent."""
    target, entity, iid, uid = update.available_version, update.entity_id, inst.id, update.id
    if not target:
        raise ValueError('missing_target_version')
    key = f'update_install:{iid}:{entity}:{target}'
    unresolved = db.query(Operation).filter(Operation.idempotency_key == key, Operation.status.in_(['outcome_unknown', 'manual_intervention_required'])).first()
    if unresolved:
        return unresolved
    token = CredentialService().get_instance_token(db, iid)
    adapter = HomeAssistantAdapter(inst, token)
    op = create_operation(db, kind='update_install', instance=inst, idempotency_key=key,
                          recovery_action='reconcile_install', batch_id=batch_id, deadline_seconds=1800,
                          details={'update_id': uid, 'entity_id': entity, 'target_version': target, 'actor': actor, 'dispatch_protocol': 2})
    if op.started_at is not None or op.status != 'queued':
        return op
    op.status = 'running'; op.state = 'Preflight'; op.started_at = now(); op.attempt_count = 1
    db.commit()  # durable intent and released SQLite writer before the first GET
    details = json.loads(op.details_json or '{}')
    try:
        before = adapter.get(f'/api/states/{entity}')
    except Exception as exc:
        op.status = 'failed'; op.state = 'Preflight failed — nothing dispatched'
        op.error_code = type(exc).__name__; op.ended_at = now(); db.commit()
        return op
    attrs = before.get('attributes') or {}
    in_progress = bool(attrs.get('in_progress')) or before.get('state') in {'installing', 'updating'}
    already_installed = attrs.get('installed_version') == target and not in_progress
    if not already_installed and attrs.get('latest_version') != target:
        op.status = 'blocked'; op.state = 'target_version_changed'; op.ended_at = now()
        details.update(reason='target_version_changed', expected=target, actual=attrs.get('latest_version'))
        op.details_json = json.dumps(details); db.commit()
        return op
    payload = {'entity_id': entity, 'version': target}
    if int(attrs.get('supported_features') or 0) & UPDATE_FEATURE_BACKUP:
        payload['backup'] = True
    post_exception, response, post_attempted = None, None, False
    if not already_installed and not in_progress and (update.category or '') not in RESTART_CAPABLE_CATEGORIES:
        # Plain add-on/integration/firmware update: remember which restart flags were already raised before it, so a
        # flag that predates this install is not blamed on it. Unreadable evidence records nothing (old behavior).
        baseline = _restart_repair_issues(adapter)
        if baseline is not None:
            details['restart_baseline'] = sorted(_repair_key(r) for r in baseline)
            op.details_json = json.dumps(details); db.commit()
    if not already_installed and not in_progress:
        # Authorization is checked again immediately before reservation/dispatch.
        if dispatch_guard:
            dispatch_guard()
        op.status = 'accepted'; op.state = 'Dispatch reserved; verification pending'
        details.update(service_payload=payload, dispatch_reserved=True)
        op.details_json = json.dumps(details); db.commit()
        try:
            if dispatch_guard:
                dispatch_guard()  # fence/reauthorize after reservation, adjacent to the POST
            post_attempted = True
            response = adapter.post('/api/services/update/install', payload)
        except Exception as exc:
            from .bulk import LostLease, DispatchDenied
            if isinstance(exc, (LostLease, DispatchDenied)):
                raise
            post_exception = {'type': type(exc).__name__, 'message': safe_exception_message(exc)}
        # Neither a timeout nor 5xx proves rejection. Never fall back to an unpinned
        # 'latest' request and never replay this non-idempotent service call.
    db.commit()
    success, after, after_attrs, observations = _poll_update_install_result(adapter, entity, target, attempts=1, delay=0)
    restart_repairs = _restart_repair_issues(adapter) if success else []
    preexisting_repairs = []
    if restart_repairs:
        restart_repairs, preexisting_repairs = split_restart_repairs(restart_repairs, details)
    if success:
        update.installation_state = 'installed'
        update.installed_version = target
        update.available_version = after_attrs.get('latest_version') or target
        update.raw_json = json.dumps(after, default=str)[:20000]
        update.approval_state = 'not_required'
        if restart_repairs is None:
            op.status = 'verification_pending'; op.state = 'Installed — restart clearance unverified'; op.ended_at = None
        else:
            update.restart_required = bool(restart_repairs)
            op.status = 'action_required' if restart_repairs else 'succeeded'
            op.state = 'Installed — restart required' if restart_repairs else 'Succeeded'
            op.ended_at = now()
    else:
        # A successful HTTP response is only acceptance, not verified installation.
        progressing = bool(after_attrs.get('in_progress')) or after.get('state') in {'installing', 'updating'}
        op.status = 'outcome_unknown' if post_exception and not progressing else 'accepted'
        op.state = 'Accepted by Home Assistant; verification pending' if not post_exception or progressing else 'Install outcome unverified; inspect Home Assistant'
        op.ended_at = now() if op.status == 'outcome_unknown' else None
        if post_exception:
            op.error_code = post_exception['type']
            if not post_attempted:
                op.status = 'blocked'; op.state = 'Authorization rejected before dispatch'; op.ended_at = now()
    update.raw_json = json.dumps(after, default=str)[:20000]
    details.update(backup_requested=bool(payload.get('backup')), service_payload=payload,
                   service_response='accepted' if response is not None else None,
                   post_exception=post_exception, restart_repairs=restart_repairs, preexisting_restart_repairs=preexisting_repairs,
                   install_attempts=[] if already_installed or in_progress else [{'attempt': 1, 'service_payload': payload, 'error_type': post_exception['type'] if post_exception else None}],
                   before={k: attrs.get(k) for k in ['installed_version', 'latest_version', 'in_progress', 'update_percentage']},
                   after={k: after_attrs.get(k) for k in ['installed_version', 'latest_version', 'in_progress', 'update_percentage']},
                   validation_observations=observations)
    op.details_json = json.dumps(details, default=str)
    audit(db, action='update_install_executed' if success else 'update_install_accepted_unverified', resource_type='update_record', resource_id=uid, instance_id=iid, result=op.status, metadata={'operation_id': op.id, 'target_version': target, 'actor': actor})
    db.commit()
    safe_append_diagnostic(lambda: append_vault_update_log(f'{ct_now()} — {inst.friendly_name} — {update.component}', [f'- Entity: `{entity}`', f'- Target: `{target}`', f'- Result: {op.state}', f'- Operation ID: {op.id}']))
    return op


def skip_update(db: Session, inst: Instance, update: UpdateRecord, *, actor: str = 'user', batch_id=None, dispatch_guard=None) -> Operation:
    target, entity, iid, uid = update.available_version, update.entity_id, inst.id, update.id
    if not target:
        raise ValueError('missing_target_version')
    key = f'update_skip:{iid}:{entity}:{target}'
    unresolved = db.query(Operation).filter(Operation.idempotency_key == key, Operation.status == 'outcome_unknown').first()
    if unresolved:
        return unresolved
    token = CredentialService().get_instance_token(db, iid)
    adapter = HomeAssistantAdapter(inst, token)
    op = create_operation(db, kind='update_skip', instance=inst, idempotency_key=key, batch_id=batch_id,
                          recovery_action='reconcile_skip', details={'update_id': uid, 'entity_id': entity, 'target_version': target, 'actor': actor, 'dispatch_protocol': 2})
    if op.started_at is not None or op.status != 'queued':
        return op
    op.state = 'Skip preflight'; op.status = 'running'; op.started_at = now(); op.attempt_count = 1
    db.commit()
    details = json.loads(op.details_json or '{}')
    post_attempted = False
    try:
        before = adapter.get(f'/api/states/{entity}')
        if (before.get('attributes') or {}).get('latest_version') != target:
            op.status = 'blocked'; op.state = 'target_version_changed'; op.ended_at = now(); db.commit()
            return op
        if dispatch_guard:
            dispatch_guard()
        op.status = 'verification_pending'; op.state = 'Skip dispatch reserved'
        details['dispatch_reserved'] = True; op.details_json = json.dumps(details)
        db.commit()
        if dispatch_guard:
            dispatch_guard()  # same post-reservation fence as install
        post_attempted = True
        adapter.post('/api/services/update/skip', {'entity_id': entity})
        state = adapter.get(f'/api/states/{entity}')
        attrs = state.get('attributes') or {}
        verified = attrs.get('skipped_version') == target
        if verified:
            update.skip_state = 'skipped'; update.installation_state = 'skipped'
            update.raw_json = json.dumps(state, default=str)[:20000]
        op.status = 'succeeded' if verified else 'verification_pending'
        op.state = 'Skipped' if verified else 'Verification pending'
        op.ended_at = now() if verified else None
    except Exception as exc:
        from .bulk import LostLease, DispatchDenied
        if isinstance(exc, (LostLease, DispatchDenied)):
            raise
        op.status = 'verification_pending' if post_attempted else 'blocked'
        op.state = 'Skip outcome unverified; verification pending' if post_attempted else 'Skip rejected before dispatch'
        op.ended_at = None if post_attempted else now()
        op.error_code = type(exc).__name__
        details['error'] = {'type': type(exc).__name__, 'message': safe_exception_message(exc)}
    op.details_json = json.dumps(details)
    audit(db, action='update_skipped' if op.status == 'succeeded' else 'update_skip_unverified', resource_type='update_record', resource_id=uid, instance_id=iid, result=op.status, metadata={'operation_id': op.id, 'actor': actor})
    db.commit()
    return op

def monitor_and_act(db: Session, *, auto_execute: bool = True, actor: str = 'automation') -> dict:
    job = JobRun(kind='monitor_and_act', status='running', started_at=now(), details_json='{}')
    db.add(job); db.flush()
    summary = {'instances': 0, 'sync_ok': 0, 'sync_failed': 0, 'manual_notifications': 0, 'auto_candidates': 0, 'auto_installed': 0, 'blocked': []}
    sync_failure_lines: list[str] = []
    manual_update_lines: list[str] = []
    review_update_lines: list[str] = []
    try:
        policy = load_auto_policy(db)
        for inst in db.query(Instance).order_by(Instance.id).all():
            summary['instances'] += 1
            try:
                token = CredentialService().get_instance_token(db, inst.id)
                persist_instance_health(db, inst, token)
                sync_updates(db, inst, token)
                # SessionLocal disables autoflush. Persist the fresh HA snapshot before querying
                # actionable rows, otherwise stale rows leak in and newly discovered rows vanish.
                db.flush()
                summary['sync_ok'] += 1
            except Exception as exc:
                summary['sync_failed'] += 1
                sync_failure_lines.append(f'- {inst.friendly_name}: {safe_exception_message(exc)}')
                continue
            updates = [
                update
                for update in db.query(UpdateRecord).filter_by(instance_id=inst.id, installation_state='available').all()
                if _is_actionable_update(update)
            ]
            manual_updates: list[UpdateRecord] = []
            auto_review_updates: list[UpdateRecord] = []
            for upd in updates:
                if upd.category in set(policy.get('excluded_categories') or []) or upd.entity_id in AUTO_EXCLUDED_ENTITY_IDS or update_matches_stack(upd, policy.get('excluded_stacks') or []) or upd.approval_state == 'required':
                    manual_updates.append(upd)
                else:
                    auto_review_updates.append(upd)
            if manual_updates:
                manual_update_lines.extend(_simple_update_line(inst, u, 'manual/high-risk') for u in manual_updates)
            for upd in auto_review_updates:
                ok, reasons, _notes = review_update_for_auto(upd, policy)
                if ok:
                    summary['auto_candidates'] += 1
                    if auto_execute:
                        op = install_update(db, inst, upd, actor=actor)
                        if op.status == 'succeeded':
                            summary['auto_installed'] += 1
                        else:
                            summary['blocked'].append({'instance': inst.friendly_name, 'component': upd.component, 'reason': op.state})
                    else:
                        review_update_lines.append(_simple_update_line(inst, upd, upd.risk_level or upd.category))
                        summary['blocked'].append({'instance': inst.friendly_name, 'component': upd.component, 'reason': 'dry_run_candidate'})
                else:
                    review_update_lines.append(_simple_update_line(inst, upd, upd.risk_level or upd.category))
                    summary['blocked'].append({'instance': inst.friendly_name, 'component': upd.component, 'reason': ','.join(reasons[:5])})
        notification_sections: list[str] = []
        if sync_failure_lines:
            notification_sections.append('Sync failed:\n' + '\n'.join(sync_failure_lines[:12]))
        update_lines = manual_update_lines + review_update_lines
        if update_lines:
            notification_sections.append('Instance | What needs update | Current → New | Risk category\n' + '\n'.join(update_lines[:30]))
        summary_title = 'Home Assistant Fleet Manager update summary'
        if notification_sections:
            severity = 'critical' if sync_failure_lines else ('warning' if manual_update_lines else 'info')
            body = '\n\n'.join(notification_sections)
            if create_or_update_consolidated_notification(db, severity=severity, title=summary_title, body=body):
                summary['manual_notifications'] += 1
        else:
            resolve_consolidated_notification(db, title=summary_title)
        job.status = 'partial_failed' if summary['sync_failed'] else 'succeeded'; job.ended_at = now(); job.details_json = json.dumps(summary, default=str)
        audit(db, action='monitor_and_act_completed', resource_type='job_run', resource_id=job.id, result=job.status, metadata=summary)
        return summary | {'job_id': job.id}
    except Exception as exc:
        job.status = 'failed'; job.ended_at = now(); job.details_json = json.dumps({'error': type(exc).__name__, 'message': safe_exception_message(exc), 'summary': summary}, default=str)
        audit(db, action='monitor_and_act_failed', resource_type='job_run', resource_id=job.id, result='failed', metadata={'error': type(exc).__name__})
        raise


def create_instance_backup(db: Session, inst: Instance, *, actor: str = 'user') -> BackupRecord:
    token = CredentialService().get_instance_token(db, inst.id)
    adapter = HomeAssistantAdapter(inst, token)
    request_id = secrets.token_urlsafe(12)
    op = create_operation(db, kind='backup_create', instance=inst, request_id=request_id,
                          idempotency_key=f'backup_create:{inst.id}',
                          recovery_action='verify_backup', details={'actor': actor, 'dispatch_protocol': 2}, deadline_seconds=900)
    existing = db.query(BackupRecord).filter(BackupRecord.details_json.like(f'%"operation_id": {op.id}%')).order_by(BackupRecord.id.desc()).first()
    if existing and op.status in {'succeeded', 'verification_pending', 'outcome_unknown'}:
        return existing
    if existing and op.request_id != request_id:
        # An earlier request already owns this backup and it is still unresolved (queued/running).
        # Its send may have happened; never send a second backup. Return the existing record.
        return existing
    if op.request_id != request_id:
        # An earlier request committed this intent but left no record (crash between commit and send). Its send may
        # have reached HA, so never send a second backup over it; the startup/reconcile path resolves it.
        raise OperationBlocked(f'backup operation {op.id} from an earlier request is unresolved')
    rec = BackupRecord(instance_id=inst.id, provider='home_assistant', status='running', started_at=now(), name=f'Fleet Manager backup {ct_now()}')
    db.add(rec); db.flush()
    details = {'actor': actor, 'operation_id': op.id, 'request_id': op.request_id,
               'backup_record_id': rec.id, 'name': rec.name, 'attempts': []}
    op.started_at = now()
    op.status = 'running'; op.state = 'running'
    try:
        response = None
        known_backup_attempts = [
            ('/api/services/backup/create', {'name': rec.name}),
            ('/api/services/backup/create_automatic', {}),
            ('/api/services/hassio/backup_full', {'name': rec.name, 'compressed': True}),
        ]
        payload_by_endpoint = dict(known_backup_attempts)
        if hasattr(adapter, 'available_backup_services'):
            advertised = adapter.available_backup_services()
            backup_attempts = [(endpoint, payload_by_endpoint[endpoint]) for endpoint in advertised if endpoint in payload_by_endpoint]
            if not backup_attempts:
                raise RuntimeError('Home Assistant instance does not advertise a supported backup service')
        else:
            # Compatibility for custom adapters; the production adapter always
            # performs capability discovery before any mutation.
            backup_attempts = known_backup_attempts
        last_error: Exception | None = None
        for endpoint, payload in backup_attempts:
            try:
                response = adapter.post(endpoint, payload)
                details['attempts'].append({'endpoint': endpoint, 'ok': True})
                break
            except Exception as exc:
                last_error = exc
                details['attempts'].append({'endpoint': endpoint, 'ok': False, 'error': type(exc).__name__, 'message': safe_exception_message(exc)})
                message = str(exc).lower()
                status_code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                # These client responses prove HA rejected the request before
                # execution, so trying the next known backup service cannot
                # duplicate a backup. Authentication/conflict errors and all
                # transport/5xx failures remain ambiguous and stop immediately.
                server_or_transport = isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.TransportError)) or (
                    status_code is not None and status_code >= 500
                )
                definitively_unsupported = not server_or_transport and (status_code in {400, 404, 405, 422} or any(
                    marker in message for marker in ('not found', 'unknown service', 'service not found')
                ))
                if not definitively_unsupported:
                    # A timeout, disconnect, or 5xx may mean HA accepted the
                    # request. Never submit a second backup in that ambiguity.
                    raise
        else:
            assert last_error is not None
            raise last_error
        rec.backup_id = str((response or {}).get('slug') or (response or {}).get('backup_id') or '') or None
        # A service response is not proof that HA persisted the backup.  A stable
        # returned identifier is the only response-only evidence we accept.
        verified = bool(rec.backup_id)
        rec.status = 'completed' if verified else 'verification_pending'
        rec.completed_at = now()
        op.status = 'succeeded' if verified else 'verification_pending'
        op.state = op.status
        op.ended_at = rec.completed_at if verified else None
        if verified:
            inst.last_successful_backup = rec.completed_at
            inst.backup_compliance_state = 'current'
        details['backup_id'] = rec.backup_id
        details['response_summary'] = {k: v for k, v in (response or {}).items() if k in {'slug','backup_id','name','date'}} if isinstance(response, dict) else {}
        safe_append_diagnostic(lambda: append_vault_update_log(f'{ct_now()} — {inst.friendly_name} — backup created', [f'- Instance: {inst.friendly_name}', f'- Backup record ID: {rec.id}', f'- Backup ID: {rec.backup_id or "not returned"}', f'- Actor: {actor}', f'- Result: {rec.status}', f'- Operation ID: {op.id}']))
        audit(db, action='backup_created', resource_type='backup_record', resource_id=rec.id, instance_id=inst.id, request_id=op.request_id, result=op.status, metadata={'actor': actor, 'operation_id': op.id})
    except Exception as exc:
        ambiguous = isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.TransportError)) or (
            isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
        )
        rec.status = 'verification_pending' if ambiguous else 'unsupported_or_failed'
        rec.completed_at = None if ambiguous else now()
        op.status = 'verification_pending' if ambiguous else 'failed'
        op.state = op.status
        op.ended_at = None if ambiguous else rec.completed_at
        # A backup that may still be running is not an error: keep the evidence in details, show nothing red.
        op.error_code = type(exc).__name__; op.error_message = None if ambiguous else safe_exception_message(exc)
        op.state = 'Waiting for Home Assistant to confirm the backup' if ambiguous else op.state
        details['error'] = {'type': type(exc).__name__, 'message': safe_exception_message(exc)}
        if not ambiguous:
            create_notification(db, severity='warning', title=f'Home Assistant backup unavailable: {inst.friendly_name}', body=safe_exception_message(exc), instance_id=inst.id)
        audit(db, action='backup_verification_pending' if ambiguous else 'backup_failed', resource_type='backup_record', resource_id=rec.id, instance_id=inst.id, request_id=op.request_id, result=op.status, metadata={'error': type(exc).__name__, 'operation_id': op.id})
    rec.details_json = json.dumps(details, default=str)
    op.details_json = json.dumps(details, default=str)
    return rec
