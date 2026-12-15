#!/usr/bin/env bash
# Build and (re)start CaseGraph + HydraDB behind Caddy (automatic HTTPS) on one EC2 host.
#
#   Run on the instance from the unpacked bundle directory:  ./deploy/aws_run.sh
#   Needs /home/ubuntu/casegraph.env with BEDROCK_MANTLE_API_KEY, AWS_REGION_NAME,
#   CASEGRAPH_MODEL (never committed). The site is served at https://<ip-with-dashes>.sslip.io
#
# The CaseGraph container wipes and re-creates its HydraDB data dir on every start and
# replays each case from SQLite, so restarts never reuse a HydraDB volume.
set -euo pipefail
cd "$(dirname "$0")/.."

ENV_FILE="${CASEGRAPH_ENV_FILE:-/home/ubuntu/casegraph.env}"
# docker --env-file keeps quotes literally (KEY="v" passes the quotes); strip them.
sed -i -E "s/^([A-Z_]+)=\"(.*)\"$/\1=\2/" "$ENV_FILE"
TOKEN=$(curl -fsS -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 60")
IP=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/public-ipv4)
HOST="${CASEGRAPH_HOST:-${IP//./-}.sslip.io}"

docker build -f deploy/Dockerfile -t casegraph:latest .
docker network create casegraph-net >/dev/null 2>&1 || true

docker rm -f casegraph >/dev/null 2>&1 || true
docker run -d --name casegraph --restart unless-stopped --network casegraph-net \
  --env-file "$ENV_FILE" \
  -e CASEGRAPH_TRUSTED_PROXIES=172.16.0.0/12 \
  casegraph:latest

mkdir -p "$HOME/caddy" 2>/dev/null || true
CADDYFILE="$HOME/caddy/Caddyfile"
DESIRED="$HOST {
  encode gzip
  reverse_proxy casegraph:7860
}"
# Rewrite the Caddyfile only when it changed. If the file is root-owned (a previous
# sudo deploy) the write fails; that is fine when the config is already up to date.
caddy_changed=0
if [ ! -f "$CADDYFILE" ] || [ "$(cat "$CADDYFILE" 2>/dev/null)" != "$DESIRED" ]; then
  if printf '%s\n' "$DESIRED" > "$CADDYFILE" 2>/dev/null; then
    caddy_changed=1
  else
    echo "warning: cannot write $CADDYFILE; keeping existing config" >&2
  fi
fi
# Only recreate the proxy when its config changed or it is not running.
if [ "$caddy_changed" = 1 ] || ! docker inspect caddy >/dev/null 2>&1; then
  docker rm -f caddy >/dev/null 2>&1 || true
  docker run -d --name caddy --restart unless-stopped --network casegraph-net \
    -p 80:80 -p 443:443 \
    -v "$CADDYFILE:/etc/caddy/Caddyfile:ro" \
    -v caddy-data:/data \
    caddy:2
fi

echo "CaseGraph starting at https://$HOST"
