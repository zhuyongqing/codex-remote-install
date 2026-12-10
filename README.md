# Codex Remote GitHub 发布目录

把 `github/` 目录里的文件上传到 `codex-remote-install` 仓库根目录（当前线上已是这个结构）。安装脚本不会安装 web 调试页面。

包含：

- `install.sh`：Mac 安装器
- `uninstall.sh`：卸载器
- `bridge.py`：Codex / Claude Code HTTP + SSE bridge
- `claude_backend.py`：Claude Code 后端适配
- `tools/make_pair_qr.py`：终端二维码生成器
- `tools/setup_funnel.sh`：Tailscale Funnel 开启/关闭/状态工具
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

#### 同时接入 Claude Code

安装器默认在检测到 `claude` 命令时启用 Claude Code 后端，会在
`~/Library/Application Support/CodexRemote/claude-venv` 创建虚拟环境并安装
`claude-agent-sdk`（首次约 200MB）。也可以显式开启/关闭：

```bash
# 同时启用 Codex 和 Claude Code
curl -fsSL https://raw.githubusercontent.com/zhuyongqing/codex-remote-install/main/install.sh | bash -s -- --claude

# 只要 Codex
curl -fsSL https://raw.githubusercontent.com/zhuyongqing/codex-remote-install/main/install.sh | bash -s -- --no-claude
```

启用后，App 侧边栏顶部会出现 `Codex / Claude Code` 切换；两者共用同一个端口、同一个
token 和同一台电脑。Claude Code 使用你 Mac 上已有的登录态；如果 LaunchAgent 无法访问
Keychain，可在 plist 中设置 `ANTHROPIC_API_KEY`，或使用 `claude setup-token`。

## Tailscale Funnel（手机不装 Tailscale）

先确保 Tailscale 已登录，并在 Tailscale 管理后台为 tailnet 开启 Funnel。然后：

```bash
curl -fsSL https://raw.githubusercontent.com/zhuyongqing/codex-remote-install/main/install.sh | bash -s -- --funnel
```

安装器会调用 `tailscale funnel --bg --yes --https=443`，把 bridge 暴露为
`https://<机器名>.<tailnet>.ts.net`。手机只要有网络就能连接，不需要安装
Tailscale App。Funnel 只支持 HTTPS 443、8443、10000；默认使用 443，可用
`CODEX_REMOTE_FUNNEL_HTTPS_PORT` 调整。首次开启可能需要几秒生成证书和 DNS 记录。

如果 Mac 还没装 Tailscale，`--funnel` 会尝试执行
`brew install --cask tailscale-app`。首次安装仍需要在系统设置里批准 Tailscale
的系统扩展并完成登录；完成后重新运行安装命令即可。没有 Homebrew 时会提示从
<https://tailscale.com/download/mac> 手动安装。可用
`CODEX_REMOTE_INSTALL_TAILSCALE=0` 禁止自动安装。

安装器会生成 `pair-token`，bridge 以 `--token-file` 启动并要求
`Authorization: Bearer <token>`。配对二维码会带上 token；不要把二维码发给别人。
从旧版本升级后，App 里已有的连接没有 token，需要重新扫描一次二维码。

查看或关闭 Funnel：

```bash
bash "$HOME/Library/Application Support/CodexRemote/tools/setup_funnel.sh" status
bash "$HOME/Library/Application Support/CodexRemote/tools/setup_funnel.sh" disable
```

`disable` 会执行 `tailscale funnel reset`，清除这台机器上的 Funnel 配置。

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
- Tailscale（仅 `--funnel` 模式需要；需已登录并开启 Funnel，未安装时会尝试用 Homebrew 安装）

终端二维码由随工具打包的 Segno 生成，不需要安装 `qrencode` 或其他第三方
Python 包；`segno.zip` 需与 `make_pair_qr.py` 放在同一目录。二维码生成失败时
仍可在 App 里手动输入服务地址。
