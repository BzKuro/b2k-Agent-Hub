#!/usr/bin/env bash
# Restore a private, verified sealed snapshot into a NEW isolated data directory.
# No network, Docker start, or in-place overwrite is performed here.
set -Eeuo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $# == 3 && "$1" == --confirm-isolated-offline && "$2" = /* && "$3" = /* ]] || {
  echo "Usage: restore.sh --confirm-isolated-offline /private/sealed.tar.gz /absolute/new-recovery-directory" >&2; exit 1; }
exec 9>.agent-hub-maintenance.lock
flock -n 9 || { echo "Another local maintenance process is active" >&2; exit 1; }
python3 -m hub.recovery_admin restore "$2" "$3" --confirm-offline
cat <<'EOF'
Cold restore prepared; no service started. Keep all ingress physically closed.
Use the version-matched source and verified images in a separate recovery installation.
Historical OAuth/session credentials and the old password are invalidated; read the new
password privately from the recovered .env. Do not start Worker until the owner confirms
upstream credentials/login state (GitHub, WorkBuddy and any external account) are current.
Keep the persisted recovery gate until independent validation and explicit local release.
Do not copy recovered data over a live installation or automatically restart services.
EOF
