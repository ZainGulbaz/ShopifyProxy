import base64
import gzip
import json
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from curl_cffi import CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import Session as RealSession
from curl_cffi.requests.exceptions import RequestException as RequestsError
from fastapi.testclient import TestClient

import app as module
from app import ApiError, FetchInput, Service, Settings, create_app, destination, public_address, resolve_public

AUTH = {'Authorization': 'Bearer test-secret'}
PAYLOAD = {'request_id': 'test-1', 'url': 'https://store.example/meta.json', 'min_gap_seconds': 0.0}


@pytest.fixture
def settings(tmp_path):
    return Settings('test-secret', frozenset({'store.example'}), min_gap=0, state_dir=tmp_path)


@pytest.fixture
def upstream(monkeypatch):
    state = SimpleNamespace(status=200, body=b'{}', headers=[('Content-Type', 'application/json')], calls=[], error=None)
    monkeypatch.setattr(module, 'resolve_public', lambda host: ['93.184.216.34'])
    class MockSession:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
        def __enter__(self):
            return self
        def __exit__(self, *args):
            state.closed = True
        def get(self, url, **kwargs):
            state.calls.append((self.kwargs, url, kwargs))
            if state.error:
                raise state.error
            callback = self.kwargs['curl_options'][CurlOpt.HEADERFUNCTION]
            for line in [f'HTTP/1.1 {state.status} Result\r\n', *[f'{k}: {v}\r\n' for k, v in state.headers], '\r\n']:
                if callback(line.encode()) == CURL_WRITEFUNC_ERROR:
                    raise RequestsError('write aborted', 23)
            if kwargs['content_callback'](state.body) == CURL_WRITEFUNC_ERROR:
                raise RequestsError('write aborted', 23)
            return SimpleNamespace(status_code=state.status)
        def post(self, url, **kwargs):
            state.posted = kwargs['data']
            return self.get(url, **kwargs)
    monkeypatch.setattr(module, 'Session', MockSession)
    return state


def test_auth_health_and_hidden_docs(settings, upstream):
    with TestClient(create_app(settings)) as client:
        for token in ({}, {'Authorization': 'Bearer wrong'}):
            response = client.post('/v1/fetch', headers=token, content=b'x' * 100)
            assert response.status_code == 401
            assert response.headers['cache-control'] == 'no-store'
        assert client.get('/healthz', headers=AUTH).json()['status'] == 'ready'
        for path in ['/docs', '/redoc', '/openapi.json']:
            assert client.get(path, headers=AUTH).status_code == 404
        assert not upstream.calls


@pytest.mark.parametrize('url', ['http://store.example/', 'https://other.example/',
    'https://store.example:444/', 'https://user:pass@store.example/', 'https://store.example/#',
    'https://store.example./', 'https://127.0.0.1/', 'https://[::1]/',
    'https://store.example\\@evil.example/', 'https://store.example/\r\nfoo'])
def test_destinations(url, settings):
    with pytest.raises(ApiError):
        destination(url, settings.allowed_hosts)


def test_user_requested_public_host_policy(settings):
    assert destination('https://arbitrary.example/', None) == 'arbitrary.example'
    with pytest.raises(ApiError):
        destination('https://127.0.0.1/', None)


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '172.16.0.1', '192.168.1.1',
    '169.254.169.254', '100.100.100.200', '0.0.0.0', '224.0.0.1', '::1', 'fc00::1',
    'fe80::1', '::ffff:127.0.0.1', '2002:0808:0808::1', '64:ff9b::a00:1', '192.0.0.8', 'fec0::1'])
def test_internal_addresses(address):
    assert not public_address(address)


def test_all_dns_answers_checked(monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [
        (None, None, None, None, ('8.8.8.8', 443)),
        (None, None, None, None, ('169.254.169.254', 443))])
    with pytest.raises(ApiError):
        resolve_public('store.example')


def test_raw_response_redirect_headers_and_pinning(settings, upstream):
    upstream.status = 302
    upstream.body = b'\x00raw\xff'
    upstream.headers = [('Location', 'https://internal.example/'), ('Set-Cookie', 'a=1'), ('Set-Cookie', 'b=2'),
                        ('X-Thing', 'one'), ('X-Thing', 'two'), ('Content-Encoding', 'gzip'),
                        ('Content-Length', '10'), ('Transfer-Encoding', 'chunked'),
                        ('Connection', 'x-hop'), ('X-Hop', 'secret')]
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json={**PAYLOAD, 'headers': {'Cookie': 'store-cookie'}})
    data = response.json()
    assert response.status_code == 200 and data['upstream_status'] == 302
    assert base64.b64decode(data['body_base64']) == upstream.body
    assert data['set_cookie'] == ['a=1', 'b=2']
    assert ['x-thing', 'one'] in data['headers'] and ['x-thing', 'two'] in data['headers']
    assert not any(k in {'content-encoding', 'content-length', 'transfer-encoding', 'set-cookie', 'x-hop'} for k, v in data['headers'])
    assert len(upstream.calls) == 1
    options, url, kwargs = upstream.calls[0]
    assert options['trust_env'] is False
    assert options['curl_options'][CurlOpt.RESOLVE] == [b'store.example:443:93.184.216.34']
    assert options['curl_options'][CurlOpt.PROXY] == b''
    assert kwargs['verify'] is True and kwargs['allow_redirects'] is False
    assert kwargs['headers'] == {'cookie': 'store-cookie'}
    assert 'test-secret' not in repr(upstream.calls)
    assert upstream.closed


@pytest.mark.parametrize('extra', [{'method': 'POST'}, {'proxy': 'http://evil'}, {'headers': {'Authorization': 'bad'}},
    {'headers': {'Host': 'bad'}}, {'headers': {'Proxy-Authorization': 'bad'}}, {'headers': {'Connection': 'close'}},
    {'headers': {'User-Agent': 'bad'}}, {'headers': {'Accept': 'a\r\nb'}}, {'min_gap_seconds': -1},
    {'min_gap_seconds': float('inf')}, {'url': 'x' * 8193}, {'request_id': 'log\nattack'}])
def test_validation(settings, upstream, extra):
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, content=json.dumps({**PAYLOAD, **extra}))
        assert response.status_code == 422
        assert response.json()['error']['code'] == 'invalid_input'
    assert not upstream.calls


def graphql_payload(query='query Categories { products(first: 1) { nodes { category { id name } } } }', **extra):
    body = json.dumps({'query': query, **extra}).encode()
    return {**PAYLOAD, 'method': 'POST', 'url': 'https://store.example/api/2026-07/graphql.json',
            'headers': {'Content-Type': 'application/json'},
            'body_base64': base64.b64encode(body).decode()}


@pytest.mark.parametrize('query,extra', [
    ('{ products(first: 1) { nodes { id } } }', {}),
    ('query Categories($first: Int!) { products(first: $first) { nodes { ...Product } } } fragment Product on Product { id }',
     {'variables': {'first': 1}, 'operationName': 'Categories'}),
    ('# mutation is a comment\nquery { products(query: "mutation") { nodes { id } } }', {}),
    ('query A { shop { name } } query B { shop { id } }', {'operationName': 'B'}),
])
def test_graphql_query_transport(settings, upstream, query, extra):
    payload = graphql_payload(query, **extra)
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json=payload)
    assert response.status_code == 200
    assert response.json()['upstream_status'] == 200
    assert upstream.posted == base64.b64decode(payload['body_base64'])
    options, url, kwargs = upstream.calls[0]
    assert url.endswith('/api/2026-07/graphql.json')
    assert kwargs['headers'] == {'content-type': 'application/json'}
    assert options['trust_env'] is False
    assert options['curl_options'][CurlOpt.RESOLVE] == [b'store.example:443:93.184.216.34']
    assert kwargs['verify'] is True and kwargs['allow_redirects'] is False
    assert base64.b64decode(response.json()['body_base64']) == upstream.body


@pytest.mark.parametrize('query,extra', [
    ('mutation { productDelete(input: {id: "x"}) { deletedProductId } }', {}),
    ('query Safe { shop { name } } mutation Unsafe { cartCreate { cart { id } } }', {'operationName': 'Safe'}),
    ('# query\n mutation\n Unsafe { cartCreate { cart { id } } }', {}),
    ('subscription { events { id } }', {}),
    ('fragment Product on Product { id }', {}),
    ('type Query { id: ID }', {}),
    ('query {', {}),
    ('', {}),
    ('query A { shop { name } } query B { shop { id } }', {}),
    ('query A { shop { name } }', {'operationName': 'Missing'}),
    ('{ shop { name } }', {'variables': []}),
    ('{ shop { name } }', {'extensions': {'persistedQuery': {'version': 1}}}),
    ('query { ' + 'field { ' * 1500 + 'id' + ' }' * 1500 + ' }', {}),
    ('{ ' + 'id ' * 10001 + '}', {}),
])
def test_graphql_unsafe_documents_rejected_before_network(settings, upstream, query, extra):
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json=graphql_payload(query, **extra))
        assert response.status_code == 422
        assert response.json()['error']['code'] == 'invalid_input'
    assert not upstream.calls


@pytest.mark.parametrize('changes', [
    {'url': 'https://store.example/api/2026-04/graphql.json'},
    {'url': 'https://store.example/admin/api/2026-07/graphql.json'},
    {'url': 'https://store.example/api/2026-07/graphql.json/'},
    {'url': 'https://store.example/api/2026-07/graphql.json?operationName=x'},
    {'url': 'https://store.example/api/2026-07/graphql.json?'},
    {'url': 'https://store.example/api/2026-07/%67raphql.json'},
    {'url': 'https://store.example/products.json'},
    {'headers': {}}, {'headers': {'Content-Type': 'text/plain'}},
    {'headers': {'Content-Type': 'application/json', 'content-type': 'application/json'}},
    {'body_base64': None}, {'body_base64': ''}, {'body_base64': '@@@@'},
    {'body_base64': base64.b64encode(b'\xff').decode()},
    {'body_base64': base64.b64encode(b'[]').decode()},
    {'body_base64': base64.b64encode(b'{"query":"{shop{name}}","query":"mutation{x}"}').decode()},
    {'method': 'PUT'}, {'method': 'GET'},
])
def test_graphql_invalid_post_envelopes(settings, upstream, changes):
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json={**graphql_payload(), **changes})
        assert response.status_code == 422
    assert not upstream.calls


def test_graphql_uses_auth_dns_limits_and_shared_pacing(settings, upstream, monkeypatch):
    settings.min_gap = 10
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', json=graphql_payload()).status_code == 401
        response = client.post('/v1/fetch', headers=AUTH, json=graphql_payload())
        assert response.status_code == 200
        assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 503
        assert client.post('/v1/fetch', headers=AUTH, json=graphql_payload()).status_code == 503
    assert len(upstream.calls) == 1
    (settings.state_dir / 'pacing.json').write_text('{"next_allowed": 0}')
    monkeypatch.setattr(module, 'resolve_public', lambda host: (_ for _ in ()).throw(ApiError(403, 'destination_denied', 'denied')))
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=graphql_payload()).status_code == 403
    assert len(upstream.calls) == 1
    settings.max_request = 20
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=graphql_payload()).status_code == 413


def test_request_limit_before_parsing(settings, upstream):
    settings.max_request = 20
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, content=b'[' * 21)
        assert response.status_code == 413
    assert not upstream.calls


def test_response_limit_and_cleanup(settings, upstream):
    settings.max_response = 3
    upstream.body = b'too much'
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json=PAYLOAD)
        assert response.status_code == 502
        assert response.json()['error']['code'] == 'response_too_large'
        assert 'body_base64' not in response.json()
    assert upstream.closed


def test_header_limit(settings, upstream):
    upstream.headers = [('X-Large', 'a' * 65536)]
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 502


@pytest.mark.parametrize('code,status', [(28, 504), (60, 502), (7, 502)])
def test_transport_error(settings, upstream, code, status):
    upstream.error = RequestsError('sensitive URL and cookie detail', code)
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json=PAYLOAD)
        assert response.status_code == status
        assert 'sensitive' not in response.text


def test_pacing_after_error_and_restart(settings, upstream):
    settings.min_gap = 10
    upstream.error = RequestsError('fail', 7)
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 502
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json=PAYLOAD)
        assert response.status_code == 503
        assert int(response.headers['retry-after']) >= 9
    assert len(upstream.calls) == 1


def test_robots_gap_and_throttling(settings, upstream):
    upstream.status = 429
    upstream.headers = [('Retry-After', '999999')]
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json={**PAYLOAD, 'min_gap_seconds': 5.0})
        assert response.status_code == 200 and response.json()['upstream_status'] == 429
        assert response.headers['retry-after'] == '3600'
    service = Service(settings)
    assert service.next_allowed > time.time() + 3590
    service.close()


def test_larger_caller_gap(settings, upstream):
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json={**PAYLOAD, 'min_gap_seconds': 20.0}).status_code == 200
    assert json.loads((settings.state_dir / 'pacing.json').read_text())['next_allowed'] > time.time() + 19


def test_busy_and_health_responsive(settings, upstream, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    def blocking(host):
        entered.set()
        assert finish.wait(5)
        return ['8.8.8.8']
    monkeypatch.setattr(module, 'resolve_public', blocking)
    with TestClient(create_app(settings)) as client, ThreadPoolExecutor() as pool:
        pending = pool.submit(client.post, '/v1/fetch', headers=AUTH, json=PAYLOAD)
        assert entered.wait(3)
        try:
            before = time.monotonic()
            assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 503
            assert client.get('/healthz', headers=AUTH).status_code == 200
            assert time.monotonic() - before < 1
        finally:
            finish.set()
        assert pending.result().status_code == 200


def test_state_single_process_and_corruption(settings):
    service = Service(settings)
    with pytest.raises(BlockingIOError):
        Service(settings)
    service.close()
    (settings.state_dir / 'pacing.json').write_text('broken')
    with pytest.raises(ValueError):
        Service(settings)


def test_startup_requires_key(monkeypatch, tmp_path):
    monkeypatch.delenv('FETCH_API_KEY', raising=False)
    with pytest.raises(ValueError, match='FETCH_API_KEY'):
        with TestClient(create_app()):
            pass


def test_profile_stable():
    assert module.browser_profile('store.example') in {'chrome123', 'chrome124'}
    assert module.browser_profile('store.example') == module.browser_profile('store.example')


@pytest.fixture(scope='module')
def tls_server(tmp_path_factory):
    root = tmp_path_factory.mktemp('tls')
    cert, key = root / 'cert.pem', root / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-keyout', str(key), '-out', str(cert), '-subj', '/CN=store.example',
                    '-addext', 'subjectAltName=DNS:store.example'], check=True, capture_output=True)
    state = SimpleNamespace(cookies=[], calls=0)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            state.calls += 1
            state.cookies.append(self.headers.get('Cookie'))
            body = gzip.compress(b'x' * 100000) if self.path == '/large' else b'{}'
            self.send_response(302 if self.path == '/redirect' else 200)
            self.send_header('Set-Cookie', 'session=private')
            self.send_header('Set-Cookie', 'second=value')
            if self.path == '/large':
                self.send_header('Content-Encoding', 'gzip')
            if self.path == '/redirect':
                self.send_header('Location', '/followed')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ssl.SSLError):
                pass
        def do_POST(self):
            state.post_body = self.rfile.read(int(self.headers['Content-Length']))
            state.post_type = self.headers.get('Content-Type')
            state.post_path = self.path
            self.do_GET()
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_port, cert, state
    server.shutdown()
    server.server_close()
    thread.join()


def test_installed_curl_resolve_sni_decompression_abort_cleanup(tls_server, monkeypatch):
    port, cert, state = tls_server
    # Isolated fixture: actual RESOLVE pins a test hostname to this loopback TLS server.
    # The application itself still rejects loopback destinations.
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('ALL_PROXY', 'http://127.0.0.1:1')
    options = {CurlOpt.RESOLVE: [f'store.example:{port}:127.0.0.1'.encode()], CurlOpt.PROXY: b''}
    received = bytearray()
    def bounded(chunk):
        if len(received) + len(chunk) > 1024:
            return CURL_WRITEFUNC_ERROR
        received.extend(chunk)
        return len(chunk)
    with RealSession(trust_env=False, curl_options=options) as session:
        with pytest.raises(RequestsError) as failure:
            session.get(f'https://store.example:{port}/large', verify=str(cert), impersonate='chrome123',
                        content_callback=bounded, timeout=3, allow_redirects=False)
        assert failure.value.code == 23
        assert len(received) <= 1024
    # Fresh verified connection succeeds immediately after the abort, with no background reader.
    for profile in ('chrome123', 'chrome124'):
        with RealSession(trust_env=False, curl_options=options) as session:
            response = session.get(f'https://store.example:{port}/redirect', verify=str(cert),
                                   impersonate=profile, allow_redirects=False, timeout=3)
            assert response.status_code == 302 and response.content == b'{}'
    assert state.cookies[-2:] == [None, None]
    # Certificate verification remains enabled and rejects a different hostname.
    wrong = {CurlOpt.RESOLVE: [f'wrong.example:{port}:127.0.0.1'.encode()], CurlOpt.PROXY: b''}
    with RealSession(trust_env=False, curl_options=wrong) as session:
        with pytest.raises(RequestsError):
            session.get(f'https://wrong.example:{port}/', verify=str(cert), timeout=3)


def test_real_service_callbacks_and_fresh_cookie_sessions(settings, tls_server, monkeypatch):
    port, cert, state = tls_server
    monkeypatch.setattr(module, 'resolve_public', lambda host: ['8.8.8.8'])
    class FixtureSession(RealSession):
        def __init__(self, **kwargs):
            assert kwargs['curl_options'][CurlOpt.RESOLVE] == [b'store.example:443:8.8.8.8']
            # Test-only port and address replacement; certificate hostname is unchanged.
            kwargs['curl_options'][CurlOpt.RESOLVE] = [f'store.example:{port}:127.0.0.1'.encode()]
            kwargs['curl_options'][CurlOpt.CAINFO] = str(cert).encode()
            super().__init__(**kwargs)
        def get(self, url, **kwargs):
            return super().get(url.replace('store.example/', f'store.example:{port}/'), **kwargs)
        def post(self, url, **kwargs):
            return super().post(url.replace('store.example/', f'store.example:{port}/'), **kwargs)
    monkeypatch.setattr(module, 'Session', FixtureSession)
    with TestClient(create_app(settings)) as client:
        for _ in range(2):
            response = client.post('/v1/fetch', headers=AUTH, json=PAYLOAD)
            assert response.status_code == 200, response.text
            assert response.json()['set_cookie'] == ['session=private', 'second=value']
            assert base64.b64decode(response.json()['body_base64']) == b'{}'
        payload = graphql_payload()
        response = client.post('/v1/fetch', headers=AUTH, json=payload)
        assert response.status_code == 200 and response.json()['upstream_status'] == 200
        assert state.post_body == base64.b64decode(payload['body_base64'])
        assert state.post_type == 'application/json'
        assert state.post_path == '/api/2026-07/graphql.json'
        settings.max_response = 1024
        response = client.post('/v1/fetch', headers=AUTH, json={**PAYLOAD, 'url': 'https://store.example/large'})
        assert response.status_code == 502 and response.json()['error']['code'] == 'response_too_large'
    assert state.cookies[-3:] == [None, None, None]


def test_dns_timeout_and_no_unbounded_resolver_queue(settings, upstream, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    settings.timeout = 0.02
    def stalled(host):
        entered.set()
        finish.wait(3)
        return ['8.8.8.8']
    monkeypatch.setattr(module, 'resolve_public', stalled)
    try:
        with TestClient(create_app(settings)) as client:
            first = client.post('/v1/fetch', headers=AUTH, json=PAYLOAD)
            assert first.status_code == 504
            assert entered.is_set()
            second = client.post('/v1/fetch', headers=AUTH, json=PAYLOAD)
            assert second.status_code == 502 and second.json()['error']['code'] == 'dns_busy'
            assert client.get('/healthz', headers=AUTH).status_code == 200
    finally:
        finish.set()
    assert not upstream.calls


def test_inflight_reservation_survives_restart(settings, upstream, monkeypatch):
    observed = []
    def dns(host):
        observed.append(json.loads((settings.state_dir / 'pacing.json').read_text())['next_allowed'])
        return ['8.8.8.8']
    monkeypatch.setattr(module, 'resolve_public', dns)
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 200
    assert observed[0] > time.time() + 40
    # Simulate the durable record that remains after termination during network I/O.
    (settings.state_dir / 'pacing.json').write_text(json.dumps({'next_allowed': observed[0]}))
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 503


def test_ipv6_pinning(settings, upstream, monkeypatch):
    monkeypatch.setattr(module, 'resolve_public', lambda host: ['2606:4700:4700::1111'])
    with TestClient(create_app(settings)) as client:
        assert client.post('/v1/fetch', headers=AUTH, json=PAYLOAD).status_code == 200
    assert upstream.calls[0][0]['curl_options'][CurlOpt.RESOLVE] == [b'store.example:443:[2606:4700:4700::1111]']


def test_no_sensitive_logging(settings, upstream, caplog):
    import logging
    caplog.set_level(logging.INFO, logger='shopify_fetch')
    with TestClient(create_app(settings)) as client:
        response = client.post('/v1/fetch', headers=AUTH, json={**PAYLOAD,
            'url': 'https://store.example/meta.json?private=query-secret', 'headers': {'Cookie': 'cookie-secret'}})
        assert response.status_code == 200
    assert 'test-1' in caplog.text and 'store.example' in caplog.text
    for secret in ['test-secret', 'cookie-secret', 'query-secret', 'meta.json']:
        assert secret not in caplog.text


def test_env_policy_and_placeholder(monkeypatch):
    monkeypatch.setenv('FETCH_API_KEY', 'safe-key')
    monkeypatch.setenv('FETCH_ALLOWED_HOSTS', '')
    assert Settings.from_env().allowed_hosts is None
    monkeypatch.setenv('FETCH_ALLOWED_HOSTS', 'APPROVED_STORE_HOST')
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.setenv('FETCH_ALLOWED_HOSTS', 'One.example,two.example')
    assert Settings.from_env().allowed_hosts == frozenset({'one.example', 'two.example'})
