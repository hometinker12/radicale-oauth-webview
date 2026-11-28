#!/bin/sh
# One-time setup on the Docker host: env files with fresh secrets, data folders.
# Safe to re-run: existing env files are left alone.
set -eu
# Everything created below, secrets included, is private to the owner from the start.
umask 077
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
# chown and chmod below follow symlinks; data/ may belong to uid 1000 after a first run.
for d in data data/collections data/apppass; do
  if [ -L "$d" ]; then
    echo "error: $d is a symlink; remove it and re-run" >&2
    exit 1
  fi
done
if [ "$(id -u)" = "0" ]; then
  as_root=""
else
  as_root="sudo"
fi
# After the chown only uid 1000 (or root) may change the modes, so go through sudo.
$as_root chown -R 1000:1000 data
$as_root chmod 700 data data/collections data/apppass
echo "data/ ready (owned by uid 1000, mode 700)"

network="${PROXY_NETWORK:-proxy}"
docker network inspect "$network" >/dev/null 2>&1 || {
  echo "note: Docker network '$network' doesn't exist. Create it, or set PROXY_NETWORK"
  echo "      in .env to the network your reverse proxy is attached to."
}
