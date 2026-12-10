#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude Code 后端：把本地 transcript 和 claude-agent-sdk 适配成 bridge 的 HTTP 数据形态。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

try:  # 允许只读模式在没有 SDK 时也能启动
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        PermissionResultAllow,
        PermissionResultDeny,
        ResultMessage,
        StreamEvent,
        SystemMessage,
        TextBlock,
        ThinkingBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    SDK_AVAILABLE = True
    SDK_IMPORT_ERROR = ""
except Exception as error:  # pragma: no cover - 取决于部署环境
    SDK_AVAILABLE = False
    SDK_IMPORT_ERROR = str(error)
    AssistantMessage = TextBlock = ThinkingBlock = ToolUseBlock = ToolResultBlock = ()
    UserMessage = SystemMessage = ResultMessage = StreamEvent = ()


CLAUDE_HOME = Path(
    os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")
).expanduser()
PROJECTS_DIR = CLAUDE_HOME / "projects"

TITLE_LIMIT = 80
TOOL_OUTPUT_CAP = 2500

CLAUDE_MODELS = [
    {"id": "sonnet", "model": "sonnet", "displayName": "Claude Sonnet", "description": "默认模型", "defaultReasoningEffort": None, "isDefault": True},
    {"id": "opus", "model": "opus", "displayName": "Claude Opus", "description": "更强推理", "defaultReasoningEffort": None, "isDefault": False},
    {"id": "haiku", "model": "haiku", "displayName": "Claude Haiku", "description": "更快更轻", "defaultReasoningEffort": None, "isDefault": False},
    {"id": "fable", "model": "fable", "displayName": "Claude Fable", "description": "创意写作", "defaultReasoningEffort": None, "isDefault": False},
]


# ---------------------------------------------------------------- 工具函数

def _parse_ts(value):
    if isinstance(value, (int, float)) and value > 0:
        return float(value / 1000) if value > 10_000_000_000 else float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        text = value.replace("Z", "+00:00")
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return None


def _clean_text(value, limit=TITLE_LIMIT):
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+", " ", value).strip()
    # 去掉 [Image #1] 这类附件引用前缀，它们不是真正的文本提问。
    text = re.sub(r"^(?:\[\s*Image\s*#\d+\s*\]\s*)+", "", text, flags=re.IGNORECASE)
    if text.startswith("<") and ">" in text:
        # 跳过 <local-command-stdout> 之类系统注入
        stripped = re.sub(r"<[^>]+>", " ", text).strip()
        if not stripped:
            return ""
        text = stripped
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "".join(parts)
    return ""


def _tool_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text") or "")
                elif block.get("type") == "image":
                    parts.append("[图片]")
        return "\n".join(parts)
    return ""


def _summarize_tool_input(name, data):
    if not isinstance(data, dict):
        return str(data)[:300]
    if name in ("Bash", "bash"):
        return str(data.get("command") or data.get("cmd") or "")
    for key in ("file_path", "path", "notebook_path"):
        if data.get(key):
            return str(data[key])
    if name in ("Grep", "Glob"):
        return str(data.get("pattern") or data.get("query") or "")
    if name in ("WebFetch", "WebSearch"):
        return str(data.get("url") or data.get("query") or "")
    return json.dumps(data, ensure_ascii=False)[:300]


def _normalized_item(item_id, kind, text="", name=None, output=None, exit_code=None, images=None):
    return {
        "id": item_id,
        "kind": kind,
        "text": text or "",
        "name": name,
        "output": output,
        "exitCode": exit_code,
        "truncated": bool(output and len(output) >= TOOL_OUTPUT_CAP),
        "images": images or [],
    }


def _diff_for_edit(tool_input):
    path = tool_input.get("file_path") or tool_input.get("path") or ""
    old = tool_input.get("old_string")
    new = tool_input.get("new_string")
    if old is None and new is None:
        edits = tool_input.get("edits") or []
        chunks = []
        for edit in edits:
            if isinstance(edit, dict):
                chunks.append("-" + str(edit.get("old_string") or ""))
                chunks.append("+" + str(edit.get("new_string") or ""))
        diff = "\n".join(chunks)
    else:
        diff = "\n".join(
            ["-" + line for line in str(old or "").splitlines()]
            + ["+" + line for line in str(new or "").splitlines()]
        )
    return path, diff


# ---------------------------------------------------------------- 后端

class ClaudeBackend:
    mode = "claude"

    def __init__(self, hub, cli_path=None):
        self.hub = hub

        from bridge import TaggedHub, ns_id  # 复用 bridge 的命名空间工具

        self._ns = ns_id
        self.tag = TaggedHub("claude", hub)

        self.cli_path = cli_path or shutil.which("claude")
        self.version = self._detect_version()

        self._lock = threading.Lock()
        self._pending = {}
        self._runners = {}
        self._active = set()
        self._forks = {}
        self._models = {}
        self._live_meta = {}
        self._live_prompts = {}

        self._meta_cache = {}
        self._hist_cache = {}
        self._scan_cache = None
        self._scan_at = 0.0

    # ---- 基础 ----

    def _detect_version(self):
        if not self.cli_path:
            return "sdk" if SDK_AVAILABLE else ""
        try:
            out = subprocess.check_output(
                [self.cli_path, "--version"], text=True, timeout=10
            ).strip()
            return out.replace(" (Claude Code)", "")
        except Exception:
            return ""

    @property
    def cli_available(self):
        return bool(self.cli_path) or SDK_AVAILABLE

    def close(self):
        for runner in list(self._runners.values()):
            runner.interrupt()

    # ---- 会话扫描 ----

    def _session_files(self):
        if not PROJECTS_DIR.exists():
            return []
        return sorted(PROJECTS_DIR.glob("*/*.jsonl"))

    def _read_meta(self, path):
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (str(path), stat.st_mtime, stat.st_size)
        cached = self._meta_cache.get(str(path))
        if cached and cached[0] == (stat.st_mtime, stat.st_size):
            return cached[1]

        cwd = None
        title = ""
        preview = ""
        model = ""
        has_assistant = False
        session_id = path.stem
        started = None
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                for index, line in enumerate(handle):
                    if index > 400:
                        break
                    try:
                        event = json.loads(line)
                    except Exception:
                        continue
                    if not cwd and event.get("cwd"):
                        cwd = event.get("cwd")
                    if event.get("sessionId"):
                        session_id = event.get("sessionId")
                    if event.get("type") == "user" and not event.get("isSidechain"):
                        if event.get("isMeta"):
                            continue
                        content = (event.get("message") or {}).get("content")
                        text = _clean_text(_content_text(content))
                        if text and not title:
                            title = text
                            preview = text
                            started = _parse_ts(event.get("timestamp"))
                    elif event.get("type") == "assistant" and not event.get("isSidechain"):
                        has_assistant = True
                        msg = event.get("message") or {}
                        if msg.get("model"):
                            model = msg.get("model")
                        if not started:
                            started = _parse_ts(event.get("timestamp"))
        except OSError:
            return None

        if not cwd:
            cwd = "~/.claude/projects/" + path.parent.name
        meta = {
            "id": session_id,
            "cwd": cwd,
            "name": title or path.stem,
            "preview": preview,
            "model": model or "sonnet",
            "updatedAt": stat.st_mtime,
            "startedAt": started or stat.st_mtime,
            "hasAssistant": has_assistant,
            "path": str(path),
        }
        self._meta_cache[str(path)] = ((stat.st_mtime, stat.st_size), meta)
        return meta

    def _sessions(self):
        now = time.time()
        with self._lock:
            if self._scan_cache is not None and now - self._scan_at < 3:
                rows = list(self._scan_cache)
            else:
                rows = []
                for path in self._session_files():
                    meta = self._read_meta(path)
                    if meta:
                        rows.append(meta)
                self._scan_cache = rows
                self._scan_at = now

        by_id = {row["id"]: dict(row) for row in rows}
        with self._lock:
            for tid, live in self._live_meta.items():
                if tid not in by_id:
                    by_id[tid] = dict(live)
                else:
                    by_id[tid].update({k: v for k, v in live.items() if v is not None})
            active = set(self._active)

        for row in by_id.values():
            row["active"] = row["id"] in active
            row["status"] = "active" if row["active"] else "completed"
        return list(by_id.values())

    def _project_id(self, cwd):
        return "p" + hashlib.sha1(cwd.encode("utf-8")).hexdigest()[:12]

    def _meta_for(self, tid):
        for row in self._sessions():
            if row["id"] == tid:
                return row
        return None

    # ---- 列表 ----

    def projects(self, rows=None):
        rows = rows if rows is not None else self._sessions()
        groups = {}
        for row in rows:
            cwd = row.get("cwd") or "~"
            pid = self._project_id(cwd)
            group = groups.setdefault(pid, {
                "id": pid,
                "name": Path(cwd).name or cwd,
                "roots": [cwd],
                "count": 0,
                "lastActive": 0,
                "running": 0,
            })
            group["count"] += 1
            group["lastActive"] = max(group["lastActive"], row.get("updatedAt") or 0)
            if row.get("active"):
                group["running"] += 1
        return sorted(groups.values(), key=lambda x: -x["lastActive"])

    def workspaces(self):
        rows = self._sessions()
        groups = {}
        for row in rows:
            cwd = row.get("cwd") or "?"
            group = groups.setdefault(cwd, {
                "cwd": cwd,
                "count": 0,
                "lastActive": 0,
                "running": 0,
                "projectId": self._project_id(cwd),
            })
            group["count"] += 1
            group["lastActive"] = max(group["lastActive"], row.get("updatedAt") or 0)
            if row.get("active"):
                group["running"] += 1
        return sorted(groups.values(), key=lambda x: -x["lastActive"])

    def threads(self, cwd=None, limit=80, project_id=None, rows=None):
        rows = rows if rows is not None else self._sessions()
        try:
            limit = max(1, min(int(limit), 300))
        except (TypeError, ValueError):
            limit = 80
        out = []
        for row in sorted(rows, key=lambda x: -(x.get("updatedAt") or 0)):
            if cwd and not str(row.get("cwd") or "").startswith(cwd):
                continue
            pid = self._project_id(row.get("cwd") or "~")
            if project_id and pid != project_id:
                continue
            out.append({
                "id": row["id"],
                "cwd": row.get("cwd"),
                "name": row.get("name") or "(未命名)",
                "preview": row.get("preview") or "",
                "updatedAt": row.get("updatedAt"),
                "model": row.get("model") or "sonnet",
                "status": "active" if row.get("active") else "completed",
                "active": bool(row.get("active")),
                "turns": 0,
                "projectId": pid,
                "projectless": False,
            })
        return out[:limit]

    def home(self, recent=12, refresh=False):
        rows = self._sessions()
        return {"projects": self.projects(rows=rows), "recent": self.threads(limit=recent, rows=rows)}

    def models(self):
        return [dict(row) for row in CLAUDE_MODELS]

    def image_allowed(self, path):
        roots = [str(CLAUDE_HOME)]
        try:
            for row in self._sessions():
                if row.get("cwd"):
                    roots.append(str(row["cwd"]))
        except Exception:
            pass
        real = os.path.realpath(os.path.expanduser(path))
        for root in roots:
            try:
                root_real = os.path.realpath(os.path.expanduser(root))
            except Exception:
                continue
            if real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep):
                return True
        return False

    def set_model(self, tid, model):
        self._models[tid] = model
        return {"ok": True}

    # ---- 历史 ----

    def _turn_items_for_tool(self, block):
        name = block.get("name") or "tool"
        tool_input = block.get("input") or {}
        if not isinstance(tool_input, dict):
            tool_input = {}
        item_id = block.get("id") or str(uuid.uuid4())
        if name in ("Bash", "bash"):
            item = _normalized_item(
                item_id, "command", str(tool_input.get("command") or tool_input.get("cmd") or "")
            )
            return item, "command"
        if name in ("Edit", "MultiEdit", "Write", "NotebookEdit", "edit", "write"):
            path, diff = _diff_for_edit(tool_input)
            kind = "add" if name in ("Write", "write") else "update"
            changes = [{"path": path, "kind": {"type": kind}, "diff": diff}]
            item = _normalized_item(
                item_id,
                "patch",
                json.dumps(changes, ensure_ascii=False)[:3000],
            )
            return item, "patch"
        item = _normalized_item(
            item_id, "tool", _summarize_tool_input(name, tool_input), name=name
        )
        return item, "tool"

    def _parse_session(self, path):
        try:
            stat = path.stat()
        except OSError:
            return []
        key = (str(path), stat.st_mtime, stat.st_size)
        cached = self._hist_cache.get(str(path))
        if cached and cached[0] == (stat.st_mtime, stat.st_size):
            return cached[1]

        turns = []
        current = None
        tool_items = {}
        turn_index = 0
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except Exception:
                        continue
                    if event.get("isSidechain"):
                        continue
                    typ = event.get("type")
                    ts = _parse_ts(event.get("timestamp"))

                    if typ == "user":
                        if event.get("isMeta"):
                            continue
                        content = (event.get("message") or {}).get("content")
                        texts = []
                        results = []
                        if isinstance(content, str):
                            texts.append(content)
                        elif isinstance(content, list):
                            for block in content:
                                if not isinstance(block, dict):
                                    continue
                                if block.get("type") == "text":
                                    texts.append(block.get("text") or "")
                                elif block.get("type") == "tool_result":
                                    results.append(block)
                        for block in results:
                            target = tool_items.get(block.get("tool_use_id"))
                            if target is not None:
                                output = _tool_result_text(block.get("content"))
                                target["output"] = output[:TOOL_OUTPUT_CAP]
                                target["truncated"] = len(output) > TOOL_OUTPUT_CAP
                                if block.get("is_error"):
                                    target["exitCode"] = 1
                        text = _clean_text("\n".join(texts), limit=20000)
                        if text:
                            turn_index += 1
                            current = {
                                "id": event.get("uuid") or event.get("promptId") or f"turn-{turn_index}",
                                "startedAt": ts,
                                "completedAt": None,
                                "durationMs": None,
                                "status": "completed",
                                "items": [
                                    _normalized_item(
                                        event.get("uuid") or f"{turn_index}-user",
                                        "user",
                                        text,
                                    )
                                ],
                            }
                            turns.append(current)
                        continue

                    if typ == "assistant":
                        msg = event.get("message") or {}
                        if current is None:
                            turn_index += 1
                            current = {
                                "id": event.get("uuid") or f"turn-{turn_index}",
                                "startedAt": ts,
                                "completedAt": None,
                                "durationMs": None,
                                "status": "completed",
                                "items": [],
                            }
                            turns.append(current)
                        content = msg.get("content")
                        if isinstance(content, str):
                            blocks = [{"type": "text", "text": content}]
                        elif isinstance(content, list):
                            blocks = content
                        else:
                            blocks = []
                        for block in blocks:
                            if not isinstance(block, dict):
                                continue
                            btype = block.get("type")
                            if btype == "text" and block.get("text"):
                                current["items"].append(
                                    _normalized_item(
                                        f"{current['id']}-a{len(current['items'])}",
                                        "assistant",
                                        block.get("text") or "",
                                    )
                                )
                            elif btype == "thinking" and block.get("thinking"):
                                current["items"].append(
                                    _normalized_item(
                                        f"{current['id']}-r{len(current['items'])}",
                                        "reasoning",
                                        block.get("thinking") or "",
                                    )
                                )
                            elif btype == "tool_use":
                                item, _ = self._turn_items_for_tool(block)
                                tool_items[block.get("id") or item["id"]] = item
                                current["items"].append(item)
                        if current:
                            current["completedAt"] = ts
                            if event.get("model") or msg.get("model"):
                                current["model"] = event.get("model") or msg.get("model")
                        continue

                    if typ == "system":
                        subtype = event.get("subtype")
                        if current and subtype in ("turn_duration", "turn_duration_ms"):
                            duration = event.get("durationMs") or event.get("duration_ms")
                            if isinstance(duration, (int, float)):
                                current["durationMs"] = int(duration)
                            current["completedAt"] = ts or current.get("completedAt")
                        elif current and subtype == "api_error":
                            current["items"].append(
                                _normalized_item(
                                    f"{current['id']}-err{len(current['items'])}",
                                    "notice",
                                    _clean_text(event.get("message") or "接口错误", 200),
                                )
                            )
        except OSError:
            return []

        for turn in turns:
            if turn["items"]:
                last_ts = turn.get("completedAt") or turn.get("startedAt")
                if turn.get("durationMs") is None and turn.get("startedAt") and last_ts:
                    turn["durationMs"] = max(0, int((last_ts - turn["startedAt"]) * 1000))
                if turn.get("completedAt") is None:
                    turn["completedAt"] = last_ts
                turn["status"] = "completed"
        self._hist_cache[str(path)] = (key[1:], turns)
        return turns

    def _live_turn(self, tid):
        info = self._live_prompts.get(tid)
        if not info:
            return None
        return {
            "id": info["turnId"],
            "startedAt": info["startedAt"],
            "completedAt": None,
            "durationMs": None,
            "status": "inProgress",
            "live": True,
            "items": [
                _normalized_item(info["turnId"] + "-user", "user", info["text"]),
            ],
        }

    def history(self, tid, limit=3, cursor=None, view="full"):
        meta = self._meta_for(tid)
        path = Path(meta["path"]) if meta and meta.get("path") else None
        turns = self._parse_session(path) if path and path.exists() else []

        live = self._live_turn(tid)
        if live:
            if not any(
                item.get("kind") == "user" and item.get("text") == live["items"][0]["text"]
                for turn in turns
                for item in turn.get("items", [])
            ):
                turns.append(live)
            else:
                turns[-1]["status"] = "inProgress"
                turns[-1]["live"] = True
                turns[-1]["completedAt"] = None

        try:
            limit = max(1, min(int(limit), 20))
        except (TypeError, ValueError):
            limit = 3

        if cursor is not None:
            try:
                end = max(0, min(int(cursor), len(turns)))
            except (TypeError, ValueError):
                end = len(turns)
            start = max(0, end - limit)
        else:
            end = len(turns)
            start = max(0, end - limit)
        rows = turns[start:end]
        next_cursor = str(start) if start > 0 else None
        active = any(turn.get("live") for turn in rows)
        base = meta or {}
        return {
            "id": tid,
            "cwd": base.get("cwd"),
            "name": base.get("name"),
            "model": base.get("model") or "sonnet",
            "status": "active" if self._is_active(tid) else "completed",
            "turns": rows,
            "nextCursor": next_cursor,
            "hasMore": next_cursor is not None,
            "active": active,
            "forkedTo": self._forks.get(tid),
        }

    def _is_active(self, tid):
        with self._lock:
            return tid in self._active

    # ---- 发送 ----

    def new_thread(self, cwd, text, model=None, project_id=None):
        cwd = os.path.expanduser(cwd) if cwd else str(Path.home())
        tid = str(uuid.uuid4())
        self._start_run(tid, text, cwd=cwd, model=model, resume=None, fork=False)
        return {"threadId": tid}

    def send(self, tid, text, model=None):
        meta = self._meta_for(tid)
        if not meta:
            raise RuntimeError("找不到这个 Claude 会话")
        if self._is_active(tid):
            raise RuntimeError("这个会话正在运行，请先等待或中断")
        cwd = meta.get("cwd") or str(Path.home())
        # 桌面端最近还在写：用 fork 避免两个进程同时写同一份 transcript。
        recent = time.time() - (meta.get("updatedAt") or 0) < 60
        self._start_run(tid, text, cwd=cwd, model=model, resume=tid, fork=recent)
        return {"threadId": tid, "forkedFrom": None}

    def _start_run(self, tid, text, cwd, model, resume, fork):
        if not (self.cli_path or SDK_AVAILABLE):
            raise RuntimeError(
                "Claude Agent SDK 未安装：请先运行 python3 -m pip install claude-agent-sdk"
            )
        if not SDK_AVAILABLE:
            raise RuntimeError(f"Claude Agent SDK 无法加载：{SDK_IMPORT_ERROR}")

        turn_id = str(uuid.uuid4())
        now = time.time()
        with self._lock:
            self._active.add(tid)
            self._live_prompts[tid] = {"text": text, "startedAt": now, "turnId": turn_id}
            self._live_meta[tid] = {
                "id": tid,
                "cwd": cwd,
                "name": _clean_text(text) or "Claude 会话",
                "preview": _clean_text(text),
                "model": model or "sonnet",
                "updatedAt": now,
                "startedAt": now,
                "hasAssistant": False,
                "path": None,
                "active": True,
                "status": "active",
            }

        runner = _ClaudeRunner(
            self,
            tid=tid,
            turn_id=turn_id,
            text=text,
            cwd=cwd,
            model=model or self._models.get(tid),
            resume=resume,
            fork=fork,
        )
        with self._lock:
            self._runners[tid] = runner
        runner.start()

        self.tag.publish({
            "t": "turn_start",
            "threadId": tid,
            "turnId": turn_id,
        })
        self.tag.publish({
            "t": "model",
            "threadId": tid,
            "model": model or "sonnet",
        })
        self.tag.publish({
            "t": "status",
            "threadId": tid,
            "status": "active",
        })

    def _finish_run(self, tid):
        with self._lock:
            self._runners.pop(tid, None)
            self._active.discard(tid)
            self._live_prompts.pop(tid, None)
            live = self._live_meta.get(tid)
            if live:
                live["active"] = False
                live["status"] = "completed"
                live["updatedAt"] = time.time()
        self._scan_at = 0

    def interrupt(self, tid, turn_id=None):
        with self._lock:
            runner = self._runners.get(tid)
        if runner:
            runner.interrupt()

    # ---- 审批 ----

    async def _can_use_tool(self, tid, tool_name, tool_input, context):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        request_id = str(uuid.uuid4())
        command = _summarize_tool_input(tool_name, tool_input) or tool_name
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        with self._lock:
            self._pending[request_id] = {"loop": loop, "future": future, "thread": tid}

        self.tag.publish({
            "t": "approval",
            "requestId": request_id,
            "kind": tool_name,
            "command": command[:4000],
            "cwd": (self._meta_for(tid) or {}).get("cwd") or "",
            "reason": f"Claude Code 请求使用 {tool_name}",
            "raw": json.dumps(tool_input, ensure_ascii=False)[:600],
        })

        try:
            decision = await asyncio.wait_for(future, timeout=300)
        except asyncio.TimeoutError:
            decision = "decline"
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

        self.tag.publish({
            "t": "approval_resolved",
            "requestId": request_id,
            "decision": decision,
        })
        if decision == "accept":
            return PermissionResultAllow()
        return PermissionResultDeny(message="用户在手机上拒绝了这次操作")

    def approve(self, request_id, decision):
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if not pending:
            return False
        value = "accept" if decision in ("accept", "allowed", "allow", True) else "decline"
        loop = pending["loop"]
        future = pending["future"]

        def resolve():
            if not future.done():
                future.set_result(value)

        loop.call_soon_threadsafe(resolve)
        return True

    # ---- 事件映射 ----

    def _publish_delta(self, tid, turn_id, item_id, kind, text):
        if not text:
            return
        self.tag.publish({
            "t": kind,
            "threadId": tid,
            "turnId": turn_id,
            "itemId": item_id,
            "text": text,
        })

    def _map_message(self, tid, turn_id, message):
        state = self._runner_state(tid, turn_id)

        if SDK_AVAILABLE and isinstance(message, SystemMessage):
            data = message.data or {}
            if message.subtype == "init":
                session_id = data.get("session_id") or data.get("sessionId")
                if session_id and session_id != tid:
                    with self._lock:
                        self._forks[tid] = session_id
                    self.tag.publish({
                        "t": "forked",
                        "from": tid,
                        "to": session_id,
                        "reused": False,
                    })
                if data.get("model"):
                    self.tag.publish({
                        "t": "model",
                        "threadId": tid,
                        "model": data.get("model"),
                    })
            return

        if SDK_AVAILABLE and isinstance(message, StreamEvent):
            event = message.event or {}
            if event.get("type") == "content_block_delta":
                delta = event.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "text_delta":
                    text = delta.get("text") or ""
                    state["assistant_text"] += text
                    state["saw_partial"] = True
                    self._publish_delta(tid, turn_id, turn_id + "-assistant", "delta", text)
                elif dtype == "thinking_delta":
                    text = delta.get("thinking") or delta.get("text") or ""
                    state["reasoning_text"] += text
                    self._publish_delta(tid, turn_id, turn_id + "-reasoning", "delta_reasoning", text)
            return

        if SDK_AVAILABLE and isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock):
                    if not state["saw_partial"]:
                        state["assistant_text"] += block.text
                    text = state["assistant_text"]
                    self.tag.publish({
                        "t": "item_done",
                        "item": _normalized_item(turn_id + "-assistant", "assistant", text),
                    })
                elif isinstance(block, ThinkingBlock):
                    state["reasoning_text"] += block.thinking
                    self.tag.publish({
                        "t": "item_done",
                        "item": _normalized_item(
                            turn_id + "-reasoning", "reasoning", state["reasoning_text"]
                        ),
                    })
                elif isinstance(block, ToolUseBlock):
                    item, _ = self._turn_items_for_tool({
                        "id": block.id,
                        "name": block.name,
                        "input": block.input,
                    })
                    state["tools"][block.id] = item
                    self.tag.publish({"t": "item_start", "item": item})
                    self.tag.publish({"t": "item_done", "item": item})
            return

        if SDK_AVAILABLE and isinstance(message, UserMessage):
            content = message.content
            blocks = content if isinstance(content, list) else []
            for block in blocks:
                if isinstance(block, ToolResultBlock):
                    item = state["tools"].get(block.tool_use_id)
                    if item is not None:
                        output = _tool_result_text(block.content)
                        item["output"] = output[:TOOL_OUTPUT_CAP]
                        item["truncated"] = len(output) > TOOL_OUTPUT_CAP
                        if block.is_error:
                            item["exitCode"] = 1
                        self.tag.publish({
                            "t": "item_done",
                            "item": dict(item),
                        })
                        if item.get("kind") == "command" and output:
                            self.tag.publish({
                                "t": "cmd_output",
                                "threadId": tid,
                                "turnId": turn_id,
                                "itemId": item["id"],
                                "text": output[:TOOL_OUTPUT_CAP],
                            })
            return

        if SDK_AVAILABLE and isinstance(message, ResultMessage):
            status = "failed" if message.is_error else "completed"
            self.tag.publish({
                "t": "turn_end",
                "threadId": tid,
                "turnId": turn_id,
                "status": status,
            })
            usage = message.usage or {}
            tokens = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
            if tokens:
                self.tag.publish({
                    "t": "usage",
                    "threadId": tid,
                    "tokens": int(tokens),
                })
            if message.is_error and message.errors:
                self.tag.publish({
                    "t": "notice",
                    "level": "error",
                    "message": "; ".join(str(e) for e in message.errors)[:300],
                })
            return

    def _runner_state(self, tid, turn_id):
        with self._lock:
            runner = self._runners.get(tid)
        if runner and runner.turn_id == turn_id:
            return runner.state
        return {"assistant_text": "", "reasoning_text": "", "tools": {}, "saw_partial": False}


# ---------------------------------------------------------------- 运行器

class _ClaudeRunner:
    def __init__(self, backend, tid, turn_id, text, cwd, model, resume, fork):
        self.backend = backend
        self.tid = tid
        self.turn_id = turn_id
        self.text = text
        self.cwd = cwd
        self.model = model
        self.resume = resume
        self.fork = fork
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.client = None
        self.state = {"assistant_text": "", "reasoning_text": "", "tools": {}, "saw_partial": False}

    def start(self):
        self.thread.start()

    def interrupt(self):
        if not self.client:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.client.interrupt(), self.loop)
        except Exception:
            pass

    def _run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception as error:
            self.backend.tag.publish({
                "t": "notice",
                "level": "error",
                "threadId": self.tid,
                "message": f"Claude 运行失败: {error}",
            })
            self.backend.tag.publish({
                "t": "turn_end",
                "threadId": self.tid,
                "turnId": self.turn_id,
                "status": "failed",
            })
        finally:
            self.backend._finish_run(self.tid)
            try:
                self.loop.close()
            except Exception:
                pass

    async def _main(self):
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        async def can_use_tool(tool_name, tool_input, context):
            return await self.backend._can_use_tool(self.tid, tool_name, tool_input, context)

        options = ClaudeAgentOptions(
            cwd=self.cwd,
            model=self.model,
            resume=self.resume,
            fork_session=bool(self.fork) if self.resume else False,
            session_id=None if self.resume else self.tid,
            permission_mode="default",
            include_partial_messages=True,
            can_use_tool=can_use_tool,
            cli_path=self.backend.cli_path,
            setting_sources=["user", "project", "local"],
            stderr=lambda line: None,
        )
        client = ClaudeSDKClient(options)
        self.client = client
        await client.connect()
        try:
            await client.query(self.text)
            async for message in client.receive_response():
                self.backend._map_message(self.tid, self.turn_id, message)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
