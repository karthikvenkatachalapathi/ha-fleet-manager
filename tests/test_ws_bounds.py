"""Regression: every websocket receive must be bounded; a silent home must not hang the caller."""
import json
import pytest

from fleet_manager.services import ha_adapter
from fleet_manager.services.ha_adapter import HomeAssistantAdapter


class _Inst:
    url = 'http://ha.example.local:8123'
    id = 1


class FakeWS:
    def __init__(self, script, recv_timeouts, silent_after=None):
        self.script, self.recv_timeouts, self.silent_after = list(script), recv_timeouts, silent_after
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def send(self, data): pass
    def recv(self, timeout=None):
        self.recv_timeouts.append(timeout)
        if not self.script:
            if timeout is None:
                raise AssertionError('recv() with no timeout on a silent peer would block forever')
            raise TimeoutError('no message within timeout')
        return json.dumps(self.script.pop(0))


def _adapter(monkeypatch, script, timeouts):
    monkeypatch.setattr(ha_adapter, 'resolve_host', lambda host: ['192.0.2.10'])
    monkeypatch.setattr(ha_adapter, 'connect', lambda *a, **k: FakeWS(script, timeouts))
    return HomeAssistantAdapter(_Inst(), 'synthetic-token')


def test_every_recv_has_a_timeout(monkeypatch):
    timeouts = []
    a = _adapter(monkeypatch, [{'type': 'auth_required'}, {'type': 'auth_ok'}, {'id': 1, 'success': True, 'result': {'ok': 1}}], timeouts)
    assert a.websocket_command('config/entity_registry/list') == {'ok': 1}
    assert len(timeouts) == 3 and all(t is not None and t > 0 for t in timeouts), f'unbounded recv timeouts: {timeouts}'


@pytest.mark.parametrize('answered', [0, 1, 2])
def test_silent_peer_raises_instead_of_hanging(monkeypatch, answered):
    timeouts = []
    script = [{'type': 'auth_required'}, {'type': 'auth_ok'}][:answered]
    a = _adapter(monkeypatch, script, timeouts)
    with pytest.raises(TimeoutError):
        a.websocket_command('config/entity_registry/list')
