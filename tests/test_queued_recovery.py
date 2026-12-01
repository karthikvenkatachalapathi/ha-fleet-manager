"""A durable intent ('queued') that survives a process restart never reached a confirmed send: the process that
owned the send is gone and HA may or may not have received it. Startup must hold it as outcome_unknown (never
re-send, never imply 'reconnecting'), while an operation that is genuinely in flight is left alone."""
import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, Operation
from datetime import timedelta

from fleet_manager.services.reliability import create_operation, migrate_operation_columns, now, reconcile_startup


@pytest.fixture(autouse=True)
def _clean():
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    yield
    db = SessionLocal()
    db.query(Operation).delete()
    db.query(Instance).filter(Instance.friendly_name.like('QRec%')).delete(synchronize_session=False)
    db.commit()
    db.close()


class Healthy:
    posts = 0
    def test_connection(self):
        return {'ok': True}
    def post(self, *a, **k):
        Healthy.posts += 1
    def get(self, *a, **k):
        return {}


def _queued(kind, protocol=2, tag='a', age=300):
    db = SessionLocal()
    inst = Instance(friendly_name=f'QRec{tag}', url=f'http://qrec{tag}.local')
    db.add(inst); db.flush()
    details = {'dispatch_protocol': protocol} if protocol else {}
    op = create_operation(db, kind=kind, instance=inst, details=details)
    op.updated_at = now() - timedelta(seconds=age)
    db.commit()
    oid = op.id
    db.close()
    return oid


def _status(oid):
    db = SessionLocal()
    try:
        o = db.get(Operation, oid)
        return o.status, o.error_code, o.ended_at
    finally:
        db.close()


@pytest.mark.parametrize('kind', ['restart', 'repair_restart', 'repair_reboot'])
def test_a_queued_intent_found_at_startup_is_held_as_outcome_unknown(kind):
    oid = _queued(kind, tag=kind)
    db = SessionLocal()
    Healthy.posts = 0
    reconcile_startup(db, adapter_factory=lambda iid: Healthy())
    db.close()
    status, code, ended = _status(oid)
    assert status == 'outcome_unknown' and code == 'dispatch_not_confirmed' and ended is not None
    assert Healthy.posts == 0, 'startup must never re-send an intent'


def test_a_just_queued_intent_is_left_alone_because_its_send_may_be_in_flight():
    """reconcile_startup also runs on every scheduler cycle; it must not claim a request that is mid-send."""
    oid = _queued('restart', tag='fresh', age=3)
    db = SessionLocal()
    reconcile_startup(db, adapter_factory=lambda iid: Healthy())
    db.close()
    assert _status(oid)[1] != 'dispatch_not_confirmed'
    assert _status(oid)[0] == 'queued' or _status(oid)[0] == 'reconnecting'


def test_the_hold_blocks_a_new_restart_for_that_home():
    from fleet_manager.services.reliability import OperationBlocked
    oid = _queued('restart', tag='block')
    db = SessionLocal()
    reconcile_startup(db, adapter_factory=lambda iid: Healthy())
    inst = db.get(Operation, oid).instance_id
    with pytest.raises((OperationBlocked, ValueError)):
        create_operation(db, kind='backup_create', instance=db.get(Instance, inst), details={'dispatch_protocol': 2})
    db.close()


def test_legacy_queued_rows_without_the_protocol_are_not_newly_frozen():
    oid = _queued('restart', protocol=None, tag='legacy')
    db = SessionLocal()
    reconcile_startup(db, adapter_factory=lambda iid: Healthy())
    db.close()
    assert _status(oid)[0] != 'outcome_unknown' or _status(oid)[1] != 'dispatch_not_confirmed'


def test_other_active_states_keep_their_existing_reconciliation():
    oid = _queued('restart', tag='restarting')
    db = SessionLocal()
    o = db.get(Operation, oid); o.status = 'restarting'; o.state = 'restarting'
    db.commit()
    reconcile_startup(db, adapter_factory=lambda iid: Healthy())
    db.close()
    assert _status(oid)[1] != 'dispatch_not_confirmed'
