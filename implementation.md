# Second server: Shopify TLS fetch service

Give this entire document to the agent on the second server. The numbered commands are for that agent to execute after implementing the application described below. This document does not deploy anything by itself.

## Prompt for the second-server agent

Implement and deploy a private Shopify fetch API on this server. Execute the installation, implement the application and tests, run the checks, and return a working handoff. Do not stop at proposing a design.

The main server assigns individual fetch requests. THIS server performs DNS resolution, establishes TLS using curl_cffi, makes the HTTP request, and downloads the response. Return the response bytes and metadata to the main server. All product extraction, JSON/meta JSON parsing, taxonomy/contact processing, durable JSON archives, scheduling, and database writes stay on the main server.

Do not install Squid or implement a CONNECT/SOCKS forwarding proxy. We need a remote fetch service. Do not deploy a second crawler scheduler or copy our database to this machine.

### Existing main-server implementation

These facts were checked in /opt/crawler-platform:

- shopify_crawler/requirements.txt pins curl_cffi==0.13.0.
- shopify_crawler/single_ip_transport.py uses curl_cffi.requests.Session with trust_env=False and verified destination TLS.
- Its browser_profile(url) chooses chrome123 or chrome124 deterministically by hostname. Preserve existing client compatibility; do not introduce new fingerprint rotation or claim it prevents restrictions.
- It disables automatic redirects and returns each HTTP response to the caller.
- JSON fetches use Accept: application/json,text/plain;q=0.9,*/*;q=0.8.
- That transport currently uses the MySQL advisory lock shopify_single_ip_http and storefront_single_ip_state, followed by a 2.0–3.5 second gap. Do not import its database-bound _request function into this service.
- Both synchronous catalog requests and asynchronous contact requests use this transport. robots.txt, products.json, meta.json, HTML/contact pages, and any required taxonomy requests need a compatible fetch path.

If source details are needed, request sanitized copies of single_ip_transport.py and the relevant header-policy code. Do not request .env files, private signing keys, database dumps, or the secrets directory. Match existing behavior rather than inventing unsupported endpoints or headers.

### Application to implement before starting the service

Create /opt/shopify-fetch/app.py, requirements.txt, and meaningful automated tests. Use Python 3.10+ and FastAPI/Uvicorn, with curl_cffi==0.13.0. Validate APIs against the installed package version; newer documentation can describe unsupported features. Freeze the resolved environment after validation.

Use these configuration variables:

- FETCH_API_KEY: required bearer token; startup fails if empty.
- FETCH_ALLOWED_HOSTS: required comma-separated exact store hostnames; no wildcard default. Reject fetching while empty. Add each approved redirected hostname explicitly.
- FETCH_EXPECTED_EGRESS_IP: optional expected public outbound IP for operator checks.
- FETCH_MIN_GAP_SECONDS=3.5
- FETCH_TIMEOUT_SECONDS=45
- FETCH_MAX_RESPONSE_BYTES=33554432 (32 MiB of decompressed bytes)
- FETCH_MAX_REQUEST_BYTES=1048576 (1 MiB)

Implement:

1. GET /healthz: authenticated liveness/configuration readiness. No outbound fetch on health checks. Do not return secrets.
2. POST /v1/fetch: authenticated, bounded, synchronous-result request API. Prefer a normal def handler to run blocking curl work in a thread, with a process-wide lock around the actual outbound request and pacing state. Run exactly ONE Uvicorn process. Bound admission: immediately return API HTTP 503 with Retry-After when busy, instead of accumulating an unlimited wait queue. Health checks must remain responsive.
3. Constant-time bearer-token verification before any fetch. Disable public documentation/debug endpoints. Reject unknown input fields.
4. Allow HTTPS port 443 and approved exact hostnames only. No userinfo, fragments, caller-selected proxy, destination-IP override, or arbitrary transport options. GET is the initial supported method. Only add POST when the actual main-server taxonomy flow requires it, restricted to approved paths and bounded body sizes; do not expose unrestricted write methods.
5. Resolve and validate all destination addresses against public-only IPv4/IPv6 rules. Prevent DNS rebinding: connect only to a validated address while preserving the original hostname for certificate verification/SNI, using the installed curl_cffi/libcurl resolution API. Do not just validate DNS and then let a second resolution choose another address. Fail closed if this cannot be implemented and tested. Never fetch metadata/internal destinations.
6. Disable automatic redirects. Return 3xx and Location for the main server to validate and resubmit. No implicit follow to another host. Initial HTTPS-only scope must be reported; main-server integration must canonicalize or explicitly handle legacy HTTP store URLs.
7. Use the existing supported curl_cffi client behavior, verified TLS, trust_env=False, and no upstream proxy. Keep API authentication headers completely separate from destination headers. Reject destination Host, Proxy-Authorization, transport/hop-by-hop headers, and unknown headers. Permit a documented narrow set such as Accept, Accept-Language, Cookie, and conditional cache headers. Generate the configured User-Agent locally. If destination-specific authentication is needed later, handle it explicitly without forwarding the fetch API token.
8. Create a fresh session per fetch, matching the current transport. Do not share cookies across stores. Preserve returned Set-Cookie values separately so the main server can maintain cookies scoped to the destination.
9. Serialize all actual network fetches on this egress IP and apply the gap after completion, including errors. Honor any larger caller-provided minimum delay from the main server's robots policy. Persist cooldown deadlines and next-allowed timestamps under /var/lib/shopify-fetch so a restart does not reset them. On upstream throttling, record a bounded conservative cooldown and return Retry-After to the scheduler. No automatic upstream retries, challenge solving, IP switching, or fallback through the main server.
10. Limit response size while receiving/decompressing, not after buffering an unlimited body. Abort on limit or timeout; do not return a truncated success. Apply request-size limits before unbounded parsing, with a bounded URL/header count and lengths. Test the installed client's streaming cleanup behavior. No persistent response files; any bounded temporary files must be deleted after return/error.
11. Log request IDs, hostname, outcome, duration, and byte counts. Never log tokens, cookies, full query strings, response bodies, or request bodies.

### API contract

Example request:

```json
{
  "request_id": "connectivity-check-001",
  "method": "GET",
  "url": "https://APPROVED_STORE_HOST/meta.json",
  "headers": {"Accept": "application/json,text/plain;q=0.9,*/*;q=0.8"},
  "min_gap_seconds": 3.5
}
```

A successful FETCH operation returns API HTTP 200 with this envelope even when the upstream returns 403, 404, or 429:

```json
{
  "request_id": "connectivity-check-001",
  "upstream_status": 200,
  "url": "https://APPROVED_STORE_HOST/meta.json",
  "headers": [["content-type", "application/json"]],
  "set_cookie": [],
  "body_base64": "e30=",
  "body_bytes": 2,
  "body_decoded": true,
  "elapsed_ms": 123,
  "transport": "curl_cffi",
  "client_profile": "chrome123"
}
```

body_base64 encodes the unparsed response bytes after curl's content decompression. Do not parse or reserialize upstream JSON. Preserve non-JSON error/challenge bodies within the size cap too. Use a header-pair list to preserve duplicate headers. Remove stale Content-Encoding, Content-Length, Transfer-Encoding, and hop-by-hop fields from returned destination headers because the returned body is already decoded. Put Set-Cookie values only in set_cookie. Retain Retry-After, Location, Content-Type and other permitted response metadata. API responses use Cache-Control: no-store.

For API errors use {"request_id":"...","error":{"code":"...","message":"..."}}. Use API 401 for bad authentication, 400/422 for invalid input, 403 for disallowed destinations, 413 for oversized API input, 503 plus Retry-After for busy/cooldown, 504 for upstream timeout, and 502 for DNS/TLS/network or upstream response-size failure. Distinguish upstream responses from API failures; never turn a blocked upstream request into an empty successful JSON result.

## Commands: execute on the SECOND server

These commands assume Debian/Ubuntu and systemd. The agent must inspect first and adapt for another OS without blindly running apt commands. Inspect applicable AGENTS.md, existing files/services, and port 8787 first. Back up files before replacing an existing deployment. Never flush the firewall or interrupt SSH.

### 1. Prepare directories and Python

```bash
cat /etc/os-release
python3 --version
sudo ss -ltnp
sudo apt-get update
sudo apt-get install -y python3 python3-venv ca-certificates curl
getent passwd shopify-fetch >/dev/null || sudo useradd --system --home-dir /var/lib/shopify-fetch --shell /usr/sbin/nologin shopify-fetch
sudo install -d -m 0755 /opt/shopify-fetch
sudo install -d -m 0700 /etc/shopify-fetch
sudo install -d -o shopify-fetch -g shopify-fetch -m 0700 /var/lib/shopify-fetch
sudo python3 -m venv /opt/shopify-fetch/.venv
```

The agent must now CREATE the app.py, requirements.txt, and tests specified above. The following installation/start commands assume those files exist; they are not a substitute for implementing them.

requirements.txt must contain curl_cffi==0.13.0 plus compatible FastAPI/Uvicorn dependencies selected and tested by the agent. Keep application code root-owned and readable by the service user; only /var/lib/shopify-fetch is writable by the service.

```bash
sudo /opt/shopify-fetch/.venv/bin/python -m pip install -r /opt/shopify-fetch/requirements.txt
sudo /opt/shopify-fetch/.venv/bin/python -m pip check
sudo /opt/shopify-fetch/.venv/bin/python -m pip freeze | sudo tee /opt/shopify-fetch/requirements.lock >/dev/null
```

### 2. Generate configuration without printing the key

Run this once for a fresh deployment. It deliberately refuses to overwrite an existing env file. Replace APPROVED_STORE_HOST in the file using sudoedit before testing a store. While the placeholder remains, the app must reject it as unconfigured.

```bash
sudo python3 - <<'PYCONFIG'
from pathlib import Path
import os
import secrets
p = Path('/etc/shopify-fetch/service.env')
text = (
    'FETCH_API_KEY=' + secrets.token_urlsafe(48) + '\n'
    'FETCH_ALLOWED_HOSTS=APPROVED_STORE_HOST\n'
    'FETCH_EXPECTED_EGRESS_IP=\n'
    'FETCH_MIN_GAP_SECONDS=3.5\n'
    'FETCH_TIMEOUT_SECONDS=45\n'
    'FETCH_MAX_RESPONSE_BYTES=33554432\n'
    'FETCH_MAX_REQUEST_BYTES=1048576\n'
)
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write(text)
print('Created restricted configuration; API key was not printed.')
PYCONFIG
sudoedit /etc/shopify-fetch/service.env
```

### 3. Install a loopback-only systemd service

This intentionally does not open a public port. systemd reads the root-only EnvironmentFile before dropping privileges.

```bash
sudo tee /etc/systemd/system/shopify-fetch.service >/dev/null <<'UNIT'
[Unit]
Description=Private Shopify TLS fetch service
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=shopify-fetch
Group=shopify-fetch
WorkingDirectory=/opt/shopify-fetch
EnvironmentFile=/etc/shopify-fetch/service.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/shopify-fetch/.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8787 --workers 1 --limit-concurrency 8 --backlog 16 --timeout-keep-alive 5 --no-access-log
Restart=on-failure
RestartSec=5
TimeoutStopSec=60
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/shopify-fetch

[Install]
WantedBy=multi-user.target
UNIT
sudo systemd-analyze verify /etc/systemd/system/shopify-fetch.service
# Run the agent's automated tests BEFORE enabling the service.
sudo systemctl daemon-reload
sudo systemctl enable --now shopify-fetch
sudo systemctl status shopify-fetch --no-pager
sudo ss -ltnp 'sport = :8787'
sudo journalctl -u shopify-fetch -n 50 --no-pager
```

Verify the listener is 127.0.0.1:8787, not 0.0.0.0 or a public IPv6 address. No inbound firewall rule for port 8787 is necessary. Validate the existing journal retention policy is bounded.

### 4. Check outbound IP from this server

```bash
curl --fail --silent --show-error --connect-timeout 10 --max-time 20 https://api.ipify.org
```

Also verify egress from the running fetch client, not only shell curl. The agent may temporarily add api.ipify.org to the exact-host allowlist, fetch https://api.ipify.org through /v1/fetch, compare results, then remove that test host and restart. Do not create a public arbitrary-URL diagnostics endpoint. Document NAT and any IPv4/IPv6 differences. If a single fixed egress is required, configure and test that address family/route rather than merely asserting it.

## Commands: execute on the MAIN server after handoff

### 5. Open an encrypted SSH tunnel

Replace SSH_USER and SECOND_SERVER_IP with actual values. Verify the SSH host key through a trusted channel. Use the normal approved SSH identity, ideally a dedicated account restricted to forwarding to 127.0.0.1:8787.

```bash
ssh -N -T \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 \
  -L 127.0.0.1:18787:127.0.0.1:8787 \
  SSH_USER@SECOND_SERVER_IP
```

This runs in the foreground; leave it open and use another terminal for checks. The main-server API base URL is http://127.0.0.1:18787. Traffic between servers is encrypted by SSH. The second server performs destination TLS itself. For production, supervise this tunnel with systemd or use an existing private VPN; do not rely on an interactive terminal. Do not disable SSH host-key verification.

Transfer the API key through an approved secure channel into a restricted file on the main server, without printing it in chat or putting it in the repository. Do not overwrite any existing secrets/shopify_proxy_api_key file without checking whether another integration owns it.

### 6. Verify health without putting the token in process arguments

This command prompts invisibly for the transferred token and keeps it out of shell history. It makes no Shopify request.

```bash
python3 - <<'PYHEALTH'
import getpass
import urllib.request
key = getpass.getpass('Fetch API key: ')
req = urllib.request.Request(
    'http://127.0.0.1:18787/healthz',
    headers={'Authorization': 'Bearer ' + key},
)
with urllib.request.urlopen(req, timeout=10) as r:
    print(r.status, r.read().decode())
PYHEALTH
```

### 7. Fetch one approved meta.json response

Use an approved store whose robots policy permits this request. This is a connectivity check, not a bulk crawl. The sample handles an upstream response separately from an API failure and does not print cookies or response bodies.

```bash
python3 - <<'PYFETCH'
import base64
import getpass
import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
key = getpass.getpass('Fetch API key: ')
host = input('Approved store hostname (no scheme/path): ').strip()
u = urlsplit('https://' + host)
if not host or u.hostname != host or u.port is not None or u.path or u.query or u.fragment or u.username:
    raise SystemExit('Enter only an approved hostname.')
payload = {
    'request_id': 'manual-connectivity-check-001',
    'method': 'GET',
    'url': 'https://' + host + '/meta.json',
    'headers': {'Accept': 'application/json,text/plain;q=0.9,*/*;q=0.8'},
    'min_gap_seconds': 3.5,
}
req = Request(
    'http://127.0.0.1:18787/v1/fetch',
    data=json.dumps(payload).encode(),
    headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
    method='POST',
)
try:
    with urlopen(req, timeout=60) as r:
        result = json.load(r)
except HTTPError as e:
    print('Fetch API failure:', e.code, 'Retry-After:', e.headers.get('Retry-After'))
    raise SystemExit(1)
body = base64.b64decode(result['body_base64'], validate=True)
assert len(body) == result['body_bytes']
print('Upstream HTTP:', result['upstream_status'])
print('Response bytes:', len(body))
print('Transport:', result['transport'], 'Profile:', result['client_profile'])
PYFETCH
```

## Required checks before handoff

The second-server agent must test authentication, exact host allowlisting, private/metadata destination rejection, DNS pinning, redirect non-following, header/token isolation, cookie isolation, bounded request/response sizes, busy behavior, durable pacing/cooldown, and service startup after restart. Mock upstreams for most tests; do not probe unrelated internal systems. A main-server integration test is pending until actually run there.

Return the deployed paths, service status, package lock, observed outbound IP, API contract, secure key location, SSH/tunnel details, approved hostnames, commands run and their outcomes, and remaining main-server work. Never paste the API key into the handoff.

## Main-server integration remains separate

Deploying this API does not automatically double crawling. Our main-server transport still needs remote routing for BOTH requests and httpx callers, raw response reconstruction, cookie handling, central archives, and error mapping. Keep central robots checks and per-store cooldowns. Route each store's related requests consistently to its assigned egress.

The current MySQL lock/state is global. It must become egress-specific before two outbound paths can run independently; otherwise the second service will still wait on the original IP's lock. Preserve per-store coordination across both paths. Do not simply increase worker count or disable the existing lock. Central workers must also avoid holding that old global lock while waiting for the remote API. Do not automatically retry a remote failure through local egress.

## Operations and rollback

```bash
# SECOND server: inspect/restart after an intentional config change
sudo systemctl status shopify-fetch --no-pager
sudo journalctl -u shopify-fetch -n 100 --no-pager
sudo systemctl restart shopify-fetch

# SECOND server: disable this new service if rolling back
sudo systemctl disable --now shopify-fetch
```

On the main server, stop the dedicated tunnel and disable remote routing before removing the remote service. Restore backed-up files if replacing a prior deployment. Do not delete unrelated users, firewall rules, services, archives, or credentials.

References for the implementing agent: [curl_cffi documentation](https://curl-cffi.readthedocs.io/en/latest/quick_start.html) and [Uvicorn settings](https://www.uvicorn.org/settings/). Check syntax against installed versions.
