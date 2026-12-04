# Codex Remote GitHub 发布目录

把 `github/` 目录里的文件上传到 `codex-remote-install` 仓库根目录（当前线上已是这个结构）。安装脚本不会安装 web 调试页面。

包含：

- `install.sh`：Mac 安装器
- `uninstall.sh`：卸载器
- `bridge.py`：Codex HTTP + SSE bridge
- `tools/make_pair_qr.py`：终端二维码生成器
- `tools/segno.zip`：随工具打包的 Segno 1.6.6（纯 Python，无第三方依赖）
- `tools/segno.LICENSE.txt`：Segno 的 BSD 3-Clause 许可证

## 发布前修改

`install.sh` 已配置：

```bash
REPO_OWNER="zhuyongqing"
REPO_NAME="codex-remote-install"
```

安装命令为：

```bash
curl -fsSL https://raw.githubusercontent.com/zhuyongqing/codex-remote-install/main/install.sh | bash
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

终端二维码由随工具打包的 Segno 生成，不需要安装 `qrencode` 或其他第三方
Python 包；`segno.zip` 需与 `make_pair_qr.py` 放在同一目录。二维码生成失败时
仍可在 App 里手动输入服务地址。
