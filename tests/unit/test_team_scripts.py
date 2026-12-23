#!/usr/bin/env python3
"""Isolated zero-model unit and CLI integration tests for team/scripts."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "skills" / "team" / "scripts"
TEAM_PY = SCRIPTS_DIR / "team.py"
BASELINE_DIR = REPO_ROOT / "baseline" / "team" / "scripts"

MOCK_CODEX_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

state = json.loads(Path(os.environ["MOCK_RPC_STATE"]).read_text(encoding="utf-8"))
assert sys.argv[1:4] == ["app-server", "--listen", "stdio://"], sys.argv

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"id": mid, "result": {"serverInfo": {"name": "mock", "version": "1.0"}}}), flush=True)
    elif method == "initialized":
        continue
    elif method == "skills/list":
        print(json.dumps({"id": mid, "result": {"data": [{"skills": [
            {"name": "team", "enabled": True, "path": state.get("skillPath", "")}
        ]}]}}), flush=True)
    elif method == "thread/read":
        tid = params["threadId"]
        if tid in state["threads"]:
            print(json.dumps({"id": mid, "result": {"thread": state["threads"][tid]}}), flush=True)
        else:
            print(json.dumps({"id": mid, "error": {"code": -32000, "message": "not found"}}), flush=True)
'''


class _MockGatewayHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/status":
            payload = {"hub": {
                "parallel_capacity": 4,
                "active_slots_busy": 1,
                "queued_requests": 1,
                "browser_connected": True,
            }}
        elif self.path == "/v1/models":
            payload = {
                "models": [{"slug": "gemini-4-carbon"}, {"slug": "gemini-4-argon"}, {"slug": "gemini-2.5-flash"}],
                "data": [{"id": "gemini-4-carbon"}, {"id": "gemini-4-argon"}, {"id": "gemini-2.5-flash"}],
            }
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

    def log_message(self, *_args):
        return


class TeamScriptsUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="team_ut_")
        self.root = Path(self.tmp.name).resolve()
        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir()
        self.project_a = self.root / "proj_a"
        self.project_b = self.root / "proj_b"
        self.project_a.mkdir()
        self.project_b.mkdir()

        self.leader_a = "01a284ce-eead-7363-8e6f-88e5dad0474b"
        self.leader_b = "01a284ce-eead-7363-8e6f-111111111111"
        self.carbon_id = str(uuid.uuid4())
        self.argon_id = str(uuid.uuid4())
        self.carbon_b_id = str(uuid.uuid4())

        self.rpc_state_path = self.root / "rpc_state.json"
        self.mock_bin = self.root / "mock_codex.py"
        self.mock_bin.write_text(MOCK_CODEX_SCRIPT, encoding="utf-8")
        self.mock_bin.chmod(self.mock_bin.stat().st_mode | stat.S_IXUSR)

        self._write_rpc_state(self.project_a)

    def _write_rpc_state(self, cwd_a):
        tag_a = self.leader_a[-6:]
        tag_b = self.leader_b[-6:]
        data = {
            "skillPath": str((REPO_ROOT / "skills" / "team" / "SKILL.md").resolve()),
            "threads": {
                self.leader_a: {
                    "id": self.leader_a,
                    "cwd": str(cwd_a),
                    "model": "gpt-5.4",
                    "name": "👑 总控 · 团队研发",
                },
                self.leader_b: {
                    "id": self.leader_b,
                    "cwd": str(self.project_b),
                    "model": "o3-pro",
                    "name": "👑 总控 · 另一项目",
                },
                self.carbon_id: {
                    "id": self.carbon_id,
                    "cwd": str(cwd_a),
                    "model": "gemini-4-carbon",
                    "name": "🔵 Team · 接口开发 (Carbon)",
                    "preview": f"[Team {tag_a}] 负责接口实现",
                },
                self.argon_id: {
                    "id": self.argon_id,
                    "cwd": str(cwd_a),
                    "model": "gemini-4-argon",
                    "name": "🟢 Team · 测试验收 (Argon)",
                    "preview": f"[Team {tag_a}] 负责测试验证",
                },
                self.carbon_b_id: {
                    "id": self.carbon_b_id,
                    "cwd": str(self.project_b),
                    "model": "gemini-4-carbon",
                    "name": "🔵 Team · 独立模块 (Carbon)",
                    "preview": f"[Team {tag_b}] 独立项目任务",
                },
            },
        }
        self.rpc_state_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, cwd=None, leader=None, extra_env=None, expect_ok=True):
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "CODEX_HOME": str(self.codex_home),
            "CODEX_THREAD_ID": leader if leader is not None else self.leader_a,
            "TEAM_CODEX_BIN": str(self.mock_bin),
            "MOCK_RPC_STATE": str(self.rpc_state_path),
        }
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, str(TEAM_PY), *args],
            cwd=str(cwd or self.project_a),
            env=env,
            capture_output=True,
            text=True,
        )
        if expect_ok and proc.returncode != 0:
            self.fail(f"CLI failed ({args}): rc={proc.returncode}, stderr={proc.stderr}, stdout={proc.stdout}")
        if not expect_ok and proc.returncode == 0:
            self.fail(f"CLI unexpectedly succeeded ({args}): stdout={proc.stdout}")
        return proc

    def run_json(self, *args, **kwargs):
        proc = self.run_cli(*args, **kwargs)
        return json.loads(proc.stdout)

    def test_01_unchanged_managed(self):
        if BASELINE_DIR.exists():
            for fname in ("managed.py",):
                cur_hash = hashlib.sha256((SCRIPTS_DIR / fname).read_bytes()).hexdigest()
                base_hash = hashlib.sha256((BASELINE_DIR / fname).read_bytes()).hexdigest()
                self.assertEqual(cur_hash, base_hash, f"{fname} must remain untouched")

    def test_model_escalation_keeps_acceptance(self):
        state = json.loads(self.rpc_state_path.read_text())
        light, normal = str(uuid.uuid4()), str(uuid.uuid4())
        for tid, model, label in [(light,"gemini-4-helium","🟡 Team · 接口开发 (Helium)"),
                                  (normal,"gemini-4-neon","🟣 Team · 接口开发 (Neon)")]:
            state["threads"][tid] = dict(state["threads"][self.carbon_id], id=tid, model=model, name=label)
        self.rpc_state_path.write_text(json.dumps(state))
        for tid, model in [(light,"gemini-4-helium"), (normal,"gemini-4-neon"), (self.carbon_id,"gemini-4-carbon")]:
            self.run_json("register",tid,model)
        self.run_json("claim","check","--member",light,"--accept","核对两份结果")
        for tid, model in [(normal,"gemini-4-neon"), (self.carbon_id,"gemini-4-carbon")]:
            self.run_cli("handoff","check","--to",tid,expect_ok=False)
            task = self.run_json("handoff","check","--to",tid,"--confirm-stopped","已停写")
            self.assertEqual(task["model"],model)
            self.assertEqual(task["accept"],"核对两份结果")

    def test_02_small_task_zero_ledger_overhead_and_doctor(self):
        server = HTTPServer(("127.0.0.1", 0), _MockGatewayHandler)
        _, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            doc = self.run_json(
                "doctor",
                extra_env={"TEAM_BRIDGE_PORT": str(port), "TEAM_ROUTER_PORT": str(port)},
            )
            self.assertEqual(doc["tag"], "d0474b")
            self.assertEqual(doc["model"], "gpt-5.4")
            self.assertEqual(doc["free"], 2)
            self.assertEqual(doc["models"], ["gemini-4-argon", "gemini-4-carbon"])
            self.assertEqual(doc["routes"], {k:["gemini-4-carbon"] for k in ("light","default","hard")})
            self.assertTrue(doc["skill"])
        finally:
            server.shutdown()
            server.server_close()

        title_leader = self.run_cli("title", "团队研发").stdout.strip()
        self.assertEqual(title_leader, "👑 总控 · 团队研发")
        title_member = self.run_cli("title", "接口开发", "gemini-4-carbon").stdout.strip()
        self.assertEqual(title_member, "🔵 Team · 接口开发 (Carbon)")

        reg = self.run_json("register", self.carbon_id, "gemini-4-carbon")
        self.assertEqual(reg["threadId"], self.carbon_id)
        listed = self.run_json("list")
        self.assertEqual(len(listed), 1)

        snap = self.run_json("next")
        self.assertEqual(snap["stats"]["total"], 0)
        self.assertEqual(len(snap["idleMembers"]), 1)
        # Verify tasks.json was not even created for pure small-task usage
        self.assertEqual(list(self.codex_home.rglob("tasks.json")), [])

    def test_03_preclaim_bind_dependency_draft_and_evidence_gate(self):
        self.run_json("register", self.carbon_id, "gemini-4-carbon")
        self.run_json("register", self.argon_id, "gemini-4-argon")

        # Model constraint check
        bad_model = self.run_cli("claim", "api", "--model", "gemini-2.5-flash", expect_ok=False)
        self.assertNotEqual(bad_model.returncode, 0)

        # 1) Pre-claim before thread binding
        reserved = self.run_json(
            "claim", "api", "--model", "gemini-4-carbon",
            "--goal", "实现核心模块", "--accept", "单测全过", "--write", "src/api.py",
        )
        self.assertEqual(reserved["status"], "reserved")
        self.assertIsNone(reserved["member"])

        # Duplicate pre-claim blocked
        dup = self.run_cli("claim", "api", "--model", "gemini-4-carbon", expect_ok=False)
        self.assertIn("请勿重复认领", dup.stderr)

        # Downstream without --allow-draft blocked while api unverified
        blocked_dep = self.run_cli(
            "claim", "tests", "--member", self.argon_id, "--after", "api",
            "--write", "tests/test_api.py", expect_ok=False,
        )
        self.assertIn("前置依赖尚未验收通过", blocked_dep.stderr)

        # Downstream WITH --allow-draft allowed on disjoint write scope
        draft = self.run_json(
            "claim", "tests", "--member", self.argon_id, "--after", "api",
            "--allow-draft", "--write", "tests/test_api.py",
        )
        self.assertTrue(draft["draft"])

        # Bind wrong-model member to reserved carbon task fails
        wrong_bind = self.run_cli("claim", "api", "--member", self.argon_id, expect_ok=False)
        self.assertIn("模型不匹配", wrong_bind.stderr)

        # Bind matching registered carbon member succeeds
        bound = self.run_json("claim", "api", "--member", self.carbon_id)
        self.assertEqual(bound["status"], "claimed")
        self.assertEqual(bound["member"], self.carbon_id)

        # Draft task runs early turn while api still running
        self.run_json("sync", "api", "--state", "running", "--turn", "turn_api_1", "--cursor", "cur_c1")
        self.run_json("sync", "tests", "--state", "idle", "--turn", "turn_test_draft", "--cursor", "cur_a1")

        # next shows ONLY carbon in waitTargets (argon already idle waiting on upstream -> zero wasted polling)
        snap1 = self.run_json("next")
        self.assertEqual(snap1["waitTargets"], [
            {"threadId": self.carbon_id, "hostId": "local", "afterCursor": "cur_c1"}
        ])
        self.assertEqual(snap1["waitingOnDeps"][0]["taskId"], "tests")

        # Draft task cannot pass review before upstream api is verified
        (self.project_a / "tests").mkdir()
        (self.project_a / "tests" / "test_api.py").write_text("assert True\n", encoding="utf-8")
        premature = self.run_cli(
            "review", "tests", "--pass", "--evidence", "tests/test_api.py", expect_ok=False
        )
        self.assertIn("前置依赖", premature.stderr)

        # api finishes turn; review fails if evidence file doesn't exist
        self.run_json("sync", "api", "--state", "idle", "--turn", "turn_api_1")
        missing_ev = self.run_cli(
            "review", "api", "--pass", "--evidence", "src/missing.py", expect_ok=False
        )
        self.assertIn("证据路径不存在", missing_ev.stderr)

        # Create real evidence file and pass api
        (self.project_a / "src").mkdir()
        (self.project_a / "src" / "api.py").write_text("def ok(): return 1\n", encoding="utf-8")
        passed_api = self.run_json(
            "review", "api", "--pass", "--turn", "turn_api_1", "--evidence", "src/api.py"
        )
        self.assertEqual(passed_api["status"], "verified")
        self.assertIn("tests", passed_api["unlockedTasks"])

        # Draft turn still cannot pass without a post-upstream verification turn!
        stale_draft_pass = self.run_cli(
            "review", "tests", "--pass", "--evidence", "tests/test_api.py", expect_ok=False
        )
        self.assertIn("早于前置依赖", stale_draft_pass.stderr)

        # Replaying the exact same draft turnId after upstream verified must NOT advance syncedSeq!
        self.run_json("sync", "tests", "--state", "idle", "--turn", "turn_test_draft")
        replay_draft_pass = self.run_cli(
            "review", "tests", "--pass", "--evidence", "tests/test_api.py", expect_ok=False
        )
        self.assertIn("早于前置依赖", replay_draft_pass.stderr)

        snap2 = self.run_json("next")
        self.assertEqual(snap2["readyToDispatch"][0]["taskId"], "tests")
        self.assertEqual(snap2["readyToDispatch"][0]["action"], "verify_after_deps")

        # Sync real post-dependency turn and pass review
        self.run_json("sync", "tests", "--state", "idle", "--turn", "turn_test_real")
        passed_tests = self.run_json(
            "review", "tests", "--pass", "--evidence", "tests/test_api.py"
        )
        self.assertEqual(passed_tests["status"], "verified")
        self.assertFalse(passed_tests["draft"])

        # Replaying a completed turn onto a new task of the same member is strictly rejected
        self.run_json("claim", "tests2", "--member", self.argon_id, "--write", "tests/test_v2.py")
        cross_replay = self.run_cli(
            "sync", "tests2", "--state", "idle", "--turn", "turn_test_real", expect_ok=False
        )
        self.assertIn("历史旧轮次", cross_replay.stderr)

    def test_04_rework_amend_invalidation_unknown_and_safe_handoff(self):
        self.run_json("register", self.carbon_id, "gemini-4-carbon")
        self.run_json("register", self.argon_id, "gemini-4-argon")
        (self.project_a / "mod.py").write_text("v = 1\n", encoding="utf-8")
        (self.project_a / "doc.md").write_text("doc\n", encoding="utf-8")

        self.run_json("claim", "core", "--member", self.carbon_id, "--goal", "v1", "--write", "mod.py")
        self.run_json("sync", "core", "--state", "idle", "--turn", "t1")

        # Intentional failure -> rework keeps member & write lock, invalidates t1
        rw = self.run_json("review", "core", "--rework", "--reason", "边界条件失败")
        self.assertEqual(rw["status"], "rework")
        self.assertEqual(rw["reworkCount"], 1)
        self.assertEqual(rw["member"], self.carbon_id)
        self.assertIn("边界条件失败", rw["deltaPrompt"])

        # Re-using invalidated turn t1 is rejected
        reuse_old = self.run_cli("sync", "core", "--state", "idle", "--turn", "t1", expect_ok=False)
        self.assertIn("旧版本或已退回", reuse_old.stderr)

        # Write lock still held during rework
        conflict = self.run_cli(
            "claim", "other", "--member", self.argon_id, "--write", "mod.py", expect_ok=False
        )
        self.assertIn("写范围冲突", conflict.stderr)

        # Complete rework on t2 and pass; create downstream verified doc task
        self.run_json("sync", "core", "--state", "idle", "--turn", "t2")
        self.run_json("review", "core", "--pass", "--evidence", "mod.py")
        self.run_json("claim", "docs", "--member", self.argon_id, "--after", "core", "--write", "doc.md")
        self.run_json("sync", "docs", "--state", "idle", "--turn", "td1")
        self.run_json("review", "docs", "--pass", "--evidence", "doc.md")

        # Mid-task requirement change via amend -> rev=2 and downstream docs becomes stale!
        amended = self.run_json("amend", "core", "--goal", "v2 新增校验")
        self.assertEqual(amended["rev"], 2)
        self.assertEqual(amended["status"], "stale")
        self.assertEqual(amended["invalidatedDownstream"], ["docs"])

        # Shrinking write scope on a bound task during amend is conservatively rejected!
        shrink = self.run_cli("amend", "core", "--write", "other.py", expect_ok=False)
        self.assertIn("不可直接释放原写范围", shrink.stderr)

        # Expanding write scope (keeping mod.py + adding extra.py) is allowed
        expanded = self.run_json("amend", "core", "--write", "mod.py", "extra.py")
        self.assertEqual(expanded["rev"], 3)
        self.assertEqual(expanded["write"], ["extra.py", "mod.py"])

        # Unknown state safety: never auto-assert not_sent; block exit/review/handoff without --confirm-checked
        unk = self.run_json("sync", "core", "--state", "unknown", "--reason", "dispatch timeout")
        self.assertEqual(unk["status"], "unknown")
        # amend while unknown is conservatively rejected
        amend_unk = self.run_cli("amend", "core", "--goal", "v3", expect_ok=False)
        self.assertIn("在途/未知态", amend_unk.stderr)
        no_confirm = self.run_cli("sync", "core", "--state", "claimed", expect_ok=False)
        self.assertIn("--confirm-checked", no_confirm.stderr)
        no_handoff_unk = self.run_cli(
            "handoff", "core", "--to", self.argon_id, "--confirm-stopped", "x", expect_ok=False
        )
        self.assertIn("unknown", no_handoff_unk.stderr)

        # Manual read-only check confirms member is running turn t3
        recovered = self.run_json(
            "sync", "core", "--state", "running", "--turn", "t3",
            "--confirm-checked", "read_thread 核实轮次 t3 正在运行",
        )
        self.assertEqual(recovered["status"], "running")

        # amend and rework while running are both conservatively rejected!
        amend_running = self.run_cli("amend", "core", "--goal", "v4", expect_ok=False)
        self.assertIn("在途/未知态", amend_running.stderr)
        rework_running = self.run_cli("review", "core", "--rework", "--reason", "x", expect_ok=False)
        self.assertIn("running", rework_running.stderr)

        # Handoff while running is rejected
        running_handoff = self.run_cli(
            "handoff", "core", "--to", self.argon_id, "--confirm-stopped", "还在跑", expect_ok=False
        )
        self.assertIn("running", running_handoff.stderr)

        # Stop/block original member first, and clean up docs on argon? Wait: argon has stale 'docs' (not in-flight),
        # let's verify safe handoff once core is blocked!
        self.run_json("sync", "core", "--state", "blocked", "--reason", "Carbon 席位维护已停写")

        # Handoff declaring files outside task write scope is rejected
        bad_files_handoff = self.run_cli(
            "handoff", "core", "--to", self.argon_id,
            "--confirm-stopped", "已停写", "--files", "doc.md", expect_ok=False,
        )
        self.assertIn("超出该任务声明的写范围", bad_files_handoff.stderr)

        handed = self.run_json(
            "handoff", "core", "--to", self.argon_id,
            "--confirm-stopped", "read_thread 与 git status 核实已停写",
            "--files", "mod.py", "--note", "已完成主体",
        )
        self.assertEqual(handed["member"], self.argon_id)
        self.assertEqual(handed["model"], "gemini-4-argon")
        self.assertEqual(handed["status"], "claimed")
        self.assertIsNone(handed["turnId"])

        # Replaying old turn t3 from previous member after handoff is rejected
        handoff_replay = self.run_cli("sync", "core", "--state", "idle", "--turn", "t3", expect_ok=False)
        self.assertIn("旧版本或已退回", handoff_replay.stderr)

    def test_05_project_and_leader_isolation_and_parallel_write_lock_race(self):
        # Register carbon_id in project_a under leader_a, carbon_b_id in project_b under leader_b
        self.run_json("register", self.carbon_id, "gemini-4-carbon", cwd=self.project_a, leader=self.leader_a)
        self.run_json("register", self.carbon_b_id, "gemini-4-carbon", cwd=self.project_b, leader=self.leader_b)

        # Same task ID and overlapping relative path in two different projects/leaders do NOT collide
        self.run_json("claim", "shared", "--member", self.carbon_id, "--write", "src", cwd=self.project_a, leader=self.leader_a)
        self.run_json("claim", "shared", "--member", self.carbon_b_id, "--write", "src", cwd=self.project_b, leader=self.leader_b)

        # Different leader in project_a sees empty member list and empty tasks
        other_list = self.run_json("list", cwd=self.project_a, leader=self.leader_b)
        self.assertEqual(other_list, [])
        other_next = self.run_json("next", cwd=self.project_a, leader=self.leader_b)
        self.assertEqual(other_next["stats"]["total"], 0)

        # Same leader_a in project_b is also strictly isolated from project_a
        same_leader_other_proj = self.run_json("next", cwd=self.project_b, leader=self.leader_a)
        self.assertEqual(same_leader_other_proj["stats"]["total"], 0)
        self.assertEqual(self.run_json("list", cwd=self.project_b, leader=self.leader_a), [])

        # Path escape outside project root rejected
        escape = self.run_cli(
            "claim", "badpath", "--model", "gemini-4-carbon", "--write", "../proj_b/x.py",
            cwd=self.project_a, leader=self.leader_a, expect_ok=False,
        )
        self.assertIn("超出当前项目根目录", escape.stderr)

        # macOS case-insensitive filesystem overlap check (SRC/foo.py overlaps src)
        case_conflict = self.run_cli(
            "claim", "case_dup", "--model", "gemini-4-argon", "--write", "SRC/foo.py",
            cwd=self.project_a, leader=self.leader_a, expect_ok=False,
        )
        self.assertIn("写范围冲突", case_conflict.stderr)

        # Parallel concurrent register race on the same member ID: all succeed cleanly with zero JSON corruption
        env_a = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "CODEX_HOME": str(self.codex_home),
            "CODEX_THREAD_ID": self.leader_a,
            "TEAM_CODEX_BIN": str(self.mock_bin),
            "MOCK_RPC_STATE": str(self.rpc_state_path),
        }
        with ThreadPoolExecutor(max_workers=6) as pool:
            reg_res = list(pool.map(
                lambda _: subprocess.run(
                    [sys.executable, str(TEAM_PY), "register", self.argon_id, "gemini-4-argon"],
                    cwd=str(self.project_a), env=env_a, capture_output=True, text=True,
                ),
                range(6),
            ))
        for r in reg_res:
            self.assertEqual(r.returncode, 0, r.stderr)

        # Concurrent parallel subprocess race on overlapping paths: exactly 1 succeeds!
        def attempt(idx):
            sub_path = "pkg/a.py" if idx % 2 == 0 else "pkg"
            return subprocess.run(
                [sys.executable, str(TEAM_PY), "claim", f"race_{idx}", "--model", "gemini-4-argon", "--write", sub_path],
                cwd=str(self.project_a),
                env={
                    **os.environ,
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "CODEX_HOME": str(self.codex_home),
                    "CODEX_THREAD_ID": self.leader_a,
                },
                capture_output=True,
                text=True,
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(attempt, range(6)))
        winners = [r for r in results if r.returncode == 0]
        losers = [r for r in results if r.returncode != 0]
        self.assertEqual(len(winners), 1, [r.stderr for r in results])
        self.assertEqual(len(losers), 5)
        for r in losers:
            self.assertIn("写范围冲突", r.stderr)

    def test_06_preclaim_failure_release_and_zsh_tasks_md_script(self):
        new_tid = str(uuid.uuid4())
        rpc = json.loads(self.rpc_state_path.read_text(encoding="utf-8"))
        rpc["threads"][new_tid] = {
            "id": new_tid,
            "cwd": str(self.project_a),
            "model": "gemini-4-carbon",
            "name": "🔵 Team · 接替开发 (Carbon)",
            "preview": f"[Team {self.leader_a[-6:]}] 接替分页实现",
        }
        self.rpc_state_path.write_text(json.dumps(rpc, ensure_ascii=False), encoding="utf-8")
        (self.project_a / "src").mkdir()
        (self.project_a / "src" / "api.py").write_text("x = 1\n", encoding="utf-8")
        (self.project_a / "tests").mkdir()
        (self.project_a / "tests" / "test_api.py").write_text("assert True\n", encoding="utf-8")

        # 1) Pre-claim release checks (direct failure + unknown timeout release + bound member release guard)
        self.run_json("claim", "pre_fail", "--model", "gemini-4-carbon", "--write", "src/api.py")
        rel1 = self.run_json("claim", "pre_fail", "--release", "--reason", "create_thread 报错未创建")
        self.assertEqual(rel1["status"], "released")

        # Unknown unbound reservation cannot release without --confirm-checked
        self.run_json("claim", "pre_task", "--model", "gemini-4-argon", "--write", "src/api.py")
        self.run_json("sync", "pre_task", "--state", "unknown", "--reason", "create_thread 超时")
        bad_rel = self.run_cli("claim", "pre_task", "--release", expect_ok=False)
        self.assertIn("--confirm-checked", bad_rel.stderr)
        rel2 = self.run_json(
            "sync", "pre_task", "--state", "released",
            "--confirm-checked", "list_threads 核实未创建线程，释放预占锁",
        )
        self.assertEqual(rel2["status"], "released")

        # 2) Run the exact tasks.md workflow under real /bin/zsh -eu with T="..." and python3 "$T"
        zsh_script = f'''
T={json.dumps(str(TEAM_PY))}
CARBON_TID={json.dumps(self.carbon_id)}
ARGON_TID={json.dumps(self.argon_id)}
NEW_TID={json.dumps(new_tid)}
TURN_1="turn_1"
TURN_2="turn_2"
TURN_REAL="turn_real"
CUR_1="cur_1"

python3 "$T" claim api --model gemini-4-carbon --goal "实现接口" --accept "单测全过" --write src/api.py
python3 "$T" claim api --release --reason "create_thread 报错未创建"
python3 "$T" claim api --model gemini-4-carbon --goal "实现接口" --accept "单测全过" --write src/api.py
python3 "$T" claim api-test --model gemini-4-argon --goal "验证接口" --accept "联调全过" --write tests/test_api.py --after api --allow-draft
python3 "$T" register "$CARBON_TID" gemini-4-carbon
python3 "$T" register "$ARGON_TID" gemini-4-argon
python3 "$T" register "$NEW_TID" gemini-4-carbon
python3 "$T" claim api --member "$CARBON_TID"
python3 "$T" sync api --state running --turn "$TURN_1"
python3 "$T" next
python3 "$T" sync api --state idle --turn "$TURN_1" --cursor "$CUR_1" --summary "接口与自测通过"
python3 "$T" review api --pass --turn "$TURN_1" --evidence src/api.py --note "单测通过"

python3 "$T" review api --rework --reason "缺少空输入边界校验，补单测并复跑"
python3 "$T" sync api --state running --turn "$TURN_2"
        python3 "$T" sync api --state blocked --reason "暂停等待需求调整"
python3 "$T" amend api --goal "支持分页参数" --accept "分页与原单测均通过"
python3 "$T" handoff api --to "$NEW_TID" --confirm-stopped "read_thread 与 git status 核实已停写" --files src/api.py --note "已完成参数解析，待补分页查询"
python3 "$T" sync api --state unknown --reason "send_message_to_thread 超时"
python3 "$T" sync api --state claimed --confirm-checked "read_thread 核实无新轮次且 git status 干净"
python3 "$T" sync api --state running --turn "$TURN_REAL"
python3 "$T" sync api --state idle --turn "$TURN_REAL"
python3 "$T" review api --pass --turn "$TURN_REAL" --evidence src/api.py
'''
        zsh_run = subprocess.run(
            ["/bin/zsh", "-eu", "-c", zsh_script],
            cwd=str(self.project_a),
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "CODEX_HOME": str(self.codex_home),
                "CODEX_THREAD_ID": self.leader_a,
                "TEAM_CODEX_BIN": str(self.mock_bin),
                "MOCK_RPC_STATE": str(self.rpc_state_path),
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(zsh_run.returncode, 0, f"zsh failed: {zsh_run.stderr}")
        done = json.loads(zsh_run.stdout.strip().splitlines()[-1])
        self.assertEqual(done["status"], "verified")
        self.assertEqual(done["rev"], 3)

        # Bound member task cannot use --release
        self.run_json("claim", "bound_only", "--member", self.argon_id, "--write", "tests/b.py")
        bound_rel = self.run_cli("claim", "bound_only", "--release", expect_ok=False)
        self.assertIn("仅未绑定成员", bound_rel.stderr)

    def test_07_downstream_idle_running_invalidation_and_legacy_list_compat(self):
        # 1) Legacy $CODEX_HOME/team/members/<leader>/<tid>.json compatibility
        legacy_tid = str(uuid.uuid4())
        legacy_dir = self.codex_home / "team" / "members" / self.leader_a
        legacy_dir.mkdir(parents=True)
        (legacy_dir / f"{legacy_tid}.json").write_text(json.dumps({
            "threadId": legacy_tid,
            "model": "gemini-4-carbon",
            "title": "🔵 Team · 旧版成员 (Carbon)",
            "mode": "desktop",
        }, ensure_ascii=False), encoding="utf-8")
        self.run_json("register", self.argon_id, "gemini-4-argon")

        listed = self.run_json("list")
        tids = {row["threadId"] for row in listed}
        self.assertIn(legacy_tid, tids)
        self.assertIn(self.argon_id, tids)

        # Legacy member can directly claim and verify a task without re-registering
        (self.project_a / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.project_a / "b.py").write_text("b = 1\n", encoding="utf-8")
        self.run_json("claim", "up", "--member", legacy_tid, "--write", "a.py")
        self.run_json("sync", "up", "--state", "idle", "--turn", "tu1")
        self.run_json("review", "up", "--pass", "--evidence", "a.py")

        # 2) Downstream 'down' is running -> upstream amend is conservatively rejected!
        self.run_json("claim", "down", "--member", self.argon_id, "--after", "up", "--write", "b.py")
        self.run_json("sync", "down", "--state", "running", "--turn", "td_run")
        blocked_amend = self.run_cli("amend", "up", "--goal", "change while down running", expect_ok=False)
        self.assertIn("下游依赖任务 'down' 当前处于 running", blocked_amend.stderr)

        # 3) Downstream 'down' finishes turn and sits in 'idle' (awaiting review, NOT verified yet!)
        #    Now upstream 'up' is amended -> 'down' MUST ALSO be invalidated to 'stale'!
        self.run_json("sync", "down", "--state", "idle", "--turn", "td_run")
        am = self.run_json("amend", "up", "--goal", "upstream v2")
        self.assertIn("down", am["invalidatedDownstream"])
        stale_pass = self.run_cli("review", "down", "--pass", "--evidence", "b.py", expect_ok=False)
        self.assertIn("stale", stale_pass.stderr)

        # 4) In-flight draft started BEFORE upstream verified cannot clear draft upon finishing after upstream verified
        self.run_json("claim", "draft_late", "--member", self.argon_id, "--after", "up", "--allow-draft", "--write", "c.py")
        (self.project_a / "c.py").write_text("c = 1\n", encoding="utf-8")
        # Starts running while 'up' is still stale (unverified)
        self.run_json("sync", "draft_late", "--state", "running")
        # Meanwhile 'up' finishes v2 and passes review
        self.run_json("sync", "up", "--state", "idle", "--turn", "tu2")
        self.run_json("review", "up", "--pass", "--evidence", "a.py")
        # Now draft_late reports idle with turn td_late (which started before up was verified!)
        late_idle = self.run_json("sync", "draft_late", "--state", "idle", "--turn", "td_late")
        self.assertTrue(late_idle["draft"])
        cannot_pass = self.run_cli("review", "draft_late", "--pass", "--evidence", "c.py", expect_ok=False)
        self.assertIn("草稿任务", cannot_pass.stderr)
        # Once draft_late runs a fresh turn td_final AFTER up is verified, it clears draft and passes!
        self.run_json("sync", "draft_late", "--state", "running", "--turn", "td_final")
        self.run_json("sync", "draft_late", "--state", "idle", "--turn", "td_final")
        ok_final = self.run_json("review", "draft_late", "--pass", "--evidence", "c.py")
        self.assertEqual(ok_final["status"], "verified")

    def test_08_multi_leader_models_and_legacy_title_compat(self):
        server = HTTPServer(("127.0.0.1", 0), _MockGatewayHandler)
        _, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for leader_model, legacy_name in (
                ("gpt-5.4", "👑 总控 · 团队研发"),
                ("o4-mini", "👑 总控 · 历史会话 (Old)"),
                ("claude-4-sonnet", "原始未改标题"),
                (None, "👑 总控 · 缺省模型"),
            ):
                st = json.loads(self.rpc_state_path.read_text(encoding="utf-8"))
                st["threads"][self.leader_a]["model"] = leader_model
                st["threads"][self.leader_a]["name"] = legacy_name
                self.rpc_state_path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")

                doc = self.run_json(
                    "doctor",
                    extra_env={"TEAM_BRIDGE_PORT": str(port), "TEAM_ROUTER_PORT": str(port)},
                )
                self.assertEqual(doc["model"], leader_model)
                self.assertEqual(doc["routes"]["default"], ["gemini-4-carbon"])
                self.assertEqual(self.run_cli("title", "团队研发").stdout.strip(), "👑 总控 · 团队研发")
                self.assertEqual(
                    self.run_cli("title", "接口开发", "gemini-4-neon").stdout.strip(),
                    "🟣 Team · 接口开发 (Neon)",
                )

            # Register & ledger operations stay compatible under legacy leader session titles
            reg = self.run_json("register", self.carbon_id, "gemini-4-carbon")
            self.assertEqual(reg["title"], "🔵 Team · 接口开发 (Carbon)")
            self.run_json("claim", "compat_t", "--member", self.carbon_id)
            self.assertEqual(len(self.run_json("list")), 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
