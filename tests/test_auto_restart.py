"""Fleet Manager clears a 'restart required' hold itself when queued work is waiting behind it, then the queue continues.
Core restart: automatic. Host reboot: only for homes that opted in (auto_host_reboot). Never a second send for the same hold."""
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, text
from test_bulk_repair import lab  # noqa: F401  (fixture)

from fleet_manager.models import AuditEvent, Instance, Operation
from fleet_manager.services import automation, bulk
from fleet_manager.services.reliability import OperationBlocked, create_operation, migrate_instance_columns

RESTART = {'domain': 'homeassistant', 'issue_id': 'restart_required'}
REBOOT = {'domain': 'hassio', 'issue_id': 'issue_system_reboot_required'}


@pytest.fixture
def ha(lab, monkeypatch):  # noqa: F811
    """Extends the shared fake Home Assistant with restart / reboot / repairs, recording everything that is sent."""
    log = SimpleNamespace(restart=[], reboot=[], order=[], repairs=[], repair_homes=None, down=0, fail_restart=False, repairs_unreadable=False, installed=set(), hold_seeded=False)
    A, original_post = lab.Adapter, lab.Adapter.post

    def post(self, path, payload):
        if path == '/api/services/homeassistant/restart':
            self.probe(); log.restart.append(self.iid); log.order.append('restart')
            if log.fail_restart:
                raise httpx.ReadTimeout('no answer')
            log.down = 1; return {}
        if path == '/api/services/update/install':
            log.installed.add(self.iid)
        return original_post(self, path, payload)

    def list_repairs(self):
        # These tests model flags the install itself raises: a home shows its flags only once an install was sent to it
        # (a flag already present before the install is covered by test_bulk_repair.py).
        self.probe()
        if log.repairs_unreadable:
            raise httpx.ConnectError('repairs unreadable')
        visible = (log.repair_homes is None or self.iid in log.repair_homes) and (self.iid in log.installed or log.hold_seeded)
        return list(log.repairs) if visible else []

    def test_connection(self):
        if log.down > 0:
            log.down -= 1; raise httpx.ConnectError('restarting')
        return {}

    def trigger_shutdown_automations(self, reason): log.order.append('stop')

    def host_reboot(self):
        log.reboot.append(self.iid); log.order.append('reboot'); log.down = 1; return {'ok': True}

    for fn in (post, list_repairs, test_connection, trigger_shutdown_automations, host_reboot):
        monkeypatch.setattr(A, fn.__name__, fn, raising=False)
    monkeypatch.setattr(automation, 'HOST_REBOOT_SETTLE_SECONDS', 0, raising=False)
    return log


def _iid(lab):  # noqa: F811
    with lab.factory() as db: return db.query(Instance).order_by(Instance.id).first().id


def _hold_directly(lab, iid):  # noqa: F811
    with lab.factory() as db:
        op = create_operation(db, kind='update_install', instance=db.get(Instance, iid), idempotency_key='hold:x', details={'dispatch_protocol': 2})
        op.status = 'action_required'; op.state = 'Installed — restart required'; db.commit(); return op.id


def _reason(lab, job, n=-1):  # noqa: F811
    return lab.summary(job)['results'][n]['reason'] or ''


def _run_to_hold(lab, ha, repairs=(RESTART,), items=(2,)):  # noqa: F811
    ids = lab.seed(items); job = lab.queue(ids)['job_id']; ha.repairs[:] = list(repairs)
    bulk.run_cycle(lab.factory); lab.finish(); return job


def test_a_restart_hold_with_queued_work_sends_exactly_one_core_restart_and_nothing_else(lab, ha):  # noqa: F811
    job = _run_to_hold(lab, ha)
    bulk.run_cycle(lab.factory)
    assert ha.restart == [_iid(lab)] and ha.reboot == [] and len(lab.posts) == 1
    assert _reason(lab, job).startswith('restarting_to_continue')
    with lab.factory() as db:
        assert db.get(Instance, _iid(lab)).connectivity_state == 'restarting'
        assert db.query(AuditEvent).filter(AuditEvent.action == 'auto_restart_requested').count() == 1
    bulk.run_cycle(lab.factory); bulk.run_cycle(lab.factory)
    assert len(ha.restart) == 1


def test_after_the_restart_clears_the_hold_the_rest_of_the_queue_continues_by_itself(lab, ha):  # noqa: F811
    job = _run_to_hold(lab, ha)
    bulk.run_cycle(lab.factory)                    # restart sent
    ha.repairs.clear()                              # Home Assistant came back with the repair gone
    for _ in range(8):
        lab.finish(); bulk.run_cycle(lab.factory)
    end = lab.summary(job)
    assert end['updated'] == end['selected'] == 2 and end['status'] == 'succeeded'
    assert len(ha.restart) == 1 and len(lab.posts) == 2


def test_if_the_restart_does_not_clear_the_hold_it_is_never_repeated_and_the_queue_is_blocked(lab, ha, monkeypatch):  # noqa: F811
    monkeypatch.setattr(automation, 'RESTART_CLEAR_GRACE_SECONDS', 0, raising=False)
    job = _run_to_hold(lab, ha)
    bulk.run_cycle(lab.factory)
    for _ in range(8):
        lab.finish(); bulk.run_cycle(lab.factory)
    assert len(ha.restart) == 1 and len(lab.posts) == 1
    assert _reason(lab, job) == 'restart_did_not_clear_hold' and lab.summary(job)['results'][-1]['status'] == 'blocked'


def test_a_restart_with_an_unknown_outcome_is_never_resent(lab, ha):  # noqa: F811
    ha.fail_restart = True
    job = _run_to_hold(lab, ha)
    for _ in range(5):
        bulk.run_cycle(lab.factory)
    assert len(ha.restart) == 1 and len(lab.posts) == 1
    assert lab.summary(job)['results'][-1]['status'] == 'blocked'
    with lab.factory() as db:
        assert db.query(Operation).filter(Operation.kind == 'repair_restart').one().status == 'outcome_unknown'


def test_a_host_reboot_needs_the_per_home_opt_in(lab, ha):  # noqa: F811
    job = _run_to_hold(lab, ha, repairs=(REBOOT,))
    for _ in range(3):
        bulk.run_cycle(lab.factory)
    assert ha.reboot == [] and ha.restart == [] and _reason(lab, job) == 'waiting_for_host_reboot_approval'
    with lab.factory() as db:
        db.get(Instance, _iid(lab)).auto_host_reboot = True; db.commit()
    bulk.run_cycle(lab.factory); bulk.run_cycle(lab.factory)
    assert ha.order == ['stop', 'reboot'] and ha.restart == []     # shutdown automations first, once, then one reboot


def test_unreadable_repairs_never_trigger_a_restart(lab, ha):  # noqa: F811
    ids = lab.seed((1,)); job = lab.queue(ids)['job_id']; _hold_directly(lab, _iid(lab)); ha.repairs_unreadable = True
    bulk.run_cycle(lab.factory); bulk.run_cycle(lab.factory)
    assert ha.restart == [] and ha.reboot == [] and _reason(lab, job) == 'restart_evidence_unavailable'


def test_a_hold_that_home_assistant_no_longer_reports_just_waits_for_verification(lab, ha):  # noqa: F811
    ids = lab.seed((1,)); job = lab.queue(ids)['job_id']; _hold_directly(lab, _iid(lab)); ha.repairs[:] = []
    bulk.run_cycle(lab.factory)
    assert ha.restart == [] and _reason(lab, job) == 'waiting_for_restart_clearance'


def test_no_restart_when_nothing_is_queued_behind_the_hold(lab, ha):  # noqa: F811
    _run_to_hold(lab, ha, items=(1,))
    for _ in range(3):
        bulk.run_cycle(lab.factory)
    assert ha.restart == [] and ha.reboot == []


def test_another_home_keeps_progressing_while_one_home_restarts(lab, ha):  # noqa: F811
    ids = lab.seed((2, 2)); lab.queue(ids)
    with lab.factory() as db: homes = [i.id for i in db.query(Instance).order_by(Instance.id)]
    ha.repairs[:] = [RESTART]; ha.repair_homes = {homes[0]}
    bulk.run_cycle(lab.factory); lab.finish(); bulk.run_cycle(lab.factory)
    assert ha.restart == [homes[0]]
    assert sorted(i for i, _ in lab.posts).count(homes[1]) == 2        # home 2 finished both without waiting for home 1's restart


def test_a_restart_hold_does_not_block_the_restart_operation_but_any_other_unresolved_operation_still_does(lab):  # noqa: F811
    lab.seed((1,)); iid = _iid(lab)
    hold = _hold_directly(lab, iid)
    for kind in ('repair_restart', 'repair_reboot'):
        with lab.factory() as db:                      # a fresh session each time; the probe operation is discarded, never committed
            probe = create_operation(db, kind=kind, instance=db.get(Instance, iid), idempotency_key=f'{kind}:ok', details={'dispatch_protocol': 2})
            assert probe.status == 'queued'
            db.delete(probe); db.commit()   # pysqlite savepoints commit early, so remove the probe explicitly instead of rolling back
    with lab.factory() as db:
        inst = db.get(Instance, iid)
        db.get(Operation, hold).status = 'outcome_unknown'; db.commit()
        with pytest.raises(OperationBlocked):
            create_operation(db, kind='repair_restart', instance=inst, idempotency_key='repair_restart:blocked', details={'dispatch_protocol': 2})


def test_auto_host_reboot_defaults_off_and_is_added_to_existing_databases(tmp_path):
    e = create_engine(f'sqlite:///{tmp_path}/old.db')
    with e.begin() as c:
        c.execute(text('CREATE TABLE instances (id INTEGER PRIMARY KEY, sync_budget_seconds INTEGER, backup_availability VARCHAR(40))'))
        c.execute(text('INSERT INTO instances (id) VALUES (1)'))
    migrate_instance_columns(e)
    with e.begin() as c:
        assert c.execute(text('SELECT auto_host_reboot FROM instances WHERE id=1')).scalar() == 0


def test_the_instance_api_reports_and_updates_auto_host_reboot():
    from test_stress_new_code import _admin, _client_call, _cleanup_users
    from fleet_manager.db import Base, SessionLocal, engine
    Base.metadata.create_all(engine); sess = _admin('ahr')
    with SessionLocal() as db:
        inst = Instance(friendly_name='AutoRb', url='http://ar.local'); db.add(inst); db.commit(); iid = inst.id
    try:
        listed = _client_call(sess, 'GET', '/api/instances').json()
        assert next(i for i in listed if i['id'] == iid)['auto_host_reboot'] is False
        r = _client_call(sess, 'PATCH', f'/api/instances/{iid}', json={'auto_host_reboot': True})
        assert r.status_code == 200 and r.json()['auto_host_reboot'] is True
        r = _client_call(sess, 'PATCH', f'/api/instances/{iid}', json={'friendly_name': 'AutoRb2'})
        assert r.json()['auto_host_reboot'] is True                       # an unrelated edit does not reset the opt-in
    finally:
        with SessionLocal() as db:
            db.query(AuditEvent).filter(AuditEvent.instance_id == iid).delete(synchronize_session=False)
            db.query(Instance).filter(Instance.id == iid).delete(synchronize_session=False); db.commit()
        _cleanup_users('stress-')
