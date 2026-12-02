"""Regression: only a real connectivity loss counts as 'the home restarted'. An auth failure, redirect
refusal or other error is not restart evidence and must never let a restart verify as succeeded."""
import json
import httpx
import pytest

from fleet_manager.db import Base, SessionLocal, engine
from fleet_manager.models import Instance, now
from fleet_manager.services.reliability import create_operation, migrate_operation_columns, reconcile_operation


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    migrate_operation_columns(engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback(); session.close()


def _restarting(db, key):
    inst = Instance(friendly_name=f'Disc{key}', url=f'http://disc{key}.local')
    db.add(inst); db.flush()
    op = create_operation(db, kind='restart', instance=inst, idempotency_key=key, deadline_seconds=600)
    op.status = 'restarting'; op.state = 'restarting'; db.flush()
    return op


def _adapter(first_error):
    class Adapter:
        def __init__(self): self.calls = 0
        def test_connection(self):
            self.calls += 1
            if self.calls == 1:
                raise first_error
            return {'config': {'version': '2026.1'}}
    return Adapter()


def _status_error(code):
    req = httpx.Request('GET', 'http://x.local/api/config')
    return httpx.HTTPStatusError('boom', request=req, response=httpx.Response(code, request=req))


@pytest.mark.parametrize('error', [
    PermissionError('Authentication failed'),
    ValueError('DNS lookup failed'),
    RuntimeError('Redirects are not followed to protect credentials'),
    KeyError('config'),
    _status_error(401),
    _status_error(404),
], ids=['auth', 'dns', 'redirect', 'keyerror', 'http401', 'http404'])
def test_non_connectivity_errors_are_not_restart_evidence(db, error):
    op = _restarting(db, f'bad-{type(error).__name__}')
    adapter = _adapter(error)
    reconcile_operation(db, op, adapter=adapter, now_value=now())
    reconcile_operation(db, op, adapter=adapter, now_value=now())
    assert op.status != 'succeeded', f'{error!r} was accepted as proof the home restarted'
    assert json.loads(op.details_json).get('disconnect_observed') is not True


@pytest.mark.parametrize('error', [
    TimeoutError('timed out'),
    ConnectionRefusedError('refused'),
    httpx.ConnectError('refused'),
    httpx.ReadTimeout('slow'),
    _status_error(502),
    _status_error(503),
], ids=['timeout', 'refused', 'httpx-connect', 'httpx-readtimeout', 'http502', 'http503'])
def test_real_connectivity_loss_still_verifies_a_restart(db, error):
    op = _restarting(db, f'good-{type(error).__name__}')
    adapter = _adapter(error)
    reconcile_operation(db, op, adapter=adapter, now_value=now())
    assert op.status == 'reconnecting'
    reconcile_operation(db, op, adapter=adapter, now_value=now())
    assert op.status == 'succeeded'
