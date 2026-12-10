#!/usr/bin/env python3
"""Print a Codex Remote pairing QR code directly in the terminal."""

import argparse
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().with_name("segno.zip")))
try:
    import segno
except ImportError:
    segno = None


def local_ipv4():
    for interface in ("en0", "en1"):
        try:
            value = subprocess.check_output(
                ["ipconfig", "getifaddr", interface],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if value:
                return value
        except Exception:
            continue
    return "127.0.0.1"


def host_name():
    try:
        return subprocess.check_output(
            ["hostname", "-s"], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except Exception:
        return "Mac"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url")
    parser.add_argument("--port", default="8787")
    parser.add_argument("--name")
    parser.add_argument("--token")
    parser.add_argument("--token-file")
    args = parser.parse_args()

    hostname = args.name or host_name()
    base_url = args.url or f"http://{local_ipv4()}:{args.port}"
    token = args.token
    if not token and args.token_file:
        try:
            token = Path(args.token_file).read_text(encoding="utf-8").strip()
        except OSError as error:
            print(f"无法读取 token 文件 {args.token_file}: {error}", file=sys.stderr)
            return 1
    query = {"url": base_url, "name": hostname}
    if token:
        query["token"] = token
    payload = "codexremote://pair?" + urlencode(query)

    print()
    print("Codex Remote · 配对二维码")
    print("────────────────────────────────────────")
    print(f"电脑: {hostname}")
    print(f"地址: {base_url}")
    if token:
        print(f"令牌: {token}")
        print("      手动连接时填写上面的令牌；扫码配对会自动带上。请勿分享。")
    print()

    if segno is None:
        print("缺少同目录下的 segno.zip，无法生成终端二维码。", file=sys.stderr)
        print(f"手动地址: {base_url}", file=sys.stderr)
        return 1

    try:
        qr = segno.make(payload, error="m")
        qr.terminal(compact=True, border=1)
    except Exception as error:
        print(f"二维码生成失败: {error}", file=sys.stderr)
        print(f"手动地址: {base_url}", file=sys.stderr)
        return 1

    print()
    print("用 iPhone 上的 Codex Remote 扫描上方二维码。")
    if token:
        print("二维码包含本次配对的访问令牌，请勿分享给他人。")
    else:
        print("二维码只包含连接地址和电脑名称，不包含长期密钥。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
