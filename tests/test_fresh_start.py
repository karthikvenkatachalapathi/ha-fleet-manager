"""Fresh-start endpoint, readable Home Assistant errors, and the 15-minute home check."""
import httpx
import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, Notification, Operation, Schedule, Session as AppSession, User
from fleet_manager.services.reliability import create_operation, migrate_operation_columns, safe_exception_message

PREFIX = 'fresh-'


@pytest.fixture
def world():
    from fleet_manager.app import app, create_session, ph, startup_init
    startup_init()
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    db = SessionLocal()

    def user(name, role):
        u = User(email=f'{PREFIX}{name}@example.local', username=f'{PREFIX}{name}', password_hash=ph.hash('x' * 14), role=role)
        db.add(u); db.flush()
        s = create_session(db, u); db.commit()
        return {'cookies': {'hafm_session': s.id}, 'headers': {'x-csrf-token': s.csrf_token}}

    home = Instance(friendly_name='Fresh Home', url='http://fresh.local', connectivity_state='online', health_state='healthy', backup_compliance_state='current')
    db.add(home); db.flush()
    ctx = dict(db=db, client=TestClient(app), admin=user('admin', 'admin'), maint=user('maint', 'maintainer'), home=home)
    yield ctx
    db.rollback()
    fresh = db.query(Instance.id).filter(Instance.friendly_name.like('Fresh Home%'))
    db.query(Operation).filter(Operation.instance_id.in_(fresh)).delete(synchronize_session=False)
    db.query(Notification).filter(Notification.title.like('fresh-%')).delete(synchronize_session=False)
    db.query(Instance).filter(Instance.friendly_name.like('Fresh Home%')).delete(synchronize_session=False)
    ids = [u.id for u in db.query(User).filter(User.email.like(f'{PREFIX}%')).all()]
    db.query(AppSession).filter(AppSession.user_id.in_(ids)).delete(synchronize_session=False)
    db.query(User).filter(User.id.in_(ids)).delete(synchronize_session=False)
    db.commit(); db.close()


def _op(ctx, kind, status, **kw):
    home = Instance(friendly_name='Fresh Home ' + str(ctx['db'].query(Instance).count()) + status, url='http://fresh2.local', connectivity_state='online', health_state='healthy', backup_compliance_state='current')
    ctx['db'].add(home); ctx['db'].flush()
    o = create_operation(ctx['db'], kind=kind, instance=home, details={})
    o.status = status; o.state = status
    for k, v in kw.items():
        setattr(o, k, v)
    ctx['db'].commit()
    return o.id


def test_clear_errors_dismisses_failed_and_unconfirmed_but_not_running_or_successful(world, monkeypatch):
    import fleet_manager.app as appmod
    monkeypatch.setattr(appmod, 'HAAdapter', lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not contact a home')), raising=False)
    failed = _op(world, 'backup_create', 'failed', error_message='x')
    unknown = _op(world, 'update_install', 'outcome_unknown')
    running = _op(world, 'update_install', 'running')
    done = _op(world, 'backup_create', 'succeeded')
    world['db'].add(Notification(title='fresh-1', body='m', severity='warning', status='open')); world['db'].commit()
    r = world['client'].post('/api/operations/clear-errors', json={}, **world['admin'])
    assert r.status_code == 200, r.text
    assert r.json()['operations'] >= 2 and r.json()['notifications'] >= 1
    world['db'].expire_all()
    by = {o.id: o for o in world['db'].query(Operation).filter(Operation.id.in_([failed, unknown, running, done]))}
    assert by[failed].error_code == 'operator_resolved' and by[failed].error_message is None
    assert by[unknown].error_code == 'operator_resolved' and by[unknown].status == 'failed'
    assert by[running].status == 'running' and by[done].status == 'succeeded'
    # running it again changes nothing
    again = world['client'].post('/api/operations/clear-errors', json={}, **world['admin']).json()
    assert again['operations'] == 0


def test_clear_errors_is_admin_only(world):
    r = world['client'].post('/api/operations/clear-errors', json={}, **world['maint'])
    assert r.status_code == 403
    assert world['client'].post('/api/operations/clear-errors', json={}).status_code in (401, 403)


@pytest.mark.parametrize('status,needle', [(409, 'busy'), (401, 'access token'), (404, 'does not offer'), (503, 'internal error')])
def test_http_errors_say_what_they_mean_without_echoing_the_payload(status, needle):
    req = httpx.Request('POST', 'http://secret-host.local/api/x?token=abc')
    exc = httpx.HTTPStatusError('boom token=abc', request=req, response=httpx.Response(status, request=req, text='secret body'))
    msg = safe_exception_message(exc)
    assert needle in msg and str(status) in msg
    assert 'secret' not in msg and 'abc' not in msg and 'HTTPStatusError' not in msg


def test_startup_installs_a_15_minute_read_only_home_check():
    from fleet_manager.app import startup_init
    startup_init()
    db = SessionLocal()
    try:
        rows = db.query(Schedule).filter(Schedule.kind == 'update_discovery').all()
        assert rows and rows[0].cron == 'every 15m' and rows[0].enabled
        startup_init()
        assert db.query(Schedule).filter(Schedule.kind == 'update_discovery').count() == len(rows)
    finally:
        db.close()


def test_home_cards_say_why(world):
    from fleet_manager.app import build_attention
    from fleet_manager.models import UpdateRecord
    home = world['home']
    home.health_state = 'warning'; home.backup_compliance_state = 'unknown'
    world['db'].add(UpdateRecord(instance_id=home.id, entity_id='update.core', component='Home Assistant Core', category='Core',
                                 installation_state='available', skip_state='none', critical_state=True))
    world['db'].commit()
    try:
        items = {i['kind']: i for i in build_attention(world['db'], None) if i['instance_id'] == home.id}
        assert 'important update' in items['unhealthy']['detail'] and 'Home Assistant Core' in items['unhealthy']['detail']
        assert items['unhealthy']['page'] == 'Updates' and 'Open the instance' not in items['unhealthy']['detail']
        assert items['backup']['page'] == 'Backups' and 'Open Backups' in items['backup']['detail']
    finally:
        world['db'].query(UpdateRecord).filter(UpdateRecord.instance_id == home.id).delete(); world['db'].commit()
