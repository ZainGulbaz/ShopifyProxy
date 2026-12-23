# Shopify HTTPS fetch service

A private, authenticated fetch API. This machine resolves DNS and performs the
verified destination TLS connection using `curl_cffi==0.13.0`. Response bytes are
returned unchanged after decompression. No crawler, database, JSON extraction,
proxy forwarding, automatic redirect following, or automatic retry is included.

## Host policy

Per the implementation conversation, an empty/unset `FETCH_ALLOWED_HOSTS` permits
**any public HTTPS hostname**. This intentionally supersedes the mandatory exact
allowlist in `implementation.md`. Private, metadata, loopback, reserved, and
transition addresses remain prohibited. All DNS answers are validated, and curl
connects to one validated address through `CURLOPT_RESOLVE`, preserving the URL
hostname for SNI and certificate verification. Each fetch creates a fresh session.

Set `FETCH_ALLOWED_HOSTS=store.example,www.store.example` to restrict the service
again. Redirected hosts must be added explicitly when this restriction is used.
Invalid hostnames, wildcards, and `APPROVED_STORE_HOST` fail configuration loading.
Only HTTPS on port 443 is supported; main-server integration must canonicalize or
explicitly handle legacy HTTP URLs.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `FETCH_API_KEY` | required | Nonempty printable ASCII bearer token |
| `FETCH_ALLOWED_HOSTS` | empty | All public HTTPS hosts; optional comma-separated exact hostnames |
| `FETCH_EXPECTED_EGRESS_IP` | empty | Optional operator expectation for the smoke check |
| `FETCH_MIN_GAP_SECONDS` | `3.5` | Gap measured after completion, including errors |
| `FETCH_TIMEOUT_SECONDS` | `45` | Total DNS plus outbound request budget (1–300 seconds) |
| `FETCH_MAX_RESPONSE_BYTES` | `33554432` | Decompressed response cap, at most 32 MiB |
| `FETCH_MAX_REQUEST_BYTES` | `1048576` | Raw API input cap, at most 1 MiB |

Production state is stored in `/var/lib/shopify-fetch/pacing.json`, with atomic
replacement and file/directory fsync. An in-flight timeout-plus-gap reservation
survives a process crash. Corrupt state prevents startup. A file lock rejects a
second process using the same state directory. Do not delete pacing state to
bypass cooldowns or run multiple independent instances on the same egress.

One request is admitted at a time; competing fetch requests immediately receive
503 with `Retry-After`, including while the first caller is uploading its body.
Body upload time is bounded to 10 seconds. Health runs separately. Network work
runs in a worker thread with an additional nonblocking lock. DNS has one bounded
worker; a stalled resolver cannot accumulate further queued lookups. DNS timeout
returns 504; subsequent attempts fail closed until that lookup completes.
Upstream 429/503 responses establish a 60–3600 second cooldown based on numeric
or HTTP-date `Retry-After`, preserved across restarts. A larger caller robots gap
always takes precedence.

## API

Every route requires `Authorization: Bearer <key>`. Documentation endpoints are
disabled. All API responses use `Cache-Control: no-store`.

`GET /healthz` returns local readiness/configuration metadata and performs no
outbound request. `POST /v1/fetch` accepts:

```json
{
  "request_id": "catalog-001",
  "method": "GET",
  "url": "https://store.example/products.json",
  "headers": {"Accept": "application/json,text/plain;q=0.9,*/*;q=0.8"},
  "min_gap_seconds": 3.5
}
```

GET requests accept only `Accept`, `Accept-Language`, `Cookie`, `If-None-Match`, and
`If-Modified-Since`. Header names are case-insensitive; duplicates
are rejected. There are at most 8 destination headers of 8192 characters each;
URLs are at most 8192 characters. Request IDs are 1–128 printable identifier
characters. Unknown fields and methods other than GET/POST are rejected. The supported browser
impersonation profile supplies its local User-Agent. API credentials are never
passed into the destination headers, and environment proxies are disabled.

For read-only Shopify GraphQL, use the same `POST /v1/fetch` API route with
`method: "POST"`, a destination URL whose exact path is
`/api/2026-07/graphql.json` (no query string), a destination
`Content-Type: application/json` header, and `body_base64` containing the UTF-8
JSON request bytes encoded with standard base64. The decoded object accepts
`query`, optional `variables` (object or null), and optional `operationName`.
The original bytes are forwarded unchanged after validation. A GraphQL parser
checks every operation: mutations, subscriptions, non-executable definitions,
malformed queries, JSON batches, duplicate JSON members, and persisted-query
extensions are rejected with API 422 before DNS or network access. Only query
operations and fragments are accepted, with at most 10,000 parser tokens.
Multiple query operations require a matching `operationName`.

GET does not accept a body or Content-Type. POST retains the same public HTTPS
destination/DNS checks, TLS verification, response envelope, response cap, timeout,
and single shared GET/POST admission and durable pacing state. The existing raw
API request cap (including base64 overhead) still applies; no separate outbound
lane is created on this server.

A completed upstream response always uses API HTTP 200, including upstream
403/404/429/503. Its envelope contains `request_id`, `upstream_status`, `url`,
`headers` (pairs, preserving duplicates), `set_cookie` (separate values),
`body_base64`, `body_bytes`, `body_decoded: true`, `elapsed_ms`,
`transport: "curl_cffi"`, and `client_profile`. Redirects are returned without
following them. Stale encoding/length, cookies, hop-by-hop fields, and headers
named by `Connection` are removed from the header pairs. Response headers have a
64 KiB receive-time cap. A synchronous curl body callback caps decompressed bytes
as they arrive; it returns `CURL_WRITEFUNC_ERROR` on overflow. No unbounded
streaming queue, truncated success, or response files are used.

Failures use `{"request_id": "...", "error": {"code": "...", "message": "..."}}`.
The ID is null when authentication or input parsing has not established it.
Status codes: 401 authentication; 400 body timeout; 422 invalid input; 403 denied
destination; 413 input too large; 503 busy/pacing with `Retry-After`; 504 timeout;
502 DNS/TLS/network, state persistence, or response-size failure. An API error
never becomes an empty successful upstream response.

## Validate

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip check
.venv/bin/python -m pytest -q
.venv/bin/python tools/smoke.py
```

`requirements.lock` freezes the validated Python 3.10 environment, including test
dependencies. Tests use mock upstreams plus a local self-signed TLS fixture with
an explicitly trusted test CA, and do not probe internal systems. The smoke check
starts a temporary loopback Uvicorn process, fetches only `api.ipify.org`, prints
the observed public IP, restarts it, verifies durable pacing, and cleans up its
processes and temporary state. It creates a transient token without printing it
or putting it in command arguments. Set `FETCH_EXPECTED_EGRESS_IP` to compare the
observed address. Production config and keys are untouched.

## Deploy on the second server

The current deployment uses PM2 with the app named `shopify-fetch`, listening on
`0.0.0.0:8787` (all IPv4 interfaces). It runs as the `shopify-fetch` account, supervised by
root's PM2 daemon. `pm2-root.service` starts PM2 at boot; the original
`shopify-fetch.service` is disabled to prevent duplicate processes.

```bash
sudo -H pm2 list
sudo -H pm2 logs shopify-fetch --lines 50
sudo -H pm2 restart shopify-fetch
```

The installed configuration is `/opt/shopify-fetch/ecosystem.config.cjs`, sourced
from `deploy/ecosystem.config.cjs`. After changing the protected environment file,
reload it and save the updated process list:

```bash
sudo -H pm2 startOrRestart /opt/shopify-fetch/ecosystem.config.cjs --update-env
sudo -H pm2 save
```

Remote callers can use `http://SERVER_IP:8787` when network routing and upstream
firewalls permit it. The server's LAN address is `172.22.23.26`; Internet access
may require a router port forward. All endpoints, including `/healthz`, require
the existing bearer key. PM2's saved environment includes
that key, so `/root/.pm2` is restricted to root.

The following installer creates the original systemd deployment. Running it again
requires stopping the PM2 app first and choosing which supervisor will own it.

```bash
sudo bash deploy/install.sh
```

The installer checks Ubuntu/Debian and port 8787, installs prerequisites, creates
the system user/directories, backs up an existing application, stages a locked
environment and runs its tests, then installs the app and loopback-only systemd
unit. It preserves any existing config and pacing state. A fresh key is generated
only if `/etc/shopify-fetch/service.env` does not exist; the file is root-only and
the key is never printed. This script requires root access; an unprivileged user
cannot install this system service. Application code is root-owned; the service
can write only its state directory. One Uvicorn process listens on 127.0.0.1:8787.
Access logs are disabled to avoid query-string exposure; structured application
log fields include request ID, hostname, outcome, duration, and byte count.

After installation, run the health/connectivity commands from `implementation.md`
with the installed API key. Verify the listener and journal retention, then
restart the system service and check authenticated health again. Check the real
production client's egress rather than assuming it matches an arbitrary shell
process. No inbound firewall changes are required or made.

## Main-server handoff

Keep `/etc/shopify-fetch/service.env` restricted. Transfer its API key through an
approved secure channel into a restricted main-server file without overwriting
an existing integration's key. Never send it in chat or commit it.

Use a trusted SSH identity and verify the server's host key before forwarding:

```bash
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 -L 127.0.0.1:18787:127.0.0.1:8787 \
  SSH_USER@SECOND_SERVER_IP
```

The main API base becomes `http://127.0.0.1:18787`. Supervise the tunnel with the
main server's service manager for production. The actual SSH account/identity
and trusted server address must be supplied by the operator.

The original main-server selector/header source was unavailable. The service uses
a stable SHA-256 hostname selection between the supported `chrome123` and
`chrome124` profiles, with curl's profile-specific default headers. Exact parity
with the main server's deterministic selector and header policy is unverified;
replace `browser_profile()` with its sanitized implementation before claiming
exact parity. No new fingerprints or rotation were introduced.

Main-server routing remains separate: integrate both synchronous and asynchronous
callers, reconstruct raw responses, maintain destination-scoped cookies and
central robots/per-store coordination, and use egress-specific advisory locks.
Do not hold the old global lock while waiting for this API, or automatically
retry a remote failure through local egress. Run the actual main-server
integration test there.

Rollback: disable remote routing and its dedicated tunnel first, then run
`sudo systemctl disable --now shopify-fetch`. Restore the timestamped application
backup and unit if replacing an earlier deployment. Preserve unrelated services,
accounts, firewall rules, state, and credentials.
