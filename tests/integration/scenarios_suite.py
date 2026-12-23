#!/usr/bin/env python3
"""Standardized 8-scenario fixtures and candidate legacy-interface checks."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket as sock_mod
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.dont_write_bytecode = True

MOCK_SERVER_SCRIPT = Path(__file__).resolve().parent / "mock_app_server.py"
PORT_IDX = int("1")

SITECUSTOMIZE_CODE = r'''import os
import subprocess
import sys
import urllib.request

_ORIG_POPEN_INIT = subprocess.Popen.__init__
_ORIG_OPENER_OPEN = urllib.request.OpenerDirector.open

def _patched_popen_init(self, args, *rest, **kw):
    if isinstance(args, (list, tuple)) and len(args) > 0:
        exe = str(args[0])
        if exe.endswith("/MacOS/codex") or os.path.basename(exe) == "codex":
            tail = list(args[slice(1, len(args))])
            if "exec" in tail:
                raise RuntimeError("FORBIDDEN: codex exec is prohibited")
            args = [sys.executable, os.environ["MOCK_APP_SERVER_BIN"], *tail]
    return _ORIG_POPEN_INIT(self, args, *rest, **kw)

def _patched_opener_open(self, fullurl, data=None, timeout=None):
    url = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
    b_port = os.environ.get("MOCK_BRIDGE_PORT", "")
    r_port = os.environ.get("MOCK_ROUTER_PORT", "")
    if url.startswith("http://127.0.0.1:8000/"):
        if os.environ.get("MOCK_HUB_OFFLINE") == "1":
            raise OSError("simulated gateway offline")
        new_url = url.replace("http://127.0.0.1:8000/", f"http://127.0.0.1:{b_port}/", 1)
        fullurl = new_url if isinstance(fullurl, str) else urllib.request.Request(new_url)
    elif url.startswith("http://127.0.0.1:18001/"):
        if os.environ.get("MOCK_HUB_OFFLINE") == "1":
            raise OSError("simulated router offline")
        new_url = url.replace("http://127.0.0.1:18001/", f"http://127.0.0.1:{r_port}/", 1)
        fullurl = new_url if isinstance(fullurl, str) else urllib.request.Request(new_url)
    elif url.startswith(("http://", "https://")) and not url.startswith("http://127.0.0.1:"):
        raise OSError(f"External network blocked in isolated test: {url}")
    if timeout is None:
        return _ORIG_OPENER_OPEN(self, fullurl, data)
    return _ORIG_OPENER_OPEN(self, fullurl, data, timeout)

subprocess.Popen.__init__ = _patched_popen_init
urllib.request.OpenerDirector.open = _patched_opener_open
'''


class EphemeralHubServers:
    """Local 127.0.0.1:0 ephemeral HTTP servers simulating 8000 & 18001."""

    def __init__(self):
        self.state = {
            "browser_connected": True,
            "parallel_capacity": 4,
            "active_slots_busy": 1,
            "queued_requests": 0,
            "http_calls": 0,
        }
        parent = self

        class BridgeHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parent.state["http_calls"] += 1
                if self.path == "/api/status":
                    payload = {"hub": {
                        "parallel_capacity": parent.state["parallel_capacity"],
                        "active_slots_busy": parent.state["active_slots_busy"],
                        "queued_requests": parent.state["queued_requests"],
                        "browser_connected": parent.state["browser_connected"],
                    }}
                elif self.path == "/v1/models":
                    payload = {"data": [
                        {"id": "gemini-4-carbon"},
                        {"id": "gemini-4-argon"},
                        {"id": "gemini-2.5-flash"},
                        {"id": "gpt-5.4"},
                    ]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class RouterHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parent.state["http_calls"] += 1
                if self.path == "/v1/models":
                    payload = {"models": [
                        {"slug": "gemini-4-carbon"},
                        {"slug": "gemini-4-argon"},
                        {"slug": "gemini-2.5-flash"},
                    ]}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        self.bridge = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.router = ThreadingHTTPServer(("127.0.0.1", 0), RouterHandler)

    def __enter__(self):
        self._t1 = threading.Thread(target=self.bridge.serve_forever, daemon=True)
        self._t2 = threading.Thread(target=self.router.serve_forever, daemon=True)
        self._t1.start()
        self._t2.start()
        return self

    def __exit__(self, *exc):
        self.bridge.shutdown()
        self.router.shutdown()
        self.bridge.server_close()
        self.router.server_close()


class ScenarioEnv:
    """Isolated /tmp fixture environment (<74 char CODEX_HOME for AF_UNIX)."""

    def __init__(self, skill_dir: Path, hub: EphemeralHubServers):
        self.skill_dir = skill_dir
        self.scripts_dir = skill_dir / "scripts"
        self.hub = hub
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="tbc_")
        self.root = Path(self.tmp.name)
        self.codex_home = self.root / "ch"
        self.codex_home.mkdir()
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.pyshim = self.root / "shim"
        self.pyshim.mkdir()
        (self.pyshim / "sitecustomize.py").write_text(SITECUSTOMIZE_CODE, encoding="utf-8")
        self.state_file = self.root / "rpc_state.json"
        self.metrics_log = self.root / "metrics.jsonl"
        self.metrics_log.write_text("", encoding="utf-8")
        self.leader_id = "01a284ce-eead-7363-8e6f-88e5dad0474b"
        self.live_skill_md = str(Path.home() / ".codex" / "skills" / "team" / "SKILL.md")
        self.state_file.write_text(json.dumps({"threads": {
            self.leader_id: {
                "id": self.leader_id,
                "cwd": str(self.ws),
                "model": "gpt-5.4",
                "name": "👑 总控 · 团队研发",
                "status": {"type": "idle"},
                "turns": [],
            }
        }}), encoding="utf-8")

    def env(self, extra: dict | None = None) -> dict:
        existing_pp = os.environ.get("PYTHONPATH", "")
        pp = f"{self.pyshim}:{existing_pp}" if existing_pp else str(self.pyshim)
        base = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": pp,
            "CODEX_HOME": str(self.codex_home),
            "CODEX_THREAD_ID": self.leader_id,
            "MOCK_APP_SERVER_BIN": str(MOCK_SERVER_SCRIPT),
            "MOCK_SERVER_STATE": str(self.state_file),
            "MOCK_METRICS_LOG": str(self.metrics_log),
            "MOCK_ENABLED_SKILL_PATH": str(self.skill_dir / "SKILL.md"),
            "MOCK_BRIDGE_PORT": str(self.hub.bridge.server_address[PORT_IDX]),
            "MOCK_ROUTER_PORT": str(self.hub.router.server_address[PORT_IDX]),
        }
        if extra:
            base.update(extra)
        return base

    def run_team(self, *args: str, extra_env: dict | None = None, check: bool = True):
        return subprocess.run(
            [sys.executable, str(self.scripts_dir / "team.py"), *args],
            cwd=str(self.ws), env=self.env(extra_env),
            capture_output=True, text=True, check=check,
        )

    def run_team_in_cwd(self, custom_cwd: Path, *args: str, check: bool = True):
        return subprocess.run(
            [sys.executable, str(self.scripts_dir / "team.py"), *args],
            cwd=str(custom_cwd), env=self.env(),
            capture_output=True, text=True, check=check,
        )

    def run_managed(self, *args: str, stdin_text: str | None = None,
                    extra_env: dict | None = None, check: bool = True):
        return subprocess.run(
            [sys.executable, str(self.scripts_dir / "managed.py"), *args],
            input=stdin_text, cwd=str(self.ws), env=self.env(extra_env),
            capture_output=True, text=True, check=check,
        )

    def popen_managed(self, *args: str, stdin_text: str):
        proc = subprocess.Popen(
            [sys.executable, str(self.scripts_dir / "managed.py"), *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(self.ws), env=self.env(), text=True,
        )
        proc.stdin.write(stdin_text)
        proc.stdin.close()
        return proc

    def metrics_counts(self) -> dict:
        spawns = 0
        rpcs = 0
        for line in self.metrics_log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("event") == "app_server_spawn":
                spawns += 1
            elif ev.get("event") == "rpc":
                rpcs += 1
        return {"app_server_spawns": spawns, "rpc_calls": rpcs}

    def close(self):
        self.tmp.cleanup()


def seed_desktop_member(ctx: ScenarioEnv, model: str, role: str) -> str:
    tid = str(uuid.uuid4())
    icon = "🔵" if model == "gemini-4-carbon" else "🟢"
    label = "Carbon" if model == "gemini-4-carbon" else "Argon"
    db = json.loads(ctx.state_file.read_text(encoding="utf-8"))
    db["threads"][tid] = {
        "id": tid,
        "cwd": str(ctx.ws),
        "model": model,
        "name": f"{icon} Team · {role} ({label})",
        "preview": f"[Team {ctx.leader_id[-6:]}] {role}",
    }
    ctx.state_file.write_text(json.dumps(db), encoding="utf-8")
    ctx.run_team("register", tid, model, "--mode", "desktop")
    return tid


def run_candidate_legacy_compat(candidate_dir: Path) -> dict:
    """Verify frozen candidate team/ stays 100% compatible with legacy CLI & directory records."""
    t0 = time.monotonic()
    checks = {}
    with EphemeralHubServers() as hub:
        ctx = ScenarioEnv(candidate_dir, hub)
        try:
            # 1) Legacy title + doctor
            lt = ctx.run_team("title", "团队研发").stdout.strip()
            mt = ctx.run_team("title", "兼容验证", "gemini-4-argon").stdout.strip()
            doc = json.loads(ctx.run_team("doctor").stdout)
            db = json.loads(ctx.state_file.read_text(encoding="utf-8"))
            db["threads"][ctx.leader_id]["model"] = "o3-pro"
            db["threads"][ctx.leader_id]["name"] = "👑 总控 · 旧版标题 (Old)"
            ctx.state_file.write_text(json.dumps(db, ensure_ascii=False), encoding="utf-8")
            lt_alt = ctx.run_team("title", "团队研发").stdout.strip()
            doc_alt = json.loads(ctx.run_team("doctor").stdout)
            checks["doctor_and_titles"] = (
                lt == "👑 总控 · 团队研发"
                and lt_alt == "👑 总控 · 团队研发"
                and mt == "🟢 Team · 兼容验证 (Argon)"
                and doc["model"] == "gpt-5.4"
                and doc_alt["model"] == "o3-pro"
                and doc["free"] == 3 and doc["skill"] is True
            )
            # 2) Legacy pre-existing record in $CODEX_HOME/team/members/<leader>/*.json
            legacy_tid = str(uuid.uuid4())
            legacy_dir = ctx.codex_home / "team" / "members" / ctx.leader_id
            legacy_dir.mkdir(parents=True, exist_ok=True)
            (legacy_dir / f"{legacy_tid}.json").write_text(json.dumps({
                "threadId": legacy_tid,
                "model": "gemini-4-carbon",
                "title": "🔵 Team · 旧版记录 (Carbon)",
                "mode": "desktop",
            }, ensure_ascii=False), encoding="utf-8")
            listed_legacy = json.loads(ctx.run_team("list").stdout)
            checks["legacy_member_record_fallback"] = any(
                m["threadId"] == legacy_tid for m in listed_legacy
            )
            # 3) Legacy desktop register + managed start/register/list
            desk_tid = seed_desktop_member(ctx, "gemini-4-argon", "桌面兼容")
            mgd = ctx.run_managed(
                "start", "受控兼容", "gemini-4-carbon", "--write", "--timeout", "15",
                stdin_text="SCENARIO:S01_FIX_CALC\n",
            )
            mgd_tid = json.loads(mgd.stdout.strip().splitlines()[-1])["threadId"]
            ctx.run_team("register", mgd_tid, "gemini-4-carbon", "--mode", "managed")
            all_ids = {m["threadId"] for m in json.loads(ctx.run_team("list").stdout)}
            checks["desktop_and_managed_register_list"] = {legacy_tid, desk_tid, mgd_tid}.issubset(all_ids)
        finally:
            ctx.close()
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "wall_time_ms": round((time.monotonic() - t0) * 1000, 2),
    }
