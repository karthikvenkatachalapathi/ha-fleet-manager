"""Regression: notifications go out only after the primary transaction commits, and a notification
failure (including its audit write) never fails or rolls back the primary outcome."""
import json
import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import AuditEvent, Notification, PolicySetting


@pytest.fixture(autouse=True)
def _clean():
    Base.metadata.create_all(engine)
    yield
    db = SessionLocal()
    try:
        db.query(Notification).filter(Notification.title.like('Ord-%')).delete(synchronize_session=False)
        db.query(PolicySetting).filter_by(key='notification_settings').delete()
        db.commit()
    finally:
        db.close()


def _enable(channel='ntfy'):
    db = SessionLocal()
    db.query(PolicySetting).filter_by(key='notification_settings').delete()
    db.add(PolicySetting(key='notification_settings', value_json=json.dumps({f'{channel}_enabled': True}), description='test'))
    db.commit(); db.close()


def test_rolled_back_transaction_sends_nothing(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable()
    sent = []
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, title, body: sent.append(title))
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Ord-rollback', body='b')
        db.rollback()
    finally:
        db.close()
    assert sent == [], f'notification was sent for a transaction that rolled back: {sent}'


def test_notification_is_sent_after_commit_not_before(monkeypatch):
    import fleet_manager.services.automation as automod
    from sqlalchemy import event
    _enable()
    state = {'committed': False}
    seen = {}
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, title, body: seen.__setitem__('committed_at_send', state['committed']))
    db = SessionLocal()
    try:
        event.listen(db, 'after_commit', lambda session: state.__setitem__('committed', True))
        automod.create_notification(db, severity='warning', title='Ord-after', body='b')
        assert 'committed_at_send' not in seen, 'sent before the primary transaction committed'
        db.commit()
        assert seen.get('committed_at_send') is True, 'sender should run only once the commit has happened'
    finally:
        db.close()


def test_audit_failure_during_dispatch_does_not_fail_the_primary(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable()
    monkeypatch.setattr(automod, '_send_ntfy', lambda *a: (_ for _ in ()).throw(RuntimeError('down')))
    def broken_audit(*a, **k): raise RuntimeError('audit table locked')
    monkeypatch.setattr(automod, 'audit', broken_audit)
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='warning', title='Ord-auditfail', body='b')
        db.commit()  # must not raise
        assert db.query(Notification).filter_by(title='Ord-auditfail').count() == 1
    finally:
        db.close()


def test_each_commit_dispatches_once(monkeypatch):
    import fleet_manager.services.automation as automod
    _enable()
    sent = []
    monkeypatch.setattr(automod, '_send_ntfy', lambda cfg, title, body: sent.append(title))
    db = SessionLocal()
    try:
        automod.create_notification(db, severity='info', title='Ord-once', body='b')
        db.commit(); db.commit(); db.add(AuditEvent(action='x', resource_type='t')); db.commit()
        assert sent == ['Ord-once']
    finally:
        db.close()
