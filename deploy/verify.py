"""Root-only post-install checks; never print API keys, cookies, or body content."""
import base64
import ipaddress
import json
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

config = dict(line.split('=', 1) for line in Path('/etc/shopify-fetch/service.env').read_text().splitlines()
              if line and not line.startswith('#') and '=' in line)
key = config['FETCH_API_KEY']
client = build_opener(ProxyHandler({}))


def call(path, payload=None):
    request = Request('http://127.0.0.1:8787' + path,
                      data=json.dumps(payload).encode() if payload is not None else None,
                      headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    try:
        with client.open(request, timeout=60) as response:
            return response.status, json.load(response), response.headers
    except HTTPError as exc:
        return exc.code, json.load(exc), exc.headers


def ready():
    for _ in range(100):
        try:
            if call('/healthz')[0] == 200:
                print('Authenticated production health: passed')
                return
        except (URLError, ConnectionError):
            pass
        time.sleep(0.1)
    raise SystemExit('Production service did not become ready')


ready()
listeners = subprocess.check_output(['ss', '-H', '-ltn', 'sport = :8787'], text=True).splitlines()
if len(listeners) != 1 or listeners[0].split()[3] != '127.0.0.1:8787':
    raise SystemExit('Unexpected listener; expected only 127.0.0.1:8787')
print('Loopback-only listener: passed')
allowed = {host.strip().lower() for host in config.get('FETCH_ALLOWED_HOSTS', '').split(',') if host.strip()}
if allowed and 'api.ipify.org' not in allowed:
    print('Production egress check skipped: api.ipify.org is outside the configured allowlist')
else:
    status, data, headers = call('/v1/fetch', {'request_id': 'production-egress-check', 'url': 'https://api.ipify.org/'})
    if status == 503 and data.get('error', {}).get('code') == 'cooldown':
        print('Production egress check deferred: existing durable cooldown is active')
    else:
        if status != 200 or data.get('upstream_status') != 200:
            raise SystemExit(f'Production egress check failed: API {status}, upstream {data.get("upstream_status")}')
        observed = ipaddress.ip_address(base64.b64decode(data['body_base64'], validate=True).decode().strip())
        expected = config.get('FETCH_EXPECTED_EGRESS_IP', '')
        if expected and observed != ipaddress.ip_address(expected):
            raise SystemExit('Production egress does not match configured expectation')
        print('Production fetch-client egress IP:', observed)
subprocess.run(['systemctl', 'restart', 'shopify-fetch'], check=True)
ready()
print('Production service restart: passed')
