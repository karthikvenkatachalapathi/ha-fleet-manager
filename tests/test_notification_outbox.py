"""Outbox: a notification is a database row written in the SAME commit as the action, so a crash between
commit and send cannot lose it. A later drain sends what is left, per channel, without re-sending channels
that already succeeded."""
import json
from datetime import timedelta

import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Notification, NotificationOutbox, PolicySetting, now


@pytest.fixture(autouse=True)
def _clean():
    Base.metadata.create_all(engine)
    yield
    db = SessionLocal()
    try:
        db.query(NotificationOutbox).filter(NotificationOutbox.title.like('Obx-%')).delete(synchronize_session=False)
        db.query(Notification).filter(Notification.title.like('Obx-%')).delete(synchronize_session=False)
        db.query(PolicySetting).filter_by(key='notification_settings').delete()
        db.commit()
    finally:
        db.close()


def _enable(*channels):
    db = SessionLocal()
    db.query(PolicySetting).filter_by(key='notification_settings').delete()
    db.add(PolicySetting(key='notification_settings', value_json=json.dumps({f'{c}_enabled': True for c in channels}), description='t'))
    db.commit(); db.close()


def _crash_before_send(monkeypatch):
    """Simulate the process dying right after the commit: the immediate post-commit send never runs."""
    import fleet_manager.services.automation as automod
    monkeypatch.setattr(automod, '_flush_pending_notifications', lambda session: None)
    return automod


def _row(title):
    db = SessionLocal()
    try:
        r = db.query(NotificationOutbox).filter_by(title=title).one()
        db.expunge(r)
        return r
    finally:
        db.close()


def test_committed_notification_survives_a_crash_and_is_sent_by_the_next_drain(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable('ntfy')
    sent = []
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, t, b: sent.append(t))
    monkeypatch.setattr(automod, '_flush_pending_notifications', lambda session: None)  # crash after commit
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Obx-crash', body='b')
        db.commit()
    finally:
        db.close()
    assert sent == [] and _row('Obx-crash').status == 'pending'
    automod.drain_outbox()
    assert sent == ['Obx-crash'] and _row('Obx-crash').status == 'sent'


def test_rolled_back_action_leaves_no_outbox_row():
    import fleet_manager.services.automation as automod
    _enable('ntfy')
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Obx-rollback', body='b')
        db.rollback()
        assert db.query(NotificationOutbox).filter_by(title='Obx-rollback').count() == 0
    finally:
        db.close()


def test_only_the_failed_channel_is_retried(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable('ntfy', 'telegram')
    calls = {'ntfy': 0, 'telegram': 0}
    def ntfy(cfg, t, b): calls['ntfy'] += 1
    state = {'down': True}
    def tg(cfg, t, b):
        calls['telegram'] += 1
        if state['down']: raise RuntimeError('down')
    monkeypatch.setattr(automod, '_send_ntfy', ntfy); monkeypatch.setattr(automod, '_send_telegram', tg)
    monkeypatch.setattr(automod, '_flush_pending_notifications', lambda session: None)
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Obx-partial', body='b'); db.commit()
    finally:
        db.close()
    automod.drain_outbox()
    r = _row('Obx-partial')
    assert r.status == 'pending' and r.attempts == 1 and json.loads(r.delivered_json) == ['ntfy']
    state['down'] = False
    db = SessionLocal(); db.query(NotificationOutbox).filter_by(title='Obx-partial').update({'next_attempt_at': now() - timedelta(seconds=1)}); db.commit(); db.close()
    automod.drain_outbox()
    assert _row('Obx-partial').status == 'sent'
    assert calls == {'ntfy': 1, 'telegram': 2}, f'ntfy must not be re-sent: {calls}'


def test_backoff_is_respected_and_gives_up_after_max_attempts(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable('ntfy')
    n = {'c': 0}
    def boom(cfg, t, b): n['c'] += 1; raise RuntimeError('down')
    monkeypatch.setattr(automod, '_send_ntfy', boom)
    monkeypatch.setattr(automod, '_flush_pending_notifications', lambda session: None)
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Obx-giveup', body='b'); db.commit()
    finally:
        db.close()
    automod.drain_outbox(); automod.drain_outbox()          # second call is inside the backoff window
    assert n['c'] == 1, 'a row still backing off must not be retried'
    for _ in range(automod.OUTBOX_MAX_ATTEMPTS + 2):
        db = SessionLocal(); db.query(NotificationOutbox).filter_by(title='Obx-giveup').update({'next_attempt_at': now() - timedelta(seconds=1)}); db.commit(); db.close()
        automod.drain_outbox()
    r = _row('Obx-giveup')
    assert r.status == 'failed' and r.attempts == automod.OUTBOX_MAX_ATTEMPTS and n['c'] == automod.OUTBOX_MAX_ATTEMPTS


def test_row_abandoned_mid_send_is_reclaimed(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable('ntfy')
    sent = []
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, t, b: sent.append(t))
    monkeypatch.setattr(automod, '_flush_pending_notifications', lambda session: None)
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Obx-stale', body='b'); db.commit()
        db.query(NotificationOutbox).filter_by(title='Obx-stale').update({'status': 'sending', 'claimed_at': now() - timedelta(minutes=30)}); db.commit()
    finally:
        db.close()
    automod.drain_outbox()
    assert sent == ['Obx-stale']


def test_two_drains_do_not_double_send(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable('ntfy')
    sent = []
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, t, b: sent.append(t))
    monkeypatch.setattr(automod, '_flush_pending_notifications', lambda session: None)
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Obx-race', body='b'); db.commit()
    finally:
        db.close()
    automod.drain_outbox(); automod.drain_outbox()
    assert sent == ['Obx-race']


def test_immediate_post_commit_send_still_works(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable('ntfy')
    sent = []
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, t, b: sent.append(t))
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='info', title='Obx-now', body='b'); db.commit()
    finally:
        db.close()
    assert sent == ['Obx-now'] and _row('Obx-now').status == 'sent'


def test_no_channels_enabled_marks_sent_and_does_not_loop():
    import fleet_manager.services.automation as automod
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='info', title='Obx-none', body='b'); db.commit()
    finally:
        db.close()
    assert _row('Obx-none').status == 'sent'
