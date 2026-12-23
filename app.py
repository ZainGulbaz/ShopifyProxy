"""Private, single-egress HTTPS fetch service. No crawler or destination parsing."""
import base64
import binascii

import anyio
import concurrent.futures
import fcntl
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from curl_cffi import CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import Session
from curl_cffi.requests.exceptions import RequestException as RequestsError
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import JSONResponse
from graphql import GraphQLError, OperationType, parse
from graphql.language import FragmentDefinitionNode, OperationDefinitionNode
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

LOG = logging.getLogger('shopify_fetch')
ALLOWED_HEADERS = {'accept', 'accept-language', 'cookie', 'if-none-match', 'if-modified-since', 'content-type'}
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te',
       'trailer', 'transfer-encoding', 'upgrade', 'content-length', 'content-encoding', 'set-cookie'}
HOST_RE = re.compile(r'(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')


class ApiError(Exception):
    def __init__(self, status, code, message, retry=None):
        self.status, self.code, self.message, self.retry = status, code, message, retry


def error_response(exc, request_id=None):
    return JSONResponse({'request_id': request_id, 'error': {'code': exc.code, 'message': exc.message}},
                        status_code=exc.status,
                        headers={'Cache-Control': 'no-store', **({'Retry-After': str(exc.retry)} if exc.retry else {})})


def number(name, default, low, high):
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'Invalid {name}')
    return value


@dataclass
class Settings:
    api_key: str
    allowed_hosts: frozenset[str] | None = None
    min_gap: float = 3.5
    timeout: float = 45
    max_response: int = 33554432
    max_request: int = 1048576
    state_dir: Path = Path('/var/lib/shopify-fetch')
    expected_egress: str = ''

    @classmethod
    def from_env(cls):
        key = os.getenv('FETCH_API_KEY', '')
        if not key or len(key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise ValueError('FETCH_API_KEY must be a nonempty ASCII bearer token')
        raw = os.getenv('FETCH_ALLOWED_HOSTS', '').strip()
        hosts = frozenset(h.strip().lower() for h in raw.split(',')) if raw else None
        if hosts and any(not HOST_RE.fullmatch(h) for h in hosts):
            raise ValueError('FETCH_ALLOWED_HOSTS contains an invalid hostname or placeholder')
        return cls(key, hosts, number('FETCH_MIN_GAP_SECONDS', 3.5, 0, 86400),
                   number('FETCH_TIMEOUT_SECONDS', 45, 1, 300),
                   int(number('FETCH_MAX_RESPONSE_BYTES', 33554432, 1, 33554432)),
                   int(number('FETCH_MAX_REQUEST_BYTES', 1048576, 1, 1048576)),
                   expected_egress=os.getenv('FETCH_EXPECTED_EGRESS_IP', ''))


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON member')
        result[key] = value
    return result


def validate_graphql_body(body):
    try:
        payload = json.loads(body.decode('utf-8'), object_pairs_hook=unique_json_object,
                             parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid JSON constant')))
        if not isinstance(payload, dict) or set(payload) - {'query', 'variables', 'operationName'}:
            raise ValueError('Expected a GraphQL JSON object')
        query = payload.get('query')
        if not isinstance(query, str) or not query.strip():
            raise ValueError('GraphQL query is required')
        if payload.get('variables') is not None and not isinstance(payload['variables'], dict):
            raise ValueError('GraphQL variables must be an object')
        name = payload.get('operationName')
        if name is not None and (not isinstance(name, str) or not name):
            raise ValueError('Invalid operationName')
        document = parse(query, max_tokens=10000, no_location=True)
        operations = []
        for definition in document.definitions:
            if isinstance(definition, OperationDefinitionNode):
                if definition.operation != OperationType.QUERY:
                    raise ValueError('Only read-only GraphQL queries are allowed')
                operations.append(definition)
            elif not isinstance(definition, FragmentDefinitionNode):
                raise ValueError('Only executable GraphQL queries are allowed')
        if not operations or (len(operations) > 1 and name is None):
            raise ValueError('A query operation must be selected')
        if name is not None and sum(op.name is not None and op.name.value == name for op in operations) != 1:
            raise ValueError('Unknown or duplicate operationName')
    except (UnicodeError, GraphQLError, RecursionError) as exc:
        raise ValueError('Invalid GraphQL JSON query') from exc


class FetchInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9._:-]+$')
    method: Literal['GET', 'POST'] = 'GET'
    url: str = Field(min_length=1, max_length=8192)
    headers: dict[str, str] = Field(default_factory=dict, max_length=8)
    min_gap_seconds: float = Field(default=3.5, ge=0, le=86400, allow_inf_nan=False)
    body_base64: str | None = Field(default=None, max_length=1398104)
    _body: bytes | None = PrivateAttr(default=None)

    @field_validator('headers')
    @classmethod
    def valid_headers(cls, headers):
        normalized = {}
        for key, value in headers.items():
            name = key.lower()
            if name not in ALLOWED_HEADERS or name in normalized or len(value) > 8192:
                raise ValueError('Unsupported or duplicate destination header')
            if any(ord(c) < 32 or ord(c) > 126 for c in value):
                raise ValueError('Destination header must be printable ASCII')
            normalized[name] = value
        return normalized

    @model_validator(mode='after')
    def valid_method_body(self):
        if self.method == 'GET':
            if self.body_base64 is not None or 'content-type' in self.headers:
                raise ValueError('GET does not accept a body or Content-Type')
            return self
        target = urlsplit(self.url)
        if target.path != '/api/2026-07/graphql.json' or '?' in self.url or '#' in self.url:
            raise ValueError('POST is restricted to /api/2026-07/graphql.json without a query string')
        if self.headers.get('content-type', '').lower() != 'application/json':
            raise ValueError('GraphQL POST requires Content-Type: application/json')
        if not self.body_base64:
            raise ValueError('GraphQL POST requires body_base64')
        try:
            self._body = base64.b64decode(self.body_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('Invalid body_base64') from exc
        if len(self._body) > 1048576:
            raise ValueError('Decoded body exceeds request limit')
        validate_graphql_body(self._body)
        return self


def destination(url, allowed):
    try:
        if any(ord(c) <= 32 or ord(c) > 126 for c in url) or '\\' in url or '#' in url:
            raise ValueError()
        u = urlsplit(url)
        host = u.hostname or ''
        if u.scheme != 'https' or u.port not in (None, 443) or u.username is not None or u.password is not None:
            raise ValueError()
        if not HOST_RE.fullmatch(host) or (allowed is not None and host not in allowed):
            raise ValueError()
        # Reject IP literals even when spelled as dotted decimal hostnames.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
        raise ValueError()
    except ValueError:
        raise ApiError(403, 'destination_denied', 'Only permitted public HTTPS hostnames on port 443 are supported') from None


def public_address(text):
    ip = ipaddress.ip_address(text)
    # Transition mechanisms can embed internal IPv4 or depend on local tunnels.
    if isinstance(ip, ipaddress.IPv4Address) and any(ip in ipaddress.ip_network(net) for net in ('192.0.0.0/24', '192.88.99.0/24')):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and (ip not in ipaddress.ip_network('2000::/3') or ip in ipaddress.ip_network('2001::/23') or ip in ipaddress.ip_network('3fff::/20')):
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_unspecified or ip.is_reserved
                                or getattr(ip, 'ipv4_mapped', None) or getattr(ip, 'sixtofour', None)
                                or getattr(ip, 'teredo', None)) and not ip in ipaddress.ip_network('64:ff9b::/96')


def resolve_public(host):
    addresses = sorted({row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
    if not addresses or any(not public_address(a) for a in addresses):
        raise ApiError(403, 'destination_denied', 'DNS must resolve exclusively to public addresses')
    return addresses


def browser_profile(host):
    # Stable fallback; exact main-server selector must be reconciled at integration.
    return ('chrome123', 'chrome124')[hashlib.sha256(host.encode('ascii')).digest()[0] % 2]


def retry_delay(value):
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            seconds = 60
    if not math.isfinite(seconds):
        seconds = 60
    return max(60, min(3600, seconds))


class Service:
    def __init__(self, settings):
        self.settings = settings
        self.admission = threading.Lock()
        self.network = threading.Lock()
        self.resolver = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='fetch-dns')
        self.dns_future = None
        settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.owner = (settings.state_dir / 'process.lock').open('a')
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.state_path = settings.state_dir / 'pacing.json'
            if self.state_path.exists():
                state = json.loads(self.state_path.read_text())
                self.next_allowed = float(state['next_allowed'])
                if not math.isfinite(self.next_allowed) or self.next_allowed < 0:
                    raise ValueError('Invalid pacing state')
            else:
                self.next_allowed = 0
                self.persist(0)
        except BaseException:
            self.owner.close()
            self.resolver.shutdown(wait=False)
            raise

    def close(self):
        self.resolver.shutdown(wait=False, cancel_futures=True)
        self.owner.close()

    def persist(self, deadline):
        tmp = self.state_path.with_suffix('.tmp')
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump({'next_allowed': deadline}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)
        fd = os.open(self.settings.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.next_allowed = deadline

    def fetch(self, item):
        host = destination(item.url, self.settings.allowed_hosts)
        if not self.network.acquire(blocking=False):
            raise ApiError(503, 'busy', 'An outbound request is active', 1)
        start = time.monotonic()
        size = 0
        outcome = 'error'
        gap = max(self.settings.min_gap, item.min_gap_seconds)
        cooldown = 0
        reserved = False
        try:
            remaining = self.next_allowed - time.time()
            if remaining > 0:
                raise ApiError(503, 'cooldown', 'Egress pacing or cooldown is active', math.ceil(remaining))
            # Reserve the worst-case deadline before DNS/network, surviving process death.
            self.persist(time.time() + self.settings.timeout + gap)
            reserved = True
            if self.dns_future is not None and not self.dns_future.done():
                raise ApiError(502, 'dns_busy', 'Previous DNS lookup has not completed')
            self.dns_future = self.resolver.submit(resolve_public, host)
            try:
                addresses = self.dns_future.result(timeout=self.settings.timeout)
            except concurrent.futures.TimeoutError:
                raise ApiError(504, 'timeout', 'Destination DNS lookup timed out') from None
            except socket.gaierror:
                raise ApiError(502, 'dns_failed', 'Destination DNS lookup failed') from None
            address = addresses[0]
            pinned = f'[{address}]' if ':' in address else address
            profile = browser_profile(host)
            body = bytearray()
            raw_headers = bytearray()
            overflow = False

            def receive(chunk):
                nonlocal size, overflow
                if size + len(chunk) > self.settings.max_response:
                    overflow = True
                    return CURL_WRITEFUNC_ERROR
                body.extend(chunk)
                size += len(chunk)
                return len(chunk)

            def header(chunk):
                nonlocal overflow
                if len(raw_headers) + len(chunk) > 65536:
                    overflow = True
                    return CURL_WRITEFUNC_ERROR
                raw_headers.extend(chunk)
                return len(chunk)

            timeout = self.settings.timeout - (time.monotonic() - start)
            if timeout <= 0:
                raise ApiError(504, 'timeout', 'Destination request timed out')
            options = {CurlOpt.RESOLVE: [f'{host}:443:{pinned}'.encode()],
                       CurlOpt.PROXY: b'', CurlOpt.HEADERFUNCTION: header,
                       CurlOpt.TIMEOUT_MS: max(1, int(timeout * 1000)),
                       CurlOpt.CONNECTTIMEOUT_MS: max(1, int(min(timeout, 10) * 1000))}
            try:
                with Session(trust_env=False, curl_options=options) as session:
                    request_method = session.post if item.method == 'POST' else session.get
                    body_options = {'data': item._body} if item.method == 'POST' else {}
                    response = request_method(item.url, headers=item.headers, impersonate=profile,
                                           verify=True, allow_redirects=False, timeout=timeout,
                                           content_callback=receive, **body_options)
            except RequestsError as exc:
                if overflow:
                    raise ApiError(502, 'response_too_large', 'Upstream response exceeds a configured limit') from None
                if exc.code == 28:
                    raise ApiError(504, 'timeout', 'Destination request timed out') from None
                raise ApiError(502, 'transport_error', 'Destination TLS or network request failed') from None
            pairs = []
            for line in raw_headers.decode('latin-1').split('\r\n'):
                if line.startswith('HTTP/'):
                    pairs = []
                elif ':' in line:
                    name, value = line.split(':', 1)
                    pairs.append((name.lower(), value.strip()))
            connection_tokens = {token.strip().lower() for k, v in pairs if k == 'connection' for token in v.split(',')}
            cookies = [v for k, v in pairs if k == 'set-cookie']
            headers = [(k, v) for k, v in pairs if k not in HOP | connection_tokens]
            retry = next((v for k, v in pairs if k == 'retry-after'), None)
            if response.status_code in (429, 503):
                cooldown = retry_delay(retry)
            outcome = str(response.status_code)
            result = {'request_id': item.request_id, 'upstream_status': response.status_code,
                      'url': item.url, 'headers': headers, 'set_cookie': cookies,
                      'body_base64': base64.b64encode(body).decode('ascii'), 'body_bytes': size,
                      'body_decoded': True, 'elapsed_ms': round((time.monotonic() - start) * 1000),
                      'transport': 'curl_cffi', 'client_profile': profile}
            return JSONResponse(result, headers={'Cache-Control': 'no-store',
                                **({'Retry-After': str(math.ceil(cooldown))} if cooldown else {})})
        except ApiError as exc:
            outcome = exc.code
            raise
        finally:
            try:
                if reserved:
                    self.persist(time.time() + max(gap, cooldown))
            finally:
                self.network.release()
                LOG.info('request_id=%s host=%s outcome=%s duration_ms=%d bytes=%d',
                         item.request_id, host, outcome, (time.monotonic() - start) * 1000, size)


class Guard:
    """Authenticate and cap raw bytes before JSON parsing; one admitted fetch."""
    def __init__(self, app, service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        auth = [v for k, v in scope['headers'] if k.lower() == b'authorization']
        expected = ('Bearer ' + self.service.settings.api_key).encode('ascii')
        if len(auth) != 1 or not hmac.compare_digest(auth[0], expected):
            return await error_response(ApiError(401, 'unauthorized', 'Bearer authentication required'))(scope, receive, send)
        fetch = scope['path'] == '/v1/fetch' and scope['method'] == 'POST'
        if fetch and not self.service.admission.acquire(blocking=False):
            return await error_response(ApiError(503, 'busy', 'A fetch request is active', 1))(scope, receive, send)
        try:
            chunks = bytearray()
            if fetch:
                lengths = [v for k, v in scope['headers'] if k.lower() == b'content-length']
                if lengths and lengths[0].isdigit() and int(lengths[0]) > self.service.settings.max_request:
                    return await error_response(ApiError(413, 'request_too_large', 'API request exceeds size limit'))(scope, receive, send)
                try:
                    with anyio.fail_after(10):
                        while True:
                            message = await receive()
                            if message['type'] == 'http.disconnect':
                                return
                            chunk = message.get('body', b'')
                            if len(chunks) + len(chunk) > self.service.settings.max_request:
                                return await error_response(ApiError(413, 'request_too_large', 'API request exceeds size limit'))(scope, receive, send)
                            chunks.extend(chunk)
                            if not message.get('more_body', False):
                                break
                except TimeoutError:
                    return await error_response(ApiError(400, 'request_timeout', 'API request body timed out'))(scope, receive, send)
                async def replay():
                    return {'type': 'http.request', 'body': bytes(chunks), 'more_body': False}
                receive = replay
            async def no_store(message):
                if message['type'] == 'http.response.start':
                    message['headers'] = [(k, v) for k, v in message.get('headers', []) if k != b'cache-control'] + [(b'cache-control', b'no-store')]
                await send(message)
            await self.app(scope, receive, no_store)
        finally:
            if fetch:
                self.service.admission.release()


def create_app(settings=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.service = Service(settings or Settings.from_env())
        try:
            yield
        finally:
            app.state.service.close()

    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, debug=False, lifespan=lifespan)

    # Service is created during lifespan so importing never reads secrets or opens state.
    class LifecycleGuard:
        def __init__(self, app):
            self.app = app
        async def __call__(self, scope, receive, send):
            if scope['type'] == 'http':
                return await Guard(self.app, api.state.service)(scope, receive, send)
            return await self.app(scope, receive, send)
    api.add_middleware(LifecycleGuard)

    @api.exception_handler(ApiError)
    async def api_error(request, exc):
        return error_response(exc, getattr(request.state, 'request_id', None))

    @api.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error_response(ApiError(exc.status_code, 'http_error', 'Unsupported API route or method'))

    @api.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error_response(ApiError(422, 'invalid_input', 'Invalid request'))

    @api.get('/healthz')
    def health():
        s = api.state.service.settings
        return {'status': 'ready', 'transport': 'curl_cffi', 'https_only': True,
                'host_policy': 'exact_allowlist' if s.allowed_hosts is not None else 'public_https',
                'allowed_host_count': len(s.allowed_hosts) if s.allowed_hosts is not None else None}

    @api.post('/v1/fetch')
    async def fetch(request: Request):
        try:
            item = FetchInput.model_validate_json(await request.body())
        except (ValidationError, ValueError, RecursionError):
            raise ApiError(422, 'invalid_input', 'Invalid fetch request') from None
        request.state.request_id = item.request_id
        try:
            return await run_in_threadpool(api.state.service.fetch, item)
        except ApiError:
            raise
        except Exception:
            LOG.error('request_id=%s outcome=internal_error', item.request_id)
            raise ApiError(502, 'internal_error', 'Fetch service could not complete the request') from None

    return api


app = create_app()
