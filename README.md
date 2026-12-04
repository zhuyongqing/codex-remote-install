# Codex Remote GitHub 发布目录

把整个 `github/` 目录上传到仓库根目录即可。安装脚本不会安装 web 调试页面。

包含：

- `install.sh`：Mac 安装器
- `uninstall.sh`：卸载器
- `bridge.py`：Codex HTTP + SSE bridge
- `tools/make_pair_qr.swift`：配对二维码生成器

## 发布前修改

`install.sh` 顶部：

```bash
REPO_OWNER="${CODEX_REMOTE_OWNER:-YOUR_GITHUB_USER}"
REPO_NAME="${CODEX_REMOTE_REPO:-codex-remote}"
```

推送到 `github.com/<owner>/codex-remote` 后，安装命令为：

```bash
curl -fsSL https://raw.githubusercontent.com/<owner>/codex-remote/main/github/install.sh | bash
```

同时把 iOS 的 `CodexRemote/Services/AppConfig.swift` 改成同一个地址。

## 本地测试

```bash
CODEX_REMOTE_RAW=file:///Users/a1111/WorkSpace/codex-remote/github \
CODEX_REMOTE_PORT=8799 \
CODEX_REMOTE_HOME=/tmp/codexremote-install-test \
bash install.sh
```

安装后：

```bash
CODEX_REMOTE_HOME=/tmp/codexremote-install-test bash uninstall.sh
```

## 依赖

- macOS
- Python 3
- Codex CLI（安装器会优先使用当前 PATH 中的 `codex`，否则使用 ChatGPT.app 内置路径）
- Swift（仅用于生成二维码；没有时安装器会提示在 App 里手动输入地址）
