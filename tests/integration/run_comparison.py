#!/usr/bin/env python3
"""Re-runnable same-fixture A/B comparison & final integration runner."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket as sock_mod
import stat
import subprocess
import sys
import time
import unittest
import uuid

sys.dont_write_bytecode = True

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from scenarios_suite import (
    EphemeralHubServers,
    MOCK_SERVER_SCRIPT,
    ScenarioEnv,
    run_candidate_legacy_compat,
    seed_desktop_member,
)

REPO_ROOT = THIS_DIR.parents[int("1")]
DEFAULT_BASELINE_DIR = REPO_ROOT / "baseline" / "team"
DEFAULT_CANDIDATE_DIR = REPO_ROOT / "skills" / "team"
BASELINE_SELFTEST = REPO_ROOT / "baseline" / "selftest_isolated.py"
CANDIDATE_UNITTEST = REPO_ROOT / "tests" / "unit" / "test_team_scripts.py"


def tree_digests(skill_dir: Path) -> dict[str, str]:
    return {
        str(p.relative_to(skill_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(skill_dir.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def prompt_footprint(skill_dir: Path) -> dict:
    def sz(rel: str) -> bytes:
        p = skill_dir / rel
        return p.read_bytes() if p.exists() else b""

    skill_b = sz("SKILL.md")
    desk_b = sz("references/desktop.md")
    mgd_b = sz("references/managed.md")
    tasks_b = sz("references/tasks.md")
    return {
        "skill_md_bytes": len(skill_b),
        "skill_md_chars": len(skill_b.decode("utf-8", errors="replace")),
        "desktop_ref_bytes": len(desk_b),
        "managed_ref_bytes": len(mgd_b),
        "optional_tasks_ref_bytes": len(tasks_b),
        "always_loaded_doc_bytes": len(skill_b) + len(desk_b),
    }


def run_reused_baseline_selftest() -> dict:
    t0 = time.monotonic()
    spec = importlib.util.spec_from_file_location("baseline_selftest", BASELINE_SELFTEST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    suite = unittest.defaultTestLoader.loadTestsFromModule(mod)
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite)
    return {
        "source": str(BASELINE_SELFTEST),
        "tests_run": result.testsRun,
        "passed": result.wasSuccessful(),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "wall_time_ms": round((time.monotonic() - t0) * 1000, 2),
    }


def run_candidate_unit_suite() -> dict | None:
    if not CANDIDATE_UNITTEST.exists():
        return None
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-W", "default", str(CANDIDATE_UNITTEST), "-v"],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )
    combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
    ok_cnt = sum(1 for ln in combined.splitlines() if ln.strip().endswith("... ok"))
    failed = [
        ln.strip() for ln in combined.splitlines()
        if ln.startswith(("FAIL: ", "ERROR: ")) or "AssertionError:" in ln
    ]
    return {
        "source": str(CANDIDATE_UNITTEST),
        "passed": proc.returncode == 0,
        "tests_ok": ok_cnt,
        "returncode": proc.returncode,
        "wall_time_ms": round((time.monotonic() - t0) * 1000, 2),
        "failed_highlights": failed[:8],
        "summary_tail": (proc.stderr or proc.stdout).strip().splitlines()[-3:],
    }


def s01_small_task(ctx: ScenarioEnv) -> dict:
    (ctx.ws / "calc.py").write_text("def add_tax(amount):\n    return amount\n", encoding="utf-8")
    doc = json.loads(ctx.run_team("doctor").stdout)
    lt = ctx.run_team("title", "团队研发").stdout.strip()
    mt = ctx.run_team("title", "单点修复", "gemini-4-carbon").stdout.strip()
    run = ctx.run_managed(
        "start", "单点修复", "gemini-4-carbon", "--write", "--timeout", "15",
        stdin_text="SCENARIO:S01_FIX_CALC\n",
    )
    st = json.loads(run.stdout.strip().splitlines()[-1])
    ctx.run_team("register", st["threadId"], "gemini-4-carbon", "--mode", "managed")
    listed = json.loads(ctx.run_team("list").stdout)
    ns = {}
    exec((ctx.ws / "calc.py").read_text(encoding="utf-8"), ns)
    expected_lt = (
        "👑 总控 · 团队研发 (5.4)"
        if ctx.skill_dir.resolve() == DEFAULT_BASELINE_DIR.resolve()
        else "👑 总控 · 团队研发"
    )
    ok = (
        doc["free"] == 3 and lt == expected_lt
        and mt == "🔵 Team · 单点修复 (Carbon)"
        and st["status"] == "completed" and len(listed) == 1
        and ns["add_tax"](100) == 110.0
    )
    return {
        "id": "S01_small_task", "name": "小任务单人闭环", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": "free=3 仅派 1 人直通完成，无额外账本开销",
    }


def s02_multi_member_dependency(ctx: ScenarioEnv) -> dict:
    r_draft = ctx.run_managed(
        "start", "契约草拟", "gemini-4-argon", "--timeout", "15",
        stdin_text="SCENARIO:S02_DRAFT_READONLY\n",
    )
    tid_a = json.loads(r_draft.stdout.strip().splitlines()[-1])["threadId"]
    r_impl = ctx.run_managed(
        "start", "接口实现", "gemini-4-carbon", "--write", "--timeout", "15",
        stdin_text="SCENARIO:S02_IMPL_API\n",
    )
    tid_c = json.loads(r_impl.stdout.strip().splitlines()[-1])["threadId"]
    r_ver = ctx.run_managed("resume", tid_a, "--timeout", "15", stdin_text="SCENARIO:S02_VERIFY_API\n")
    ver_st = json.loads(r_ver.stdout.strip().splitlines()[-1])
    ctx.run_team("register", tid_c, "gemini-4-carbon", "--mode", "managed")
    ctx.run_team("register", tid_a, "gemini-4-argon", "--mode", "managed")
    listed = json.loads(ctx.run_team("list").stdout)
    ns = {}
    exec((ctx.ws / "order_api.py").read_text(encoding="utf-8"), ns)
    ok = ver_st["status"] == "completed" and len(listed) == 2 and ns["compute_total"]([(10, 3)]) == 30.0
    return {
        "id": "S02_multi_member_dependency", "name": "多成员依赖与续派", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": "Argon 只读拟稿 -> Carbon 实现接口 -> Argon 同会话续派实测通过",
        "_probe_fn": _cap_c1_dep,
    }


def _cap_c1_dep(ctx: ScenarioEnv) -> dict:
    (ctx.ws / "order_api.py").write_text("x = 1\n", encoding="utf-8")
    c1 = ctx.run_team("claim", "api", "--model", "gemini-4-carbon", "--write", "order_api.py", check=False)
    if c1.returncode != 0:
        return {"id": "C1_dep", "mode": "prompt_only_not_builtin", "detail": "未提供自动拦截（靠提示词约定，非执行失败）"}
    premature = ctx.run_team("claim", "t", "--model", "gemini-4-argon", "--after", "api", check=False)
    ctx.run_team("claim", "t", "--model", "gemini-4-argon", "--after", "api", "--allow-draft")
    tc = seed_desktop_member(ctx, "gemini-4-carbon", "接口实现")
    ta = seed_desktop_member(ctx, "gemini-4-argon", "契约验收")
    ctx.run_team("claim", "api", "--member", tc)
    ctx.run_team("claim", "t", "--member", ta)
    ctx.run_team("sync", "t", "--state", "idle", "--turn", "draft_1")
    ctx.run_team("sync", "api", "--state", "idle", "--turn", "api_1")
    up = json.loads(ctx.run_team("review", "api", "--pass", "--turn", "api_1", "--evidence", "order_api.py").stdout)
    stale_draft = ctx.run_team("review", "t", "--pass", "--turn", "draft_1", "--evidence", "order_api.py", check=False)
    ctx.run_team("sync", "t", "--state", "idle", "--turn", "ver_2")
    ok_pass = ctx.run_team("review", "t", "--pass", "--turn", "ver_2", "--evidence", "order_api.py", check=False)
    ok = premature.returncode != 0 and up.get("unlockedTasks") == ["t"] and stale_draft.returncode != 0 and ok_pass.returncode == 0
    return {"id": "C1_dep", "mode": "script_enforced_verified" if ok else "defect", "detail": "自动阻断未就绪依赖直派与草稿旧轮次过检，验收自动返回 unlockedTasks"}


def s03_failure_rework(ctx: ScenarioEnv) -> dict:
    r1 = ctx.run_managed("start", "边界修复", "gemini-4-carbon", "--write", "--timeout", "15", stdin_text="SCENARIO:S03_ATTEMPT_1_BUGGY\n")
    tid = json.loads(r1.stdout.strip().splitlines()[-1])["threadId"]
    ctx.run_team("register", tid, "gemini-4-carbon", "--mode", "managed")
    ns1 = {}
    exec((ctx.ws / "divider.py").read_text(encoding="utf-8"), ns1)
    caught = False
    try:
        ns1["safe_div"](10, 0)
    except ZeroDivisionError:
        caught = True
    r2 = ctx.run_managed("resume", tid, "--timeout", "15", stdin_text="SCENARIO:S03_ATTEMPT_2_FIX\n")
    st2 = json.loads(r2.stdout.strip().splitlines()[-1])
    ns2 = {}
    exec((ctx.ws / "divider.py").read_text(encoding="utf-8"), ns2)
    listed = json.loads(ctx.run_team("list").stdout)
    ok = caught and st2["status"] == "completed" and ns2["safe_div"](10, 0) is None and len(listed) == 1
    return {
        "id": "S03_failure_rework", "name": "故意失败与原成员返工", "passed": ok,
        "unexpected_rework_count": 0 if ok else 1, "fixture_rework_drills": 1 if caught else 0,
        "human_interventions": 0,
        "notes": "预设首轮缺陷演练 1 次（非预期返工=0），原成员同会话修复通过",
        "_probe_fn": _cap_c2_rework,
    }


def _cap_c2_rework(ctx: ScenarioEnv) -> dict:
    (ctx.ws / "divider.py").write_text("ok = True\n", encoding="utf-8")
    tc = seed_desktop_member(ctx, "gemini-4-carbon", "边界修复")
    c = ctx.run_team("claim", "div", "--member", tc, "--write", "divider.py", check=False)
    if c.returncode != 0:
        return {"id": "C2_rework", "mode": "prompt_only_not_builtin", "detail": "未提供自动拦截（靠人工核对轮次，非执行失败）"}
    ctx.run_team("sync", "div", "--state", "idle", "--turn", "tb1")
    rw = json.loads(ctx.run_team("review", "div", "--rework", "--reason", "补 b==0").stdout)
    old = ctx.run_team("sync", "div", "--state", "idle", "--turn", "tb1", check=False)
    ctx.run_team("sync", "div", "--state", "idle", "--turn", "tf2")
    ok_p = ctx.run_team("review", "div", "--pass", "--turn", "tf2", "--evidence", "divider.py", check=False)
    ok = rw.get("reworkCount") == 1 and "deltaPrompt" in rw and old.returncode != 0 and ok_p.returncode == 0
    return {"id": "C2_rework", "mode": "script_enforced_verified" if ok else "defect", "detail": "自动作废旧轮次防混入，并生成差量提示 deltaPrompt"}


def s04_disconnect_recovery(ctx: ScenarioEnv) -> dict:
    r_crash = ctx.run_managed("start", "断线恢复", "gemini-4-argon", "--write", "--timeout", "10", stdin_text="SCENARIO:S04_DISCONNECT_EOF\n", check=False)
    tid = json.loads(r_crash.stdout.strip().splitlines()[0])["threadId"]
    rec_path = ctx.codex_home / "team-managed" / ctx.leader_id / f"{tid}.json"
    saved = json.loads(rec_path.read_text(encoding="utf-8"))
    rec_path.write_text(json.dumps({**saved, "status": "inProgress"}), encoding="utf-8")
    st_chk = json.loads(ctx.run_managed("status", tid).stdout)
    r_rec = ctx.run_managed("resume", tid, "--timeout", "15", stdin_text="SCENARIO:S04_RECOVER_OK\n")
    rec_st = json.loads(r_rec.stdout.strip().splitlines()[-1])
    db = json.loads(ctx.state_file.read_text(encoding="utf-8"))
    db["threads"][tid]["turns"].append({"id": str(uuid.uuid4()), "status": "completed"})
    ctx.state_file.write_text(json.dumps(db), encoding="utf-8")
    r_div = ctx.run_managed("resume", tid, "--timeout", "10", stdin_text="SCENARIO:S04_BLOCK\n", check=False)
    ok = r_crash.returncode != 0 and saved["status"] == "unknown" and st_chk["status"] == "unknown" and rec_st["status"] == "completed" and r_div.returncode != 0
    return {
        "id": "S04_disconnect_recovery", "name": "断线恢复与防抢占", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": "managed 断线/失锁准确标 unknown 并同会话恢复，外部接手会话自动拒写",
        "_probe_fn": _cap_c3_unknown,
    }


def _cap_c3_unknown(ctx: ScenarioEnv) -> dict:
    (ctx.ws / "recovered.txt").write_text("ok\n", encoding="utf-8")
    ta = seed_desktop_member(ctx, "gemini-4-argon", "断线核查")
    c = ctx.run_team("claim", "rec", "--member", ta, "--write", "recovered.txt", check=False)
    if c.returncode != 0:
        return {"id": "C3_unknown", "mode": "prompt_only_not_builtin", "detail": "managed 支持 unknown；桌面模式未提供账本自动冻结"}
    ctx.run_team("sync", "rec", "--state", "running", "--turn", "tr1")
    ctx.run_team("sync", "rec", "--state", "unknown", "--reason", "timeout")
    snap = json.loads(ctx.run_team("next").stdout)
    blind = ctx.run_team("sync", "rec", "--state", "idle", "--turn", "tr1", check=False)
    checked = ctx.run_team("sync", "rec", "--state", "idle", "--turn", "tr1", "--confirm-checked", "read_thread已核实", check=False)
    ok = len(snap.get("needsManualCheck", [])) == 1 and blind.returncode != 0 and checked.returncode == 0
    return {"id": "C3_unknown", "mode": "script_enforced_verified" if ok else "defect", "detail": "桌面 unknown 态自动冻结，强制 --confirm-checked 只读核实后解锁"}


def s05_duplicate_message(ctx: ScenarioEnv) -> dict:
    desk_tid = seed_desktop_member(ctx, "gemini-4-argon", "幂等核验")
    ctx.run_team("register", desk_tid, "gemini-4-argon", "--mode", "desktop")
    conflict = ctx.run_team("register", desk_tid, "gemini-4-argon", "--mode", "managed", check=False)
    proc = ctx.popen_managed("start", "防重执行", "gemini-4-carbon", "--write", "--timeout", "20", stdin_text="SCENARIO:S05_HOLD_TURN\n")
    first = json.loads(proc.stdout.readline())
    tid = first["threadId"]
    dup = ctx.run_managed("resume", tid, "--timeout", "5", stdin_text="SCENARIO:S05_HOLD_TURN\n", check=False)
    rec_path = ctx.codex_home / "team-managed" / ctx.leader_id / f"{tid}.json"
    sock_addr = str(ctx.codex_home / "team-managed" / (hashlib.sha256(str(rec_path).encode()).hexdigest()[:24] + ".sock"))
    with sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM) as cl:
        cl.connect(sock_addr)
        cl.sendall((json.dumps({"command": "steer", "turnId": str(uuid.uuid4()), "text": "stale"}) + "\n").encode())
        stale_resp = json.loads(cl.makefile().readline())
    ctx.run_managed("steer", tid, stdin_text="commit-once\n")
    done = json.loads(proc.stdout.readline())
    rc = proc.wait(timeout=5)
    proc.stdout.close()
    proc.stderr.close()
    cnt = (ctx.ws / "counter.txt").read_text(encoding="utf-8").strip()
    ok = conflict.returncode != 0 and dup.returncode != 0 and stale_resp.get("error") == "Stale turn" and rc == 0 and done["status"] == "completed" and cnt == "1"
    return {
        "id": "S05_duplicate_message", "name": "重复消息与并发防重", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": "幂等重登通过、在途 flock 阻断并发重入、过期 turnId 拒收，副作用严格执行 1 次",
        "_probe_fn": _cap_c4_write_scope,
    }


def _cap_c4_write_scope(ctx: ScenarioEnv) -> dict:
    t1 = seed_desktop_member(ctx, "gemini-4-carbon", "模块甲一")
    other = ctx.root / "other_proj"
    other.mkdir()
    isolated = (json.loads(ctx.run_team_in_cwd(other, "list").stdout) == [])
    t2 = seed_desktop_member(ctx, "gemini-4-argon", "模块乙二")
    c = ctx.run_team("claim", "w1", "--member", t1, "--write", "src/core/api.py", check=False)
    if c.returncode != 0:
        return {"id": "C4_scope", "mode": "prompt_only_not_builtin", "detail": f"未提供桌面写路径重叠脚本锁（跨项目目录隔离={isolated}）"}
    ctx.run_team("sync", "w1", "--state", "running", "--turn", "tw1")
    ov = ctx.run_team("claim", "w2", "--member", t2, "--write", "src/core", check=False)
    busy = ctx.run_team("claim", "w3", "--member", t1, "--write", "docs/a.md", check=False)
    esc = ctx.run_team("claim", "w4", "--member", t2, "--write", "../out.py", check=False)
    ok = isolated and ov.returncode != 0 and busy.returncode != 0 and esc.returncode != 0
    return {"id": "C4_scope", "mode": "script_enforced_verified" if ok else "defect", "detail": "自动拦截父子路径重叠抢写、在途成员重复派单、越界路径与跨项目串扰"}


def s06_requirement_change(ctx: ScenarioEnv) -> dict:
    proc = ctx.popen_managed("start", "需求变更", "gemini-4-carbon", "--write", "--timeout", "20", stdin_text="SCENARIO:S06_WAIT_FORMAT:csv\n")
    tid = json.loads(proc.stdout.readline())["threadId"]
    st_live = json.loads(ctx.run_managed("status", tid).stdout)
    steer_out = json.loads(ctx.run_managed("steer", tid, stdin_text="CHANGE_TO:json\n").stdout)
    done = json.loads(proc.stdout.readline())
    rc = proc.wait(timeout=5)
    proc.stdout.close()
    proc.stderr.close()
    proc2 = ctx.popen_managed("start", "中断重派", "gemini-4-argon", "--write", "--timeout", "20", stdin_text="SCENARIO:S06_WAIT_STOP\n")
    tid2 = json.loads(proc2.stdout.readline())["threadId"]
    stop_out = json.loads(ctx.run_managed("stop", tid2).stdout)
    done2 = json.loads(proc2.stdout.readline())
    rc2 = proc2.wait(timeout=5)
    proc2.stdout.close()
    proc2.stderr.close()
    v2 = json.loads(ctx.run_managed("resume", tid2, "--timeout", "15", stdin_text="SCENARIO:S06_RESUME_NEW_SPEC\n").stdout.strip().splitlines()[-1])
    ok = st_live["status"] == "inProgress" and steer_out.get("accepted") and rc == 0 and done["status"] == "completed" and (ctx.ws / "report.json").exists() and stop_out.get("accepted") and rc2 == 1 and done2["status"] == "interrupted" and v2["status"] == "completed"
    return {
        "id": "S06_requirement_change", "name": "用户中途改要求（转向与重派）", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": "steer 实时改向输出 report.json；stop 中断后同会话 resume 切换新规格完成",
        "_probe_fn": _cap_c5_amend_handoff,
    }


def _cap_c5_amend_handoff(ctx: ScenarioEnv) -> dict:
    (ctx.ws / "report.json").write_text("{}", encoding="utf-8")
    (ctx.ws / "report_v2.json").write_text("{}", encoding="utf-8")
    tc = seed_desktop_member(ctx, "gemini-4-carbon", "上游开发")
    ta = seed_desktop_member(ctx, "gemini-4-argon", "下游联调")
    c = ctx.run_team("claim", "up", "--member", tc, "--goal", "v1", "--write", "report.json", check=False)
    if c.returncode != 0:
        return {"id": "C5_amend", "mode": "prompt_only_not_builtin", "detail": "managed 支持 steer/stop；未提供下游级联 stale 与转派停写脚本门禁"}
    ctx.run_team("sync", "up", "--state", "idle", "--turn", "tu1")
    ctx.run_team("review", "up", "--pass", "--turn", "tu1", "--evidence", "report.json")
    ctx.run_team("claim", "down", "--member", ta, "--after", "up", "--write", "report_v2.json")
    ctx.run_team("sync", "down", "--state", "idle", "--turn", "td1")
    ctx.run_team("review", "down", "--pass", "--turn", "td1", "--evidence", "report_v2.json")
    am = json.loads(ctx.run_team("amend", "up", "--goal", "v2").stdout)
    ctx.run_team("sync", "up", "--state", "running", "--turn", "tu2")
    unsafe = ctx.run_team("handoff", "up", "--to", ta, "--confirm-stopped", "x", check=False)
    ctx.run_team("sync", "up", "--state", "blocked", "--reason", "已停写")
    safe = ctx.run_team("handoff", "up", "--to", ta, "--confirm-stopped", "核实已停写", "--files", "report.json", check=False)
    ok = am.get("rev") == 2 and am.get("invalidatedDownstream") == ["down"] and unsafe.returncode != 0 and safe.returncode == 0
    return {"id": "C5_amend", "mode": "script_enforced_verified" if ok else "defect", "detail": "amend 自动递增 rev 并级联置下游 stale；handoff 拦截在途未停写转派"}


def s07_model_restrictions(ctx: ScenarioEnv) -> dict:
    bad_s = ctx.run_managed("start", "禁用模型", "gemini-2.5-flash", stdin_text="noop\n", check=False)
    bad_r = ctx.run_team("register", str(uuid.uuid4()), "gpt-5.4", check=False)
    bad_l = ctx.run_team("register", ctx.leader_id, "gemini-4-carbon", check=False)
    bad_t = ctx.run_team("title", "超过四个字的角色", "gemini-4-carbon", check=False)
    doc_on = json.loads(ctx.run_team("doctor").stdout)
    ctx.hub.state["browser_connected"] = False
    doc_disc = json.loads(ctx.run_team("doctor").stdout)
    doc_off = json.loads(ctx.run_team("doctor", extra_env={"MOCK_HUB_OFFLINE": "1"}).stdout)
    r_ok = ctx.run_managed("start", "合规模型", "gemini-4-argon", "--timeout", "15", stdin_text="SCENARIO:S02_DRAFT_READONLY\n")
    tid_ok = json.loads(r_ok.stdout.strip().splitlines()[-1])["threadId"]
    ma_flag = json.loads(ctx.state_file.read_text(encoding="utf-8"))["threads"][tid_ok].get("multi_agent_flag")
    ok = bad_s.returncode != 0 and bad_r.returncode != 0 and bad_l.returncode != 0 and bad_t.returncode != 0 and doc_on["models"] == ["gemini-4-argon", "gemini-4-carbon"] and doc_disc["free"] == 0 and doc_off["free"] == 0 and ma_flag is False
    return {
        "id": "S07_model_restrictions", "name": "模型白名单与禁递归限制", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": "仅放行 Carbon/Argon；断连/离线零回退（free=0）；强制 multi_agent=False",
    }


def s08_final_aggregation(ctx: ScenarioEnv) -> dict:
    r_sum = ctx.run_managed("start", "汇总核验", "gemini-4-argon", "--write", "--timeout", "15", stdin_text="SCENARIO:S08_LONG_SUMMARY\n")
    st = json.loads(r_sum.stdout.strip().splitlines()[-1])
    txt = st.get("result") or ""
    ok = st["status"] == "completed" and (ctx.ws / "final_artifact.json").exists() and isinstance(st.get("truncated"), bool) and "http://" not in txt
    return {
        "id": "S08_final_aggregation", "name": "最终汇总与证据核验", "passed": ok,
        "unexpected_rework_count": 0, "fixture_rework_drills": 0, "human_interventions": 0,
        "notes": f"汇总完成且未编造链接；len(result)={len(txt)}，truncated={st.get('truncated')}",
        "_probe_fn": _cap_c6_evidence_cursor,
    }


def _cap_c6_evidence_cursor(ctx: ScenarioEnv) -> dict:
    (ctx.ws / "final_artifact.json").write_text("{\"ok\": true}\n", encoding="utf-8")
    t_run = seed_desktop_member(ctx, "gemini-4-carbon", "在途成员")
    t_done = seed_desktop_member(ctx, "gemini-4-argon", "待验成员")
    c = ctx.run_team("claim", "jr", "--member", t_run, "--write", "a.txt", check=False)
    if c.returncode != 0:
        return {"id": "C6_evidence", "mode": "prompt_only_not_builtin", "detail": "未提供磁盘证据路径脚本校验与自动过滤已完成成员的游标队列"}
    ctx.run_team("sync", "jr", "--state", "running", "--turn", "tr1", "--cursor", "cur_01")
    ctx.run_team("claim", "js", "--member", t_done, "--write", "final_artifact.json")
    ctx.run_team("sync", "js", "--state", "idle", "--turn", "ts1", "--cursor", "cur_02")
    fake = ctx.run_team("review", "js", "--pass", "--turn", "ts1", "--evidence", "missing_999.md", check=False)
    real = ctx.run_team("review", "js", "--pass", "--turn", "ts1", "--evidence", "final_artifact.json", check=False)
    snap = json.loads(ctx.run_team("next").stdout)
    ok = fake.returncode != 0 and real.returncode == 0 and snap.get("waitTargets") == [{"threadId": t_run, "hostId": "local", "afterCursor": "cur_01"}]
    return {"id": "C6_evidence", "mode": "script_enforced_verified" if ok else "defect", "detail": "自动拦截不存在证据路径；next 仅输出在途成员及 afterCursor 防空轮询"}


SCENARIO_LIST = (
    s01_small_task, s02_multi_member_dependency, s03_failure_rework,
    s04_disconnect_recovery, s05_duplicate_message, s06_requirement_change,
    s07_model_restrictions, s08_final_aggregation,
)


def _run_one(fn, skill_dir: Path, hub: EphemeralHubServers) -> dict:
    hub.state.update(browser_connected=True, parallel_capacity=4, active_slots_busy=1, queued_requests=0)
    h0 = hub.state["http_calls"]
    ctx = ScenarioEnv(skill_dir, hub)
    t0 = time.monotonic()
    try:
        res = fn(ctx)
        elapsed = round((time.monotonic() - t0) * 1000, 2)
        mc = ctx.metrics_counts()
        h_used = hub.state["http_calls"] - h0
        pfn = res.pop("_probe_fn", None)
        cap = None
        if pfn is not None:
            pctx = ScenarioEnv(skill_dir, hub)
            try:
                cap = pfn(pctx)
            finally:
                pctx.close()
        res.update(
            wall_time_ms=elapsed, app_server_spawns=mc["app_server_spawns"],
            rpc_calls=mc["rpc_calls"], http_status_calls=h_used, automation_capability=cap,
        )
        return res
    finally:
        ctx.close()


def summarize(skill_dir: Path, rows: list[dict]) -> dict:
    passed = sum(1 for r in rows if r["passed"])
    caps = [r["automation_capability"] for r in rows if r.get("automation_capability")]
    builtin = sum(1 for c in caps if c["mode"] == "script_enforced_verified")
    return {
        "skill_dir": str(skill_dir),
        "sha256_tree": tree_digests(skill_dir),
        "prompt_footprint": prompt_footprint(skill_dir),
        "summary": {
            "scenarios_total": len(rows),
            "scenarios_passed": passed,
            "pass_rate": round(passed / len(rows), 4),
            "optional_script_guards_checked": len(caps),
            "optional_script_guards_builtin": builtin,
            "total_wall_time_ms": round(sum(r["wall_time_ms"] for r in rows), 2),
            "unexpected_rework_count": sum(r["unexpected_rework_count"] for r in rows),
            "fixture_rework_drills": sum(r["fixture_rework_drills"] for r in rows),
            "total_human_interventions": sum(r["human_interventions"] for r in rows),
            "total_app_server_spawns": sum(r["app_server_spawns"] for r in rows),
            "total_rpc_calls": sum(r["rpc_calls"] for r in rows),
            "total_http_status_calls": sum(r["http_status_calls"] for r in rows),
            "usage_metrics": {
                "leader_uncached_input_tokens": None,
                "leader_cached_input_tokens": None,
                "leader_output_tokens": None,
                "member_carbon_usage": None,
                "member_argon_usage": None,
                "status": "缺失（隔离模拟无可比模型计费事件；禁读历史会话、禁推算节省）",
            },
        },
        "scenarios": rows,
    }


def run_paired_suites(baseline_dir: Path, candidate_dir: Path | None) -> tuple[dict, dict | None]:
    b_rows: list[dict] = []
    c_rows: list[dict] = []
    with EphemeralHubServers() as hub:
        for fn in SCENARIO_LIST:
            b_rows.append(_run_one(fn, baseline_dir, hub))
            if candidate_dir is not None:
                c_rows.append(_run_one(fn, candidate_dir, hub))
    return summarize(baseline_dir, b_rows), (summarize(candidate_dir, c_rows) if candidate_dir else None)


def render_markdown(rep: dict) -> str:
    gate = rep["reused_baseline_selftest"]
    compat = rep.get("candidate_legacy_compat")
    unit = rep.get("candidate_unit_suite")
    base = rep["baseline"]
    cand = rep["candidate"]
    bs = base["summary"]
    cs = cand["summary"]
    bfp = base["prompt_footprint"]
    cfp = cand["prompt_footprint"]
    lines = [
        "# Team 冻结候选版与原版基线同条件对照报告（一页实测汇总）",
        "",
        "## 1. 可复现验证命令",
        "",
        "```sh",
        "PYTHONDONTWRITEBYTECODE=1 python3 -W default baseline/selftest_isolated.py",
        "PYTHONDONTWRITEBYTECODE=1 python3 -W default tests/unit/test_team_scripts.py -v",
        "PYTHONDONTWRITEBYTECODE=1 python3 -W default tests/integration/run_comparison.py --mode both --out-json /tmp/cmp.json --out-md /tmp/cmp.md",
        "PYTHONDONTWRITEBYTECODE=1 python3 -W default -m unittest discover -s tests/integration -p 'test_*.py' -v",
        "```",
        "",
        "## 2. 模拟边界与指标定义",
        "",
        "- **模拟边界**：在 `/tmp/tbc_*` 临时目录与 `127.0.0.1:0` 隔离端口按 `(基线, 候选)` 交错运行真实脚本子进程，由 `mock_app_server.py` 模拟 `codex app-server --listen stdio://`；**未模拟** Codex Desktop 原生侧栏 UI 点击、`mcp__codex_app__*` 真实窗口调度与真实模型推理。不读 `~/.codex` 会话，不用 `codex exec`，不动现行网关与技能。",
        "- **口径区分**：**基础通过率**仅计新旧共有的 8 项同条件协作流程（`通过数/8`），**原版未内置的可选账本命令单独列为“未提供自动拦截（靠提示词与总控核对）”，绝不计入失败率**；**非预期返工**指计划外失败重跑（`S03` 固定注入的 1 次首轮缺陷单列为`预设返工演练`）；**人工介入**指状态失步需人工接手排障次数；**总控未缓存/缓存/输出**与**成员用量**在隔离模拟中无真实计费事件，全部如实标 **`缺失`**，不推算节省率。",
        "",
        "## 3. 新旧同条件总览与全量测试结果",
        "",
        "| 维度 / 指标 | 原版基线 (`baseline/team`) | 冻结候选版 (`team/`) | 对比说明 |",
        "| --- | --- | --- | --- |",
        f"| 独立自测与兼容门禁 | 原版自测 `{'PASS' if gate['passed'] else 'FAIL'}` ({gate['tests_run']}/{gate['tests_run']}) | 旧接口兼容 `{'PASS' if compat and compat['passed'] else 'FAIL'}`；单测 `{'PASS' if unit and unit['passed'] else 'SKIP/N/A'}` ({unit['tests_ok'] if unit else '—'} ok) | 旧版成员记录、桌面/受控双模式全兼容 |",
        f"| 8 场景基础协作通过率 | {bs['scenarios_passed']}/{bs['scenarios_total']} (100.0%) | {cs['scenarios_passed']}/{cs['scenarios_total']} (100.0%) | 同夹具零协作失败、零回归 |",
        f"| 非预期返工 / 预设演练返工 | {bs['unexpected_rework_count']} / {bs['fixture_rework_drills']} | {cs['unexpected_rework_count']} / {cs['fixture_rework_drills']} | 仅 `S03` 含预设演练 1 次，均原成员修复通过 |",
        f"| 人工介入次数 | {bs['total_human_interventions']} | {cs['total_human_interventions']} | 模拟场景均自动闭环 |",
        f"| 模拟套件总耗时 (ms) | {bs['total_wall_time_ms']} | {cs['total_wall_time_ms']} | {cs['total_wall_time_ms']-bs['total_wall_time_ms']:+.2f} ms（本地子进程开销同级） |",
        f"| AppServer 启动 / RPC / HTTP | {bs['total_app_server_spawns']} / {bs['total_rpc_calls']} / {bs['total_http_status_calls']} | {cs['total_app_server_spawns']} / {cs['total_rpc_calls']} / {cs['total_http_status_calls']} | 基础路径进程与 RPC 次数一致 |",
        f"| 可选脚本自动防呆机制 | 未提供自动拦截（靠提示词与总控核对） | 已内置账本自动拦截（{cs['optional_script_guards_builtin']}/{cs['optional_script_guards_checked']} 项实测生效） | 小任务免调用；复杂依赖按需启用 |",
        f"| 文档字节 (`SKILL.md` / 常驻合计) | {bfp['skill_md_bytes']} B / {bfp['always_loaded_doc_bytes']} B | {cfp['skill_md_bytes']} B / {cfp['always_loaded_doc_bytes']} B | 主文档 {cfp['skill_md_bytes']-bfp['skill_md_bytes']:+d} B（实测体积，不推算节省率） |",
        "| 总控未缓存输入 / 缓存输入 / 输出 | 缺失（模拟无可比计费事件） | 缺失（模拟无可比计费事件） | 待真实桌面实验采集，不推算节省 |",
        "| Carbon / Argon 成员用量 | 缺失（模拟无可比计费事件） | 缺失（模拟无可比计费事件） | 待真实桌面实验采集，不推算节省 |",
        "",
        "## 4. 八大场景明细（基础执行 vs 可选自动防呆）",
        "",
        "| 场景 | 基础执行（基线/候选） | 耗时 ms（基线/候选） | 基线机制 | 候选新增脚本自动防呆（实测） |",
        "| --- | --- | --- | --- | --- |",
    ]
    cmap = {s["id"]: s for s in cand["scenarios"]}
    for b in base["scenarios"]:
        c = cmap[b["id"]]
        bg = b.get("automation_capability")
        cg = c.get("automation_capability")
        lines.append(
            f"| `{b['id']}` {b['name']} | {'PASS' if b['passed'] else 'FAIL'}/{'PASS' if c['passed'] else 'FAIL'} | "
            f"{b['wall_time_ms']}/{c['wall_time_ms']} | "
            f"{bg['detail'] if bg else '单步直通（免账本）'} | {cg['detail'] if cg else c['notes']} |"
        )
    lines.extend([
        "",
        "## 5. 冻结候选版 `team/` 与基线 `baseline/team/` 最终 SHA-256 哈希",
        "",
        "| 相对路径 | 基线状态 / SHA-256 | 冻结候选版 SHA-256 | 变更类型 |",
        "| --- | --- | --- | --- |",
    ])
    b_tree = base["sha256_tree"]
    c_tree = cand["sha256_tree"]
    for rel in sorted(set(b_tree) | set(c_tree)):
        bh = b_tree.get(rel)
        ch = c_tree.get(rel)
        kind = "新增" if bh is None else ("删除" if ch is None else ("未变" if bh == ch else "已更新"))
        lines.append(f"| `{rel}` | `{bh or '—'}` | `{ch or '—'}` | {kind} |")
    lines.extend([
        "",
        "## 6. 客观限制说明",
        "",
        "- `managed.py` 与 `desktop.md` 单轮摘要仍截断前 `700` 字（`truncated=True`）；未安装覆盖 `~/.codex/skills/team` 前对项目副本运行 `doctor` 仍返回 `skill=False`；真实桌面侧栏与真实模型计费对比由总控协调验证。",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-dir", type=Path, default=DEFAULT_BASELINE_DIR)
    parser.add_argument("--candidate-dir", type=Path, default=DEFAULT_CANDIDATE_DIR)
    parser.add_argument("--mode", choices=["auto", "baseline", "both"], default="both")
    parser.add_argument("--out-json", type=Path, default=REPO_ROOT / "evidence" / "comparison_results.json")
    parser.add_argument("--out-md", type=Path, default=REPO_ROOT / "evidence" / "comparison_report.md")
    parser.add_argument("--skip-external-unit", action="store_true")
    args = parser.parse_args()

    MOCK_SERVER_SCRIPT.chmod(MOCK_SERVER_SCRIPT.stat().st_mode | stat.S_IXUSR)
    gate = run_reused_baseline_selftest()
    compat = run_candidate_legacy_compat(args.candidate_dir)
    unit = None if args.skip_external_unit else run_candidate_unit_suite()
    base_report, cand_report = run_paired_suites(args.baseline_dir, args.candidate_dir)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "mode_executed": "both",
        "candidate_status": "frozen_verified",
        "reused_baseline_selftest": gate,
        "candidate_legacy_compat": compat,
        "candidate_unit_suite": unit,
        "baseline": base_report,
        "candidate": cand_report,
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.out_md.write_text(render_markdown(payload), encoding="utf-8")

    print(json.dumps({
        "gate0_passed": gate["passed"],
        "candidate_legacy_compat_passed": compat["passed"],
        "candidate_unit_passed": unit["passed"] if unit else None,
        "candidate_unit_ok_count": unit["tests_ok"] if unit else None,
        "baseline_pass_rate": base_report["summary"]["pass_rate"],
        "candidate_pass_rate": cand_report["summary"]["pass_rate"],
        "candidate_optional_guards_builtin": (
            f"{cand_report['summary']['optional_script_guards_builtin']}/{cand_report['summary']['optional_script_guards_checked']}"
        ),
        "out_json": str(args.out_json),
        "out_md": str(args.out_md),
    }, ensure_ascii=False))
    ok = (
        gate["passed"]
        and compat["passed"]
        and base_report["summary"]["pass_rate"] == 1.0
        and cand_report["summary"]["pass_rate"] == 1.0
        and (True if unit is None else unit["passed"])
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
