"""Regression: release-note fetching must never reach private/internal addresses, directly,
via DNS, or via redirect, and must not read unbounded bodies. No real network is used."""
import httpx
import pytest

from fleet_manager.services import automation

PUBLIC_IP = '93.184.216.34'


@pytest.fixture
def net(monkeypatch):
    """Fake DNS + fake transport. Records every request that would have gone out."""
    state = {'requests': [], 'dns': {'notes.example.org': [PUBLIC_IP], 'rebind.example.org': ['10.0.0.7'],
                                      'localhost': ['127.0.0.1']}, 'handler': None}

    def fake_getaddrinfo(host, port, *a, **k):
        if host not in state['dns']:
            import socket
            raise socket.gaierror('nx')
        return [(2, 1, 6, '', (ip, 0)) for ip in state['dns'][host]]

    def handler(request):
        state['requests'].append(str(request.url))
        return state['handler'](request)

    real_client = httpx.Client

    def fake_client(*a, **k):
        k['transport'] = httpx.MockTransport(handler)
        return real_client(*a, **k)

    import socket as _socket
    monkeypatch.setattr(_socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(automation.httpx, 'Client', fake_client)
    state['handler'] = lambda req: httpx.Response(200, text='<p>Release notes</p> fine')
    return state


@pytest.mark.parametrize('url', [
    'http://127.0.0.1:14321/secrets', 'http://169.254.169.254/latest/meta-data', 'http://10.1.2.3/x',
    'http://192.168.2.7:8080/', 'http://[::1]/x', 'http://localhost/x', 'http://rebind.example.org/x',
    'http://0.0.0.0/x', 'http://nonexistent.example.org/x',
], ids=['loopback', 'metadata', 'rfc1918-10', 'rfc1918-192', 'ipv6-loopback', 'localhost', 'dns-to-private', 'unspecified', 'unresolvable'])
def test_internal_targets_are_never_requested(net, url):
    notes, err = automation.fetch_release_notes(url)
    assert notes is None and err, (notes, err)
    assert net['requests'] == [], f'request escaped to {net["requests"]}'


def test_redirect_to_internal_address_is_not_followed(net):
    def handler(req):
        if req.url.host == 'notes.example.org':
            return httpx.Response(302, headers={'location': 'http://169.254.169.254/latest/meta-data'})
        return httpx.Response(200, text='SECRET METADATA')
    net['handler'] = handler
    notes, err = automation.fetch_release_notes('https://notes.example.org/r')
    assert notes is None or 'SECRET' not in notes
    assert all('169.254' not in u for u in net['requests']), net['requests']


def test_redirect_loop_is_bounded(net):
    net['handler'] = lambda req: httpx.Response(302, headers={'location': 'https://notes.example.org/again'})
    notes, err = automation.fetch_release_notes('https://notes.example.org/r')
    assert notes is None and err
    assert len(net['requests']) <= 6


def test_body_is_not_downloaded_past_the_cap(net):
    chunks = {'n': 0}
    def body():
        for _ in range(10_000):
            chunks['n'] += 1
            yield b'A' * 65536
    net['handler'] = lambda req: httpx.Response(200, content=body())
    notes, err = automation.fetch_release_notes('https://notes.example.org/big')
    assert chunks['n'] < 100, f'read {chunks["n"]} chunks (~{chunks["n"] * 64} KB) before stopping'
    assert notes is None or len(notes) <= automation.MAX_RELEASE_BYTES


def test_public_url_still_works(net):
    notes, err = automation.fetch_release_notes('https://notes.example.org/r')
    assert err is None and 'Release notes' in notes and '<p>' not in notes


def test_public_redirect_to_public_still_works(net):
    def handler(req):
        if req.url.path == '/r':
            return httpx.Response(301, headers={'location': '/final'})
        return httpx.Response(200, text='final notes')
    net['handler'] = handler
    notes, err = automation.fetch_release_notes('https://notes.example.org/r')
    assert err is None and 'final notes' in notes
