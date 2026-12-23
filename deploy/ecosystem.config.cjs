// Run with sudo: the production environment file is intentionally root-only.
const fs = require('node:fs');

const env = { PYTHONUNBUFFERED: '1' };
for (const line of fs.readFileSync('/etc/shopify-fetch/service.env', 'utf8').split(/\r?\n/)) {
  if (!line || line.startsWith('#')) continue;
  const separator = line.indexOf('=');
  if (separator > 0) {
    const name = line.slice(0, separator);
    if (name.startsWith('FETCH_')) env[name] = line.slice(separator + 1);
  }
}
if (!env.FETCH_API_KEY) throw new Error('Production FETCH_API_KEY is missing');

module.exports = {
  apps: [{
    name: 'shopify-fetch',
    cwd: '/opt/shopify-fetch',
    script: '/opt/shopify-fetch/.venv/bin/uvicorn',
    interpreter: 'none',
    args: 'app:app --host 0.0.0.0 --port 8787 --workers 1 --limit-concurrency 8 --backlog 16 --timeout-keep-alive 5 --no-access-log --log-level info --log-config /opt/shopify-fetch/logging.json',
    uid: 'shopify-fetch',
    gid: 'shopify-fetch',
    instances: 1,
    exec_mode: 'fork',
    autorestart: true,
    restart_delay: 5000,
    kill_timeout: 60000,
    env,
  }],
};
