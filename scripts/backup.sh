#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd "$(dirname "$0")/.."
leave=0
legacy_cold=0
resume=""
version=""
held=0
if [[ "${1:-}" == --held-lock-fd9 ]]; then held=1; shift; fi
case "${1:-}" in
  --leave-stopped) leave=1; shift ;;
  --legacy-cold)
    # Old release must be physically fenced by its owner before this command.
    [[ "${2:-}" == --confirm-ingress-blocked && "${3:-}" == --confirm-reconciled && "${4:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
      echo "Usage: backup.sh --legacy-cold --confirm-ingress-blocked --confirm-reconciled OLD_VERSION /absolute/archive.tar.gz" >&2; exit 1; }
    legacy_cold=1; leave=1; version=$4; shift 4 ;;
esac
if [[ "${1:-}" == --resume-epoch ]]; then resume=${2:-}; shift 2; [[ "$resume" =~ ^[0-9a-f]{32}$ ]] || exit 1; fi
[[ $# -le 1 ]] || { echo "Invalid backup arguments"; exit 1; }
out=${1:-/root/b2k-agent-hub-$(date +%Y%m%d-%H%M%S).tar.gz}
[[ "$out" = /* ]] || { echo "Provide an absolute output path"; exit 1; }
[[ ! -e "$out" && ! -L "$out" ]] || { echo "Backup already exists"; exit 1; }
[[ -f .env && -d data/hub && -d data/worker ]] || { echo "Incomplete installation"; exit 1; }
dest=$(realpath -e -- "$(dirname "$out")")
data=$(realpath -e -- data)
[[ "$dest" != "$data" && "$dest" != "$data/"* ]] || { echo "Choose a location outside data/"; exit 1; }
# Serialize local maintenance scripts. The durable DB admission fence also
# controls service mutations; this host lock is not a replacement for it.
if (( held )); then
    # Explicit trusted-host caller, same inherited locked open-file-description.
    [[ -e /proc/$$/fd/9 && /proc/$$/fd/9 -ef .agent-hub-maintenance.lock ]] || exit 1
else
    exec 9>.agent-hub-maintenance.lock
fi
flock -n 9 || { echo "Another local maintenance process is active" >&2; exit 1; }

# Acquire a database gate before any service is stopped. A one-off Hub
# container uses only the local DB and does not start HTTP or WorkBuddy.
gate(){
    if (( held )); then docker compose exec -T hub python -m hub.maintenance "$@"
    else docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance "$@"; fi
}
# Trusted local source and Docker control plane; no credentials/log contents are printed.
stop_proof(){
    local ids id status
    ids=$(docker compose ps -a -q hub worker) || return 1
    [[ $(wc -w <<< "$ids") == 2 ]] || return 1
    for id in $ids; do
        [[ "$id" =~ ^[0-9a-f]{12,64}$ ]] || return 1
        status=$(docker inspect --format '{{.State.Status}}' "$id") || return 1
        [[ "$status" == exited || "$status" == created ]] || return 1
    done
}
observed_image(){
    local id image verified
    id=$(docker compose ps -a -q "$1") || return 1
    [[ "$id" =~ ^[0-9a-f]{12,64}$ ]] || return 1
    image=$(docker inspect --format '{{.Image}}' "$id") || return 1
    [[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    verified=$(docker image inspect --format '{{.Id}}' "$image") || return 1
    [[ "$verified" == "$image" ]] || return 1
    printf '%s' "$image"
}
source_images(){
    hi=$(observed_image hub) || return 1
    wi=$(observed_image worker) || return 1
    # No volumes, credentials, or network; read VERSION from the exact
    # stopped immutable images instead of inferring from the checkout.
    hv=$(docker run --rm --network none --read-only --entrypoint python "$hi" -c 'from hub import VERSION; print(VERSION)') || return 1
    wv=$(docker run --rm --network none --read-only --entrypoint python3 "$wi" -c 'from hub import VERSION; print(VERSION)') || return 1
    [[ "$hv" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$hv" == "$wv" ]] || return 1
}
export HUB_DB="$(pwd)/data/hub/hub.sqlite3"
schema=$(python3 -m hub.maintenance protocol)
if [[ "$schema" == v040 ]] || (( legacy_cold )); then python3 -m hub.recovery_admin preflight "$(pwd)" "$out"; fi
if (( legacy_cold )); then
    [[ "$schema" == legacy ]] || { echo "Expected legacy database" >&2; exit 1; }
    stop_proof || { echo "Hub/Worker must already be physically stopped" >&2; exit 1; }
    source_images || { echo "Cannot establish stopped source images" >&2; exit 1; }
    [[ "$version" == "$hv" ]] || { echo "Requested legacy version differs from actual image version" >&2; exit 1; }
    token=$(openssl rand -hex 16)
    python3 -m hub.recovery_admin prepare-legacy "$(pwd)" "$token" --confirm-offline
    python3 -m hub.recovery_admin preflight "$(pwd)" "$out"
    python3 -m hub.recovery_admin archive "$(pwd)" "$out" --legacy --version "$version" --hub-image-id "$hi" --worker-image-id "$wi" --confirm-offline
    echo "Legacy cold snapshot sealed. Do not restart old services or reopen ingress."
    exit 0
fi
if [[ "$schema" == v040 ]]; then
    token=${resume:-$(openssl rand -hex 16)}
    echo "Maintenance epoch: $token" >&2
    # On any error the durable fence remains and original service state is
    # NOT restored automatically. An explicit owner recovery is required.
    # The legacy EXIT trap below is never installed for v0.4.0.
    state=$(python3 -m hub.maintenance state)
    if [[ "$state" == "sealed $token" && -n "$resume" ]]; then
        : # retrying an already-sealed stopped snapshot, never reopen automatically
        leave=1
    else
        gate begin "$token"
        sealed=0
        for ((i=0;i<31;i++)); do
            if gate seal "$token"; then sealed=1; break; fi
            (( i==30 )) || sleep 2
        done
        (( sealed )) || { echo "Not drained; keep frozen and inspect. Retry with --resume-epoch $token" >&2; exit 1; }
    fi
    active=$(docker compose ps --services --status running hub worker)
    running=()
    for service in worker hub; do
        if grep -Fxq "$service" <<< "$active"; then running+=("$service"); fi
    done
    if (( ${#running[@]} )); then docker compose stop "${running[@]}"; fi
    stop_proof || { echo "Cannot prove services stopped; keep sealed" >&2; exit 1; }
    source_images || { echo "Cannot establish stopped source images; keep sealed" >&2; exit 1; }
    python3 -m hub.recovery_admin preflight "$(pwd)" "$out"
    python3 -m hub.recovery_admin archive "$(pwd)" "$out" --version "$hv" --hub-image-id "$hi" --worker-image-id "$wi" --confirm-offline
    if (( leave )); then
        echo "Cold snapshot complete. Admission sealed; services remain stopped."
        exit 0
    fi
    # Only ordinary successful backup may restore original service state.
    # Restart behind the still-sealed gate; if Docker start partially fails,
    # admission remains sealed and no external write can slip through.
    stop_proof
    if (( ${#running[@]} )); then
        docker compose start "${running[@]}"
        restarted=$(docker compose ps --services --status running hub worker)
        for service in "${running[@]}"; do grep -Fxq "$service" <<< "$restarted" || exit 1; done
    fi
    gate release-sealed "$token" --confirm-reviewed
    echo "Private backup: $out (contains authentication credentials)"
    exit 0
fi
[[ "$schema" == legacy && "$leave" == 0 && -z "$resume" ]] || {
    echo "Legacy database requires --legacy-cold with external fence for a final upgrade snapshot" >&2; exit 1; }
echo "Legacy ordinary backup only; NOT a final upgrade snapshot." >&2
# Historical ordinary backup compatibility; not used for modern sealed backups.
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
