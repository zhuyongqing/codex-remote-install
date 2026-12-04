#!/usr/bin/env bash
set -euo pipefail

PORT="${CODEX_REMOTE_PORT:-8787}"
HTTPS_PORT="${CODEX_REMOTE_FUNNEL_HTTPS_PORT:-443}"
INSTALL_TAILSCALE="${CODEX_REMOTE_INSTALL_TAILSCALE:-1}"

case "$INSTALL_TAILSCALE" in
  1|true|TRUE|yes|YES|on|ON) INSTALL_TAILSCALE=1 ;;
  *) INSTALL_TAILSCALE=0 ;;
esac

usage() {
  cat <<'EOF'
用法: setup_funnel.sh <enable|disable|status> [--port 8787] [--https-port 443]

  enable   把本机 bridge 通过 Tailscale Funnel 暴露到公网
           缺少 Tailscale 时尝试用 Homebrew 安装 tailscale-app
  disable  清除 Tailscale Funnel 配置
  status   查看当前 Funnel 配置和公网地址

环境变量:
  CODEX_REMOTE_INSTALL_TAILSCALE=0  禁止自动安装 Tailscale
  CODEX_REMOTE_TAILSCALE=/path      指定 tailscale CLI 路径
EOF
}

COMMAND="${1:-}"
if [[ -z "$COMMAND" ]]; then
  usage >&2
  exit 2
fi
shift || true

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?--port 需要参数}"
      shift
      ;;
    --https-port)
      HTTPS_PORT="${2:?--https-port 需要参数}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
RERUN_CMD="bash \"$SELF\" $COMMAND --port $PORT"
if [[ "$HTTPS_PORT" != "443" ]]; then
  RERUN_CMD="$RERUN_CMD --https-port $HTTPS_PORT"
fi
TAILSCALE_DOWNLOAD_URL="https://tailscale.com/download/mac"

print_login_help() {
  cat >&2 <<EOF

安装完成后请：
  1. 打开 Tailscale 并登录
  2. 重新运行命令：
     $RERUN_CMD
EOF
}

print_manual_install_help() {
  cat >&2 <<EOF

也可以手动下载安装 Tailscale：
  下载地址: $TAILSCALE_DOWNLOAD_URL
  或命令:   brew install --cask tailscale-app
EOF
  print_login_help
}

PYTHON="${PYTHON:-$(command -v python3 || true)}"
if [[ -z "$PYTHON" ]]; then
  echo "没有找到 python3。" >&2
  exit 1
fi

tailscale_usable() {
  local bin="$1"
  [[ -n "$bin" && -x "$bin" ]] || return 1
  # 卸载 Tailscale App 后，/usr/local/bin/tailscale 之类的包装脚本可能残留，
  # 文件仍然可执行但实际指向已删除的 App。必须真正执行一次才能确认可用。
  "$bin" version >/dev/null 2>&1
}

find_tailscale() {
  local candidate
  if [[ -n "${CODEX_REMOTE_TAILSCALE:-}" ]]; then
    if tailscale_usable "$CODEX_REMOTE_TAILSCALE"; then
      printf '%s\n' "$CODEX_REMOTE_TAILSCALE"
      return 0
    fi
    echo "无法执行 CODEX_REMOTE_TAILSCALE=$CODEX_REMOTE_TAILSCALE" >&2
    return 1
  fi

  for candidate in \
    "$(command -v tailscale 2>/dev/null || true)" \
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale" \
    "/opt/homebrew/bin/tailscale" \
    "/usr/local/bin/tailscale"; do
    if tailscale_usable "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

find_brew() {
  local candidate
  for candidate in \
    "$(command -v brew 2>/dev/null || true)" \
    "/opt/homebrew/bin/brew" \
    "/usr/local/bin/brew"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

install_tailscale() {
  if [[ "$INSTALL_TAILSCALE" -ne 1 ]]; then
    echo "未找到可用的 Tailscale CLI，且 CODEX_REMOTE_INSTALL_TAILSCALE=0。" >&2
    print_manual_install_help
    return 1
  fi

  local stale
  stale="$(command -v tailscale 2>/dev/null || true)"
  if [[ -n "$stale" && -x "$stale" ]]; then
    echo "提示: $stale 存在但无法运行，可能指向已卸载的 Tailscale.app，将重新安装。" >&2
  fi

  local brew
  brew="$(find_brew || true)"
  if [[ -z "$brew" ]]; then
    echo "未找到可用的 Tailscale，也没有 Homebrew 可用于自动安装。" >&2
    print_manual_install_help
    return 1
  fi

  echo "==> 未找到可用的 Tailscale，使用 Homebrew 自动安装 Tailscale App" >&2
  if ! "$brew" install --cask tailscale-app; then
    echo "Homebrew 安装失败。" >&2
    print_manual_install_help
    return 1
  fi

  if [[ -d "/Applications/Tailscale.app" ]] && command -v open >/dev/null 2>&1; then
    open -a Tailscale >/dev/null 2>&1 || true
    sleep 2
  fi

  print_login_help
  return 0
}

TS="$(find_tailscale || true)"
if [[ -z "$TS" ]]; then
  install_tailscale || exit 1
  TS="$(find_tailscale || true)"
fi
if [[ -z "$TS" ]]; then
  echo "Tailscale 安装后仍未找到 CLI，请重新打开终端后重试。" >&2
  print_login_help
  exit 1
fi

TS_JSON=""

read_status() {
  TS_JSON="$("$TS" status --json 2>/dev/null || true)"
}

json_field() {
  printf '%s' "$TS_JSON" | "$PYTHON" -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    data = {}
print(data.get(sys.argv[1], ""))
' "$1"
}

dns_name() {
  printf '%s' "$TS_JSON" | "$PYTHON" -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    data = {}
print(((data.get("Self") or {}).get("DNSName") or "").rstrip("."))
'
}

ensure_running() {
  read_status
  if [[ "$(json_field BackendState)" == "Running" ]]; then
    return 0
  fi

  if [[ -d "/Applications/Tailscale.app" ]] && command -v open >/dev/null 2>&1; then
    open -a Tailscale >/dev/null 2>&1 || true
    sleep 1
  fi

  echo "Tailscale 未连接，尝试启动..." >&2
  "$TS" up --timeout=20s >&2 || true
  read_status
  if [[ "$(json_field BackendState)" != "Running" ]]; then
    echo "Tailscale 仍未连接。" >&2
    echo "请打开 Tailscale 并登录，然后重新运行命令：" >&2
    echo "  $RERUN_CMD" >&2
    echo "如果还没有安装 Tailscale: $TAILSCALE_DOWNLOAD_URL" >&2
    return 1
  fi
}

funnel_url() {
  local dns
  dns="$(dns_name)"
  if [[ -z "$dns" ]]; then
    echo "无法从 Tailscale 获取这台机器的 DNS 名称。" >&2
    return 1
  fi
  if [[ "$HTTPS_PORT" == "443" ]]; then
    printf 'https://%s\n' "$dns"
  else
    printf 'https://%s:%s\n' "$dns" "$HTTPS_PORT"
  fi
}

enable_funnel() {
  ensure_running

  local dns
  dns="$(dns_name)"
  if [[ -z "$dns" ]]; then
    echo "无法从 Tailscale 获取这台机器的 DNS 名称。" >&2
    return 1
  fi

  echo "==> Tailscale Funnel: https://$dns -> 127.0.0.1:$PORT" >&2
  if ! "$TS" funnel --bg --yes --https="$HTTPS_PORT" "http://127.0.0.1:$PORT" >&2; then
    echo "启用 Tailscale Funnel 失败。" >&2
    echo "请确认 tailnet 已开启 Funnel、节点允许 Funnel，且 HTTPS 端口 $HTTPS_PORT 可用。" >&2
    return 1
  fi

  "$TS" funnel status >&2 || true
  funnel_url
}

disable_funnel() {
  ensure_running
  "$TS" funnel reset >&2
  echo "已清除 Tailscale Funnel 配置。" >&2
}

show_status() {
  read_status
  "$TS" funnel status >&2 || true
}

case "$COMMAND" in
  enable)
    enable_funnel
    ;;
  disable)
    disable_funnel
    ;;
  status)
    show_status
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "未知命令: $COMMAND" >&2
    usage >&2
    exit 2
    ;;
esac
