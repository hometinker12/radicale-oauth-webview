#!/bin/sh
# One-time setup on the Docker host: env files with fresh secrets, data folders.
# Safe to re-run: existing env files are left alone.
set -eu
cd "$(dirname "$0")/.."

gen() { head -c 48 /dev/urandom | base64 | tr -d '\n/+=' | cut -c1-48; }

if [ ! -f shared.env ]; then
  sed "s|^RADICALE_APPPASS_SERVICE_SECRET=.*|RADICALE_APPPASS_SERVICE_SECRET=$(gen)|" shared.env.example > shared.env
  echo "created shared.env"
fi
if [ ! -f web.env ]; then
  sed "s|^WEB_SECRET_KEY=.*|WEB_SECRET_KEY=$(gen)|" web.env.example > web.env
  echo "created web.env (fill in the OIDC_* and RADICALE_URL values)"
fi
chmod 600 shared.env web.env

mkdir -p data/collections data/apppass
if [ "$(id -u)" = "0" ]; then
  chown -R 1000:1000 data
else
  sudo chown -R 1000:1000 data
fi
echo "data/ ready (owned by uid 1000)"

network="${PROXY_NETWORK:-proxy}"
docker network inspect "$network" >/dev/null 2>&1 || {
  echo "note: Docker network '$network' doesn't exist. Create it, or set PROXY_NETWORK"
  echo "      in .env to the network your reverse proxy is attached to."
}
