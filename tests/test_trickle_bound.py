"""Regression: httpx timeouts are per-read, so a home that trickles bytes forever escaped the per-home budget.
Uses a real localhost socket (no Home Assistant is contacted)."""
import socket
import threading
import time

import pytest

from fleet_manager.services import ha_adapter
from fleet_manager.services.ha_adapter import HomeAssistantAdapter, home_budget


@pytest.fixture
def trickler():
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(4)
    stop = threading.Event()

    def serve():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=handle, args=(c,), daemon=True).start()

    def handle(c):
        try:
            c.recv(4096)
            c.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n')
            for _ in range(1000):
                if stop.is_set():
                    break
                c.sendall(b' ')
                time.sleep(0.25)
        except OSError:
            pass
        finally:
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    yield srv.getsockname()[1]
    stop.set()
    srv.close()


def _adapter(port, monkeypatch):
    class Inst:
        id = 1
        url = f'http://127.0.0.1:{port}'
        friendly_name = 'trickle'

    monkeypatch.setattr(ha_adapter, 'resolve_host', lambda host: ['127.0.0.1'])
    a = HomeAssistantAdapter.__new__(HomeAssistantAdapter)
    a.instance, a.base, a.token = Inst, Inst.url, 'synthetic'
    a.host = '127.0.0.1'
    return a


def test_a_trickling_home_cannot_outlive_its_budget(trickler, monkeypatch):
    a = _adapter(trickler, monkeypatch)
    start = time.monotonic()
    with pytest.raises(Exception):
        with home_budget(2):
            a.get('/api/states')
    elapsed = time.monotonic() - start
    assert elapsed < 5, f'a 2s budget let a trickling home hold the call for {elapsed:.1f}s'


def test_a_trickling_home_is_cut_off_even_without_an_explicit_budget(trickler, monkeypatch):
    """The default per-call timeout (20s for GET) must be a total cap, not a per-read gap. Use a short one."""
    a = _adapter(trickler, monkeypatch)
    monkeypatch.setattr(ha_adapter, 'DEFAULT_GET_TIMEOUT', 2, raising=False)
    start = time.monotonic()
    with pytest.raises(Exception):
        a.get('/api/states')
    assert time.monotonic() - start < 6
