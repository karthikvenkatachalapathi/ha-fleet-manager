"""Regression: an ambiguous host-reboot outcome must never trigger another reboot endpoint."""
import httpx
import pytest
from fleet_manager.models import Instance
from fleet_manager.services import ha_adapter as hamod


def _adapter(monkeypatch, behaviours):
    monkeypatch.setattr(hamod, 'resolve_host', lambda host: ['127.0.0.1'])
    monkeypatch.setattr('fleet_manager.services.api_policy.assert_live_access', lambda *a, **k: None)
    calls = []

    class Resp:
        status_code = 200
        text = '{}'
        def raise_for_status(self): pass
        def json(self): return {}

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, headers=None, json=None):
            calls.append(url)
            b = behaviours[len(calls) - 1] if len(calls) <= len(behaviours) else Resp()
            if isinstance(b, Exception):
                raise b
            return b
    monkeypatch.setattr(hamod.httpx, 'Client', FakeClient)
    return hamod.HomeAssistantAdapter(Instance(id=1, friendly_name='T', url='http://ha.local'), 'tok'), calls, Resp


@pytest.mark.parametrize('exc', [httpx.ReadTimeout('t'), httpx.RemoteProtocolError('closed'), httpx.ReadError('reset')])
def test_ambiguous_failure_does_not_try_another_reboot_endpoint(monkeypatch, exc):
    adapter, calls, _ = _adapter(monkeypatch, [exc])
    with pytest.raises(Exception):
        adapter.host_reboot()
    assert len(calls) == 1, f'reboot was re-sent to other endpoints after an ambiguous outcome: {calls}'


def test_definite_rejection_may_try_next_endpoint(monkeypatch):
    class Rej:
        status_code = 404
        text = ''
        def raise_for_status(self):
            raise httpx.HTTPStatusError('nf', request=httpx.Request('POST', 'http://x'), response=httpx.Response(404))
        def json(self): return {}
    adapter, calls, Resp = _adapter(monkeypatch, [Rej()])
    result = adapter.host_reboot()
    assert len(calls) == 2 and result['ok'] is True


@pytest.mark.parametrize('status', [500, 502, 504])
def test_server_error_is_ambiguous_and_not_retried(monkeypatch, status):
    class Err:
        status_code = status
        text = ''
        def raise_for_status(self):
            raise httpx.HTTPStatusError('e', request=httpx.Request('POST', 'http://x'), response=httpx.Response(status))
        def json(self): return {}
    adapter, calls, _ = _adapter(monkeypatch, [Err()])
    with pytest.raises(Exception):
        adapter.host_reboot()
    assert len(calls) == 1
