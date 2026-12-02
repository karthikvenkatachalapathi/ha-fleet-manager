"""A trickling notification endpoint must not hold the caller: the immediate send runs in the request thread after commit,
and httpx timeouts are per read."""
import socket
import threading
import time

import pytest

from fleet_manager.services import automation


@pytest.fixture
def trickler():
    srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(4); port = srv.getsockname()[1]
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
                    c.recv(8192)
                    c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n')
                    for _ in range(400):
                        if stop.is_set():
                            break
                        c.sendall(b'x'); time.sleep(0.25)
                except OSError:
                    pass
                finally:
                    c.close()
            threading.Thread(target=h, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    yield port
    stop.set(); srv.close()


def test_a_trickling_ntfy_server_cannot_hold_the_sender(trickler, monkeypatch):
    monkeypatch.setattr(automation, 'NOTIFY_SEND_TOTAL_SECONDS', 2, raising=False)
    start = time.monotonic()
    with pytest.raises(Exception):
        automation._send_ntfy({'ntfy_url': f'http://127.0.0.1:{trickler}', 'ntfy_topic': 't'}, 'title', 'body')
    assert time.monotonic() - start < 6, 'a trickling ntfy server held the sender'


def test_a_silent_smtp_server_cannot_hold_the_sender(monkeypatch):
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
                    c.sendall(b'220 hi\r\n')
                    for _ in range(400):          # answer EHLO, then trickle one byte per 0.25s forever
                        if stop.is_set():
                            break
                        c.sendall(b'2'); time.sleep(0.25)
                except OSError:
                    pass
                finally:
                    c.close()
            threading.Thread(target=h, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(automation, 'NOTIFY_SEND_TOTAL_SECONDS', 2, raising=False)
    start = time.monotonic()
    with pytest.raises(Exception):
        automation._send_email({'email_to': 'a@x.test', 'email_from': 'b@x.test', 'smtp_host': '127.0.0.1', 'smtp_port': port}, 't', 'b')
    elapsed = time.monotonic() - start
    stop.set(); srv.close()
    assert elapsed < 6, f'a trickling SMTP server held the sender for {elapsed:.1f}s'


def test_the_test_notification_route_helper_is_also_capped(trickler, monkeypatch):
    from fleet_manager.app import send_test_notification
    monkeypatch.setattr(automation, 'NOTIFY_SEND_TOTAL_SECONDS', 2, raising=False)
    start = time.monotonic()
    with pytest.raises(Exception):
        send_test_notification('ntfy', {'ntfy_url': f'http://127.0.0.1:{trickler}', 'ntfy_topic': 't'})
    assert time.monotonic() - start < 6, 'the test-notification helper held the request on a trickling server'


def test_missing_fields_still_give_a_422_naming_the_field():
    from fastapi import HTTPException
    from fleet_manager.app import send_test_notification
    for channel, cfg, word in [('ntfy', {}, 'topic'), ('pushover', {}, 'Pushover'), ('telegram', {}, 'Telegram'), ('email', {}, 'email_to'), ('sms', {}, 'Channel')]:
        with pytest.raises(HTTPException) as e:
            send_test_notification(channel, cfg)
        assert e.value.status_code == 422 and word in e.value.detail, (channel, e.value.detail)
