# Deployment handoff — 2026-12-23

## Read-only GraphQL POST update

The fetch API now accepts `method: "POST"` only for destination path
`/api/2026-07/graphql.json` without query strings. Send destination header
`Content-Type: application/json` and `body_base64` encoding the UTF-8 JSON object
`{"query":"query ...", "variables":{}, "operationName":"..."}`. `variables`
and `operationName` are optional for a single query. The API route remains
`POST /v1/fetch` and the response envelope is unchanged.

All operations are parsed using pinned `graphql-core==3.2.7`. Any mutation or
subscription rejects the whole document, even if operationName selects a query.
Invalid JSON/base64/GraphQL, duplicate JSON keys, JSON batches, extensions, wrong
paths, and missing/incorrect Content-Type return API 422 before outbound access.
Only query operations and fragments are accepted. Existing authentication, DNS
checks/pinning, TLS, limits, admission lock, and durable GET/POST pacing remain.

Validation: 99 tests passed, including real TLS POST bytes/content-type/path,
mutation rejection, DNS/auth checks, and shared GET/POST pacing. No main-server
workers were activated by this change. Store taxonomy verification remains with
the main-server integration.

Deployed to `/opt/shopify-fetch/app.py` and restarted/saved under PM2. Live
authenticated health via `172.22.23.26:8787` returned 200. Mutation, wrong-path,
and missing-Content-Type probes returned 422. A permitted POST transport probe
to `https://api.ipify.org/api/2026-07/graphql.json` returned API 200 and upstream
520 in the existing response envelope; this verifies POST transport, not Shopify
GraphQL or taxonomy success. The real TLS fixture verified successful POST
responses locally. Prior application backup:
`/opt/shopify-fetch-backup-graphql.HjYrd0`. Existing bearer key and pacing state
were preserved. The first rollout exposed root-only dependency permissions;
those were corrected and import verified as `shopify-fetch` before redeploying.

## Current process supervision

The second-server fetch API now runs under root's PM2 daemon as `shopify-fetch`,
with the application process still using the dedicated `shopify-fetch` account.
The listener is now `0.0.0.0:8787`, accepting IPv4 connections on all interfaces
as requested. Remote callers can use `http://172.22.23.26:8787` on the LAN;
Internet callers need an externally routed address and any required router port
forward. Bearer authentication remains required. `pm2-root.service` is enabled for boot and the original
`shopify-fetch.service` is disabled. Manage it with `sudo -H pm2 list`,
`sudo -H pm2 logs shopify-fetch`, and `sudo -H pm2 restart shopify-fetch`.
The original configuration, key, and pacing state are preserved. PM2 configuration
is `/opt/shopify-fetch/ecosystem.config.cjs`; its source is in `deploy/`.
Main-server integration and the supervised SSH tunnel remain separate work.
The systemd deployment checks below describe the earlier installation.

## Production checks

- Ubuntu 22.04; Python 3.10.12; `curl_cffi==0.13.0`.
- `shopify-fetch.service`: active/running and enabled; one Uvicorn process.
- Listener: **127.0.0.1:8787 only**, confirmed with `ss`.
- Authenticated production health: passed before and after a service restart.
- Production `/v1/fetch` to `https://api.ipify.org/`: API 200, upstream 200.
- Production fetch-client public IPv4: **146.66.146.228**, matching shell curl.
- Staged production environment: **62 tests passed**, one upstream dependency
  deprecation warning; `pip check` passed in staged and installed environments.
- Earlier temporary real Uvicorn checks verified durable pacing after restart.
- `systemd-analyze verify` passed; an unrelated existing snapd unit warning was
  emitted. No firewall rules were changed and no reboot was performed.
- Journald uses the installed systemd defaults: maximum disk usage is 10% of
  the filesystem, capped at 4 GiB, with free-space constraints. No explicit
  retention-time override was found. Reported journal disk use was 3.6 GiB.
- IPv6 egress and a single fixed NAT/address-family route were not verified.

## Deployed files and key

| Purpose | Location |
| --- | --- |
| Application | `/opt/shopify-fetch/app.py` |
| Frozen environment | `/opt/shopify-fetch/requirements.lock` |
| Python environment | `/opt/shopify-fetch/.venv` |
| Production API key/configuration | `/etc/shopify-fetch/service.env` — root-only, mode 0600 |
| Durable pacing | `/var/lib/shopify-fetch/pacing.json` |
| Systemd unit | `/etc/systemd/system/shopify-fetch.service` |

A fresh production API key was generated without printing it. The service runs
as `shopify-fetch`; systemd reads the protected config before dropping privileges.
The user-provided root password was used only for the authorized installer command
(two attempts). Sudo's timestamp cache was invalidated afterward. The supplied
password file was restricted to mode 0600 and added to `.gitignore`.

Per the user's follow-up, store hostname preapproval is not required: empty
`FETCH_ALLOWED_HOSTS` allows arbitrary public HTTPS hostnames. An exact allowlist
is still supported when configured. Internal-address rejection and DNS pinning
remain enforced. No Shopify store was fetched during deployment validation.

## Commands and outcomes

- `sudo bash deploy/install.sh`: completed successfully on the second attempt.
  The installer installed prerequisites, tested a staged locked environment,
  installed root-owned code, created protected configuration, enabled the
  service, and ran production health/listener/egress/restart checks.
- The first attempt was interrupted by an in-place installer update while Bash
  was reading it. It stopped before service creation; the corrected script was
  then rerun successfully.
- During the first attempt, the OS package manager's `needrestart` hook restarted
  existing services, including SSH, nginx, MongoDB, and Redis. All four were
  subsequently confirmed active. The installer now uses `NEEDRESTART_MODE=l`
  to prevent that automatic restart behavior on future runs.
- `.venv/bin/python -m pytest -q`: 62 passed, also repeated by the root installer.
- `.venv/bin/python tools/smoke.py`: real fetch, restart health, and durable pacing
  passed before production deployment.
- `systemd-analyze verify`, `pip check`, shell syntax checks, and Python
  compilation passed. The resolved package versions are frozen in the lockfile.

## Remaining main-server work

Transfer the API key through an approved secure channel into a restricted
main-server file. Supply the actual trusted SSH account/identity and server
address, verify its host key, and supervise a tunnel forwarding
`127.0.0.1:18787` to this server's `127.0.0.1:8787`. No tunnel was created here.

Integrate synchronous and asynchronous main-server callers, reconstruct raw
responses, maintain destination-scoped cookies and central robots/per-store
coordination, and make the advisory lock/state egress-specific. Do not retry
remote failures through local egress. Run a real permitted store request and the
main-server integration test there.

Exact existing main-server profile selection/header compatibility remains
unverified because its sanitized source was unavailable. The service uses the
two specified supported Chrome profiles with stable hostname selection.

See `README.md` for the API contract, configuration, tunnel command, operations,
and rollback. API responses use `Cache-Control: no-store`; completed upstream
403/404/429/503 responses remain API HTTP 200, distinct from API failures.
