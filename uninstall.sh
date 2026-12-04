#!/usr/bin/env bash
set -euo pipefail

LABEL="com.codexremote.bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
INSTALL_DIR="${CODEX_REMOTE_HOME:-$HOME/Library/Application Support/CodexRemote}"

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
rm -f "$PLIST"
rm -rf "$INSTALL_DIR"

echo "已卸载 Codex Remote bridge。"
echo "日志保留在 $HOME/Library/Logs/CodexRemote/"
