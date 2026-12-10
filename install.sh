#!/usr/bin/env bash
set -euo pipefail

REPO_OWNER="${CODEX_REMOTE_OWNER:-zhuyongqing}"
REPO_NAME="${CODEX_REMOTE_REPO:-codex-remote-install}"
REPO_BRANCH="${CODEX_REMOTE_BRANCH:-main}"
REPO_PATH="${CODEX_REMOTE_PATH:-}"
DEFAULT_BASE="https://raw.githubusercontent.com/${REPO_OWNER}/${REPO_NAME}/${REPO_BRANCH}"
if [[ -n "$REPO_PATH" ]]; then
  DEFAULT_BASE="${DEFAULT_BASE}/${REPO_PATH}"
fi
RAW_BASE="${CODEX_REMOTE_RAW:-$DEFAULT_BASE}"

PORT="${CODEX_REMOTE_PORT:-8787}"
HOST="${CODEX_REMOTE_HOST:-0.0.0.0}"
INSTALL_DIR="${CODEX_REMOTE_HOME:-$HOME/Library/Application Support/CodexRemote}"
LOG_DIR="$HOME/Library/Logs/CodexRemote"
LABEL="com.codexremote.bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
FUNNEL="${CODEX_REMOTE_FUNNEL:-0}"
CLAUDE_MODE="${CODEX_REMOTE_CLAUDE:-auto}"

usage() {
  cat <<'EOF'
用法: install.sh [--funnel|--no-funnel] [--claude|--no-claude] [--port 8787]

  --funnel      通过 Tailscale Funnel 暴露到公网，手机无需安装 Tailscale
  --no-funnel   只使用局域网地址（默认）
  --claude      同时启用 Claude Code 后端（会安装 Agent SDK，约 200MB）
  --no-claude   只启用 Codex 后端
  --port PORT   bridge 监听端口，默认 8787

默认自动检测：找到 claude 命令时启用 Claude Code 后端。
也可以设置 CODEX_REMOTE_FUNNEL=1 / CODEX_REMOTE_CLAUDE=1 启用。
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --funnel)
      FUNNEL=1
      ;;
    --no-funnel)
      FUNNEL=0
      ;;
    --claude)
      CLAUDE_MODE=1
      ;;
    --no-claude)
      CLAUDE_MODE=0
      ;;
    --port)
      PORT="${2:?--port 需要参数}"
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

case "$FUNNEL" in
  1|true|TRUE|yes|YES|on|ON) FUNNEL=1 ;;
  *) FUNNEL=0 ;;
esac

PYTHON="$(command -v python3 || true)"
if [[ -z "$PYTHON" ]]; then
  echo "没有找到 python3，请先安装 Python 3。" >&2
  exit 1
fi

CODEX_BIN="${CODEX_REMOTE_CODEX:-$(command -v codex || true)}"
if [[ -z "$CODEX_BIN" && -x "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex" ]]; then
  CODEX_BIN="/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
fi
CODEX_ARG=""
if [[ -n "$CODEX_BIN" ]]; then
  CODEX_ARG="    <string>--codex</string>
    <string>$CODEX_BIN</string>"
else
  echo "警告：没有找到 codex 可执行文件，安装后可能无法启动 bridge。" >&2
fi

mkdir -p "$INSTALL_DIR/tools" "$LOG_DIR" "$HOME/Library/LaunchAgents"

TOKEN_FILE="$INSTALL_DIR/pair-token"
if [[ ! -s "$TOKEN_FILE" ]]; then
  (umask 077; "$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$TOKEN_FILE")
fi
chmod 600 "$TOKEN_FILE" 2>/dev/null || true
TOKEN="$(tr -d '\n' < "$TOKEN_FILE")"
if [[ -z "$TOKEN" ]]; then
  echo "无法生成访问令牌。" >&2
  exit 1
fi

echo "==> 下载 Codex Remote bridge"
curl -fsSL "$RAW_BASE/bridge.py" -o "$INSTALL_DIR/bridge.py.tmp"
mv "$INSTALL_DIR/bridge.py.tmp" "$INSTALL_DIR/bridge.py"

curl -fsSL "$RAW_BASE/claude_backend.py" -o "$INSTALL_DIR/claude_backend.py.tmp"
mv "$INSTALL_DIR/claude_backend.py.tmp" "$INSTALL_DIR/claude_backend.py"

curl -fsSL "$RAW_BASE/tools/make_pair_qr.py" -o "$INSTALL_DIR/tools/make_pair_qr.py.tmp"
mv "$INSTALL_DIR/tools/make_pair_qr.py.tmp" "$INSTALL_DIR/tools/make_pair_qr.py"

if curl -fsSL "$RAW_BASE/tools/segno.zip" -o "$INSTALL_DIR/tools/segno.zip.tmp"; then
  mv "$INSTALL_DIR/tools/segno.zip.tmp" "$INSTALL_DIR/tools/segno.zip"
else
  rm -f "$INSTALL_DIR/tools/segno.zip.tmp"
  echo "警告：内置二维码生成器下载失败，仍可手动输入服务地址。" >&2
fi

curl -fsSL "$RAW_BASE/tools/segno.LICENSE.txt" \
  -o "$INSTALL_DIR/tools/segno.LICENSE.txt" 2>/dev/null || true

if curl -fsSL "$RAW_BASE/tools/setup_funnel.sh" \
     -o "$INSTALL_DIR/tools/setup_funnel.sh.tmp"; then
  mv "$INSTALL_DIR/tools/setup_funnel.sh.tmp" "$INSTALL_DIR/tools/setup_funnel.sh"
  chmod +x "$INSTALL_DIR/tools/setup_funnel.sh"
else
  rm -f "$INSTALL_DIR/tools/setup_funnel.sh.tmp"
  echo "警告：Tailscale Funnel 辅助脚本下载失败。" >&2
fi

echo "==> 检查 Claude Code 后端"
CLAUDE_BIN="$(command -v claude || true)"
WANT_CLAUDE=0
case "$CLAUDE_MODE" in
  1|true|TRUE|yes|YES|on|ON) WANT_CLAUDE=1 ;;
  0|false|FALSE|no|NO|off|OFF) WANT_CLAUDE=0 ;;
  *) if [[ -n "$CLAUDE_BIN" ]]; then WANT_CLAUDE=1; fi ;;
esac

PYTHON_BIN="$PYTHON"
CLAUDE_ARG=""
if [[ "$WANT_CLAUDE" -eq 1 ]]; then
  VENV="$INSTALL_DIR/claude-venv"
  if [[ ! -x "$VENV/bin/python" ]]; then
    "$PYTHON" -m venv "$VENV" >/dev/null 2>&1 || true
  fi
  if [[ ! -x "$VENV/bin/python" ]]; then
    echo "警告：无法创建 Claude SDK 虚拟环境，只启用 Codex。" >&2
  else
    if ! "$VENV/bin/python" -c 'import claude_agent_sdk' >/dev/null 2>&1; then
      echo "==> 安装 Claude Agent SDK（首次约 200MB，请稍候）"
      "$VENV/bin/pip" install --only-binary=:all: claude-agent-sdk >/dev/null 2>&1 || true
    fi
    if "$VENV/bin/python" -c 'import claude_agent_sdk' >/dev/null 2>&1; then
      PYTHON_BIN="$VENV/bin/python"
      CLAUDE_ARG="    <string>--claude</string>"
      if [[ -n "$CLAUDE_BIN" ]]; then
        CLAUDE_ARG="$CLAUDE_ARG
    <string>--claude-bin</string>
    <string>$CLAUDE_BIN</string>"
      fi
      echo "    Claude Code: ${CLAUDE_BIN:-SDK bundled CLI}"
    else
      echo "警告：Claude Agent SDK 安装失败，只启用 Codex。" >&2
      echo "      可稍后手动运行：$VENV/bin/pip install claude-agent-sdk" >&2
    fi
  fi
else
  echo "    Claude Code: 未启用（--claude 可开启）"
fi

echo "==> 写入 LaunchAgent"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$INSTALL_DIR/bridge.py</string>
    <string>--host</string>
    <string>$HOST</string>
    <string>--port</string>
    <string>$PORT</string>
    <string>--token-file</string>
    <string>$TOKEN_FILE</string>
$CODEX_ARG
$CLAUDE_ARG
  </array>
  <key>WorkingDirectory</key>
  <string>$INSTALL_DIR</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/bridge.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/bridge.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
if ! launchctl bootstrap "gui/$UID" "$PLIST" 2>/dev/null; then
  launchctl load -w "$PLIST"
fi

echo "==> 等待 bridge 启动"
READY=0
for _ in $(seq 1 30); do
  if curl -fsS -H "Authorization: Bearer $TOKEN" \
       "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.5
done

if [[ "$READY" -ne 1 ]]; then
  echo "bridge 启动失败，查看日志：$LOG_DIR/bridge.err.log" >&2
  exit 1
fi

LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
if [[ -z "$LAN_IP" ]]; then
  LAN_IP="127.0.0.1"
fi

LAN_URL="http://$LAN_IP:$PORT"
FUNNEL_URL=""
if [[ "$FUNNEL" -eq 1 ]]; then
  echo "==> 配置 Tailscale Funnel"
  if FUNNEL_URL="$(bash "$INSTALL_DIR/tools/setup_funnel.sh" enable --port "$PORT")"; then
    FUNNEL_URL="$(printf '%s\n' "$FUNNEL_URL" | tail -n 1)"
    if [[ -z "$FUNNEL_URL" ]]; then
      echo "没有获取到 Funnel 公网地址，继续使用局域网地址。" >&2
    else
      echo "公网地址: $FUNNEL_URL"
    fi
  else
    FUNNEL_URL=""
    echo "Tailscale Funnel 配置失败，继续使用局域网地址。" >&2
  fi
fi

PAIR_URL="$LAN_URL"
if [[ -n "$FUNNEL_URL" ]]; then
  PAIR_URL="$FUNNEL_URL"
fi

echo "==> 生成配对二维码"
cd "$INSTALL_DIR"
QR_SHOWN=0
if "$PYTHON" tools/make_pair_qr.py \
     --url "$PAIR_URL" \
     --port "$PORT" \
     --name "$(hostname -s)" \
     --token-file "$TOKEN_FILE"; then
  QR_SHOWN=1
else
  echo "终端二维码生成失败。"
  echo "请在 App 里选择手动连接：$PAIR_URL"
fi

if [[ "$QR_SHOWN" -eq 1 ]]; then
  QR_STATUS="  二维码:   已在上方终端显示"
  if [[ -n "$FUNNEL_URL" ]]; then
    PAIR_HINT="手机无需安装 Tailscale；在 Codex Remote 里扫码即可。"
  else
    PAIR_HINT="在 iPhone 上打开 Codex Remote → 添加电脑 → 扫描二维码。"
  fi
else
  QR_STATUS="  二维码:   未生成"
  PAIR_HINT="在 iPhone 上打开 Codex Remote → 添加电脑 → 手动输入上面的服务地址。"
fi

if [[ -n "$FUNNEL_URL" ]]; then
  ADDRESS_BLOCK="  公网地址: $FUNNEL_URL
  局域网地址: $LAN_URL"
  SECURITY_HINT="Tailscale Funnel 已开启，bridge 使用 Bearer token 鉴权。二维码和下面的访问令牌都包含凭证，请勿分享。"
else
  ADDRESS_BLOCK="  服务地址: $LAN_URL"
  SECURITY_HINT="bridge 使用 Bearer token 鉴权。手动连接时必须填写下面的访问令牌；二维码配对会自动带上。请勿分享。"
fi

cat <<EOF

Codex Remote 已安装并启动
$ADDRESS_BLOCK
$QR_STATUS
  日志:     $LOG_DIR/bridge.log

  访问令牌: $TOKEN
  令牌文件: $TOKEN_FILE

$PAIR_HINT
$SECURITY_HINT
EOF
