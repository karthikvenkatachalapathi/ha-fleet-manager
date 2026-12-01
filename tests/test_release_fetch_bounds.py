"""Release-note fetch: only web ports, and a hard wall-clock cap (httpx timeouts are per read, so a trickle evades them)."""
import socket
import threading
import time

import pytest

from fleet_manager.services import automation


@pytest.mark.parametrize('url', ['https://github.com:22/x', 'http://github.com:25/x', 'https://github.com:6379/x', 'http://github.com:8123/x'])
def test_non_web_ports_are_refused(url, monkeypatch):
    monkeypatch.setattr('socket.getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('140.82.112.3', 0))])
    assert automation._public_release_url(url) is False


@pytest.mark.parametrize('url', ['https://github.com/a/b', 'http://github.com/a', 'https://github.com:443/a', 'http://github.com:80/a'])
def test_normal_web_urls_still_work(url, monkeypatch):
    monkeypatch.setattr('socket.getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('140.82.112.3', 0))])
    assert automation._public_release_url(url) is True


def test_a_trickling_release_server_cannot_hold_the_fetch(monkeypatch):
    srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(2); port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            def h(c=c):
                try:
                    c.recv(4096)
                    c.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 100000\r\n\r\n')
                    for _ in range(400):
                        if stop.is_set(): break
                        c.sendall(b'x'); time.sleep(0.25)
                except OSError:
                    pass
                finally:
                    c.close()
            threading.Thread(target=h, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(automation, '_public_release_url', lambda u: True)
    monkeypatch.setattr(automation, 'RELEASE_FETCH_TOTAL_SECONDS', 2, raising=False)
    start = time.monotonic()
    notes, error = automation.fetch_release_notes(f'http://127.0.0.1:{port}/notes')
    elapsed = time.monotonic() - start
    stop.set(); srv.close()
    assert elapsed < 6, f'a trickling release server held the fetch for {elapsed:.1f}s'
    assert notes is None and error and error.startswith('release_fetch_failed')
