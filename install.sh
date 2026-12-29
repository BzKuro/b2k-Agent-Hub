#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
REPO=https://github.com/BzKuro/b2k-Agent-Hub.git
DEST=${INSTALL_DIR:-/opt/b2k-agent-hub}
REQUEST=""
case "${1:-}" in
  "") ;;
  --setup) REQUEST=setup ;;
  --https) REQUEST=https ;;
  --help|-h) echo "Usage: bash install.sh [--setup | --https]"; exit 0 ;;
  *) echo "Unknown option: $1"; exit 1 ;;
esac
[[ $# -le 1 ]] || { echo "Only one mode option is allowed."; exit 1; }
command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || { echo "请先安装 Docker Engine 和 Compose v2（兼容 1Panel）。"; exit 1; }
command -v git >/dev/null && command -v openssl >/dev/null || { echo "请先安装 git 和 openssl。"; exit 1; }
if [[ -f ./compose.yaml && -f ./hub/server.py && -f ./worker/runner.py ]]; then DEST=$(pwd); fi
if [[ ! -d "$DEST/.git" ]]; then
  mkdir -p "$(dirname "$DEST")"
  git clone "$REPO" "$DEST"
fi
cd "$DEST"
[[ -f compose.yaml && -f worker/runner.py ]] || { echo "Not an Agent Hub checkout"; exit 1; }
get_env(){ sed -n "s/^$1=//p" .env | tail -n 1; }
ask(){ read -r -p "$1" "$2" </dev/tty || { echo "无法读取终端输入，请通过 HUB_BASE_URL、HUB_PORT 和 --setup/--https 指定配置。"; exit 1; }; }
fail(){ echo "$*" >&2; exit 1; }
valid_port(){ [[ "$1" =~ ^[0-9]{1,5}$ ]] && ((10#$1 >= 1 && 10#$1 <= 65535)); }
valid_ipv4(){
  local a b c d octet
  [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
  IFS=. read -r a b c d <<< "$1"
  for octet in "$a" "$b" "$c" "$d"; do
    [[ "$octet" == 0 || "$octet" != 0* ]] && ((10#$octet <= 255)) || return 1
  done
  [[ "$1" != 0.0.0.0 && "$1" != 255.255.255.255 ]] && ((10#$a < 224 || 10#$a > 239))
}

OLD_MODE=""
OLD_URL=""
PORT="${HUB_PORT:-8765}"
if [[ -f .env ]]; then
  OLD_MODE=$(get_env HUB_MODE); OLD_MODE=${OLD_MODE:-https}
  OLD_URL=$(get_env HUB_BASE_URL)
  PORT=${HUB_PORT:-$(get_env HUB_PORT)}; PORT=${PORT:-8765}
fi
TLS=${ENABLE_CADDY:-0}
URL=${HUB_BASE_URL:-}
MODE=$REQUEST
if [[ -z "$MODE" ]]; then
  if [[ -n "$OLD_MODE" ]]; then MODE=$OLD_MODE
  elif [[ "$TLS" == 1 || "$URL" == https://* ]]; then MODE=https
  elif [[ "$URL" == http://* ]]; then MODE=setup
  else
    echo "选择部署模式："
    echo "  1) IP + 端口：仅临时 HTTP 测试 WorkBuddy，不启用 MCP（无需域名）"
    echo "  2) HTTPS 域名：完整功能，启用 MCP / OAuth"
    ask "选择 [1/2，默认 1]: " CHOICE
    case "${CHOICE:-1}" in 1) MODE=setup ;; 2) MODE=https ;; *) fail "无效选项" ;; esac
  fi
fi
if [[ "$OLD_MODE" == https && "$MODE" == setup ]]; then
  fail "为避免把已有项目或凭据暴露到 HTTP，不支持将正式 HTTPS 安装降级为测试模式。"
fi
if [[ "$MODE" == setup && "$TLS" == 1 ]]; then fail "IP 测试模式不启动 Caddy。请去掉 ENABLE_CADDY。"; fi
if [[ "$MODE" == setup ]]; then
  if [[ -z "$URL" && "$OLD_MODE" == setup ]]; then URL=$OLD_URL; fi
  if [[ -z "$URL" ]]; then
    ask "请输入 VPS IPv4 地址（如 203.0.113.10）: " IP
    ask "后台端口 [默认 $PORT]: " INPUT_PORT
    PORT=${INPUT_PORT:-$PORT}
    URL="http://$IP:$PORT"
  fi
  [[ "$URL" =~ ^http://([0-9.]+):([0-9]{1,5})$ ]] || fail "测试模式需要 http://IPv4:port"
  IP=${BASH_REMATCH[1]}; PORT=${BASH_REMATCH[2]}
  valid_ipv4 "$IP" && valid_port "$PORT" || fail "IPv4 地址或端口不合法。"
  PORT=$((10#$PORT)); URL="http://$IP:$PORT"
  BIND=0.0.0.0
  EXTRA="警告：HTTP 不加密。建议在 VPS/云防火墙只允许你的 IP 访问该端口，仅测试非敏感任务。"
  if [[ "$IP" == 127.* ]]; then
    BIND=$IP
    EXTRA="临时测试模式仅监听 $IP，请使用本机浏览器或 SSH 隧道访问。"
  fi
elif [[ "$MODE" == https ]]; then
  if [[ -z "$URL" && "$OLD_MODE" == https ]]; then URL=$OLD_URL; fi
  if [[ -z "$URL" ]]; then ask "HTTPS 域名（如 https://hub.example.com）: " URL; fi
  [[ "$URL" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || fail "请输入有效的 HTTPS origin，不含路径或结尾斜杠。"
  valid_port "$PORT" || fail "后台端口不合法。"
  PORT=$((10#$PORT)); BIND=127.0.0.1
else
  fail "未知部署模式。"
fi

if [[ ! -e .env ]]; then
  cat > .env <<ENV
HUB_BASE_URL=$URL
HUB_MODE=$MODE
HUB_BIND=$BIND
ADMIN_PASSWORD=$(openssl rand -hex 24)
WORKER_TOKEN=$(openssl rand -hex 32)
HUB_PORT=$PORT
WORKER_SLOTS=1
HUB_MEMORY=256m
WORKER_MEMORY=896m
WORKSPACE_SIZE=192m
CODEBUDDY_VERSION=2.192.0
HINDSIGHT_MCP_URL=
HINDSIGHT_TOKEN=
ENV
elif [[ "$MODE" != "$OLD_MODE" || "$URL" != "$OLD_URL" || -n "$REQUEST" || -z "$(get_env HUB_MODE)" || ( "$MODE" == setup && "$BIND" == 127.* && "$(get_env HUB_BIND)" != "$BIND" ) ]]; then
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
# Older installers wrote "latest" automatically. Pin that legacy default on
# upgrade; a caller can still explicitly select a different release/tag.
cli_override=${CODEBUDDY_VERSION:-}
cli_version=${cli_override:-$(get_env CODEBUDDY_VERSION)}
if [[ -z "$cli_override" && ( -z "$cli_version" || "$cli_version" == latest ) ]]; then
  cli_version=2.192.0
fi
[[ "$cli_version" =~ ^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$ ]] || fail "Invalid CODEBUDDY_VERSION"
if [[ "$(get_env CODEBUDDY_VERSION)" != "$cli_version" ]]; then
  newenv=$(mktemp .env.XXXXXX)
  trap 'rm -f -- "$newenv"' EXIT
  awk -F= '$1 != "CODEBUDDY_VERSION"' .env > "$newenv"
  printf 'CODEBUDDY_VERSION=%s\n' "$cli_version" >> "$newenv"
  mv "$newenv" .env
  trap - EXIT
fi
unset CODEBUDDY_VERSION
chmod 600 .env
mkdir -p data/{hub,worker,outbox}
chown 10000:10000 data/hub
chown 10001:10001 data/worker
chown 0:0 data/outbox
chmod 700 data/hub data/worker data/outbox
# Compose prefers shell variables over .env: use the recorded settings.
if [[ "$MODE" == setup ]]; then echo "$EXTRA" >&2; fi
unset HUB_BASE_URL HUB_MODE HUB_BIND HUB_PORT ADMIN_PASSWORD WORKER_TOKEN
if [[ "$TLS" == 1 ]]; then docker compose --profile tls up -d --build; else docker compose up -d --build; fi
release=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' hub/__init__.py)
[[ -n "$release" ]] || fail "无法确定本地源码版本。"
worker_host=$(docker compose exec -T worker python3 -c 'import os; print(os.getenv("HOSTNAME", "worker"))')
docker compose exec -T hub python -m hub.check "$release" "$cli_version" "$worker_host" || \
  fail "自检未通过，请保持暂停并检查服务。凭据及配置保存在 $DEST/.env。"
echo "安装目录: $DEST"
echo "管理后台: $URL"
if [[ -z "$OLD_URL" || ( "$OLD_MODE" == setup && "$MODE" == https ) ]]; then
  echo "管理员密码（请保密）: $(get_env ADMIN_PASSWORD)"
fi
if [[ "$MODE" == setup ]]; then
  echo "$EXTRA"
  echo "MCP 暂停启用。配置域名时执行: cd $DEST && bash install.sh --https"
else
  echo "MCP 地址: $URL/mcp"
  echo "1Panel/Nginx: 反代 http://127.0.0.1:$PORT，启用 HTTPS，屏蔽 /worker/*。"
fi
echo "WorkBuddy 登录: cd $DEST && docker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy"
