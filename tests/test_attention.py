"""GET /api/attention: a prioritised, per-home list of what needs a human, computed from the database only."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, Operation, Session as AppSession, UpdateRecord, User
from fleet_manager.services.reliability import create_operation, migrate_operation_columns, now

PREFIX = 'attn-'


@pytest.fixture
def world():
    from fleet_manager.app import app, create_session, ph, startup_init
    startup_init()
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    db = SessionLocal()

    def user(name, role):
        u = User(email=f'{PREFIX}{name}@example.local', username=f'{PREFIX}{name}', password_hash=ph.hash('x' * 14), role=role)
        db.add(u)
        db.flush()
        s = create_session(db, u)
        db.commit()
        return {'cookies': {'hafm_session': s.id}, 'headers': {'x-csrf-token': s.csrf_token}}

    def home(name, **kw):
        i = Instance(friendly_name=f'Attn {name}', url=f'http://attn-{name}.local', connectivity_state='online',
                     health_state='healthy', backup_compliance_state='current', **kw)
        db.add(i)
        db.flush()
        return i

    def update(inst, **kw):
        vals = dict(instance_id=inst.id, entity_id=f'update.{kw.pop("eid", "x")}', component='Thing', installation_state='available', skip_state='none')
        vals.update(kw)
        r = UpdateRecord(**vals)
        db.add(r)
        db.flush()
        return r

    def op(inst, status, protocol=2, age_hours=0, kind='update_install'):
        o = create_operation(db, kind=kind, instance=inst, details={'dispatch_protocol': 2} if protocol else {})
        o.status = status
        o.state = status
        o.deadline_at = now() - timedelta(hours=age_hours)
        db.flush()
        return o

    ctx = dict(db=db, client=TestClient(app), admin=user('admin', 'admin'), maint=user('maint', 'maintainer'),
               ro=user('ro', 'read_only'), home=home, update=update, op=op)
    yield ctx
    db.rollback()
    db.query(Operation).filter(Operation.instance_id.in_(db.query(Instance.id).filter(Instance.friendly_name.like('Attn %')))).delete(synchronize_session=False)
    db.query(UpdateRecord).filter(UpdateRecord.instance_id.in_(db.query(Instance.id).filter(Instance.friendly_name.like('Attn %')))).delete(synchronize_session=False)
    db.query(Instance).filter(Instance.friendly_name.like('Attn %')).delete(synchronize_session=False)
    ids = [u.id for u in db.query(User).filter(User.email.like(f'{PREFIX}%')).all()]
    db.query(AppSession).filter(AppSession.user_id.in_(ids)).delete(synchronize_session=False)
    db.query(User).filter(User.id.in_(ids)).delete(synchronize_session=False)
    db.commit()
    db.close()


def items(w, who='admin'):
    w['db'].commit()
    r = w['client'].get('/api/attention', **w[who])
    assert r.status_code == 200, r.text
    return r.json()['items']


def mine(rows, kind=None):
    out = [i for i in rows if 'Attn ' in (i.get('title', '') + i.get('detail', ''))]
    return [i for i in out if kind is None or i['kind'] == kind]


def test_a_quiet_fleet_has_nothing_for_these_homes(world):
    world['home']('calm')
    assert mine(items(world)) == []


def test_offline_home_is_high_priority_and_points_at_instances(world):
    h = world['home']('down')
    h.connectivity_state = 'offline'
    [it] = mine(items(world), 'offline')
    assert it['severity'] == 'high' and 'Attn down' in it['title'] and it['page'] == 'Settings' and it['instance_id'] == h.id


@pytest.mark.parametrize('state,sev', [('warning', 'medium'), ('critical', 'high')])
def test_unhealthy_online_home(world, state, sev):
    h = world['home']('sick')
    h.health_state = state
    [it] = mine(items(world), 'unhealthy')
    assert it['severity'] == sev


def test_updates_needing_review_are_separated_from_plain_available_ones(world):
    h = world['home']('upd')
    world['update'](h, eid='a')                                              # plain
    world['update'](h, eid='b', breaking_state=True)                         # review
    world['update'](h, eid='c', manual_action_required=True)                 # review
    world['update'](h, eid='d', approval_state='required')                   # review
    world['update'](h, eid='e', skip_state='skipped')                        # ignored
    world['update'](h, eid='f', installation_state='current')                # ignored
    rows = items(world)
    [review] = mine(rows, 'updates_review')
    [plain] = mine(rows, 'updates_available')
    assert review['count'] == 3 and review['severity'] == 'high' and review['page'] == 'Updates'
    assert plain['count'] == 1 and plain['severity'] == 'low'


def test_snoozed_updates_are_not_nagging(world):
    h = world['home']('snooze')
    world['update'](h, eid='a', snooze_until=now() + timedelta(days=1))
    world['update'](h, eid='b', snooze_until=now() - timedelta(days=1))      # snooze over: counts again
    [plain] = mine(items(world), 'updates_available')
    assert plain['count'] == 1


def test_recent_held_operations_need_attention_but_old_legacy_ones_do_not(world):
    h = world['home']('held')
    world['op'](h, 'action_required', protocol=2, age_hours=1)
    h2 = world['home']('old')
    world['op'](h2, 'outcome_unknown', protocol=0, age_hours=24 * 60, kind='update_install')   # months-old legacy row
    rows = items(world)
    held = mine(rows, 'held_operations')
    assert [i['instance_id'] for i in held] == [h.id] and held[0]['severity'] == 'high' and held[0]['page'] == 'Recent activity'
    assert not [i for i in mine(rows) if i.get('instance_id') == h2.id]


def test_durable_holds_never_age_out(world):
    h = world['home']('durable')
    world['op'](h, 'outcome_unknown', protocol=2, age_hours=24 * 90)
    assert len(mine(items(world), 'held_operations')) == 1


def test_backup_state_is_low_priority_and_only_when_not_current(world):
    h = world['home']('bk')
    h.backup_compliance_state = 'unknown'
    world['home']('bk-ok')
    [it] = mine(items(world), 'backup')
    assert it['severity'] == 'low' and it['instance_id'] == h.id


def test_items_are_sorted_most_urgent_first(world):
    a = world['home']('sort-a'); a.backup_compliance_state = 'unknown'
    b = world['home']('sort-b'); b.connectivity_state = 'offline'
    c = world['home']('sort-c'); c.health_state = 'warning'
    order = [i['severity'] for i in mine(items(world))]
    rank = {'high': 0, 'medium': 1, 'low': 2}
    assert order == sorted(order, key=lambda v: rank[v]) and order[0] == 'high' and order[-1] == 'low'


def test_every_item_is_well_formed_and_has_a_stable_id(world):
    h = world['home']('shape'); h.connectivity_state = 'offline'
    for it in items(world):
        assert {'id', 'kind', 'severity', 'title', 'detail', 'page', 'count'} <= set(it)
        assert it['severity'] in ('high', 'medium', 'low') and isinstance(it['count'], int) and it['count'] >= 1
    ids = [i['id'] for i in items(world)]
    assert len(ids) == len(set(ids))


def test_requires_a_session_and_view_permission(world):
    world['client'].cookies.clear()
    assert world['client'].get('/api/attention').status_code == 401


def test_no_secrets_or_urls_leak_into_items(world):
    h = world['home']('leak'); h.connectivity_state = 'offline'
    text = str(items(world))
    assert 'attn-leak.local' not in text and 'http://' not in text and 'https://' not in text
