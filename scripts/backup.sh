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

# Acquire a database gate before any service is stopped. A one-off Hub
# container uses only the local DB and does not start HTTP or WorkBuddy.
gate(){ docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance "$@"; }
token=$(openssl rand -hex 16)
running=()
tmp=""
attempted=0
stop_attempted=0
cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    [[ -z "$tmp" ]] || rm -f -- "$tmp" || rc=1
    if (( attempted )); then
        if ! gate release "$token"; then
            echo "Backup gate could not be released; inspect maintenance state before resuming." >&2
            rc=1
        fi
    fi
    if (( stop_attempted && ${#running[@]} )); then
        docker compose start "${running[@]}" || rc=1
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
attempted=1
gate acquire "$token"
active=$(docker compose ps --services --status running hub worker)
for service in worker hub; do
    if grep -Fxq "$service" <<< "$active"; then running+=("$service"); fi
done
tmp=$(mktemp -- "$dest/.agent-hub-backup.XXXXXXXX")
if (( ${#running[@]} )); then
    stop_attempted=1
    docker compose stop "${running[@]}"
fi

# Archive retains the backup gate so an isolated restore cannot claim a task
# until the owner explicitly inspects and unlocks it.
paths=(.env data/hub data/worker)
if [[ -d data/outbox ]]; then paths+=(data/outbox); fi
tar --numeric-owner -czf "$tmp" "${paths[@]}"
tar -tzf "$tmp" >/dev/null
chmod 600 "$tmp"
ln -T -- "$tmp" "$out"
echo "Private backup: $out (contains authentication credentials; restore is gated)"
