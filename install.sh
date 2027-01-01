#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
REPO=https://github.com/BzKuro/b2k-Agent-Hub.git
DEST=${INSTALL_DIR:-/opt/b2k-agent-hub}
REQUEST=""
OPERATION=""
SNAPSHOT=""
INGRESS=0
EXTERNAL=0
PROXY_MIGRATED=0
LEGACY_CADDY=0
PROFILE_REQUEST=${RESOURCE_PROFILE:-}
PROFILE_FLAG=0
while (( $# )); do
  case "$1" in
    --setup) echo "Public HTTP setup mode was removed. Configure an external HTTPS origin." >&2; exit 1 ;;
    --https)
      [[ -z "$REQUEST" ]] || { echo "Only one mode option is allowed."; exit 1; }
      REQUEST=https; shift ;;
    --upgrade)
      [[ -z "$OPERATION" && "${2:-}" = /* ]] || { echo "Use --upgrade /absolute/sealed-backup.tar.gz"; exit 1; }
      OPERATION=upgrade; SNAPSHOT=$2; shift 2 ;;
    --upgrade-auto)
      [[ -z "$OPERATION" ]] || { echo "Only one maintenance operation is allowed."; exit 1; }
      OPERATION=auto; shift ;;
    --recover)
      [[ -z "$OPERATION" ]] || { echo "Only one maintenance operation is allowed."; exit 1; }
      OPERATION=recover; shift ;;
    --resource-profile)
      [[ $PROFILE_FLAG == 0 && "${2:-}" =~ ^(auto|light|standard)$ && ( -z "$PROFILE_REQUEST" || "$PROFILE_REQUEST" == "$2" ) ]] || { echo "Use --resource-profile auto|light|standard for a new installation." >&2; exit 1; }
      PROFILE_REQUEST=$2; PROFILE_FLAG=1; shift 2 ;;
    --confirm-ingress-blocked) INGRESS=1; shift ;;
    --confirm-external-credentials) EXTERNAL=1; shift ;;
    --confirm-external-https) PROXY_MIGRATED=1; shift ;;
    --help|-h)
      echo "Usage: bash install.sh [--https] [--resource-profile auto|light|standard]"
      echo "Existing modern DB: --upgrade-auto --confirm-ingress-blocked [--https]"
      echo "Existing DB: --upgrade /absolute/final-sealed.tar.gz --confirm-ingress-blocked"
      echo "Prepared historical restore: --recover --confirm-ingress-blocked --confirm-external-credentials"
      echo "Retiring an already stopped legacy bundled proxy: --confirm-external-https"
      exit 0 ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done
[[ -z "$PROFILE_REQUEST" || "$PROFILE_REQUEST" =~ ^(auto|light|standard)$ ]] || { echo "Resource profile must be auto, light or standard." >&2; exit 1; }
# The selected or already persisted .env is authoritative. Stale resource
# exports must not change a deployment after its exact configuration was saved.
unset RESOURCE_PROFILE HUB_MEMORY WORKER_MEMORY WORKSPACE_SIZE WORKER_SLOTS
[[ -z "${ENABLE_CADDY:-}" || "$ENABLE_CADDY" == 0 ]] || { echo "Bundled Caddy was removed; configure external HTTPS." >&2; exit 1; }
command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || { echo "请先安装 Docker Engine 和 Compose v2（兼容 1Panel）。"; exit 1; }
command -v git >/dev/null && command -v openssl >/dev/null && command -v python3 >/dev/null || { echo "请先安装 git、openssl 和 Python 3。"; exit 1; }
if [[ -f ./compose.yaml && -f ./hub/server.py && -f ./worker/runner.py ]]; then DEST=$(pwd); fi
if [[ ! -d "$DEST/.git" ]]; then
  mkdir -p "$(dirname "$DEST")"
  git clone "$REPO" "$DEST"
fi
cd "$DEST"
[[ -f compose.yaml && -f worker/runner.py ]] || { echo "Not an Agent Hub checkout"; exit 1; }
get_env(){ sed -n "s/^$1=//p" .env | tail -n 1; }
exec 9>.agent-hub-maintenance.lock
flock -n 9 || { echo "Another local maintenance process is active" >&2; exit 1; }
# A real existing DB is never rebuilt/reopened from ordinary install.sh.
# Caller first physically isolates every ingress (including local bypass),
# drains and creates a final sealed snapshot. We validate the exact captured
# file set, durable epoch, and actual stopped Docker container state.
stop_proof(){
  local ids id status
  ids=$(docker compose ps -a -q hub worker) || return 1
  [[ $(wc -w <<< "$ids") == 2 || ( "${1:-}" == allow-missing && $(wc -w <<< "$ids") -le 2 ) || ( "$OPERATION" == recover && -z "$ids" ) ]] || return 1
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
mounted_sources(){
  local service=$1 id mounts expected destination path
  id=$(docker compose ps -a -q "$service") || return 1
  [[ "$id" =~ ^[0-9a-f]{12,64}$ ]] || return 1
  mounts=$(docker inspect --format '{{range .Mounts}}{{println .Destination .Source}}{{end}}' "$id") || return 1
  local bindings
  if [[ "$service" == hub ]]; then bindings=(/data:data/hub); else bindings=(/home/buddy:data/worker /outbox:data/outbox /managed:data/managed); fi
  for expected in "${bindings[@]}"; do
    destination=${expected%%:*};path=$(realpath -e "${expected#*:}") || return 1
    [[ $(grep -Fc "$destination " <<< "$mounts") == 1 ]] || return 1
    grep -Fxq "$destination $path" <<< "$mounts" || return 1
  done
}
fail(){ echo "$*" >&2; exit 1; }
EXISTING=0
AUTOMATIC=0
AUTO_MARKER=.agent-hub-backup.auto
AUTO_PREVIOUS=""
AUTO_CONFIG_DIGEST=""
source_digest(){
  # Actual checkout bytes, not just git HEAD (tracked edits and untracked
  # build input covered; generated data and private backup state excluded).
  python3 - <<'PYCODE'
import hashlib,os,subprocess
from pathlib import Path
files=set(subprocess.check_output(['git','ls-files','-z','--cached','--others','--exclude-standard']).split(b'\0'))-{b''}
h=hashlib.sha256()
h.update(subprocess.check_output(['git','rev-parse','HEAD']).strip())
for raw in sorted(files):
    p=Path(os.fsdecode(raw))
    if p.is_symlink() or not p.is_file():raise SystemExit('Invalid candidate source member')
    h.update(len(raw).to_bytes(4,'big'));h.update(raw)
    with p.open('rb') as f:
        filehash=hashlib.sha256()
        for chunk in iter(lambda:f.read(1024*1024),b''):filehash.update(chunk)
        d=filehash.digest()
    h.update(d)
print(h.hexdigest())
PYCODE
}
# Match source bytes actually bundled into each built image, not only a
# version tag or a mutable checkout fingerprint.
PACKAGE_SHA_CODE=$(cat <<'PYCODE'
import hashlib,os,sys
from pathlib import Path
paths=[Path(x) for x in sys.argv[1:]]
files=[]
for root in paths:
    files.extend(p for p in (root.rglob('*') if root.is_dir() else [root]) if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc')
h=hashlib.sha256()
for p in sorted(files):
    if p.is_symlink():raise SystemExit('Unexpected symlink in image source')
    raw=os.fsencode(str(p));h.update(len(raw).to_bytes(4,'big'));h.update(raw)
    with p.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
print(h.hexdigest())
PYCODE
)
prove_candidate_packages(){
  local candidate actual
  candidate=$(python3 -c "$PACKAGE_SHA_CODE" hub requirements.txt) || return 1
  actual=$(docker run --rm --network none --read-only --entrypoint python "$hi" -c "$PACKAGE_SHA_CODE" hub requirements.txt) || return 1
  [[ "$candidate" == "$actual" ]] || return 1
  local paths=(worker hub/__init__.py hub/options.py hub/usage.py hub/admin_protocol.py hub/limits.py hub/result_wire.py)
  candidate=$(python3 -c "$PACKAGE_SHA_CODE" "${paths[@]}") || return 1
  actual=$(docker run --rm --network none --read-only --entrypoint python3 "$wi" -c "$PACKAGE_SHA_CODE" "${paths[@]}") || return 1
  [[ "$candidate" == "$actual" ]]
}
auto_proof(){
  python3 - "$AUTO_NONCE" "$AUTO_TREE" "$TARGET_RELEASE" "$SNAPSHOT" "$AUTO_CONFIG_DIGEST" <<'PYCODE'
import hashlib,json,sys
h=hashlib.sha256()
with open(sys.argv[4],'rb') as f:
    for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
d=h.hexdigest()
print(json.dumps(dict(nonce=sys.argv[1],source=sys.argv[2],release=sys.argv[3],archive=d,config=sys.argv[5])))
PYCODE
}
ask(){ read -r -p "$1" "$2" </dev/tty || { echo "无法读取终端输入，请通过 HUB_BASE_URL、HUB_PORT 指定 HTTPS 配置。"; exit 1; }; }
fail(){ echo "$*" >&2; exit 1; }
valid_port(){ [[ "$1" =~ ^[0-9]{1,5}$ ]] && ((10#$1 >= 1 && 10#$1 <= 65535)); }
FRESH_MARKER=.agent-hub-install.new
FRESH_STAGE=.env.install-stage
FRESH=0
FRESH_RESUME=0
OLD_MODE="";OLD_URL=""
[[ ! -L .env ]] || fail "Unsafe configuration path"
if [[ -f .env && ! -L .env ]]; then OLD_MODE=$(get_env HUB_MODE); OLD_MODE=${OLD_MODE:-https}; OLD_URL=$(get_env HUB_BASE_URL); fi
[[ -z "$OLD_MODE" || "$OLD_MODE" == https || "$OLD_MODE" == setup ]] || fail "Invalid existing deployment mode"
if [[ ! -e data/hub/hub.sqlite3 && ! -L data/hub/hub.sqlite3 ]]; then
  [[ -z "$OPERATION" && ! -e "$AUTO_MARKER" ]] || fail "Existing installation footprint has missing database"
  if [[ -e "$FRESH_MARKER" || -L "$FRESH_MARKER" ]]; then FRESH_RESUME=1
  elif [[ -e .env || -L .env || -e data || -L data || -e "$FRESH_STAGE" || -L "$FRESH_STAGE" ]]; then
    fail "Existing installation footprint has missing database; restore or inspect offline, never initialize fresh."
  fi
  FRESH=1
elif [[ -z "$OPERATION" || "$INGRESS" != 1 ]]; then
  fail "Existing installation: isolate all ingress and use --upgrade-auto, --upgrade or --recover. No changes made."
fi
if [[ $FRESH == 0 && -n "${PROFILE_REQUEST:-}" ]]; then
  fail "Resource profile selection is for new installations only; existing deployment values are preserved."
fi
resolve_config(){
PORT="${HUB_PORT:-8765}"
if [[ -f .env ]]; then PORT=${HUB_PORT:-$(get_env HUB_PORT)}; PORT=${PORT:-8765}; fi
# Keep these fixed compatibility keys in marker/config proofs; they are
# not configurable modes. Existing HTTPS installations retain their origin.
TLS=0; MODE=https
valid_port "$PORT" || fail "后台端口不合法。"
URL=${HUB_BASE_URL:-}
if [[ -z "$URL" && "$OLD_MODE" == setup ]]; then
  fail "旧 HTTP 安装需要显式 HUB_BASE_URL=https://你的域名，准备外部 HTTPS 后再升级；未修改数据。"
fi
if [[ -z "$URL" && "$OLD_MODE" == https ]]; then URL=$OLD_URL; fi
if [[ -z "$URL" ]]; then ask "HTTPS 域名（如 https://hub.example.com）: " URL; fi
  URL=$(python3 - "$URL" <<'PYCODE'
import ipaddress,re,sys
m=re.fullmatch(r'https://([A-Za-z0-9.\-]+)(?::([0-9]{1,5}))?',sys.argv[1])
if not m:raise SystemExit('Invalid HTTPS origin')
host,port=m.groups();host=host.lower()
if re.fullmatch(r'[0-9.]+',host):
    try: ip=ipaddress.IPv4Address(host)
    except ValueError:raise SystemExit('Invalid IPv4 HTTPS origin')
    if ip.is_unspecified or ip.is_multicast or int(ip)==0xffffffff:raise SystemExit('Invalid IPv4 HTTPS origin')
elif len(host)>253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in host.split('.')):
    raise SystemExit('Invalid HTTPS hostname')
if port and not 1<=int(port)<=65535:raise SystemExit('Invalid HTTPS origin port')
print('https://'+host+(':'+str(int(port)) if port and int(port)!=443 else ''))
PYCODE
) || fail "请输入有效的 HTTPS origin，不含路径或结尾斜杠。"

valid_port "$PORT" || fail "后台端口不合法。"
PORT=$((10#$PORT)); BIND=127.0.0.1

CLI_OVERRIDE=${CODEBUDDY_VERSION:-}
cli_version=${CLI_OVERRIDE:-$(if [[ -f .env ]]; then get_env CODEBUDDY_VERSION; fi)}
if [[ -z "$CLI_OVERRIDE" && ( -z "$cli_version" || "$cli_version" == latest ) ]]; then cli_version=2.192.0; fi
[[ "$cli_version" =~ ^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$ ]] || fail "Invalid CODEBUDDY_VERSION"
if [[ "$OPERATION" == auto ]]; then
  pinned_cli=$(python3 -c 'from hub.admin_protocol import CLI_PIN; print(CLI_PIN)')
  [[ "$cli_version" == "$pinned_cli" ]] || fail "Automatic upgrade requires candidate pinned CLI $pinned_cli; use reviewed manual upgrade for custom CLI"
fi

}
config_json(){
  python3 - "$MODE" "$URL" "$PORT" "$BIND" "$TLS" "$cli_version" <<'PYCODE'
import json,sys
print(json.dumps(dict(zip(('mode','url','port','bind','tls','cli'),sys.argv[1:])),sort_keys=True))
PYCODE
}
marker_config(){
  python3 - "$1" <<'PYCODE'
import json,os,stat,sys
p=sys.argv[1];st=os.stat(p,follow_symlinks=False)
if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode)!=0o600 or st.st_uid!=os.geteuid() or st.st_nlink!=1:raise SystemExit('Unsafe installation marker')
with open(p) as f:m=json.load(f)
c=m['config']
if set(c)!=set(('mode','url','port','bind','tls','cli')) or any(not isinstance(x,str) or '\n' in x for x in c.values()):raise SystemExit('Invalid marker configuration')
for key in ('mode','url','port','bind','tls','cli'):print(c[key])
PYCODE
}
restore_marker_config(){
  local saved
  saved=$(marker_config "$1") || fail "Invalid interrupted installation marker"
  mapfile -t final <<< "$saved"
  [[ ${#final[@]} == 6 ]] || fail "Invalid saved configuration"
  local expected
  expected=$(python3 - "${final[@]}" <<'PYCODE'
import json,sys
print(json.dumps(dict(zip(('mode','url','port','bind','tls','cli'),sys.argv[1:])),sort_keys=True))
PYCODE
)
  [[ "${final[0]}" == https && "${final[3]}" == 127.0.0.1 && "${final[4]}" == 0 ]] ||
    fail "Interrupted legacy HTTP/Caddy transaction: keep ingress closed and resume the exact original version/options."
  HUB_BASE_URL=${HUB_BASE_URL:-${final[1]}};HUB_PORT=${HUB_PORT:-${final[2]}}
  CODEBUDDY_VERSION=${CODEBUDDY_VERSION:-${final[5]}}
  resolve_config
  [[ "$(config_json)" == "$expected" ]] || fail "Interrupted final configuration differs"

}
check_legacy_ingress(){
  local project root_dir by_project by_root legacy_ids existing_hub id retired_status
  # Retired bundled proxy is no longer a Compose service. Inspect only
  # the exact old installation, before any marker/freeze or other mutation.
  # Never stop/remove a container, delete its certificates, or act on an
  # unrelated reverse proxy. A previously stopped one may be retained.
  project=${COMPOSE_PROJECT_NAME:-$(get_env COMPOSE_PROJECT_NAME)}; project=${project:-b2k-agent-hub}
  [[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "Invalid Compose project name"
  root_dir=$(pwd -P)
  by_project=$(docker ps -aq --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=caddy") || fail "Cannot inspect legacy ingress"
  by_root=$(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$root_dir" --filter "label=com.docker.compose.service=caddy") || fail "Cannot inspect legacy ingress"
  legacy_ids=$(printf '%s\n%s\n' "$by_project" "$by_root" | sed '/^$/d' | sort -u)
  if [[ -n "$legacy_ids" ]]; then
    LEGACY_CADDY=1
    # If an actual old Hub exists, establish its project/path before
    # interpreting obsolete service labels. No raw inspect data is printed.
    existing_hub=$(docker compose ps -a -q hub)
    prove_project(){
      local service=$1 id=$2
      [[ "$id" =~ ^[0-9a-f]{12,64}$ ]] || return 1
      docker inspect --format '{{json .Config.Labels}}' "$id" |
        python3 -c 'import json,sys; labels=json.load(sys.stdin); sys.exit(0 if isinstance(labels,dict) and labels.get("com.docker.compose.project")==sys.argv[1] and labels.get("com.docker.compose.project.working_dir")==sys.argv[2] and labels.get("com.docker.compose.service")==sys.argv[3] else 1)' "$project" "$root_dir" "$service"
    }
    if [[ -n "$existing_hub" ]]; then prove_project hub "$existing_hub" || fail "Legacy ingress project identity is uncertain; inspect before maintenance."; fi
    for id in $legacy_ids; do
      prove_project caddy "$id" || fail "Legacy ingress project identity is uncertain; inspect before maintenance."
      retired_status=$(docker inspect --format '{{.State.Status}}' "$id")
      [[ "$retired_status" == exited || "$retired_status" == created ]] ||
        fail "Legacy bundled Caddy is not stopped. Configure external HTTPS and stop only this verified old service before retrying."
    done
  fi
  if (( LEGACY_CADDY )) && (( ! PROXY_MIGRATED )); then
    fail "Confirm the old bundled proxy is retired and external HTTPS is ready with --confirm-external-https; keep all ingress closed during maintenance."
  fi
}
# Complete old upgrades against the **actual deployed target**, before taking
# any saved config as the new target. A proved completed legacy proxy intent
# is historical, never copied into the new HTTPS-only transaction.
if [[ "$OPERATION" != auto && ( -e "$AUTO_MARKER" || -L "$AUTO_MARKER" ) ]]; then
  fail "Existing automatic upgrade marker; resolve the exact transaction before manual maintenance, or restore into a separate isolated directory."
fi
if [[ "$OPERATION" == auto && ( -e "$AUTO_MARKER" || -L "$AUTO_MARKER" ) ]]; then
  old_marker=$(python3 - "$AUTO_MARKER" <<'PYCODE'
from hub.recovery_admin import read_auto_marker
import json,sys
print(json.dumps(read_auto_marker(sys.argv[1]),sort_keys=True))
PYCODE
)
  old_nonce=$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["nonce"])' "$old_marker")
  old_snapshot="$(pwd)/.agent-hub-backup.$old_nonce.tar.gz"
  old_state=$(HUB_DB="$(pwd)/data/hub/hub.sqlite3" python3 -m hub.maintenance state)
  if [[ "$old_state" == open\ * && ( -e "$old_snapshot" || -L "$old_snapshot" ) ]]; then
    mounted_sources hub && mounted_sources worker || fail "Completed deployment volume mounts differ"
    oldhi=$(observed_image hub);oldwi=$(observed_image worker)
    hv=$(docker run --rm --network none --read-only --entrypoint python "$oldhi" -c 'from hub import VERSION; print(VERSION)')
    wv=$(docker run --rm --network none --read-only --entrypoint python3 "$oldwi" -c 'from hub import VERSION; print(VERSION)')
    [[ "$hv" == "$wv" ]] || fail "Completed Hub/Worker versions differ"
    observed_cli=$(docker run --rm --network none --read-only --entrypoint codebuddy "$oldwi" --version |
      python3 -c 'import re,sys;m=re.search(r"(?<![\d.])\d+\.\d+\.\d+(?:[-+][\w.+-]+)?(?![\d.])",sys.stdin.read());sys.exit(1) if not m else print(m.group())')
    # Inspect only the necessary nonsecret running-container configuration.
    # The raw inspect data stays in the local process/pipe, never output.
    actualhub=$(docker compose ps -a -q hub)
    runtime_config=$(docker inspect --format '{{json .Config.Env}} {{json .HostConfig.PortBindings}}' "$actualhub" |
      python3 -c 'import json,sys;d=json.JSONDecoder();text=sys.stdin.read();env,i=d.raw_decode(text);ports=json.loads(text[i:]);fields=dict(x.split("=",1) for x in env if "=" in x);bindings=ports.get("8080/tcp",[]);keys=("HUB_MODE","HUB_BASE_URL","HUB_IMAGE_ID","WORKER_IMAGE_ID");assert len(bindings)==1;print(json.dumps({**{k:fields[k] for k in keys},"HUB_PORT":bindings[0]["HostPort"],"HUB_BIND":bindings[0]["HostIp"],"CODEBUDDY_VERSION":sys.argv[1]}))' "$observed_cli")
    python3 -m hub.recovery_admin completed-marker "$(pwd)" "$AUTO_MARKER" --hub-image-id "$oldhi" --worker-image-id "$oldwi" --target-release "$hv" --observed-cli "$observed_cli" --runtime-config "$runtime_config" >/dev/null
    # Old target is proved committed; no old configuration is applied.
    AUTO_PREVIOUS=$old_marker
    LEGACY_CADDY=$(python3 -c 'import json,sys;m=json.loads(sys.argv[1]);print(int(m["config"]["tls"]=="1" or m["caddy"]=="caddy"))' "$old_marker")
    resolve_config
  else
    if [[ "$old_state" == open\ * ]]; then
      python3 - "$AUTO_MARKER" <<'PYCODE'
import sys
from hub.recovery_admin import require_unstarted_marker
require_unstarted_marker('.',sys.argv[1])
PYCODE
    fi
    restore_marker_config "$AUTO_MARKER"
  fi
elif (( FRESH_RESUME )); then restore_marker_config "$FRESH_MARKER"
else
  resolve_config
fi
FINAL_CONFIG=$(config_json)

if [[ -e data/hub/hub.sqlite3 || -L data/hub/hub.sqlite3 ]]; then
  EXISTING=1
  [[ -f data/hub/hub.sqlite3 && ! -L data/hub/hub.sqlite3 && -s data/hub/hub.sqlite3 && -f .env && ! -L .env ]] || fail "Existing installation database/config invalid; no fresh install permitted."
  [[ $INGRESS == 1 && -n "$OPERATION" ]] || fail "Existing installation: isolate all ingress and use --upgrade-auto, --upgrade or --recover. No changes made."
  command -v python3 >/dev/null || fail "Cold migration requires trusted local Python 3."
  export HUB_DB="$(pwd)/data/hub/hub.sqlite3"
  schema=$(python3 -m hub.maintenance protocol)
  [[ -z "$(get_env RESTORE_EXTERNAL_UNVERIFIED)" || "$(get_env RESTORE_EXTERNAL_UNVERIFIED)" == 0 || "$OPERATION" == recover ]] || fail "Use --recover for a historical restore."
  check_legacy_ingress
  if [[ "$OPERATION" == auto ]]; then
    AUTOMATIC=1
    [[ "$schema" == v040 ]] || fail "Legacy and historical restores require reviewed manual maintenance."
    TARGET_RELEASE=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' hub/__init__.py)
    [[ "$TARGET_RELEASE" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Invalid candidate release"
    AUTO_TREE=$(source_digest)
    AUTO_CLI=$cli_version
    AUTO_OPTIONS=$FINAL_CONFIG
    AUTO_CONFIG_DIGEST=$(python3 -c 'from hub.recovery_admin import config_digest;import json,sys;print(config_digest(json.loads(sys.argv[1])))' "$AUTO_OPTIONS")
    state=$(python3 -m hub.maintenance state)
    if [[ -n "$AUTO_PREVIOUS" ]] && python3 - "$AUTO_PREVIOUS" "$AUTO_TREE" "$TARGET_RELEASE" "$AUTO_OPTIONS" <<'PYCODE'
import json,sys
v=json.loads(sys.argv[1]);sys.exit(0 if (v['tree'],v['release'],v['config'])==(sys.argv[2],sys.argv[3],json.loads(sys.argv[4])) else 1)
PYCODE
    then
      [[ "$state" == open\ * ]] || fail "Another maintenance transaction is active."
      worker_host=$(docker compose exec -T worker python3 -c 'import os; print(os.getenv("HOSTNAME", "worker"))')
      check_legacy_ingress
      docker compose exec -T hub python -m hub.check "$TARGET_RELEASE" "$cli_version" "$worker_host" ||
        fail "已完成的旧部署健康检查未通过；保留标记，不启动旧入口。"
      unset HUB_BASE_URL HUB_MODE HUB_BIND HUB_PORT ADMIN_PASSWORD WORKER_TOKEN HUB_IMAGE_ID WORKER_IMAGE_ID CODEBUDDY_VERSION
      python3 - "$AUTO_MARKER" "$AUTO_PREVIOUS" <<'PYCODE'
import json,sys
from hub.recovery_admin import publish_auto_marker
publish_auto_marker(sys.argv[1],previous=json.loads(sys.argv[2]))
PYCODE
      echo "已完成的自动升级已核验并收尾；原备份保留，没有重建或新建备份。"
      echo "管理后台: $URL"
      exit 0
    fi
    if [[ "$state" != recovery\ * ]]; then mounted_sources hub && mounted_sources worker || fail "Selected service volume mounts differ from the actual installation"; fi
    if [[ -n "$AUTO_PREVIOUS" || ( ! -e "$AUTO_MARKER" && ! -L "$AUTO_MARKER" ) ]]; then
      [[ "$state" == open\ * ]] || fail "Unrelated maintenance fence; use its reviewed recovery workflow."
      AUTO_NONCE=$(openssl rand -hex 16)
      SNAPSHOT="$(pwd)/.agent-hub-backup.$AUTO_NONCE.tar.gz"
      python3 -m hub.recovery_admin preflight "$(pwd)" "$SNAPSHOT"
      # Durable marker is private and no-clobber. Interrupted attempts keep
      # identity, source bytes and archive name, never generate a blank DB.
      python3 - "$AUTO_MARKER" "$AUTO_NONCE" "$AUTO_TREE" "$TARGET_RELEASE" "$AUTO_OPTIONS" "$AUTO_PREVIOUS" <<'PYCODE'
import sys,json
from hub.recovery_admin import publish_auto_marker
p,nonce,tree,release,config,previous=sys.argv[1:]
publish_auto_marker(p,dict(nonce=nonce,tree=tree,release=release,caddy="",config=json.loads(config)),json.loads(previous) if previous else None)
PYCODE
    else
      [[ -f "$AUTO_MARKER" && ! -L "$AUTO_MARKER" ]] || fail "Unsafe automatic upgrade marker"
      marker=$(python3 - "$AUTO_MARKER" "$AUTO_TREE" "$TARGET_RELEASE" "$AUTO_OPTIONS" <<'PYCODE'
import json,os,re,stat,sys
p,tree,release,options=sys.argv[1:]
st=os.stat(p,follow_symlinks=False)
if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode)!=0o600 or st.st_uid!=os.geteuid():raise SystemExit('Unsafe auto marker')
with open(p) as f:v=json.load(f)
if set(v)!=set(('nonce','tree','release','caddy','config')) or not re.fullmatch(r'[0-9a-f]{32}',v['nonce']) or (v['tree'],v['release'])!=(tree,release) or v['caddy']!='' or v['config']!=json.loads(options):
    raise SystemExit('Interrupted upgrade source/options differ; keep ingress closed')
print(v['nonce'])
PYCODE
)
      AUTO_NONCE=$marker
      SNAPSHOT="$(pwd)/.agent-hub-backup.$AUTO_NONCE.tar.gz"
    fi
    CURRENT_MARKER=$(python3 - "$AUTO_MARKER" <<'PYCODE'
import json,sys
from hub.recovery_admin import read_auto_marker
print(json.dumps(read_auto_marker(sys.argv[1]),sort_keys=True))
PYCODE
)
    if [[ "$state" == recovery\ * ]]; then
      AUTO_EPOCH=$(python3 -m hub.recovery_admin auto-resume "$(pwd)" "$SNAPSHOT" --auto-nonce "$AUTO_NONCE" --source-digest "$AUTO_TREE" --target-release "$TARGET_RELEASE" --config-digest "$AUTO_CONFIG_DIGEST")
      # A matching interrupted candidate may be stopped and rebuilt, while
      # admission remains closed. No old-image assumptions after prepare.
      docker compose stop worker hub
      stop_proof allow-missing || fail "Cannot prove interrupted services stopped."
    else
      [[ "$state" == open\ * || "$state" == "freezing $AUTO_NONCE" || "$state" == "sealed $AUTO_NONCE" ]] || fail "Automatic upgrade marker does not own the current fence."
      if [[ ! -e "$SNAPSHOT" ]]; then
        bash scripts/backup.sh --held-lock-fd9 --leave-stopped --resume-epoch "$AUTO_NONCE" "$SNAPSHOT"
      fi
      stop_proof || fail "Cannot prove sealed source services physically stopped."
      oldhi=$(observed_image hub);oldwi=$(observed_image worker)
      [[ "$(source_digest)" == "$AUTO_TREE" ]] || fail "Candidate source changed"
      python3 -m hub.recovery_admin prepare-upgrade "$(pwd)" "$SNAPSHOT" --hub-image-id "$oldhi" --worker-image-id "$oldwi" --confirm-offline --auto-nonce "$AUTO_NONCE" --source-digest "$AUTO_TREE" --target-release "$TARGET_RELEASE" --config-digest "$AUTO_CONFIG_DIGEST"
    fi
  else
    stop_proof || fail "Cannot prove Hub and Worker physically stopped."
    if [[ "$OPERATION" == upgrade ]]; then
      oldhi=$(observed_image hub);oldwi=$(observed_image worker)
      python3 -m hub.recovery_admin prepare-upgrade "$(pwd)" "$SNAPSHOT" --hub-image-id "$oldhi" --worker-image-id "$oldwi" --confirm-offline
    else
      [[ $EXTERNAL == 1 ]] || fail "Verify current GitHub, WorkBuddy and other upstream credentials before starting Worker."
      python3 -m hub.recovery_admin check-recovery "$(pwd)" --confirm-offline
    fi
  fi
  unset HUB_DB
fi

if (( FRESH )); then
  # Only retry pre-container creation. A database, nonempty volume, or
  # unknown existing container is evidence of an installation, not a blank.
  project=${COMPOSE_PROJECT_NAME:-b2k-agent-hub}
  [[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "Invalid Compose project name"
  known=$(docker ps -aq --filter "label=com.docker.compose.project=$project")
  rooted=$(docker ps -aq --filter "label=com.docker.compose.project.working_dir=$(pwd)")
  [[ -z "$known" && -z "$rooted" ]] || fail "Fresh retry refuses existing containers; inspect offline"
  FRESH_TREE=$(source_digest)
  python3 - "$FRESH_MARKER" "$FRESH_STAGE" "$FRESH_TREE" "$FINAL_CONFIG" "$project" "$FRESH_RESUME" "$PROFILE_REQUEST" <<'PYCODE'
import hashlib,json,os,stat,sys,secrets
from pathlib import Path
from hub.resources import fresh_profile,memory_mib
marker,stage=map(Path,sys.argv[1:3]);tree,cfg,project,resume,profile_request=sys.argv[3:];cfg=json.loads(cfg)
env=Path('.env');data=Path('data')
def sync():
    fd=os.open('.',os.O_RDONLY|os.O_DIRECTORY);os.fsync(fd);os.close(fd)
def clean_dir(path):
    return path.is_dir() and not path.is_symlink()
if data.exists() or data.is_symlink():
    if not clean_dir(data):raise SystemExit('Unsafe fresh data path')
    for child in data.iterdir():
        if child.name not in ('hub','worker','outbox','managed') or not clean_dir(child) or any(child.iterdir()):
            raise SystemExit('Fresh retry refuses nonempty or unknown historical volume')
def private_read(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as f:
        st=os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o600 or st.st_nlink>2:
            raise SystemExit('Unsafe fresh configuration metadata')
        return f.read()
def create_private(path,raw):
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_WRONLY,0o600)
    with os.fdopen(fd,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
if resume=='0':
    if any(p.exists() or p.is_symlink() for p in (marker,stage,env,data)):raise SystemExit('Existing fresh footprint refused')
    profile_request=profile_request or 'auto'
    visible=memory_mib()
    try:resources=fresh_profile(visible,selection=profile_request)
    except ValueError as exc:raise SystemExit(str(exc)) from None
    if visible is None or visible<1024:
        print('Warning: less than 1 GiB visible RAM or unavailable memory detection; verify capacity before running heavy tasks.',file=sys.stderr)
    body=dict(HUB_BASE_URL=cfg['url'],HUB_MODE=cfg['mode'],HUB_BIND=cfg['bind'],
              ADMIN_PASSWORD=secrets.token_hex(24),WORKER_TOKEN=secrets.token_hex(32),HUB_PORT=cfg['port'],
              **resources,CODEBUDDY_VERSION=cfg['cli'],HINDSIGHT_MCP_URL='',HINDSIGHT_TOKEN='')
    raw=''.join(f'{k}={v}\n' for k,v in body.items()).encode()
    create_private(stage,raw)
    create_private(marker,json.dumps(dict(tree=tree,config=cfg,project=project,resource_request=profile_request,sha256=hashlib.sha256(raw).hexdigest()),sort_keys=True).encode())
    sync()
else:
    m=json.loads(private_read(marker))
    if (set(m)!=set(('tree','config','project','resource_request','sha256')) or
        (m['tree'],m['config'],m['project'])!=(tree,cfg,project) or
        m['resource_request'] not in ('auto','light','standard') or
        profile_request and profile_request!=m['resource_request']):
        raise SystemExit('Fresh retry source, configuration or resource profile differs')
    if not (stage.exists() or env.exists()):raise SystemExit('Fresh retry missing exact configuration')
    if (env.exists() or env.is_symlink()) and not stage.exists() and env.lstat().st_nlink!=1:
        raise SystemExit('Unsafe fresh configuration hardlink')
    if stage.exists() and not env.exists() and stage.lstat().st_nlink!=1:
        raise SystemExit('Unsafe fresh stage hardlink')
    for p in (stage,env):
        if p.exists() or p.is_symlink():
            if hashlib.sha256(private_read(p)).hexdigest()!=m['sha256']:raise SystemExit('Fresh retry configuration digest differs')
if not env.exists():
    # No-clobber publication. A crash between link and unlink is recognized
    # by the marker SHA; the original credentials are never regenerated.
    os.link(stage,env,follow_symlinks=False);sync()
if stage.exists():
    if not os.path.samefile(stage,env):raise SystemExit('Fresh stage does not match published configuration')
    stage.unlink();sync()
PYCODE
fi

if (( ! FRESH )) && [[ "$MODE" != "$OLD_MODE" || "$URL" != "$OLD_URL" || "$PORT" != "$(get_env HUB_PORT)" || "$BIND" != "$(get_env HUB_BIND)" || -z "$(get_env HUB_MODE)" ]]; then
  # Preserve the worker auth, SQLite data, project settings and all other env values.
  newenv=$(mktemp .env.XXXXXX)
  trap 'rm -f -- "$newenv"' EXIT
  awk -F= '$1 !~ /^(HUB_BASE_URL|HUB_MODE|HUB_BIND|HUB_PORT)$/' .env > "$newenv"
  if [[ "$OLD_MODE" == setup && "$MODE" == https ]]; then
    # Credentials used over temporary HTTP should not be reused for HTTPS.
    sed -i '/^ADMIN_PASSWORD=/d' "$newenv"
    printf 'ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> "$newenv"
    echo "切换 HTTPS：将生成新管理员密码；保留 WorkBuddy 登录和任务。请确保没有正在运行的任务。"
  fi
  printf 'HUB_BASE_URL=%s\nHUB_MODE=%s\nHUB_BIND=%s\nHUB_PORT=%s\n' "$URL" "$MODE" "$BIND" "$PORT" >> "$newenv"
  mv "$newenv" .env
  trap - EXIT
fi
if [[ "$(get_env CODEBUDDY_VERSION)" != "$cli_version" ]]; then
  newenv=$(mktemp .env.XXXXXX)
  trap 'rm -f -- "$newenv"' EXIT
  awk -F= '$1 != "CODEBUDDY_VERSION"' .env > "$newenv"
  printf 'CODEBUDDY_VERSION=%s\n' "$cli_version" >> "$newenv"
  mv "$newenv" .env
  trap - EXIT
fi
if (( AUTOMATIC )); then [[ "$cli_version" == "$AUTO_CLI" ]] || fail "CLI selection changed"; fi
unset CODEBUDDY_VERSION
chmod 600 .env
for volume in data data/hub data/worker data/outbox data/managed; do
  [[ ! -L "$volume" && ( ! -e "$volume" || -d "$volume" ) ]] || fail "Unsafe data volume path: $volume"
done
mkdir -p data/{hub,worker,outbox,managed}
chown 10000:10000 data/hub
chown 10001:10001 data/worker
chown 0:0 data/outbox data/managed
chmod 700 data/hub data/worker data/outbox
chmod 755 data/managed
# Compose prefers shell variables over .env: use the recorded settings.
unset HUB_BASE_URL HUB_MODE HUB_BIND HUB_PORT ADMIN_PASSWORD WORKER_TOKEN HUB_IMAGE_ID WORKER_IMAGE_ID RESTORE_EXTERNAL_UNVERIFIED
# Build, create without running, then inspect the actual image attached to
# each container. Never use a tag or a caller's string as provenance.
if (( AUTOMATIC )); then [[ "$(source_digest)" == "$AUTO_TREE" ]] || fail "Candidate source changed before build"; fi
if (( FRESH )); then [[ "$(source_digest)" == "$FRESH_TREE" ]] || fail "Fresh candidate source changed"; fi
docker compose build hub worker
docker compose create --force-recreate hub worker

hi=$(observed_image hub) || hi=""
wi=$(observed_image worker) || wi=""
if [[ -z "$hi" || -z "$wi" ]]; then
  (( ! AUTOMATIC )) || fail "Automatic upgrade requires exact candidate image IDs"
  hi=""; wi=""
  echo "Actual image IDs not established; remote Worker management stays disabled." >&2
fi
newenv=$(mktemp .env.XXXXXX)
trap 'rm -f -- "$newenv"' EXIT
awk -F= '$1 !~ /^(HUB_IMAGE_ID|WORKER_IMAGE_ID|RESTORE_EXTERNAL_UNVERIFIED)$/' .env > "$newenv"
printf 'HUB_IMAGE_ID=%s\nWORKER_IMAGE_ID=%s\nRESTORE_EXTERNAL_UNVERIFIED=0\n' "$hi" "$wi" >> "$newenv"
chmod 600 "$newenv"; mv "$newenv" .env
trap - EXIT
# Recreate with the now-recorded metadata. If the tag changed between builds,
# refuse to start. No production write ever opens automatically on upgrade.
docker compose create --force-recreate hub worker
if [[ -n "$hi" && ( "$(observed_image hub)" != "$hi" || "$(observed_image worker)" != "$wi" ) ]]; then
  fail "Image identity changed before start; services remain stopped."
fi
if (( AUTOMATIC )); then
  mounted_sources hub && mounted_sources worker || fail "Candidate service volume mounts differ from the installation"
  [[ "$(source_digest)" == "$AUTO_TREE" ]] || fail "Candidate source changed during build"
  hv=$(docker run --rm --network none --read-only --entrypoint python "$hi" -c 'from hub import VERSION; print(VERSION)')
  wv=$(docker run --rm --network none --read-only --entrypoint python3 "$wi" -c 'from hub import VERSION; print(VERSION)')
  [[ "$hv" == "$TARGET_RELEASE" && "$wv" == "$TARGET_RELEASE" ]] || fail "Built image versions do not match target source"
  prove_candidate_packages || fail "Built package bytes do not match candidate source"
fi
if (( EXISTING )); then check_legacy_ingress; fi
docker compose start hub worker
release=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' hub/__init__.py)
[[ -n "$release" ]] || fail "无法确定本地源码版本。"
worker_host=$(docker compose exec -T worker python3 -c 'import os; print(os.getenv("HOSTNAME", "worker"))')
if (( AUTOMATIC )); then
  mounted_sources hub && mounted_sources worker || fail "Runtime volume mounts differ from candidate installation"
  [[ "$(observed_image hub)" == "$hi" && "$(observed_image worker)" == "$wi" && "$(source_digest)" == "$AUTO_TREE" ]] || fail "Candidate identity changed"
  proof=$(auto_proof)
  check_legacy_ingress
  docker compose exec -T hub python -m hub.check "$release" "$cli_version" "$worker_host" "$proof" "$hi" "$wi" || fail "自动升级自检未通过，保持外部入口关闭；重试同一升级，不要重建数据库。"
  # Only the owner restores external ingress after exact release proof.
  python3 - "$AUTO_MARKER" "$CURRENT_MARKER" <<'PYCODE'
import json,sys
from hub.recovery_admin import publish_auto_marker
publish_auto_marker(sys.argv[1],previous=json.loads(sys.argv[2]))
PYCODE
  echo "自动升级通过。保留原任务、暂停/健康栅栏；备份: $SNAPSHOT。外部入口由 owner 核对后恢复。"
else
  docker compose exec -T hub python -m hub.check "$release" "$cli_version" "$worker_host" || fail "自检未通过，请保持暂停并检查服务。凭据及配置保存在 $DEST/.env。"
  if (( EXISTING )); then
    echo "迁移/恢复检查完成。持久写栅栏仍关闭；保持所有外部入口关闭，owner 核对后通过本机维护命令明确放行。"
  fi
  if (( FRESH )); then rm -- "$FRESH_MARKER"; fi
fi

echo "安装目录: $DEST"
echo "管理后台: $URL"
if (( FRESH )) || [[ -z "$OLD_URL" || ( "$OLD_MODE" == setup && "$MODE" == https ) ]]; then
  echo "管理员密码（请保密）: $(get_env ADMIN_PASSWORD)"
fi
echo "MCP 地址: $URL/mcp"
echo "1Panel/Nginx: 仅 HTTPS 入口反代 http://127.0.0.1:$PORT；保留 Host，屏蔽 /worker/*；明文入口关闭或跳转 HTTPS。"
echo "WorkBuddy 登录: cd $DEST && docker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy"
