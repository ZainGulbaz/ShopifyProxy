"""Temporary loopback API, real egress check, restart and durable pacing check.

Run from the repository with .venv/bin/python tools/smoke.py. No deployment
configuration is read or changed. Generated tokens stay in process memory/env.
"""
import base64
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
CLIENT = build_opener(ProxyHandler({}))


def call(port, key, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(f'http://127.0.0.1:{port}{path}', data=data,
                  headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    try:
        with CLIENT.open(req, timeout=60) as response:
            return response.status, json.load(response), response.headers
    except HTTPError as exc:
        return exc.code, json.load(exc), exc.headers


def main():
    with tempfile.TemporaryDirectory(prefix='shopify-fetch-smoke-') as state:
        key = secrets.token_urlsafe(48)
        env = {**os.environ, 'FETCH_API_KEY': key, 'FETCH_ALLOWED_HOSTS': 'api.ipify.org',
               'FETCH_SMOKE_STATE': state, 'FETCH_MIN_GAP_SECONDS': '15'}
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        code = (
            'import os; from pathlib import Path; import uvicorn; '
            'from app import Settings, create_app; '
            's=Settings.from_env(); s.state_dir=Path(os.environ["FETCH_SMOKE_STATE"]); '
            f'uvicorn.run(create_app(s), host="127.0.0.1", port={port}, access_log=False, log_level="warning")'
        )
        def start():
            process = subprocess.Popen([sys.executable, '-c', code], cwd=ROOT, env=env)
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError('Smoke service failed to start')
                try:
                    if call(port, key, '/healthz')[0] == 200:
                        return process
                except (URLError, ConnectionError):
                    pass
                time.sleep(0.1)
            process.terminate()
            process.wait(timeout=10)
            raise RuntimeError('Smoke service did not become ready')
        def stop(process):
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process = start()
        payload = {'request_id': 'egress-smoke', 'url': 'https://api.ipify.org/'}
        try:
            status, data, headers = call(port, key, '/v1/fetch', payload)
            assert status == 200, (status, data)
            assert data['upstream_status'] == 200, data['upstream_status']
            observed = str(ipaddress.ip_address(base64.b64decode(data['body_base64']).decode().strip()))
            print('Fetch-client egress IP:', observed)
            expected = os.getenv('FETCH_EXPECTED_EGRESS_IP', '')
            if expected:
                assert ipaddress.ip_address(observed) == ipaddress.ip_address(expected), 'Unexpected egress IP'
            assert headers['Cache-Control'] == 'no-store'
            print('Authenticated live fetch: passed')
        finally:
            stop(process)
        process = start()
        try:
            assert call(port, key, '/healthz')[0] == 200
            status, data, headers = call(port, key, '/v1/fetch', payload)
            assert status == 503 and data['error']['code'] == 'cooldown'
            assert int(headers['Retry-After']) > 0
            print('Restart health and durable pacing: passed')
        finally:
            stop(process)


if __name__ == '__main__':
    main()
