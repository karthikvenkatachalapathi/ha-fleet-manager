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


# ---- early-return paths (review of 5004994 blocked on these): the fence must cover every status write ----

def _final_status(db, op_id):
    check = SessionLocal()
    try:
        return check.get(Operation, op_id).status
    finally:
        check.close()


def test_early_return_restart_not_expired_does_not_overwrite_concurrent_success():
    """Deadline not reached + probe fails: old code set `reconnecting` and returned before the fence."""
    db, op_id, _ = _op('early-restart', status='restarting', expired=False)
    op = db.get(Operation, op_id)
    reconcile_operation(db, op, adapter=_Adapter(_other_session_sets(op_id, 'succeeded'), raises=True))
    db.commit()
    assert _final_status(db, op_id) == 'succeeded'
    db.close()


class _StateAdapter:
    def __init__(self, during, state):
        self.during, self.state = during, state
    def get(self, path):
        self.during()
        return self.state


def test_early_return_update_install_in_progress_does_not_overwrite_concurrent_failure():
    details = {'entity_id': 'update.core', 'target_version': '2026.12.0'}
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    db = SessionLocal()
    inst = Instance(friendly_name='Fence-upd', url='http://fence-upd.local')
    db.add(inst); db.flush()
    op = create_operation(db, kind='update_install', instance=inst, details=details)
    op.status = 'reconnecting'; op.state = 'reconnecting'
    db.commit()
    state = {'state': 'installing', 'attributes': {'in_progress': True, 'installed_version': '2026.11.0'}}
    reconcile_operation(db, db.get(Operation, op.id), adapter=_StateAdapter(_other_session_sets(op.id, 'failed'), state))
    db.commit()
    assert _final_status(db, op.id) == 'failed'
    db.close()


def test_early_return_still_works_when_nothing_else_moved():
    db, op_id, _ = _op('early-plain', status='restarting', expired=False)
    op = db.get(Operation, op_id)
    reconcile_operation(db, op, adapter=_Adapter(lambda: None, raises=True))
    db.commit()
    assert _final_status(db, op_id) == 'reconnecting'
    db.close()


def test_a_lost_race_also_discards_the_probe_evidence_it_had_staged():
    """Details staged before the fence must not be written over the winner's record."""
    db, op_id, _ = _op('early-details', status='restarting', expired=False)
    op = db.get(Operation, op_id)
    reconcile_operation(db, op, adapter=_Adapter(_other_session_sets(op_id, 'succeeded'), raises=True))
    db.commit()
    check = SessionLocal()
    try:
        assert 'last_probe_error' not in (check.get(Operation, op_id).details_json or '')
    finally:
        check.close(); db.close()
