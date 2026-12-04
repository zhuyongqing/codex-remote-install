#!/usr/bin/env bash
set -euo pipefail

# Change these two values after pushing this repository to GitHub.
REPO_OWNER="${CODEX_REMOTE_OWNER:-YOUR_GITHUB_USER}"
REPO_NAME="${CODEX_REMOTE_REPO:-codex-remote}"
REPO_BRANCH="${CODEX_REMOTE_BRANCH:-main}"
REPO_PATH="${CODEX_REMOTE_PATH:-github}"
RAW_BASE="${CODEX_REMOTE_RAW:-https://raw.githubusercontent.com/${REPO_OWNER}/${REPO_NAME}/${REPO_BRANCH}/${REPO_PATH}}"

PORT="${CODEX_REMOTE_PORT:-8787}"
HOST="${CODEX_REMOTE_HOST:-0.0.0.0}"
INSTALL_DIR="${CODEX_REMOTE_HOME:-$HOME/Library/Application Support/CodexRemote}"
LOG_DIR="$HOME/Library/Logs/CodexRemote"
LABEL="com.codexremote.bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ "$RAW_BASE" == *"YOUR_GITHUB_USER"* ]]; then
  cat >&2 <<'EOF'
请先把 install.sh 顶部的 REPO_OWNER/REPO_NAME 改成你的 GitHub 仓库，
或者运行时显式传入：

  CODEX_REMOTE_RAW=https://raw.githubusercontent.com/<owner>/<repo>/main/github bash install.sh
EOF
  exit 1
fi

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

echo "==> 下载 Codex Remote bridge"
curl -fsSL "$RAW_BASE/bridge.py" -o "$INSTALL_DIR/bridge.py.tmp"
mv "$INSTALL_DIR/bridge.py.tmp" "$INSTALL_DIR/bridge.py"

curl -fsSL "$RAW_BASE/tools/make_pair_qr.swift" -o "$INSTALL_DIR/tools/make_pair_qr.swift.tmp"
mv "$INSTALL_DIR/tools/make_pair_qr.swift.tmp" "$INSTALL_DIR/tools/make_pair_qr.swift"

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
    <string>$PYTHON</string>
    <string>$INSTALL_DIR/bridge.py</string>
    <string>--host</string>
    <string>$HOST</string>
    <string>--port</string>
    <string>$PORT</string>
$CODEX_ARG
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
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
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

echo "==> 生成配对二维码"
cd "$INSTALL_DIR"
if command -v swift >/dev/null 2>&1 && \
   swift tools/make_pair_qr.swift \
     --url "http://$LAN_IP:$PORT" \
     --port "$PORT" \
     --name "$(hostname -s)" \
     --no-open; then
  open "$INSTALL_DIR/pair-qr.png" 2>/dev/null || true
else
  echo "未找到 swift 或二维码生成失败，跳过二维码。"
  echo "请在 App 里选择手动连接：http://$LAN_IP:$PORT"
fi

if [[ -f "$INSTALL_DIR/pair-qr.png" ]]; then
  QR_STATUS="  二维码:   $INSTALL_DIR/pair-qr.png"
  PAIR_HINT="在 iPhone 上打开 Codex Remote → 添加电脑 → 扫描二维码。"
else
  QR_STATUS="  二维码:   未生成"
  PAIR_HINT="在 iPhone 上打开 Codex Remote → 添加电脑 → 手动输入上面的服务地址。"
fi

cat <<EOF

Codex Remote 已安装并启动
  服务地址: http://$LAN_IP:$PORT
$QR_STATUS
  日志:     $LOG_DIR/bridge.log

$PAIR_HINT
如果手机和 Mac 不在同一网络，可把地址换成 Tailscale IP。

安全提示：bridge 当前没有鉴权，请只在可信局域网或 Tailscale 内使用。
EOF
