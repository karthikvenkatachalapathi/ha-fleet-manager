"""Regression: deleting a home archives its operations/backups (secret-free, uncapped) for 30 days,
a purge removes expired archives only, and the archive is readable by audit viewers only."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import AuditEvent, BackupRecord, Instance, InstanceCredential, Operation, User, now
from fleet_manager.services.reliability import create_operation, migrate_operation_columns


_OPEN = []


@pytest.fixture(autouse=True)
def _clean():
    yield
    while _OPEN:
        _OPEN.pop().close()  # an open read transaction would block the cleanup below
    from fleet_manager.models import DeletedInstanceArchive
    db = SessionLocal()
    try:
        db.query(Operation).delete(); db.query(BackupRecord).delete(); db.query(InstanceCredential).delete()
        db.query(DeletedInstanceArchive).delete()
        db.query(AuditEvent).filter(AuditEvent.action == 'instance_deleted').delete()
        db.query(Instance).filter(Instance.friendly_name.like('Arch%')).delete(synchronize_session=False)
        db.query(User).filter(User.email.like('arch-%@example.local')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _make_home(db, name='Archhome', n_ops=3, n_backups=2):
    inst = Instance(friendly_name=name, url=f'http://{name.lower()}.local:8123')
    db.add(inst); db.flush()
    for i in range(n_ops):
        op = create_operation(db, kind='restart', instance=inst, details={'access_token': 'LEAK-ME-12345', 'i': i})
        op.status = 'failed'; op.state = 'failed'; op.error_code = 'ReadTimeout'; op.error_message = 'password=LEAK-ME-99999'
        db.flush()
    for i in range(n_backups):
        db.add(BackupRecord(instance_id=inst.id, status='created', backup_id=f'bk-{i}', name='pre-update',
                            details_json='{"password": "LEAK-ME-67890"}'))
    db.flush()
    return inst.id


def _session(db, role='admin', tag='a'):
    from fleet_manager.app import create_session
    u = User(email=f'arch-{tag}@example.local', username=f'arch-{tag}', password_hash='x', role=role)
    db.add(u); db.flush()
    s = create_session(db, u); db.commit()
    return {'cookies': {'hafm_session': s.id}, 'headers': {'x-csrf-token': s.csrf_token}}


def _setup(**kw):
    Base.metadata.create_all(engine); migrate_operation_columns(engine)
    db = SessionLocal(); _OPEN.append(db)
    inst_id = _make_home(db, **kw)
    auth = _session(db)
    return db, inst_id, auth


def _delete(client, inst_id, auth):
    r = client.delete(f'/api/instances/{inst_id}', **auth)
    assert r.status_code == 200, r.text


def test_delete_writes_a_secret_free_archive_with_all_rows_and_30_day_expiry():
    from fleet_manager.app import app
    from fleet_manager.models import DeletedInstanceArchive
    db, inst_id, auth = _setup(n_ops=3, n_backups=2)
    _delete(TestClient(app), inst_id, auth)
    db.expire_all()
    row = db.query(DeletedInstanceArchive).one()
    assert row.friendly_name == 'Archhome' and row.url_host == 'archhome.local:8123'
    assert row.operations_total == 3 and row.backups_total == 2
    assert len(json.loads(row.operations_json)) == 3 and len(json.loads(row.backups_json)) == 2
    blob = row.operations_json + row.backups_json + row.url_host
    assert 'LEAK-ME' not in blob and 'access_token' not in blob and 'synthetic' not in blob
    days = (row.expires_at - row.deleted_at).total_seconds() / 86400
    assert 29.99 < days < 30.01, days


def test_archive_is_not_capped_like_the_audit_snapshot():
    from fleet_manager.app import app
    from fleet_manager.models import DeletedInstanceArchive
    db, inst_id, auth = _setup(n_ops=150, n_backups=2)
    _delete(TestClient(app), inst_id, auth)
    db.expire_all()
    row = db.query(DeletedInstanceArchive).one()
    assert len(json.loads(row.operations_json)) == 150


def test_deleting_two_homes_or_the_same_id_twice_keeps_separate_archives():
    from fleet_manager.app import app
    from fleet_manager.models import DeletedInstanceArchive
    db, a, auth = _setup(name='Archone')
    b = _make_home(db, name='Archtwo'); db.commit()
    c = TestClient(app)
    _delete(c, a, auth); _delete(c, b, auth)
    db.expire_all()
    assert sorted(r.friendly_name for r in db.query(DeletedInstanceArchive).all()) == ['Archone', 'Archtwo']


def test_purge_removes_only_expired_archives():
    from fleet_manager.app import app
    from fleet_manager.models import DeletedInstanceArchive
    from fleet_manager.services.archive import purge_expired_archives
    db, a, auth = _setup(name='Archold')
    b = _make_home(db, name='Archnew'); db.commit()
    c = TestClient(app)
    _delete(c, a, auth); _delete(c, b, auth)
    old = db.query(DeletedInstanceArchive).filter_by(friendly_name='Archold').one()
    old.expires_at = now() - timedelta(seconds=1); db.commit()
    assert purge_expired_archives(db) == 1; db.commit()
    assert [r.friendly_name for r in db.query(DeletedInstanceArchive).all()] == ['Archnew']
    assert purge_expired_archives(db) == 0


def test_scheduler_cycle_purges_expired_archives(monkeypatch):
    import fleet_manager.app as appmod
    from fleet_manager.models import DeletedInstanceArchive
    db, a, auth = _setup(name='Archcyc')
    _delete(TestClient(appmod.app), a, auth)
    db.query(DeletedInstanceArchive).update({'expires_at': now() - timedelta(days=1)}); db.commit()
    appmod.run_schedule_cycle()
    db.expire_all()
    assert db.query(DeletedInstanceArchive).count() == 0


def test_archive_read_route_is_gated_and_returns_no_secrets():
    from fleet_manager.app import app
    db, a, auth = _setup()
    reader = _session(db, role='read_only', tag='ro')
    c = TestClient(app)
    _delete(c, a, auth)
    r = c.get('/api/deleted-instances', **auth)
    assert r.status_code == 200, r.text
    body = r.text
    assert 'Archhome' in body and 'LEAK-ME' not in body
    assert c.get('/api/deleted-instances', **reader).status_code == 200  # view_audit_history holders may read
    assert c.get('/api/deleted-instances').status_code == 401  # no session
