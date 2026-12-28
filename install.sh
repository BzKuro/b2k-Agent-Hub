#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
REPO=https://github.com/BzKuro/b2k-Agent-Hub.git
DEST=${INSTALL_DIR:-/opt/b2k-agent-hub}
command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || { echo "Please install Docker Engine and Compose v2 (1Panel is supported)."; exit 1; }
command -v git >/dev/null && command -v openssl >/dev/null || { echo "Install git and openssl first."; exit 1; }
if [[ -f ./compose.yaml && -f ./hub/server.py && -f ./worker/runner.py ]]; then DEST=$(pwd); fi
if [[ ! -d "$DEST/.git" ]]; then
  mkdir -p "$(dirname "$DEST")"
  git clone "$REPO" "$DEST"
fi
cd "$DEST"
[[ -f compose.yaml && -f worker/runner.py ]] || { echo "Not an Agent Hub checkout"; exit 1; }
if [[ ! -e .env ]]; then
  DOMAIN=${HUB_BASE_URL:-}
  if [[ -z "$DOMAIN" ]]; then read -r -p "HTTPS URL, e.g. https://hub.example.com: " DOMAIN </dev/tty; fi
  [[ "$DOMAIN" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || { echo "Enter an HTTPS origin without path or trailing slash."; exit 1; }
  cat > .env <<ENV
HUB_BASE_URL=$DOMAIN
ADMIN_PASSWORD=$(openssl rand -hex 24)
WORKER_TOKEN=$(openssl rand -hex 32)
HUB_PORT=${HUB_PORT:-8765}
WORKER_SLOTS=1
HUB_MEMORY=256m
WORKER_MEMORY=896m
WORKSPACE_SIZE=192m
CODEBUDDY_VERSION=latest
HINDSIGHT_MCP_URL=
HINDSIGHT_TOKEN=
ENV
fi
chmod 600 .env
mkdir -p data/{hub,worker}
chown 10000:10000 data/hub
chown 10001:10001 data/worker
chmod 700 data/hub data/worker
TLS=${ENABLE_CADDY:-0}
if [[ "$TLS" == "1" ]]; then docker compose --profile tls up -d --build; else docker compose up -d --build; fi
echo "Installed in $DEST"
grep '^HUB_BASE_URL=' .env
echo "MCP: $(sed -n 's/^HUB_BASE_URL=//p' .env)/mcp"
echo "Admin password (keep private): $(sed -n 's/^ADMIN_PASSWORD=//p' .env)"
echo "For existing 1Panel, reverse proxy to http://127.0.0.1:$(sed -n 's/^HUB_PORT=//p' .env); enable HTTPS; block /worker/*."
echo "WorkBuddy login: cd $DEST && docker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy"
