"""Regression: reconciliation must not overwrite an operation transition made while it was talking to HA."""
from datetime import timedelta

import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, Operation
from fleet_manager.services.reliability import create_operation, migrate_operation_columns, now, reconcile_operation


@pytest.fixture(autouse=True)
def _leave_no_rows():
    yield
    db = SessionLocal()
    try:
        db.query(Operation).delete()
        db.query(Instance).filter(Instance.friendly_name.like('Fence%')).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _op(tag, status='reconnecting', expired=False, details=None):
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    db = SessionLocal()
    inst = Instance(friendly_name=f'Fence{tag}', url=f'http://fence{tag}.local')
    db.add(inst); db.flush()
    op = create_operation(db, kind='restart', instance=inst, details=details or {'disconnect_observed': True})
    op.status = status; op.state = status
    if expired:
        op.deadline_at = now() - timedelta(minutes=5)
    db.commit()
    return db, op.id, inst


class _Adapter:
    def __init__(self, during, raises=False):
        self.during, self.raises = during, raises
    def test_connection(self):
        self.during()
        if self.raises:
            raise RuntimeError('ha unreachable')
        return {'ok': True}


def _other_session_sets(op_id, status):
    def run():
        other = SessionLocal()
        try:
            o = other.get(Operation, op_id)
            o.status = status; o.state = status; o.ended_at = now()
            other.commit()
        finally:
            other.close()
    return run


@pytest.mark.parametrize('final', ['succeeded', 'failed'])
def test_reconcile_does_not_overwrite_concurrent_terminal_transition(final):
    db, op_id, _ = _op(f'term-{final}', expired=True)
    op = db.get(Operation, op_id)
    reconcile_operation(db, op, adapter=_Adapter(_other_session_sets(op_id, final), raises=True))
    db.commit()
    check = SessionLocal()
    try:
        assert check.get(Operation, op_id).status == final, 'reconciliation clobbered a transition made while it was waiting on HA'
    finally:
        check.close(); db.close()


def test_reconcile_still_resolves_an_untouched_operation():
    db, op_id, _ = _op('plain', expired=True)
    op = db.get(Operation, op_id)
    reconcile_operation(db, op, adapter=_Adapter(lambda: None, raises=True))
    db.commit()
    assert db.get(Operation, op_id).status == 'outcome_unknown'
    db.close()
