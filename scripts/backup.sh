#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd "$(dirname "$0")/.."
out=${1:-/root/b2k-agent-hub-$(date +%Y%m%d-%H%M%S).tar.gz}
[[ "$out" = /* ]] || { echo "Provide an absolute output path"; exit 1; }
[[ ! -e "$out" && ! -L "$out" ]] || { echo "Backup already exists"; exit 1; }
[[ -f .env && -d data/hub && -d data/worker ]] || { echo "Incomplete installation"; exit 1; }
dest=$(realpath -e -- "$(dirname "$out")")
data=$(realpath -e -- data)
[[ "$dest" != "$data" && "$dest" != "$data/"* ]] || { echo "Choose a location outside data/"; exit 1; }

echo "Pause the queue in the dashboard and ensure no running jobs first."
active=$(docker compose ps --services --status running hub worker)
running=()
for service in worker hub; do
    if grep -Fxq "$service" <<< "$active"; then running+=("$service"); fi
done
tmp=$(mktemp -- "$dest/.agent-hub-backup.XXXXXXXX")
cleanup() {
    local rc=$?
    rm -f -- "$tmp" || rc=1
    if (( ${#running[@]} )); then
        docker compose start "${running[@]}" || rc=1
    fi
    exit "$rc"
}
trap cleanup EXIT
if (( ${#running[@]} )); then docker compose stop "${running[@]}"; fi

# The requested name only becomes visible once the complete archive is readable.
tar --numeric-owner -czf "$tmp" .env data/hub data/worker
tar -tzf "$tmp" >/dev/null
chmod 600 "$tmp"
ln -T -- "$tmp" "$out"
echo "Private backup: $out (contains authentication credentials)"
