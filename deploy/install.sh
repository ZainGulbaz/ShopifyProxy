#!/usr/bin/env bash
# Run as root on the second server after reviewing this script.
set -euo pipefail
if [[ $(id -u) != 0 ]]; then
    echo 'Root is required: sudo bash deploy/install.sh' >&2
    exit 1
fi
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
. /etc/os-release
case "$ID" in ubuntu|debian) ;; *) echo 'Review OS-specific installation before proceeding.' >&2; exit 1;; esac
if [[ $(ss -H -ltn 'sport = :8787' | wc -l) != 0 ]] && ! systemctl is-active --quiet shopify-fetch; then
    echo 'Port 8787 is already in use by another service.' >&2
    exit 1
fi
apt-get update
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y python3 python3-venv ca-certificates curl openssl
getent passwd shopify-fetch >/dev/null || useradd --system --home-dir /var/lib/shopify-fetch --shell /usr/sbin/nologin shopify-fetch
install -d -m 0755 /opt/shopify-fetch
install -d -m 0700 /etc/shopify-fetch
install -d -o shopify-fetch -g shopify-fetch -m 0700 /var/lib/shopify-fetch
backup_dir="/opt/shopify-fetch-backup-$(date -u +%Y%m%dT%H%M%SZ)"
if [[ -f /opt/shopify-fetch/app.py || -f /etc/systemd/system/shopify-fetch.service ]]; then
    install -d -m 0700 "$backup_dir"
    cp -a /opt/shopify-fetch "$backup_dir/application"
    if [[ -f /etc/systemd/system/shopify-fetch.service ]]; then cp -a /etc/systemd/system/shopify-fetch.service "$backup_dir/"; fi
    echo "Existing application backed up to $backup_dir"
fi
# Stage and validate before replacing the running application.
stage_dir=$(mktemp -d /opt/shopify-fetch-stage.XXXXXX)
trap 'rm -rf -- "$stage_dir"' EXIT
python3 -m venv "$stage_dir/.venv"
"$stage_dir/.venv/bin/pip" install -r "$source_dir/requirements.lock"
"$stage_dir/.venv/bin/pip" check
cp "$source_dir/app.py" "$stage_dir/app.py"
cp -r "$source_dir/tests" "$stage_dir/tests"
(cd "$stage_dir" && .venv/bin/python -m pytest -q)
if [[ ! -e /etc/shopify-fetch/service.env ]]; then
    python3 - <<'PY'
import os
import secrets
fd = os.open('/etc/shopify-fetch/service.env', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write('FETCH_API_KEY=' + secrets.token_urlsafe(48) + '\n'
            'FETCH_ALLOWED_HOSTS=\n'
            'FETCH_EXPECTED_EGRESS_IP=\n'
            'FETCH_MIN_GAP_SECONDS=3.5\n'
            'FETCH_TIMEOUT_SECONDS=45\n'
            'FETCH_MAX_RESPONSE_BYTES=33554432\n'
            'FETCH_MAX_REQUEST_BYTES=1048576\n')
print('Created /etc/shopify-fetch/service.env; API key was not printed.')
PY
fi
# Stop only this service before changing files; preserve durable pacing and configuration.
if systemctl is-active --quiet shopify-fetch; then systemctl stop shopify-fetch; fi
install -m 0644 "$source_dir/app.py" "$source_dir/logging.json" "$source_dir/requirements.txt" "$source_dir/requirements.lock" /opt/shopify-fetch/
install -d -m 0755 /opt/shopify-fetch/tests
install -m 0644 "$source_dir/tests/"*.py /opt/shopify-fetch/tests/
python3 -m venv /opt/shopify-fetch/.venv
/opt/shopify-fetch/.venv/bin/pip install -r /opt/shopify-fetch/requirements.lock
/opt/shopify-fetch/.venv/bin/pip check
install -m 0644 "$source_dir/deploy/shopify-fetch.service" /etc/systemd/system/shopify-fetch.service
systemd-analyze verify /etc/systemd/system/shopify-fetch.service
systemctl daemon-reload
systemctl enable --now shopify-fetch
"/opt/shopify-fetch/.venv/bin/python" "$source_dir/deploy/verify.py"
systemctl status shopify-fetch --no-pager
ss -ltnp 'sport = :8787'
journalctl -u shopify-fetch -n 25 --no-pager
journalctl --disk-usage
printf '%s\n' 'Next: run the operator check, verify bounded journal retention, then configure the SSH tunnel.'
