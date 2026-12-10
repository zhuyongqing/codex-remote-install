#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bridge.py — Codex 远程桥：把 app-server 暴露成 HTTP + SSE，供手机浏览器使用

  python3 bridge.py                 # 自动：优先挂已有 daemon，失败则自起 app-server
  python3 bridge.py --mode proxy    # 强制挂 daemon（桌面 App 在跑时用它）
  python3 bridge.py --mode stdio    # 自起独立运行时
  python3 bridge.py --port 8787 --host 0.0.0.0

多智能体：
  所有 /api/* 请求可带 ?agent=codex|claude；/api/agents 返回可用后端。
  同一个端口、同一个 token 同时服务 Codex app-server 和 Claude Code。

接口：
  GET  /                        H5 页面
  GET  /api/agents              可用智能体
  GET  /api/workspaces          工作空间列表
  GET  /api/threads?cwd=        会话列表
  GET  /api/threads/<id>        历史（含 turns/items）
  POST /api/threads             新建会话 {cwd, text}
  POST /api/threads/<id>/send   续跑 {text}
  POST /api/threads/<id>/interrupt
  POST /api/approve             审批 {requestId, decision}
  GET  /events                  SSE 事件流
"""

import argparse
import hmac
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote, unquote

WEB_DIR = Path(__file__).parent / "web"
FORKS_FILE = Path(__file__).parent / "forks.json"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
CODEX_STATE = CODEX_HOME / ".codex-global-state.json"

DELTA_TEXT = {
    "item/agentMessage/delta": "delta",
    "item/reasoning/summaryTextDelta": "delta_reasoning",
    "item/reasoning/textDelta": "delta_reasoning",
    "item/plan/delta": "delta_plan",
}
OUTPUT_DELTA = {
    "item/commandExecution/outputDelta": "cmd_output",
    "item/fileChange/outputDelta": "patch_output",
}


# ---------------------------------------------------------------- codex 定位

def find_codex(explicit=None):
    if explicit:
        return explicit
    for name in ("codex",):
        p = shutil.which(name)
        if p:
            return p
    candidates = [
        Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
        Path.home() / ".workbuddy-ai/binaries/node/versions/22.22.2-6/bin/codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    # 扫一遍 workbuddy 的 node 目录
    base = Path.home() / ".workbuddy-ai/binaries/node/versions"
    if base.exists():
        for d in sorted(base.iterdir(), reverse=True):
            c = d / "bin" / "codex"
            if c.exists():
                return str(c)
    raise SystemExit("找不到 codex 可执行文件，用 --codex 指定路径")


# ---------------------------------------------------------------- app-server

class AppServer:
    def __init__(self, argv, on_event, on_request):
        self.argv = argv
        self.on_event = on_event
        self.on_request = on_request
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, encoding="utf-8", errors="replace",
        )
        self._id = 0
        self._replies = {}
        self._lock = threading.Lock()
        self._wlock = threading.Lock()
        self.alive = True
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_err(self):
        for line in self.proc.stderr:
            line = line.strip()
            if line and ("ERROR" in line or "panic" in line.lower()):
                print(f"[app-server] {line}", file=sys.stderr, flush=True)

    def _read(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if "method" not in msg and "id" in msg:
                with self._lock:
                    self._replies[msg["id"]] = msg
            elif "method" in msg and "id" in msg:
                self.on_request(msg)
            elif "method" in msg:
                self.on_event(msg)
        self.alive = False
        self.on_event({"method": "__closed__", "params": {}})

    def _write(self, payload):
        with self._wlock:
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def notify(self, method, params=None):
        p = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            p["params"] = params
        self._write(p)

    def reply(self, req_id, result):
        self._write({"jsonrpc": "2.0", "id": req_id, "result": result})

    def reply_error(self, req_id, message):
        self._write({"jsonrpc": "2.0", "id": req_id,
                     "error": {"code": -32601, "message": message}})

    def call(self, method, params=None, timeout=90):
        self._id += 1
        rid = self._id
        p = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            p["params"] = params
        self._write(p)
        end = time.time() + timeout
        while time.time() < end:
            with self._lock:
                if rid in self._replies:
                    m = self._replies.pop(rid)
                    if "error" in m:
                        err = m["error"]
                        raise RuntimeError(err.get("message") if isinstance(err, dict) else str(err))
                    return m.get("result")
            if not self.alive:
                raise RuntimeError("app-server 已退出")
            time.sleep(0.01)
        raise TimeoutError(f"{method} 超时")

    def close(self):
        try:
            self.proc.terminate()
        except Exception:
            pass


# ---------------------------------------------------------------- 事件扇出

class Hub:
    def __init__(self):
        self._subs = []
        self._lock = threading.Lock()

    def publish(self, ev):
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass

    def subscribe(self):
        q = queue.Queue(maxsize=2000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)


# ---------------------------------------------------------------- 多智能体命名空间

AGENT_NAMES = ("codex", "claude")
ID_KEYS = {
    "id", "threadId", "turnId", "itemId", "requestId",
    "projectId", "projectID", "from", "to", "forkedTo",
}


def ns_id(agent, value):
    if not isinstance(value, str) or not value:
        return value
    prefix = agent + ":"
    if value.startswith(prefix):
        return value
    return prefix + value


def strip_ns(value):
    if isinstance(value, str) and ":" in value:
        head, _, rest = value.partition(":")
        if head in AGENT_NAMES and rest:
            return rest
    return value


def namespace_payload(agent, value):
    """给返回给 App 的 ID 加 agent 前缀，避免 Codex/Claude 的 UUID 撞车。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in ID_KEYS and isinstance(item, str):
                out[key] = ns_id(agent, item)
            elif key in ("nextCursor", "raw"):
                out[key] = item
            else:
                out[key] = namespace_payload(agent, item)
        return out
    if isinstance(value, list):
        return [namespace_payload(agent, item) for item in value]
    return value


class TaggedHub:
    """每个后端把自己的事件打上 agent 标签并统一前缀，汇入共享 Hub。"""

    def __init__(self, agent, hub):
        self.agent = agent
        self.hub = hub

    def publish(self, ev):
        ev = dict(ev)
        ev["agent"] = self.agent
        for key in ("threadId", "turnId", "itemId", "requestId", "from", "to"):
            if ev.get(key) is not None:
                ev[key] = ns_id(self.agent, ev[key])
        item = ev.get("item")
        if isinstance(item, dict):
            ev["item"] = namespace_payload(self.agent, item)
        self.hub.publish(ev)


# ---------------------------------------------------------------- 数据归一化

def text_of(item):
    if not isinstance(item, dict):
        return ""
    if item.get("text"):
        return item["text"]
    parts = []
    for c in item.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(c.get("text") or "")
    return "".join(parts)


def images_of(item):
    if not isinstance(item, dict):
        return []
    out = []
    for content in item.get("content") or []:
        if not isinstance(content, dict):
            continue
        if content.get("type") not in ("image", "input_image", "output_image"):
            continue
        value = content.get("image_url") or content.get("url") or content.get("path")
        if isinstance(value, dict):
            value = value.get("url")
        if value:
            out.append(value)
    for value in item.get("images") or []:
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, dict):
            value = value.get("url") or value.get("image_url")
            if value:
                out.append(value)
    return out


def norm_item(item, out_cap=2500):
    if not isinstance(item, dict):
        return {"kind": "other", "text": str(item)[:200], "id": None}
    ty = item.get("type")
    iid = item.get("id")
    if ty == "userMessage":
        return {"kind": "user", "text": text_of(item)[:20000], "id": iid,
                "images": images_of(item)}
    if ty == "agentMessage":
        return {"kind": "assistant", "text": (item.get("text") or "")[:20000], "id": iid,
                "phase": item.get("phase"), "images": images_of(item)}
    if ty == "reasoning":
        sm = item.get("summary")
        txt = "\n".join(sm) if isinstance(sm, list) else (sm or "")
        if not txt:
            txt = text_of(item)
        return {"kind": "reasoning", "text": txt[:8000], "id": iid}
    if ty in ("commandExecution", "command_execution", "command"):
        cmd = item.get("command") or item.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        out = item.get("aggregatedOutput") or item.get("output") or ""
        cut = len(out) > out_cap
        return {"kind": "command", "text": str(cmd)[:2000], "id": iid,
                "output": out[:out_cap],
                "truncated": cut,
                "exitCode": item.get("exitCode")}
    if ty in ("fileChange", "file_change", "patch"):
        return {"kind": "patch", "text": json.dumps(item.get("changes") or item, ensure_ascii=False)[:3000],
                "id": iid}
    if ty == "plan":
        return {"kind": "plan", "text": text_of(item) or json.dumps(item, ensure_ascii=False)[:500], "id": iid}
    if ty == "imageView":
        path = item.get("path") or ""
        return {"kind": "tool", "name": "imageView", "text": "", "id": iid,
                "images": [path] if path else []}
    if ty in ("customToolCall", "custom_tool_call", "toolCall", "tool_call", "mcpToolCall", "webSearch"):
        name = item.get("name") or item.get("tool") or ty
        q = item.get("query") or item.get("input") or item.get("text") or ""
        if isinstance(q, (dict, list)):
            q = json.dumps(q, ensure_ascii=False)
        return {"kind": "tool", "name": str(name), "text": str(q)[:200], "id": iid}
    # 未知类型也当工具调用，别再吐原始 JSON
    name = item.get("name") or (ty if isinstance(ty, str) else "tool")
    q = item.get("query") or item.get("input") or ""
    if isinstance(q, (dict, list)):
        q = json.dumps(q, ensure_ascii=False)
    return {"kind": "tool", "name": str(name), "text": str(q)[:200], "id": iid,
            "images": images_of(item)}


# 桌面端会话在 stdio 模式下始终是 notLoaded，只能从 session jsonl 的
# 生命周期事件推断是否正在运行：最后一条 task_started 之后没有 task_complete /
# turn_aborted。按 (path, mtime) 缓存，文件没变就不重复读。
@lru_cache(maxsize=512)
def _session_task_active(path, mtime):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 131072))
            chunk = f.read()
    except OSError:
        return False

    for line in reversed(chunk.decode("utf-8", "replace").splitlines()):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") != "event_msg":
            continue
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "task_started":
            return True
        if kind in ("task_complete", "turn_aborted"):
            return False

    # 极长的输出可能把 task_started 挤出尾部窗口；文件仍在快速写入时按活跃处理。
    return (time.time() - mtime) < 20


ACTIVE_STATUSES = {"active", "running", "inprogress", "in_progress"}
ACTIVE_FILE_LOOKBACK = 1800.0


class Bridge:
    def __init__(self, codex, mode="auto", hub=None, agent="codex"):
        self.agent = agent
        self.hub = TaggedHub(agent, hub or Hub())
        self.lock = threading.Lock()
        self.server = None
        self.mode = mode
        self.codex = codex
        self.pending_approvals = {}
        self._state_cache = None
        self._state_sig = None
        self.forks = self._load_forks()

        # 会话列表缓存：thread/list 的耗时跟 limit 成正比，必须缓存复用
        self._tcache = None
        self._tcache_at = 0.0
        self._tcache_lock = threading.Lock()
        self._refreshing = False
        self.TTL = 15.0
        self.THREAD_LIMIT = 80
        self._models_cache = None
        self._models_at = 0.0
        self._models_lock = threading.Lock()

        self._boot(mode)
        threading.Thread(target=self._refresh_threads, daemon=True).start()

    # ---- 会话列表缓存 ----
    def _refresh_threads(self):
        try:
            rows = self._threads(limit=self.THREAD_LIMIT)
            with self._tcache_lock:
                self._tcache = rows
                self._tcache_at = time.time()
            return rows
        except Exception:
            with self._tcache_lock:
                return self._tcache or []
        finally:
            with self._tcache_lock:
                self._refreshing = False

    def _threads_cached(self):
        """有缓存就先返回（过期则后台刷新），没有缓存才同步拉"""
        with self._tcache_lock:
            have = self._tcache is not None
            fresh = have and (time.time() - self._tcache_at) < self.TTL
            stale_copy = self._tcache
            need_bg = have and not fresh and not self._refreshing
            if need_bg:
                self._refreshing = True
        if fresh:
            return self._tcache
        if need_bg:
            threading.Thread(target=self._refresh_threads, daemon=True).start()
            return stale_copy
        if have:
            return stale_copy
        return self._refresh_threads()

    def invalidate(self):
        with self._tcache_lock:
            self._tcache_at = 0.0

    # ---- fork 记录：同一个原会话只允许存在一个副本 ----
    def _load_forks(self):
        try:
            return json.loads(FORKS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_forks(self):
        try:
            FORKS_FILE.write_text(json.dumps(self.forks, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        except Exception:
            pass

    def _alive(self, tid):
        try:
            self.server.call("thread/read", {"threadId": tid, "includeTurns": False}, timeout=20)
            return True
        except Exception:
            return False

    def _boot(self, mode):
        if mode in ("proxy", "auto"):
            argv = [self.codex, "app-server", "proxy"]
            srv = AppServer(argv, self._on_event, self._on_request)
            try:
                srv.call("initialize", {
                    "clientInfo": {"name": "bridge", "title": "Codex Bridge", "version": "0.1"},
                    "capabilities": {"experimentalApi": True}}, timeout=8)
                srv.notify("initialized")
                self.server = srv
                self.mode = "proxy"
                print("[bridge] 已挂到运行中的 daemon（proxy 模式）", flush=True)
                return
            except Exception as e:
                srv.close()
                if mode == "proxy":
                    raise SystemExit(f"挂 daemon 失败：{e}\n先执行 codex app-server daemon start")
                print(f"[bridge] proxy 不可用（{e}），改用独立运行时", flush=True)

        argv = [self.codex, "app-server", "--stdio"]
        srv = AppServer(argv, self._on_event, self._on_request)
        srv.call("initialize", {
            "clientInfo": {"name": "bridge", "title": "Codex Bridge", "version": "0.1"},
            "capabilities": {"experimentalApi": True}})
        srv.notify("initialized")
        self.server = srv
        self.mode = "stdio"
        print("[bridge] 已启动独立 app-server（stdio 模式）", flush=True)

    # ---- 事件翻译 ----
    def _on_event(self, msg):
        method = msg.get("method")
        p = msg.get("params") or {}
        if method in ("turn/started", "turn/completed", "thread/status/changed"):
            self.invalidate()
        if method == "__closed__":
            self.hub.publish({"t": "closed"})
            return

        if method in DELTA_TEXT:
            self.hub.publish({"t": DELTA_TEXT[method],
                              "itemId": p.get("itemId") or (p.get("item") or {}).get("id"),
                              "threadId": p.get("threadId"),
                              "text": p.get("delta") or p.get("text") or ""})
        elif method in OUTPUT_DELTA:
            self.hub.publish({"t": OUTPUT_DELTA[method],
                              "itemId": p.get("itemId") or (p.get("item") or {}).get("id"),
                              "threadId": p.get("threadId"),
                              "text": p.get("delta") or p.get("text") or ""})
        elif method == "item/started":
            it = norm_item(p.get("item") or {})
            it["threadId"] = p.get("threadId")
            self.hub.publish({"t": "item_start", "item": it})
        elif method == "item/completed":
            it = norm_item(p.get("item") or {})
            it["threadId"] = p.get("threadId")
            self.hub.publish({"t": "item_done", "item": it})
        elif method == "turn/started":
            self.hub.publish({"t": "turn_start", "threadId": p.get("threadId"),
                              "turnId": p.get("turnId")})
        elif method == "turn/completed":
            self.hub.publish({"t": "turn_end", "threadId": p.get("threadId"),
                              "turnId": p.get("turnId"),
                              "status": (p.get("turn") or {}).get("status") or p.get("status")})
        elif method == "thread/status/changed":
            st = p.get("status") or {}
            self.hub.publish({"t": "status", "threadId": p.get("threadId"),
                              "status": st.get("type") if isinstance(st, dict) else st})
        elif method == "thread/settings/updated":
            settings = p.get("threadSettings") or {}
            self.hub.publish({"t": "model", "threadId": p.get("threadId"),
                              "model": settings.get("model")})
        elif method in ("error", "warning", "configWarning"):
            self.hub.publish({"t": "notice", "level": method,
                              "message": p.get("message") or p.get("summary") or json.dumps(p, ensure_ascii=False)[:300]})
        elif method == "thread/tokenUsage/updated":
            usage = (p.get("tokenUsage") or {}).get("total") or {}
            self.hub.publish({"t": "usage", "threadId": p.get("threadId"),
                              "tokens": usage.get("totalTokens")})

    # ---- 服务端请求（审批）----
    def _on_request(self, msg):
        method = msg.get("method")
        p = msg.get("params") or {}
        rid = msg.get("id")
        self.pending_approvals[rid] = method
        self.hub.publish({
            "t": "approval", "requestId": rid, "kind": method,
            "command": p.get("command") or p.get("cmd") or "",
            "cwd": p.get("cwd") or "",
            "reason": p.get("reason") or "",
            "raw": json.dumps(p, ensure_ascii=False)[:600],
        })

    def approve(self, rid, decision):
        if rid not in self.pending_approvals:
            return False
        self.server.reply(rid, {"decision": decision})
        self.pending_approvals.pop(rid, None)
        self.hub.publish({"t": "approval_resolved", "requestId": rid, "decision": decision})
        return True

    # ---- 业务 ----
    def _state(self):
        """桌面端状态：优先读新版 SQLite，旧版 JSON 作为兼容映射"""
        sqlite_path = self._state_sqlite_path()
        legacy = self._legacy_state()
        sig = self._state_signature(sqlite_path)
        if self._state_cache is not None and self._state_sig == sig:
            return self._state_cache

        state = None
        if sqlite_path is not None:
            state = self._read_sqlite_state(sqlite_path, legacy)
        if state is None:
            state = legacy

        self._state_cache = state
        self._state_sig = sig
        return state

    def _state_sqlite_path(self):
        best = None
        for path in CODEX_HOME.glob("state_*.sqlite"):
            parts = path.stem.split("_")
            if len(parts) != 2 or not parts[1].isdigit():
                continue
            version = int(parts[1])
            if best is None or version > best[0]:
                best = (version, path)
        return best[1] if best else None

    def _legacy_state(self):
        try:
            with open(CODEX_STATE, encoding="utf-8") as f:
                return json.load(f)
        except OSError:
            return {}
        except Exception:
            return {}

    def _state_signature(self, sqlite_path):
        paths = [CODEX_STATE]
        if sqlite_path is not None:
            paths.extend(
                [
                    sqlite_path,
                    Path(str(sqlite_path) + "-wal"),
                    Path(str(sqlite_path) + "-shm"),
                ]
            )
        sig = []
        for path in paths:
            try:
                st = path.stat()
                sig.append((str(path), st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((str(path), None, None))
        return tuple(sig)

    def _read_sqlite_state(self, sqlite_path, legacy):
        try:
            con = sqlite3.connect(
                f"file:{quote(str(sqlite_path))}?mode=ro",
                uri=True,
                timeout=2,
            )
        except sqlite3.Error:
            return None

        try:
            try:
                project_rows = con.execute(
                    "select id, name, position from projects "
                    "order by position asc, id asc"
                ).fetchall()
            except sqlite3.Error:
                return None

            try:
                root_rows = con.execute(
                    "select project_id, path from project_roots "
                    "order by project_id asc, position asc"
                ).fetchall()
            except sqlite3.Error:
                root_rows = []

            try:
                thread_rows = con.execute(
                    "select id, project_id from threads "
                    "where project_id is not null"
                ).fetchall()
            except sqlite3.Error:
                thread_rows = []
        finally:
            con.close()

        projects = {}
        order = []
        for pid, name, _ in project_rows:
            projects[pid] = {"id": pid, "name": name, "rootPaths": []}
            order.append(pid)
        for pid, path in root_rows:
            if pid in projects:
                projects[pid]["rootPaths"].append(path)

        assignments = {}
        for tid, pid in thread_rows:
            if pid in projects:
                assignments[tid] = {"projectId": pid}

        # 旧 JSON 里的线程归属仍是旧项目 ID，需要映射到新版 SQLite 项目 ID。
        id_map = {}
        legacy_map = legacy.get("app-server-project-id-by-legacy-project-id-by-host") or {}
        for host_map in legacy_map.values():
            if not isinstance(host_map, dict):
                continue
            for old_id, new_id in host_map.items():
                id_map[old_id] = new_id
        for tid, assignment in (legacy.get("thread-project-assignments") or {}).items():
            if not isinstance(assignment, dict) or tid in assignments:
                continue
            old_id = assignment.get("projectId")
            new_id = id_map.get(old_id, old_id)
            if new_id in projects:
                assignments[tid] = {"projectId": new_id}

        return {
            "local-projects": projects,
            "project-order": order,
            "thread-project-assignments": assignments,
        }

    def _project_map(self, threads):
        """会话 → 项目 id：先看桌面端的归属表，再按 cwd 落在哪个项目根目录下兜底"""
        st = self._state()
        projects = st.get("local-projects") or {}
        assign = st.get("thread-project-assignments") or {}
        roots = []
        for pid, p in projects.items():
            for r in (p.get("rootPaths") or []):
                roots.append((pid, str(r).rstrip("/")))
        out = {}
        for t in threads:
            tid = t.get("id")
            pid = t.get("projectId")
            if pid not in projects:
                a = assign.get(tid) or {}
                pid = a.get("projectId")
            if pid in projects:
                out[tid] = pid
                continue
            cwd = str(t.get("cwd") or "").rstrip("/")
            best = None
            for pid2, r in roots:
                if cwd == r or cwd.startswith(r + "/"):
                    if best is None or len(r) > len(best[1]):
                        best = (pid2, r)
            if best:
                out[tid] = best[0]
        return out

    def _thread_active(self, row):
        status = row.get("status")
        kind = status.get("type") if isinstance(status, dict) else status
        if isinstance(kind, str) and kind.lower() in ACTIVE_STATUSES:
            return True
        path = row.get("path")
        if not path:
            return False
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return False
        if time.time() - mtime > ACTIVE_FILE_LOOKBACK:
            return False
        return _session_task_active(path, mtime)

    def image_allowed(self, path):
        """只允许读取 Codex 目录、项目根目录或已知会话 cwd 下的图片。"""
        roots = [str(CODEX_HOME)]
        try:
            state = self._state()
            for project in (state.get("local-projects") or {}).values():
                roots.extend(project.get("rootPaths") or [])
        except Exception:
            pass
        try:
            for thread in self._threads_cached():
                cwd = thread.get("cwd")
                if cwd:
                    roots.append(cwd)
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

    def projects(self, rows=None):
        st = self._state()
        lp = st.get("local-projects") or {}
        order = st.get("project-order") or list(lp.keys())
        threads = rows if rows is not None else self._threads_cached()
        pmap = self._project_map(threads)
        out = []
        for pid in order:
            p = lp.get(pid)
            if not p:
                continue
            mine = [t for t in threads if pmap.get(t.get("id")) == pid]
            out.append({
                "id": pid,
                "name": p.get("name") or Path((p.get("rootPaths") or ["?"])[0]).name,
                "roots": p.get("rootPaths") or [],
                "count": len(mine),
                "lastActive": max([t.get("updatedAt") or 0 for t in mine] or [0]),
                "running": sum(1 for t in mine if self._thread_active(t)),
            })
        return out

    def workspaces(self):
        rows = self._threads_cached()
        pmap = self._project_map(rows)
        groups = {}
        for t in rows:
            cwd = t.get("cwd") or "?"
            g = groups.setdefault(cwd, {"cwd": cwd, "count": 0, "lastActive": 0, "running": 0,
                                        "projectId": pmap.get(t.get("id"))})
            g["count"] += 1
            g["lastActive"] = max(g["lastActive"], t.get("updatedAt") or 0)
            if self._thread_active(t):
                g["running"] += 1
        return sorted(groups.values(), key=lambda x: -x["lastActive"])

    def home(self, recent=12, refresh=False):
        """主页：项目 + 最近会话，共用一次 thread/list"""
        rows = self._refresh_threads() if refresh else self._threads_cached()
        return {"projects": self.projects(rows=rows),
                "recent": self.threads(limit=recent, rows=rows)}

    def _threads(self, limit=50, cwd=None):
        params = {"limit": limit, "sortKey": "updated_at"}
        if cwd:
            params["cwd"] = cwd
        r = self.server.call("thread/list", params, timeout=30)
        return r.get("data") or r.get("threads") or []

    def threads(self, cwd=None, limit=80, project_id=None, rows=None):
        try:
            limit = max(1, min(int(limit), 300))
        except (TypeError, ValueError):
            limit = 80
        rows = rows if rows is not None else self._threads_cached()
        pmap = self._project_map(rows)
        out = []
        for t in rows:
            pid = pmap.get(t.get("id"))
            if cwd and not str(t.get("cwd") or "").startswith(cwd):
                continue
            if project_id and pid != project_id:
                continue
            st = t.get("status")
            out.append({
                "id": t.get("id"),
                "cwd": t.get("cwd"),
                "name": t.get("name") or t.get("preview") or "(未命名)",
                "preview": t.get("preview"),
                "updatedAt": t.get("updatedAt"),
                "model": t.get("model"),
                "status": st.get("type") if isinstance(st, dict) else st,
                "active": self._thread_active(t),
                "turns": t.get("turns"),
                "projectId": pid,
                "projectless": pid is None,
            })
        return out[:limit]

    def history(self, tid, limit=3, cursor=None, view="full"):
        """分页读历史：默认取最近 limit 轮；cursor 用于继续往前翻"""
        meta = {"id": tid}
        try:
            r = self.server.call("thread/read", {"threadId": tid, "includeTurns": False}, timeout=40)
            th = r.get("thread") or {}
            meta.update({
                "cwd": th.get("cwd"),
                "name": th.get("name"),
                "model": th.get("model"),
                "path": th.get("path"),
                "status": (th.get("status") or {}).get("type") if isinstance(th.get("status"), dict) else None,
            })
        except Exception as e:
            meta["metaError"] = str(e)

        params = {"threadId": tid, "limit": max(1, min(limit, 20)), "sortDirection": "desc"}
        if view:
            params["itemsView"] = view
        if cursor:
            params["cursor"] = cursor
        r = self.server.call("thread/turns/list", params, timeout=90)
        rows = r.get("data") or []

        mtime = 0.0
        try:
            mtime = os.path.getmtime(meta.get("path") or "")
        except (OSError, TypeError):
            pass
        recent = (time.time() - mtime) < 120 if mtime else False

        turns = []
        ordered = list(reversed(rows))
        for idx, t in enumerate(ordered):
            is_last = (idx == len(ordered) - 1)
            # 跑着的时候 status 会误报 interrupted，completedAt 为空才是真信号
            live = is_last and t.get("completedAt") is None and recent
            turns.append({
                "id": t.get("id"),
                "status": t.get("status"),
                "durationMs": t.get("durationMs"),
                "completedAt": t.get("completedAt"),
                "live": live,
                "items": [norm_item(i) for i in (t.get("items") or [])],
            })
        cur = r.get("nextCursor")
        active = any(x["live"] for x in turns)
        return {**meta, "turns": turns, "nextCursor": cur, "hasMore": bool(cur),
                "active": active, "forkedTo": self.forks.get(tid)}

    def models(self):
        """返回桌面端当前可用的真实模型列表。"""
        with self._models_lock:
            if self._models_cache is not None and (time.time() - self._models_at) < 60:
                return self._models_cache
        r = self.server.call("model/list", {}, timeout=30)
        out = []
        for m in r.get("data") or []:
            if m.get("hidden"):
                continue
            out.append({
                "id": m.get("model") or m.get("id"),
                "model": m.get("model") or m.get("id"),
                "displayName": m.get("displayName") or m.get("id"),
                "description": m.get("description") or "",
                "defaultReasoningEffort": m.get("defaultReasoningEffort"),
                "isDefault": bool(m.get("isDefault")),
            })
        with self._models_lock:
            self._models_cache = out
            self._models_at = time.time()
        return out

    def set_model(self, tid, model):
        """切换会话模型（不发送消息），与桌面端保持一致。"""
        self.server.call("thread/settings/update",
                         {"threadId": tid, "model": model}, timeout=30)
        self.invalidate()
        return {"ok": True, "threadId": tid, "model": model}

    def send(self, tid, text, model=None, allow_fork=True):
        """续跑。若会话被桌面端占用（active writer），自动 fork 一份继续；
        同一个原会话只会有一个副本，再次发送直接进已有副本。"""
        with self.lock:
            forked_from = None
            reused = False
            try:
                self.server.call("thread/resume", {"threadId": tid}, timeout=60)
            except RuntimeError as e:
                msg = str(e)
                if "active writer" not in msg:
                    raise
                if not allow_fork:
                    raise RuntimeError("该会话正被 Codex 桌面端打开着，请先关掉那个会话窗口再试")

                existing = self.forks.get(tid)
                reused_ok = False
                if existing:
                    try:
                        # 副本本身没被占用，resume 就能加载进当前运行时
                        self.server.call("thread/resume", {"threadId": existing}, timeout=60)
                        forked_from, tid, reused, reused_ok = tid, existing, True, True
                        self.hub.publish({"t": "forked", "from": forked_from, "to": tid, "reused": True})
                    except Exception:
                        reused_ok = False

                if not reused_ok:
                    r = self.server.call("thread/fork", {"threadId": tid}, timeout=60)
                    new_tid = (r.get("thread") or {}).get("id") or r.get("threadId")
                    if not new_tid:
                        raise RuntimeError("会话被桌面端占用，且创建副本失败")
                    forked_from, tid = tid, new_tid
                    self.forks[forked_from] = tid
                    self._save_forks()
                    self.hub.publish({"t": "forked", "from": forked_from, "to": tid, "reused": False})

            params = {"threadId": tid, "input": [{"type": "text", "text": text}]}
            if model:
                params["model"] = model
            res = self.server.call("turn/start", params, timeout=60)
            self.invalidate()
            turn = res.get("turn") if isinstance(res, dict) else None
            return {"threadId": tid, "forkedFrom": forked_from, "reused": reused,
                    "turnId": (turn or {}).get("id")}

    def new_thread(self, cwd, text, model=None, project_id=None):
        with self.lock:
            cwd = os.path.expanduser(cwd) if cwd else str(Path.home())
            params = {"cwd": cwd, "approvalPolicy": "on-request"}
            if model:
                params["model"] = model
            if project_id:
                params["projectId"] = project_id
            r = self.server.call("thread/start", params, timeout=60)
            tid = (r.get("thread") or {}).get("id") or r.get("threadId")
            tp = {"threadId": tid, "input": [{"type": "text", "text": text}]}
            if model:
                tp["model"] = model
            self.server.call("turn/start", tp, timeout=60)
            self.invalidate()
            return {"threadId": tid}

    def interrupt(self, tid, turn_id=None):
        if not turn_id:
            try:
                r = self.server.call(
                    "thread/turns/list",
                    {"threadId": tid, "limit": 1, "sortDirection": "desc"},
                    timeout=30,
                )
                rows = r.get("data") or []
                if rows:
                    turn_id = rows[0].get("id")
            except Exception:
                pass
        params = {"threadId": tid}
        if turn_id:
            params["turnId"] = turn_id
        self.server.call("turn/interrupt", params, timeout=30)


# ---------------------------------------------------------------- HTTP

BRIDGE = None
AGENTS = {}
EVENTS = Hub()
AUTH_TOKEN = None
AGENT_VERSIONS = {}


def load_token(explicit=None, token_file=None):
    if explicit:
        return explicit.strip()
    if token_file:
        try:
            return Path(token_file).read_text(encoding="utf-8").strip()
        except OSError as error:
            raise SystemExit(f"无法读取 token 文件 {token_file}: {error}")
    return (os.environ.get("CODEX_REMOTE_TOKEN") or "").strip() or None


def authorized(header, token):
    if not token:
        return True
    if not header:
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.strip(), token)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if "/events" in (args[0] if args else ""):
            return
        sys.stderr.write(f"[http] {fmt % args}\n")

    # ---- 工具 ----
    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _err(self, msg, code=400):
        self._json({"error": str(msg)}, code)

    def _check_auth(self):
        if authorized(self.headers.get("Authorization"), AUTH_TOKEN):
            return True
        self.close_connection = True
        self._json(
            {"error": "unauthorized"},
            401,
            {
                "WWW-Authenticate": 'Bearer realm="codex-remote"',
                "Connection": "close",
            },
        )
        return False

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except Exception:
            return {}

    def _agent_name(self, qs):
        name = (qs.get("agent") or ["codex"])[0]
        if name not in AGENT_NAMES:
            raise ValueError(f"未知智能体: {name}")
        return name

    def _agent(self, qs):
        name = self._agent_name(qs)
        backend = AGENTS.get(name)
        if backend is None:
            raise ValueError(f"{name} 后端未启用")
        return name, backend

    def _agents_payload(self):
        out = []
        for name in AGENT_NAMES:
            backend = AGENTS.get(name)
            out.append({
                "id": name,
                "name": "Claude Code" if name == "claude" else "Codex",
                "available": backend is not None,
                "version": AGENT_VERSIONS.get(name, ""),
            })
        return {"data": out}

    def _file(self, path, ctype):
        p = WEB_DIR / path
        if not p.exists():
            self._err("not found", 404)
            return
        data = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _image(self, raw_path, backend=None):
        if not raw_path:
            return self._err("path 不能为空", 400)
        path = os.path.realpath(os.path.expanduser(raw_path))
        checker = getattr(backend, "image_allowed", None) or (
            BRIDGE.image_allowed if BRIDGE else None
        )
        if checker is None or not checker(path):
            return self._err("不允许访问该路径", 403)

        types = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".heic": "image/heic",
            ".bmp": "image/bmp",
            ".tiff": "image/tiff",
            ".tif": "image/tiff",
        }
        ctype = types.get(os.path.splitext(path)[1].lower())
        if not ctype:
            return self._err("不支持的图片类型", 415)
        try:
            if os.path.getsize(path) > 20 * 1024 * 1024:
                return self._err("图片过大", 413)
            data = Path(path).read_bytes()
        except OSError:
            return self._err("图片不存在", 404)

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=60")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    # ---- 路由 ----
    def do_GET(self):
        if not self._check_auth():
            return
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        try:
            if path in ("/", "/index.html"):
                return self._file("index.html", "text/html; charset=utf-8")
            if path == "/events":
                return self._sse(qs)
            if path == "/api/agents":
                return self._json(self._agents_payload())
            if path == "/api/health":
                codex_backend = AGENTS.get("codex")
                mode = getattr(codex_backend, "mode", "claude" if AGENTS else "none")
                return self._json({
                    "ok": True,
                    "mode": mode,
                    "agents": self._agents_payload()["data"],
                })

            agent, backend = self._agent(qs)

            if path == "/api/home":
                refresh = (qs.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
                return self._json(namespace_payload(agent, backend.home(refresh=refresh)))
            if path == "/api/models":
                return self._json({"data": backend.models()})
            if path == "/api/image":
                return self._image((qs.get("path") or [""])[0], backend)
            if path == "/api/projects":
                return self._json(namespace_payload(agent, backend.projects()))
            if path == "/api/workspaces":
                return self._json(namespace_payload(agent, backend.workspaces()))
            if path == "/api/threads":
                project_id = (qs.get("projectId") or [None])[0]
                if project_id:
                    project_id = strip_ns(project_id)
                data = backend.threads(
                    cwd=(qs.get("cwd") or [None])[0],
                    limit=(qs.get("limit") or [80])[0],
                    project_id=project_id,
                )
                return self._json(namespace_payload(agent, data))
            if path.startswith("/api/threads/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) != 3:
                    return self._err("not found", 404)
                tid = strip_ns(unquote(parts[2]))
                try:
                    limit = int((qs.get("limit") or ["3"])[0])
                except ValueError:
                    limit = 3
                view = (qs.get("view") or ["full"])[0]
                cur_raw = (qs.get("cursor") or [None])[0]
                cur = None
                if cur_raw:
                    try:
                        cur = json.loads(cur_raw)
                    except Exception:
                        cur = cur_raw
                return self._json(namespace_payload(agent, backend.history(tid, limit, cur, view)))
            return self._err("not found", 404)
        except Exception as e:
            return self._err(e, 500)

    def do_POST(self):
        if not self._check_auth():
            return
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        body = self._body()
        try:
            agent, backend = self._agent(qs)

            if path == "/api/threads":
                project_id = body.get("projectId") or body.get("project_id")
                if project_id:
                    project_id = strip_ns(project_id)
                data = backend.new_thread(
                    body.get("cwd"),
                    body.get("text", ""),
                    body.get("model"),
                    project_id,
                )
                return self._json(namespace_payload(agent, data))
            if path.startswith("/api/threads/") and path.endswith("/send"):
                tid = strip_ns(unquote(path.split("/")[3]))
                data = backend.send(tid, body.get("text", ""), body.get("model"))
                return self._json(namespace_payload(agent, data))
            if path.startswith("/api/threads/") and path.endswith("/model"):
                tid = strip_ns(unquote(path.split("/")[3]))
                model = (body.get("model") or "").strip()
                if not model:
                    return self._err("model 不能为空", 400)
                return self._json(backend.set_model(tid, model))
            if path.startswith("/api/threads/") and path.endswith("/interrupt"):
                tid = strip_ns(unquote(path.split("/")[3]))
                backend.interrupt(tid, body.get("turnId"))
                return self._json({"ok": True})
            if path == "/api/approve":
                request_id = strip_ns(body.get("requestId"))
                ok = backend.approve(request_id, body.get("decision", "accept"))
                return self._json({"ok": ok})
            return self._err("not found", 404)
        except Exception as e:
            return self._err(e, 500)

    # ---- SSE ----
    def _sse(self, qs=None):
        qs = qs or {}
        agent_filter = (qs.get("agent") or [None])[0]
        q = EVENTS.subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                    if agent_filter and ev.get("agent") != agent_filter:
                        continue
                    data = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()
                except queue.Empty:
                    data = b": ping\n\n"
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            EVENTS.unsubscribe(q)


def main():
    global AUTH_TOKEN, BRIDGE, EVENTS
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--mode", choices=["auto", "proxy", "stdio"], default="auto")
    ap.add_argument("--codex")
    ap.add_argument("--claude", action="store_true", help="启用 Claude Code 后端")
    ap.add_argument("--no-claude", action="store_true", help="不启用 Claude Code 后端")
    ap.add_argument("--claude-bin", help="Claude Code CLI 路径")
    ap.add_argument("--token")
    ap.add_argument("--token-file")
    a = ap.parse_args()

    AUTH_TOKEN = load_token(a.token, a.token_file)
    EVENTS = Hub()

    try:
        codex = find_codex(a.codex)
    except SystemExit:
        codex = None
    if codex:
        try:
            BRIDGE = Bridge(codex, a.mode, hub=EVENTS, agent="codex")
            AGENTS["codex"] = BRIDGE
            AGENT_VERSIONS["codex"] = "codex"
            print(f"[bridge] codex = {codex}", flush=True)
        except Exception as error:
            print(f"[bridge] Codex 后端启动失败: {error}", flush=True)
            BRIDGE = None
    else:
        print("[bridge] 未找到 codex，跳过 Codex 后端", flush=True)

    claude_bin = a.claude_bin or shutil.which("claude")
    use_claude = not a.no_claude and bool(a.claude or claude_bin)
    if use_claude:
        try:
            from claude_backend import ClaudeBackend

            claude_backend = ClaudeBackend(hub=EVENTS, cli_path=claude_bin)
            AGENTS["claude"] = claude_backend
            AGENT_VERSIONS["claude"] = claude_backend.version
            print(f"[bridge] claude = {claude_bin or 'bundled SDK CLI'}", flush=True)
        except Exception as error:
            print(f"[bridge] Claude Code 后端不可用: {error}", flush=True)
            print("[bridge] 安装: python3 -m pip install claude-agent-sdk", flush=True)

    if not AGENTS:
        raise SystemExit("没有可用的智能体后端")

    httpd = ThreadingHTTPServer((a.host, a.port), Handler)
    httpd.daemon_threads = True
    print(f"\n  打开 http://{a.host}:{a.port}  (手机访问把 host 换成这台机的局域网/Tailscale IP)")
    print(f"  鉴权: {'Bearer token' if AUTH_TOKEN else '未启用'}")
    enabled = ", ".join(
        name + (("/" + AGENT_VERSIONS[name]) if AGENT_VERSIONS.get(name) else "")
        for name in AGENTS
    )
    print(f"  智能体: {enabled}")
    print("  Ctrl-C 退出\n", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[bridge] 退出")
    finally:
        if BRIDGE and BRIDGE.server:
            BRIDGE.server.close()
        claude_backend = AGENTS.get("claude")
        if claude_backend is not None:
            try:
                claude_backend.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
