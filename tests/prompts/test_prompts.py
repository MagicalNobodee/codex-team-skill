#!/usr/bin/env python3
"""Self-contained, zero-model, repeatable verification for team/SKILL.md and team/references/desktop.md.

Compares candidate files in team/ directly against immutable snapshots in baseline/team/
without requiring any external /tmp copies, live models, or ~/.codex state.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_DIR = REPO_ROOT / "baseline"
CANDIDATE_SKILL = REPO_ROOT / "skills" / "team" / "SKILL.md"
CANDIDATE_DESKTOP = REPO_ROOT / "skills" / "team" / "references" / "desktop.md"
BASELINE_SKILL = BASELINE_DIR / "team" / "SKILL.md"
BASELINE_DESKTOP = BASELINE_DIR / "team" / "references" / "desktop.md"

EXPECTED_BASELINE_HASHES = {
    "team/SKILL.md": "e2a8d7b9f06769981af2a77bb6b62aee51c4488f6f6ecb1a609eb4ad6228d225",
    "team/references/desktop.md": "d6d4c544eebcb38da7b9c04155f7cdc0d3442e2fb9ef305af6fcbe381dce32c6",
    "team/agents/openai.yaml": "ae94fcf9a23e300dd5bdacf592ececf23f7fe56ea13da96238f5793712b167b4",
    "team/references/managed.md": "af36085841f99c70060178c45abb872c88763d21cc674b71196215bba3b30639",
    "team/scripts/titles.py": "9dda67652f67ebab72c7d4276b70cacaa932a304b87edc71411a58d685ebc4f5",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_member_blockquote(md: str) -> str:
    blocks = [ln for ln in md.splitlines() if ln.startswith("> ")]
    if len(blocks) != 1:
        raise AssertionError(f"Expected 1 member template blockquote, got {len(blocks)}")
    return blocks[0]


def compute_metrics() -> dict:
    orig_skill = BASELINE_SKILL.read_text(encoding="utf-8")
    new_skill = CANDIDATE_SKILL.read_text(encoding="utf-8")
    orig_desk = BASELINE_DESKTOP.read_text(encoding="utf-8")
    new_desk = CANDIDATE_DESKTOP.read_text(encoding="utf-8")

    orig_member = extract_member_blockquote(orig_skill)
    new_member = extract_member_blockquote(new_skill)
    orig_coord = orig_skill.replace(orig_member, "")
    new_coord = new_skill.replace(new_member, "")

    def stat_pair(old_s: str, new_s: str) -> dict:
        ob, nb = len(old_s.encode("utf-8")), len(new_s.encode("utf-8"))
        oc, nc = len(old_s), len(new_s)
        ol, nl = len(old_s.splitlines()), len(new_s.splitlines())
        return {
            "old_chars": oc,
            "new_chars": nc,
            "char_delta_pct": round((nc - oc) / oc * 100, 1),
            "old_bytes": ob,
            "new_bytes": nb,
            "byte_delta_pct": round((nb - ob) / ob * 100, 1),
            "old_lines": ol,
            "new_lines": nl,
        }

    return {
        "skill_full": stat_pair(orig_skill, new_skill),
        "coordinator_only": stat_pair(orig_coord, new_coord),
        "member_template": stat_pair(orig_member, new_member),
        "desktop_ref": stat_pair(orig_desk, new_desk),
        "combined": stat_pair(orig_skill + orig_desk, new_skill + new_desk),
    }


class PromptStreamlineVerification(unittest.TestCase):
    def test_01_baseline_snapshot_integrity(self) -> None:
        if not BASELINE_SKILL.exists():
            self.skipTest("baseline snapshot not present in standalone repo")
        for rel, expected in EXPECTED_BASELINE_HASHES.items():
            self.assertEqual(sha256(BASELINE_DIR / rel), expected, f"Baseline altered: {rel}")

    def test_routes(self) -> None:
        import runpy
        rules = runpy.run_path(str(REPO_ROOT / "skills/team/scripts/titles.py"))
        h, n, c = "gemini-4-helium", "gemini-4-neon", "gemini-4-carbon"
        for mask in range(8):
            active = {m for i,m in enumerate((h,n,c)) if mask & (1 << i)}
            routes = rules["model_routes"](active | {"gemini-4-argon", "gemini-flash"})
            for tier, order in (("default",[n,c]), ("light",[h,n,c]), ("hard",[c])):
                self.assertEqual(routes[tier], [m for m in order if m in active])
        for model, name in ((h,"Helium"),(n,"Neon"),(c,"Carbon"),("gemini-4-argon","Argon")):
            self.assertIn(name, rules["title"]("测试",model))
        self.assertEqual(rules["title"]("团队研发"), "👑 总控 · 团队研发")
        for leader_model in (None, "gpt-5.4", "o3-pro", "claude-4-opus", "gemini-4-carbon"):
            self.assertEqual(rules["title"]("团队研发", leader_model, True), "👑 总控 · 团队研发")
        with self.assertRaises(KeyError):
            rules["title"]("测试", "gpt-5.4", False)

    def test_quality_and_transition(self) -> None:
        skill = CANDIDATE_SKILL.read_text(encoding="utf-8")
        for rule in ("总控亲写提示词", "代表性样品", "免中途审样", "只读查看最终成品",
                     "不能仅凭成员摘要", "复核改动及受影响路径", "Helium"):
            self.assertIn(rule, skill)
        entry = (REPO_ROOT / "skills/team/agents/openai.yaml").read_text(encoding="utf-8")
        self.assertIn("亲审最终成品", entry)
        self.assertIn("allow_implicit_invocation: false", entry)
        managed = (REPO_ROOT / "skills/team/references/managed.md").read_text(encoding="utf-8")
        self.assertIn("start '只读检查' gemini-4-neon", managed)
        self.assertIn("默认只读", managed)

    def test_02_quantitative_length_reduction(self) -> None:
        if not BASELINE_SKILL.exists():
            self.skipTest("baseline snapshot not present in standalone repo")
        m = compute_metrics()
        self.assertLess(m["skill_full"]["new_chars"], m["skill_full"]["old_chars"])
        self.assertLess(m["skill_full"]["new_bytes"], m["skill_full"]["old_bytes"])
        self.assertLessEqual(m["skill_full"]["char_delta_pct"], -30.0)
        self.assertLess(m["coordinator_only"]["new_chars"], m["coordinator_only"]["old_chars"])
        self.assertLessEqual(m["member_template"]["char_delta_pct"], -40.0)
        self.assertLess(m["combined"]["new_chars"], m["combined"]["old_chars"])
        self.assertLessEqual(m["combined"]["byte_delta_pct"], -20.0)

    def test_03_boundaries_links_and_deduplication(self) -> None:
        skill = CANDIDATE_SKILL.read_text(encoding="utf-8")
        desk = CANDIDATE_DESKTOP.read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\nname: team\ndescription: 仅在用户明确点名 $team 时启用。"))

        # Verify all relative reference links in team/SKILL.md resolve to existing files
        rel_links = re.findall(r"\[[^\]]+\]\((references/[^)]+)\)", skill)
        self.assertEqual(set(rel_links), {"references/tasks.md", "references/desktop.md", "references/managed.md"})
        for rel in rel_links:
            self.assertTrue((CANDIDATE_SKILL.parent / rel).is_file(), f"Broken reference link: {rel}")

        # Verify desktop steps were sunk into desktop.md rather than duplicated in SKILL.md
        self.assertNotIn("list_projects", skill)
        self.assertNotIn("wait_threads", skill)
        self.assertNotIn("send_message_to_thread", skill)

        required_skill_phrases = [
            "沿用当前实际总控模型",
            "无推荐模型",
            "无不一致警告",
            "👑 总控 · 团队研发",
            "gemini-4-carbon",
            "gemini-4-argon",
            "Flash",
            "codex exec",
            "spawn_agent",
            "递归派人",
            "静默换模",
            "付费 API 回退",
            "总控零项目执行",
            "继续 / 修好 / 你来处理",
            "python3 ~/.codex/skills/team/scripts/team.py doctor",
            "python3 ~/.codex/skills/team/scripts/team.py list",
            "python3 ~/.codex/skills/team/scripts/team.py title",
            "mcp__codex_app__set_thread_title",
            "小任务零新增步骤",
            "允许按需查下方桌面",
            "最小阻塞接口",
            "依赖解除续派",
            "原责任人差量返工",
            "必先确认原成员已停写",
            "已送达、执行中、阻塞、待验、已验证",
            "游标长超时",
            "短报状态",
            "未跑写未运行",
            "统计数字",
            "上线地址",
            "独立核验",
            "未部署明写未部署",
            "缓存输入",
            "未缓存输入",
        ]
        for phrase in required_skill_phrases:
            self.assertIn(phrase, skill, f"Missing required SKILL.md boundary/mechanism: {phrase}")

        required_desk_phrases = [
            "list_projects",
            "python3 ~/.codex/skills/team/scripts/team.py register",
            "timeoutMs:120000",
            "afterCursor",
            "latestTurn.id",
            "prevTurn",
            "expectTurn",
            "turnLimit:2, maxOutputCharsPerItem:1000, includeOutputs:false",
            "slice(0,700)",
            "list_threads",
            "completed",
            "归档",
        ]
        for phrase in required_desk_phrases:
            self.assertIn(phrase, desk, f"Missing required desktop.md rule: {phrase}")

    def test_04_desktop_js_snippets_vm_execution(self) -> None:
        desk = CANDIDATE_DESKTOP.read_text(encoding="utf-8")
        blocks = re.findall(r"```js\n(.*?)\n```", desk, flags=re.S)
        self.assertEqual(len(blocks), 3)

        node_driver = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const [bCreate, bWait, bSend] = JSON.parse(process.argv.at(1));

(async () => {
  const runSnippet = async (code, ctx) => {
    let out;
    const sandbox = { ...ctx, text: (v) => { out = v; }, Promise, Set, Error, JSON, String };
    await vm.runInNewContext(`(async () => {\n${code}\n})()`, sandbox);
    return out;
  };

  const routes={light:['gemini-4-helium'],default:['gemini-4-neon'],hard:['gemini-4-carbon']};
  for (const model of ['gemini-flash', 'gemini-4-argon', 'gemini-4-helium','gemini-4-carbon']) {
    await assert.rejects(() => runSnippet(bCreate, {
    projectId: 'p1', tag: 'd0474b', routes,
    jobs: [{ role: '测试', model, title: 'x', prompt: 'hi' }],
    tools: {},
    }), /模型不符合当前派单顺序/);
  }

  // (b) create_thread returns only threadId/hostId/instructions (no turnId)
  const created = await runSnippet(bCreate, {
    projectId: 'p1', tag: 'd0474b', routes,
    jobs: [
      { role: '接口先验', model: 'gemini-4-neon', title: '🟣 Team · 接口先验 (Neon)', prompt: 'build' },
      { role: '独立核验', tier:'hard', model: 'gemini-4-carbon', title: '🔵 Team · 独立核验 (Carbon)', prompt: 'verify' },
      { role: '资料整理', tier:'light', model: 'gemini-4-helium', title: '🟡 Team · 资料整理 (Helium)', prompt: 'sort' },
    ],
    tools: {
      mcp__codex_app__create_thread: async (args) => {
        assert.ok(args.prompt.startsWith('[Team d0474b] '));
        return { isError: false, content: [{ text: JSON.stringify({
          threadId: 'tid-' + args.title, hostId: 'local', instructions: 'open thread'
        }) }] };
      }
    }
  });
  assert.equal(created.length, 3);
  assert.notEqual(created[0].threadId, created[1].threadId);
  assert.equal(created[0].turnId, undefined);
  assert.equal(created[0].instructions, 'open thread');

  // (c) First-round wait_threads extracts turnId from latestTurn.id + 700-char cap + 120000ms timeout
  let usedTimeout = 0;
  const pollsFirst = await runSnippet(bWait, {
    targets: [{ threadId: 't1', hostId: 'local' }],
    tools: {
      mcp__codex_app__wait_threads: async (args) => {
        usedTimeout = args.timeoutMs;
        return { isError: false, content: [{ text: JSON.stringify({ polls: [{
          thread: { id: 't1', status: 'idle' }, cursor: 'cur-1',
          latestTurn: { id: 'turn-1', status: 'completed' },
          latestAssistantMessage: { turnId: 'turn-1', text: 'X'.repeat(750) },
          latestToolMarker: { status: 'done' }
        }] }) }] };
      }
    }
  });
  assert.equal(usedTimeout, 120000);
  assert.equal(pollsFirst[0].turnId, 'turn-1');
  assert.equal(pollsFirst[0].cursor, 'cur-1');
  assert.equal(pollsFirst[0].reply.length, 700);
  assert.equal(pollsFirst[0].truncated, true);

  // (d) Stale turn guard via prevTurn AND expectTurn
  const pollsPrevBlocked = await runSnippet(bWait, {
    targets: [{ threadId: 't1', hostId: 'local', afterCursor: 'cur-1' }],
    prevTurn: { t1: 'turn-1' },
    tools: {
      mcp__codex_app__wait_threads: async () => ({
        isError: false, content: [{ text: JSON.stringify({ polls: [{
          thread: { id: 't1', status: 'running' }, cursor: 'cur-2',
          latestTurn: { id: 'turn-1', status: 'completed' },
          latestAssistantMessage: { turnId: 'turn-1', text: 'OLD_REPLY' }
        }] }) }]
      })
    }
  });
  assert.equal(pollsPrevBlocked[0].reply, undefined);

  const pollsExpectMatched = await runSnippet(bWait, {
    targets: [{ threadId: 't1', hostId: 'local', afterCursor: 'cur-2' }],
    prevTurn: { t1: 'turn-1' },
    expectTurn: { t1: 'turn-2' },
    tools: {
      mcp__codex_app__wait_threads: async () => ({
        isError: false, content: [{ text: JSON.stringify({ polls: [{
          thread: { id: 't1', status: 'idle' }, cursor: 'cur-3',
          latestTurn: { id: 'turn-2', status: 'completed' },
          latestAssistantMessage: { turnId: 'turn-2', text: 'NEW_DELTA_OK' }
        }] }) }]
      })
    }
  });
  assert.equal(pollsExpectMatched[0].reply, 'NEW_DELTA_OK');

  // (d2) In-turn steering stop-write: returned turnId matches active turn-1 via expectTurn without forcing turn-2
  const pollsSteeredStop = await runSnippet(bWait, {
    targets: [{ threadId: 't1', hostId: 'local', afterCursor: 'cur-3' }],
    prevTurn: { t1: 'turn-1' },
    expectTurn: { t1: 'turn-1' },
    tools: {
      mcp__codex_app__wait_threads: async () => ({
        isError: false, content: [{ text: JSON.stringify({ polls: [{
          thread: { id: 't1', status: 'idle' }, cursor: 'cur-4',
          latestTurn: { id: 'turn-1', status: 'completed' },
          latestAssistantMessage: { turnId: 'turn-1', text: '已在安全位置停写 team/SKILL.md，未动其他文件' }
        }] }) }]
      })
    }
  });
  assert.match(pollsSteeredStop[0].reply, /停写/);

  // (e) Follow-up / delta rework model & host enforcement
  await assert.rejects(() => runSnippet(bSend, {
    members: [{ threadId: 't1', mode: 'desktop', model: 'gemini-4-carbon' }],
    current: { id: 't1', hostId: 'local', model: 'gemini-4-argon' },
    prompt: 'delta', tools: {}
  }), /不符/);

  const sentOk = await runSnippet(bSend, {
    members: [{ threadId: 't1', mode: 'desktop', model: 'gemini-4-carbon' }],
    current: { id: 't1', hostId: 'local', model: 'gemini-4-carbon' },
    prompt: 'delta rework',
    tools: {
      mcp__codex_app__send_message_to_thread: async (args) => {
        assert.equal(args.model, 'gemini-4-carbon');
        return { isError: false, content: [{ text: JSON.stringify({ turnId: 'turn-2' }) }] };
      }
    }
  });
  assert.equal(sentOk.turnId, 'turn-2');
})();
"""
        subprocess.run(["node", "-e", node_driver, json.dumps(blocks)], check=True)

    def test_05_leader_autonomy_and_model_agnostic_guards(self) -> None:
        skill = CANDIDATE_SKILL.read_text(encoding="utf-8")
        desk = CANDIDATE_DESKTOP.read_text(encoding="utf-8")
        member = extract_member_blockquote(skill)

        active_paths = list((REPO_ROOT / "skills" / "team").rglob("*")) + [
            REPO_ROOT / "README.md",
            REPO_ROOT / "research" / "leader-quality.md",
        ]
        for p in active_paths:
            if p.is_file() and "__pycache__" not in p.parts:
                txt = p.read_text(encoding="utf-8")
                self.assertIsNone(
                    re.search(r"astra|official-gpt|-sol\b", txt, flags=re.I),
                    f"Unexpected hardcoded leader model alias in {p}",
                )

        required_autonomy_rules = (
            "默认放手到交付",
            "安全风险及时止损",
            "按新证据与干预收益决定",
            "现在纠偏比等交付代价低",
            "发改变决策的差量，不把纠偏当停工",
            "不按时长、读文件数、等待超时或求省 token 催停",
            "阻塞只交最小依赖，独立工作继续",
            "高代价决策",
            "只暂停受影响扩展",
            "真停写须写明理由与恢复条件",
            "常规单不设默认交样",
            "禁加“尽快”等催报催停词",
            "禁无信号反复读成员历史",
            "不重复上下文",
            "短报不减工作",
            "总控看原件",
        )
        for phrase in required_autonomy_rules:
            self.assertIn(phrase, skill, f"Missing autonomy/anti-nagging rule: {phrase}")
        self.assertEqual(skill.count("暂停受影响扩展"), 1)

        for forbidden_template_word in ("先交", "样品", "尽快"):
            self.assertNotIn(forbidden_template_word, member)
        self.assertIn("受阻只报最小卡点，独立工作继续", member)

        for desk_rule in (
            "续等不催停",
            "无新报错或关键截断禁反复调 `read_thread`",
            "用户指令与安全止损优先",
            "实质偏航/重复同错",
            "真实下游被卡",
            "现在纠偏比等交付代价低",
            "发改变决策的差量，不把纠偏当停工",
            "因【理由】在安全位置停写【范围】",
            "待【恢复条件】再续",
            "按返回 `turnId`（可能在原轮转向）核 `completed` 与明确停写回执",
        ):
            self.assertIn(desk_rule, desk, f"Missing desktop anti-nagging/stop-write rule: {desk_rule}")
        self.assertNotIn("尽快", desk)
        self.assertNotIn("等新轮次", desk)


if __name__ == "__main__":
    if "--metrics" in sys.argv:
        print(json.dumps(compute_metrics(), ensure_ascii=False, indent=2))
        sys.exit(0)
    unittest.main(verbosity=2)
