#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd "$(dirname "$0")/.."
out=${1:-/root/b2k-agent-hub-$(date +%Y%m%d-%H%M%S).tar.gz}
[[ "$out" = /* ]] || { echo "Provide an absolute output path"; exit 1; }
[[ ! -e "$out" ]] || { echo "Backup already exists"; exit 1; }
[[ -f .env && -d data/hub ]] || { echo "No installation"; exit 1; }
echo "Stop new tasks in dashboard and ensure no running jobs first."
docker compose stop worker hub
trap 'docker compose up -d hub worker' EXIT
tar --numeric-owner -czf "$out" .env data/hub data/worker
chmod 600 "$out"
echo "Private backup: $out (contains authentication credentials)"
