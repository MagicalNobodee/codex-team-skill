#!/usr/bin/env python3
"""Independent black-box audit for team/scripts/ledger.py and team/scripts/team.py.

Runs entirely inside temporary directories under /tmp without calling any live
models, touching ~/.codex, or mutating repository state.
"""
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
TEAM_SCRIPT = REPO_ROOT / "skills" / "team" / "scripts" / "team.py"

LEADER = "01a284ce-eead-7363-8e6f-88e5dad0474b"
OTHER_LEADER = "01a284ce-eead-7363-8e6f-999999999999"
CARBON_A = "01a284cf-1111-7111-8111-111111111111"
ARGON_B = "01a284cf-2222-7222-8222-222222222222"
CARBON_C = "01a284cf-3333-7333-8333-333333333333"
ROGUE_M = "01a284cf-4444-7444-8444-444444444444"


def _write_fake_codex_binary(bin_path: Path, state_file: Path) -> None:
    script = f"""#!{sys.executable}
import json
from pathlib import Path
import sys

STATE = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {{}}
    if req_id is None:
        continue
    if method == "initialize":
        res = {{"serverInfo": {{"name": "audit_fake_app_server", "version": "1.0"}}}}
        print(json.dumps({{"id": req_id, "result": res}}), flush=True)
    elif method == "thread/read":
        tid = params.get("threadId")
        threads = STATE.get("threads", {{}})
        if tid not in threads:
            print(json.dumps({{"id": req_id, "error": {{"code": -32602, "message": "unknown thread"}}}}), flush=True)
        else:
            print(json.dumps({{"id": req_id, "result": {{"thread": threads[tid]}}}}), flush=True)
    elif method == "skills/list":
        print(json.dumps({{"id": req_id, "result": {{"data": [{{"skills": STATE.get("skills", [])}}]}}}}), flush=True)
    else:
        print(json.dumps({{"id": req_id, "error": {{"code": -32601, "message": f"unsupported: {{method}}"}}}}), flush=True)
"""
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)


def _parallel_claim_worker(args):
    home, project, leader, task_id, member, write_path, fake_bin = args
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CODEX_HOME"] = home
    env["CODEX_THREAD_ID"] = leader
    env["TEAM_CODEX_BIN"] = fake_bin
    proc = subprocess.run(
        [
            sys.executable,
            str(TEAM_SCRIPT),
            "claim",
            task_id,
            "--member",
            member,
            "--goal",
            f"parallel {task_id}",
            "--write",
            write_path,
        ],
        cwd=project,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


class BlackBoxAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="team-blackbox-audit-", dir="/tmp")
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "codex_home"
        self.project = self.base / "workspace"
        self.other_project = self.base / "other_workspace"
        self.outside_dir = self.base / "outside"
        for d in (self.home, self.project, self.other_project, self.outside_dir):
            d.mkdir(parents=True, exist_ok=True)

        for rel in (
            "src/api.py",
            "src/ui.py",
            "src/sub/child.py",
            "docs/spec.md",
            "evidence/e1.txt",
            "evidence/e2.txt",
            "evidence/e3.txt",
        ):
            target = self.project / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"content of {rel}\n", encoding="utf-8")

        (self.outside_dir / "secret.txt").write_text("outside\n", encoding="utf-8")
        self.state_file = self.base / "fake_app_server_state.json"
        self.fake_bin = self.base / "fake_codex"
        self._init_fake_app_server()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _init_fake_app_server(self) -> None:
        tag = LEADER[-6:]
        threads = {
            LEADER: {
                "id": LEADER,
                "cwd": str(self.project),
                "model": "gpt-5.4",
                "name": "👑 总控 · 团队验收",
                "preview": "leader",
            },
            OTHER_LEADER: {
                "id": OTHER_LEADER,
                "cwd": str(self.project),
                "model": "o3-pro",
                "name": "👑 总控 · 另一总控",
                "preview": "other leader",
            },
            CARBON_A: {
                "id": CARBON_A,
                "cwd": str(self.project),
                "model": "gemini-4-carbon",
                "name": "🔵 Team · 后端开发 (Carbon)",
                "preview": f"[Team {tag}] backend",
            },
            ARGON_B: {
                "id": ARGON_B,
                "cwd": str(self.project),
                "model": "gemini-4-argon",
                "name": "🟢 Team · 独立审计 (Argon)",
                "preview": f"[Team {tag}] audit",
            },
            CARBON_C: {
                "id": CARBON_C,
                "cwd": str(self.project),
                "model": "gemini-4-carbon",
                "name": "🔵 Team · 接手成员 (Carbon)",
                "preview": f"[Team {tag}] handoff",
            },
            ROGUE_M: {
                "id": ROGUE_M,
                "cwd": str(self.project),
                "model": "gpt-5-codex",
                "name": "🔵 Team · 违规模型 (Carbon)",
                "preview": f"[Team {tag}] rogue",
            },
        }
        self.state_file.write_text(
            json.dumps(
                {
                    "threads": threads,
                    "skills": [
                        {
                            "name": "team",
                            "enabled": True,
                            "path": str((REPO_ROOT / "skills" / "team" / "SKILL.md").resolve()),
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _write_fake_codex_binary(self.fake_bin, self.state_file)

    def run_cli(self, *args: str, cwd: Path | None = None, leader: str = LEADER, expect_ok: bool = True):
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["CODEX_HOME"] = str(self.home)
        env["CODEX_THREAD_ID"] = leader
        env["TEAM_CODEX_BIN"] = str(self.fake_bin)
        proc = subprocess.run(
            [sys.executable, str(TEAM_SCRIPT), *args],
            cwd=str(cwd or self.project),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        if expect_ok and proc.returncode != 0:
            self.fail(f"CLI failed ({args}): rc={proc.returncode}, stderr={proc.stderr}, stdout={proc.stdout}")
        if not expect_ok and proc.returncode == 0:
            self.fail(f"CLI unexpectedly succeeded ({args}): stdout={proc.stdout}")
        if expect_ok:
            out = proc.stdout.strip()
            return json.loads(out) if out.startswith(("{", "[")) else out
        return proc.stderr.strip() or proc.stdout.strip()

    def register_standard_members(self) -> None:
        self.run_cli("register", CARBON_A, "gemini-4-carbon")
        self.run_cli("register", ARGON_B, "gemini-4-argon")
        self.run_cli("register", CARBON_C, "gemini-4-carbon")

    # =========================================================================
    # 1. 相同旧轮次回放 (Same Old Turn Replay)
    # =========================================================================
    def test_01_turn_replay_all_vectors(self) -> None:
        self.register_standard_members()
        self.run_cli(
            "claim", "t-replay", "--member", CARBON_A,
            "--goal", "实现接口 v1", "--accept", "pytest pass", "--write", "src/api.py"
        )
        # 空轮次与无轮次直接置 idle 必须拦截
        err_no_turn = self.run_cli("sync", "t-replay", "--state", "idle", expect_ok=False)
        self.assertIn("有效 --turn", err_no_turn)
        err_blank_turn = self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "   ", expect_ok=False)
        self.assertIn("--turn 不能为空", err_blank_turn)

        # 正常提交 turn-101，随后退回返工
        self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "turn-101")
        rework_res = self.run_cli("review", "t-replay", "--rework", "--reason", "边界条件漏判")
        self.assertEqual(rework_res["status"], "rework")
        self.assertIn("turn-101", rework_res["invalidatedTurns"])

        # (a) 返工后原任务重放旧轮次 turn-101 -> 必须失败
        err_same_task = self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "turn-101", expect_ok=False)
        self.assertIn("不能复用", err_same_task)

        # (b) 正常提交 turn-102，但此时发生 amend 升版 (rev=2)，再用同一個 turn-102 同步 idle -> 必须失败
        self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "turn-102")
        self.run_cli("amend", "t-replay", "--goal", "实现接口 v2")
        err_amend_replay = self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "turn-102", expect_ok=False)
        self.assertIn("不能复用", err_amend_replay)

        # (c) 成员交接 handoff 后，新成员重放旧成员的轮次 turn-102 -> 必须失败
        self.run_cli(
            "handoff", "t-replay", "--to", CARBON_C,
            "--confirm-stopped", "CARBON_A 已在 rev=2 停写", "--files", "src/api.py"
        )
        err_handoff_replay = self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "turn-102", expect_ok=False)
        self.assertIn("不能复用", err_handoff_replay)

        # 新成员提交 turn-103 并通过验收
        self.run_cli("sync", "t-replay", "--state", "idle", "--turn", "turn-103")
        self.run_cli("review", "t-replay", "--pass", "--turn", "turn-103", "--evidence", "evidence/e1.txt")

        # (d) 跨任务重放：同一成员（或另一成员）在新任务 t-replay-2 中重放已用过的 turn-101 / turn-103 -> 必须失败
        self.run_cli(
            "claim", "t-replay-2", "--member", CARBON_A,
            "--goal", "第二阶段", "--write", "src/ui.py"
        )
        for used_turn in ("turn-101", "turn-102", "turn-103"):
            err_cross = self.run_cli("sync", "t-replay-2", "--state", "idle", "--turn", used_turn, expect_ok=False)
            self.assertIn("禁止重放", err_cross)

        # (e) 草稿先行轮次在上游验收后被原样重放充当最终联调结果 -> 必须失败
        self.run_cli(
            "claim", "t-draft", "--member", ARGON_B,
            "--goal", "下游草稿", "--write", "docs/spec.md",
            "--after", "t-replay-2", "--allow-draft"
        )
        self.run_cli("sync", "t-draft", "--state", "idle", "--turn", "turn-draft-1")
        # 上游还没验收时，下游直接验收必败
        err_premature = self.run_cli("review", "t-draft", "--pass", "--evidence", "evidence/e2.txt", expect_ok=False)
        self.assertIn("尚未验收通过", err_premature)

        # 上游 t-replay-2 正常完成并验收（此时 upstream.verifiedSeq > draft.syncedSeq）
        self.run_cli("sync", "t-replay-2", "--state", "idle", "--turn", "turn-201")
        self.run_cli("review", "t-replay-2", "--pass", "--turn", "turn-201", "--evidence", "evidence/e1.txt")

        # 下游不跑新轮次直接 review --pass -> 必须因序列号早于上游验收被拒
        err_stale_draft = self.run_cli("review", "t-draft", "--pass", "--evidence", "evidence/e2.txt", expect_ok=False)
        self.assertIn("早于前置依赖", err_stale_draft)
        # 下游企图再次用旧草稿轮次 turn-draft-1 刷 syncedSeq -> 不会推进 syncedSeq，依然不能通过验收
        self.run_cli("sync", "t-draft", "--state", "idle", "--turn", "turn-draft-1")
        err_still_early = self.run_cli("review", "t-draft", "--pass", "--evidence", "evidence/e2.txt", expect_ok=False)
        self.assertIn("早于前置依赖", err_still_early)
        # 只有提交全新联调轮次 turn-draft-2 才能验收通过
        self.run_cli("sync", "t-draft", "--state", "idle", "--turn", "turn-draft-2")
        final_draft = self.run_cli("review", "t-draft", "--pass", "--turn", "turn-draft-2", "--evidence", "evidence/e2.txt")
        self.assertEqual(final_draft["status"], "verified")
        self.assertFalse(final_draft["draft"])

    # =========================================================================
    # 2. 运行中改要求与下游级联失效 (Mid-Run Amend & Downstream Invalidation)
    # =========================================================================
    def test_02_mid_run_amend_and_transitive_downstream_invalidation(self) -> None:
        self.register_standard_members()
        # 场景 A: 任务处于 running 运行中时直接 amend 改要求
        self.run_cli("claim", "t-up", "--member", CARBON_A, "--goal", "v1", "--write", "src/api.py")
        self.run_cli("sync", "t-up", "--state", "running", "--turn", "turn-run-v1", "--cursor", "cur-1")

        err_running_amend = self.run_cli("amend", "t-up", "--goal", "v2 运行中直接改", expect_ok=False)
        self.assertIn("running", err_running_amend)
        err_running_rework = self.run_cli("review", "t-up", "--rework", "--reason", "运行中直接退回", expect_ok=False)
        self.assertIn("running", err_running_rework)

        self.run_cli("sync", "t-up", "--state", "blocked", "--reason", "已通知成员安全点停写")
        amended_running = self.run_cli("amend", "t-up", "--goal", "v2 运行中中途改需求", "--accept", "new check")
        self.assertEqual(amended_running["rev"], 2)
        self.assertEqual(amended_running["status"], "stale")
        self.assertIsNone(amended_running["turnId"])
        self.assertIn("turn-run-v1", amended_running["invalidatedTurns"])

        err_shrink_write = self.run_cli("amend", "t-up", "--write", "docs/spec.md", expect_ok=False)
        self.assertIn("不可直接释放原写范围", err_shrink_write)

        # 在途的旧轮次 turn-run-v1 结束后若尝试交账 idle，必须因属于旧版本被拒
        err_old_inflight = self.run_cli("sync", "t-up", "--state", "idle", "--turn", "turn-run-v1", expect_ok=False)
        self.assertIn("不能复用", err_old_inflight)
        # 不带 --turn 直接置 idle 也必须因缺少 rev=2 的有效 turn 被拒
        err_missing_v2_turn = self.run_cli("sync", "t-up", "--state", "idle", expect_ok=False)
        self.assertIn("rev=2", err_missing_v2_turn)

        # 提交 rev=2 新轮次并验收
        self.run_cli("sync", "t-up", "--state", "idle", "--turn", "turn-run-v2")
        self.run_cli("review", "t-up", "--pass", "--evidence", "evidence/e1.txt")

        # 场景 B: 构建三级依赖链 t-up -> t-mid -> t-leaf 并全部验收通过
        self.run_cli("claim", "t-mid", "--member", ARGON_B, "--goal", "mid", "--write", "src/ui.py", "--after", "t-up")
        self.run_cli("sync", "t-mid", "--state", "idle", "--turn", "turn-mid-1")
        self.run_cli("review", "t-mid", "--pass", "--evidence", "evidence/e2.txt")

        self.run_cli("claim", "t-leaf", "--member", CARBON_C, "--goal", "leaf", "--write", "docs/spec.md", "--after", "t-mid")
        self.run_cli("sync", "t-leaf", "--state", "idle", "--turn", "turn-leaf-1")
        self.run_cli("review", "t-leaf", "--pass", "--evidence", "evidence/e3.txt")

        self.run_cli(
            "claim", "t-inflight-down", "--member", CARBON_C,
            "--write", "src/sub/child.py", "--after", "t-up"
        )
        self.run_cli("sync", "t-inflight-down", "--state", "running", "--turn", "turn-down-run-1")
        err_down_running = self.run_cli("amend", "t-up", "--goal", "v3 下游在途时强改上游", expect_ok=False)
        self.assertIn("下游依赖任务 't-inflight-down' 当前处于 running", err_down_running)
        self.run_cli("sync", "t-inflight-down", "--state", "blocked", "--reason", "暂停等待上游变更")

        # 对上游 t-up 执行 amend，验证多跳下游 t-mid 与 t-leaf 同时失效为 stale
        cascade = self.run_cli("amend", "t-up", "--goal", "v3 顶层协议变更")
        self.assertEqual(cascade["status"], "stale")
        self.assertEqual(set(cascade["invalidatedDownstream"]), {"t-mid", "t-leaf", "t-inflight-down"})

        # 此时其它人若企图抢占已变为 stale 的下游写范围 src/ui.py 或 docs/spec.md，必须被写锁保护拦截
        err_lock_mid = self.run_cli(
            "claim", "t-intruder", "--model", "gemini-4-carbon", "--write", "src/ui.py", expect_ok=False
        )
        self.assertIn("写范围冲突", err_lock_mid)

        # 上游 t-up 未重新验收前，下游 t-mid 不能直接进入 running/idle
        err_dep_unverified = self.run_cli("sync", "t-mid", "--state", "running", "--turn", "turn-mid-2", expect_ok=False)
        self.assertIn("前置依赖尚未验收通过", err_dep_unverified)

        # 场景 C: 若上游通过 review --rework 退回返工，且其原本释放的写范围已被新任务占用，必须先拒绝破坏性重开
        self.run_cli("sync", "t-up", "--state", "idle", "--turn", "turn-up-v3")
        self.run_cli("review", "t-up", "--pass", "--evidence", "evidence/e1.txt")
        self.run_cli("sync", "t-mid", "--state", "idle", "--turn", "turn-mid-2")
        self.run_cli("review", "t-mid", "--pass", "--evidence", "evidence/e2.txt")
        self.run_cli("sync", "t-leaf", "--state", "idle", "--turn", "turn-leaf-2")
        self.run_cli("review", "t-leaf", "--pass", "--evidence", "evidence/e3.txt")

        # 全部 verified 后，新预占 t-occupy 合法接管 src/ui.py
        self.run_cli("claim", "t-occupy", "--model", "gemini-4-argon", "--write", "src/ui.py")
        # 此时若对 t-up 执行 review --rework（会连带重开 t-mid 并锁回 src/ui.py），必须检测到与 t-occupy 的写锁冲突
        err_reopen_conflict = self.run_cli("review", "t-up", "--rework", "--reason", "试图重开但下游文件已被新任务占用", expect_ok=False)
        self.assertIn("写范围冲突", err_reopen_conflict)

    # =========================================================================
    # 3. 未确认停写 / 未知状态时移交 (Unconfirmed Stop / Unknown State Handoff)
    # =========================================================================
    def test_03_handoff_and_unknown_state_guards(self) -> None:
        self.register_standard_members()
        self.run_cli("claim", "t-hand", "--member", CARBON_A, "--goal", "handoff test", "--write", "src/api.py")

        # (a) delivered 与 running 状态下严禁直接 handoff
        self.run_cli("sync", "t-hand", "--state", "delivered")
        err_deliv = self.run_cli(
            "handoff", "t-hand", "--to", CARBON_C, "--confirm-stopped", "假称已停", expect_ok=False
        )
        self.assertIn("delivered", err_deliv)

        self.run_cli("sync", "t-hand", "--state", "running", "--turn", "turn-h1", "--cursor", "cursor-h1")
        err_run = self.run_cli(
            "handoff", "t-hand", "--to", CARBON_C, "--confirm-stopped", "假称已停", expect_ok=False
        )
        self.assertIn("running", err_run)

        # (b) 进入 unknown 状态后：严禁直接 handoff、严禁直接 review、严禁直接 claim --release、严禁该成员接新单、严禁不带 --confirm-checked 退出 unknown
        unk = self.run_cli("sync", "t-hand", "--state", "unknown", "--reason", "send_message 超时未返回")
        self.assertEqual(unk["status"], "unknown")
        self.assertEqual(unk["afterCursor"], "cursor-h1")

        err_unk_hand = self.run_cli(
            "handoff", "t-hand", "--to", CARBON_C, "--confirm-stopped", "未核对先转派", expect_ok=False
        )
        self.assertIn("unknown", err_unk_hand)

        err_unk_rev = self.run_cli(
            "review", "t-hand", "--pass", "--evidence", "evidence/e1.txt", expect_ok=False
        )
        self.assertIn("unknown", err_unk_rev)

        err_unk_rel = self.run_cli("claim", "t-hand", "--release", expect_ok=False)
        self.assertIn("unknown", err_unk_rel)

        err_member_busy_unk = self.run_cli(
            "claim", "t-other", "--member", CARBON_A, "--write", "docs/spec.md", expect_ok=False
        )
        self.assertIn("unknown", err_member_busy_unk)

        err_no_confirm = self.run_cli("sync", "t-hand", "--state", "blocked", "--reason", "卡住", expect_ok=False)
        self.assertIn("--confirm-checked", err_no_confirm)

        # (c) 人工只读核对后带 --confirm-checked 转为 blocked
        checked = self.run_cli(
            "sync", "t-hand", "--state", "blocked",
            "--confirm-checked", "read_thread 核对 turn-h1 已停止且未写文件",
            "--reason", "等待外部凭证"
        )
        self.assertEqual(checked["status"], "blocked")
        self.assertIsNone(checked["unknownReason"])
        self.assertIn("read_thread", checked["lastChecked"])

        # (d) 已处于可移交状态 (blocked)，但缺少或空白 --confirm-stopped、目标相同、或交接文件越界 -> 必须拦截
        err_missing_stop = self.run_cli("handoff", "t-hand", "--to", CARBON_C, expect_ok=False)
        self.assertIn("--confirm-stopped", err_missing_stop)
        err_blank_stop = self.run_cli("handoff", "t-hand", "--to", CARBON_C, "--confirm-stopped", "   ", expect_ok=False)
        self.assertIn("--confirm-stopped", err_blank_stop)
        err_same_member = self.run_cli(
            "handoff", "t-hand", "--to", CARBON_A, "--confirm-stopped", "已停写", expect_ok=False
        )
        self.assertIn("相同", err_same_member)
        err_file_scope = self.run_cli(
            "handoff", "t-hand", "--to", CARBON_C, "--confirm-stopped", "已停写", "--files", "src/ui.py", expect_ok=False
        )
        self.assertIn("超出该任务声明的写范围", err_file_scope)

        # (e) 合规移交后，原轮次失效，状态回到 claimed，责任人切换为 CARBON_C
        ho = self.run_cli(
            "handoff", "t-hand", "--to", CARBON_C,
            "--confirm-stopped", "已在侧栏核对 CARBON_A 停止在 turn-h1",
            "--files", "src/api.py",
            "--note", "已完成签名校验"
        )
        self.assertEqual(ho["status"], "claimed")
        self.assertEqual(ho["member"], CARBON_C)
        self.assertIsNone(ho["turnId"])
        self.assertIn("turn-h1", ho["invalidatedTurns"])
        self.assertEqual(len(ho["handoffs"]), 1)

    # =========================================================================
    # 4. 预占释放与重认领边界 (Pre-Claim Reservation Release)
    # =========================================================================
    def test_04_pre_claim_reservation_release(self) -> None:
        self.register_standard_members()
        # 未指定 --member 且未指定 --model 的预占必须拒绝
        err_no_model = self.run_cli("claim", "t-res", "--write", "src/api.py", expect_ok=False)
        self.assertIn("--model", err_no_model)

        # 创建预占 t-res，锁住 src/api.py
        res = self.run_cli(
            "claim", "t-res", "--model", "gemini-4-carbon",
            "--goal", "预占接口开发", "--write", "src/api.py"
        )
        self.assertEqual(res["status"], "reserved")
        self.assertIsNone(res["member"])

        # 预占期间存在下游草稿依赖 t-res 时，禁止直接释放 t-res
        self.run_cli(
            "claim", "t-dep-draft", "--model", "gemini-4-argon",
            "--write", "docs/spec.md", "--after", "t-res", "--allow-draft"
        )
        err_dep_active = self.run_cli("claim", "t-res", "--release", expect_ok=False)
        self.assertIn("未完成下游任务", err_dep_active)

        # 先释放下游预占 t-dep-draft（验证 sync --state released 路径），再通过 claim --release 释放 t-res
        rel_down = self.run_cli("sync", "t-dep-draft", "--state", "released", "--reason", "取消下游草稿")
        self.assertEqual(rel_down["status"], "released")
        rel_up = self.run_cli("claim", "t-res", "--release", "--reason", "create_thread 超时且核对未落盘")
        self.assertEqual(rel_up["status"], "released")

        # 释放后写锁必须立即解除，其它任务可立刻认领 src/api.py
        other = self.run_cli("claim", "t-takeover", "--member", ARGON_B, "--write", "src/api.py")
        self.assertEqual(other["status"], "claimed")

        # 已绑定成员的任务严禁通过 claim --release 或 sync --state released 释放预占
        err_bound_claim_rel = self.run_cli("claim", "t-takeover", "--release", expect_ok=False)
        self.assertIn("仅未绑定成员的 reserved 预占任务可直接释放", err_bound_claim_rel)
        err_bound_sync_rel = self.run_cli("sync", "t-takeover", "--state", "released", expect_ok=False)
        self.assertIn("已绑定成员的任务不能释放预占", err_bound_sync_rel)

        # 释放后的任务编号 t-dep-draft 若重新 claim，版本号递增为 rev=2
        reclaimed = self.run_cli(
            "claim", "t-dep-draft", "--member", CARBON_A,
            "--goal", "重新派发", "--write", "docs/spec.md"
        )
        self.assertEqual(reclaimed["status"], "claimed")
        self.assertEqual(reclaimed["rev"], 2)

        # 预占任务先经过 unknown 未知态后，必须带 --confirm-checked 才能用 sync --state released 释放
        self.run_cli("claim", "t-res-unk", "--model", "gemini-4-carbon", "--write", "src/sub/child.py")
        self.run_cli("sync", "t-res-unk", "--state", "unknown", "--reason", "create_thread 返回异常")
        err_unk_direct = self.run_cli("sync", "t-res-unk", "--state", "released", expect_ok=False)
        self.assertIn("--confirm-checked", err_unk_direct)
        ok_unk_rel = self.run_cli(
            "sync", "t-res-unk", "--state", "released",
            "--confirm-checked", "list_threads 确认无新线程落盘",
            "--reason", "安全释放"
        )
        self.assertEqual(ok_unk_rel["status"], "released")

    # =========================================================================
    # 5. 登记模型强校验与目录/总控隔离 (Registered Model & Isolation Enforcement)
    # =========================================================================
    def test_05_registered_model_and_scope_isolation(self) -> None:
        # (a) 拒绝登记总控自身
        err_self = self.run_cli("register", LEADER, "gemini-4-carbon", expect_ok=False)
        self.assertIn("不能登记总控自身", err_self)

        # (b) 拒绝非 Carbon/Argon 模型参数
        err_bad_model = self.run_cli("register", ROGUE_M, "gpt-5-codex", expect_ok=False)
        self.assertIn("invalid choice", err_bad_model)

        # (c) 线程真实模型与声明模型不一致（例如把 ROGUE_M 伪装成 gemini-4-carbon 登记）-> 必须拦截
        err_mismatch = self.run_cli("register", ROGUE_M, "gemini-4-carbon", expect_ok=False)
        self.assertIn("成员模型不匹配", err_mismatch)

        # (d) 正常登记 CARBON_A，但在认领任务时企图用 gemini-4-argon 派给 CARBON_A -> 必须拦截
        self.run_cli("register", CARBON_A, "gemini-4-carbon")
        err_claim_model = self.run_cli(
            "claim", "t-model-mismatch", "--member", CARBON_A, "--model", "gemini-4-argon", expect_ok=False
        )
        self.assertIn("成员模型不匹配", err_claim_model)

        # (e) 预占为 gemini-4-argon 的任务，后续企图绑定给 gemini-4-carbon 成员 -> 必须拦截
        self.run_cli("claim", "t-argon-only", "--model", "gemini-4-argon", "--write", "docs/spec.md")
        err_bind_wrong = self.run_cli("claim", "t-argon-only", "--member", CARBON_A, expect_ok=False)
        self.assertIn("成员模型不匹配", err_bind_wrong)
        err_sync_wrong = self.run_cli(
            "sync", "t-argon-only", "--state", "claimed", "--member", CARBON_A, expect_ok=False
        )
        self.assertIn("成员模型不匹配", err_sync_wrong)

        # (f) 未登记成员直接 claim 或 sync -> 必须拦截
        err_unreg = self.run_cli("claim", "t-unreg", "--member", ARGON_B, expect_ok=False)
        self.assertIn("未在当前项目与总控下登记", err_unreg)

        # (g) 跨总控隔离：同一项目下 OTHER_LEADER 无法看到或使用 LEADER 登记的 CARBON_A
        other_list = self.run_cli("list", leader=OTHER_LEADER)
        self.assertEqual(other_list, [])
        err_cross_leader = self.run_cli(
            "claim", "t-cross-leader", "--member", CARBON_A, leader=OTHER_LEADER, expect_ok=False
        )
        self.assertIn("未在当前项目与总控下登记", err_cross_leader)

        # (h) 跨目录隔离：在 other_project 下执行 register 会因与总控 cwd 不一致被拒
        err_wrong_cwd = self.run_cli(
            "register", ARGON_B, "gemini-4-argon", cwd=self.other_project, expect_ok=False
        )
        self.assertIn("工作目录不一致", err_wrong_cwd)

    # =========================================================================
    # 6. 抢写冲突、符号链接越界、大小写折叠与多进程并发锁 (Write-Scope & Concurrency)
    # =========================================================================
    def test_06_write_conflicts_path_escape_and_parallel_race(self) -> None:
        self.register_standard_members()

        # (a) 路径越界与符号链接逃逸拦截
        err_dotdot = self.run_cli(
            "claim", "t-escape-1", "--member", CARBON_A, "--write", "../outside/secret.txt", expect_ok=False
        )
        self.assertIn("超出当前项目根目录", err_dotdot)

        symlink_path = self.project / "src" / "escape_link"
        symlink_path.symlink_to(self.outside_dir)
        err_symlink = self.run_cli(
            "claim", "t-escape-2", "--member", CARBON_A, "--write", "src/escape_link/secret.txt", expect_ok=False
        )
        self.assertIn("超出当前项目根目录", err_symlink)

        # (b) 父子目录包含冲突与根路径 '.' 全仓锁冲突
        self.run_cli("claim", "t-dir-lock", "--member", CARBON_A, "--write", "src/sub")
        err_child = self.run_cli(
            "claim", "t-child-conflict", "--member", ARGON_B, "--write", "src/sub/child.py", expect_ok=False
        )
        self.assertIn("写范围冲突", err_child)
        err_parent = self.run_cli(
            "claim", "t-parent-conflict", "--member", ARGON_B, "--write", "src", expect_ok=False
        )
        self.assertIn("写范围冲突", err_parent)
        err_root = self.run_cli(
            "claim", "t-root-conflict", "--member", ARGON_B, "--write", ".", expect_ok=False
        )
        self.assertIn("写范围冲突", err_root)

        # (c) macOS APFS 大小写不敏感文件系统上的大小写变体抢写冲突
        err_case = self.run_cli(
            "claim", "t-case-conflict", "--member", ARGON_B, "--write", "SRC/SUB/CHILD.PY", expect_ok=False
        )
        self.assertIn("写范围冲突", err_case)

        # (d) 同一成员在 running 期间禁止并发派第二个任务（即使写范围不重叠）
        self.run_cli("sync", "t-dir-lock", "--state", "running", "--turn", "turn-lock-1")
        err_busy_member = self.run_cli(
            "claim", "t-busy-second", "--member", CARBON_A, "--write", "docs/spec.md", expect_ok=False
        )
        self.assertIn("正在执行任务", err_busy_member)

        # (e) 多进程真实并发抢写同一路径：8 个并行进程同时认领 docs/spec.md，必须恰好 1 个成功、7 个因冲突失败，且 JSON 账本完好无损
        worker_args = [
            (
                str(self.home),
                str(self.project),
                LEADER,
                f"t-race-{idx}",
                ARGON_B if idx % 2 == 0 else CARBON_C,
                "docs/spec.md",
                str(self.fake_bin),
            )
            for idx in range(8)
        ]
        with ProcessPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(_parallel_claim_worker, worker_args))

        successes = [o for o in outcomes if o[0] == 0]
        failures = [o for o in outcomes if o[0] != 0]
        self.assertEqual(len(successes), 1, f"Expected exactly 1 winner, got: {outcomes}")
        self.assertEqual(len(failures), 7)
        for _, _, err_msg in failures:
            self.assertIn("写范围冲突", err_msg)

        # 核对 next 快照可正常解析，证明并发写未损坏 tasks.json
        snap = self.run_cli("next")
        self.assertEqual(snap["stats"]["inFlight"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
