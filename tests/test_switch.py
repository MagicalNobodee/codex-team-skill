#!/usr/bin/env python3
"""Re-runnable unit & fault-injection test suite for tools/switch.py.

Runs strictly inside isolated TemporaryDirectory instances without touching
~/.codex/skills/team or the workspace team/ directory.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "tools"))

import switch  # noqa: E402

SKILLS_TEAM = PROJECT_ROOT / "skills" / "team"
BASELINE_TEAM = (
    PROJECT_ROOT / "baseline" / "team"
    if (PROJECT_ROOT / "baseline" / "team").exists()
    else SKILLS_TEAM
)


class SwitchSafetyTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._old_env = os.environ.get("TEAM_SWITCH_TEST_SANDBOX")
        os.environ["TEAM_SWITCH_TEST_SANDBOX"] = "1"
        self.tmp = tempfile.TemporaryDirectory(prefix="test_switch_")
        self.root = Path(self.tmp.name).resolve()
        self.target = self.root / "live" / "team"
        self.cand = self.root / "candidate" / "team"
        self.backup_root = self.root / "backups"
        self.v1_manifest = self.root / "manifests" / "v1_target.json"
        self.cand_manifest = self.root / "manifests" / "cand_v2.json"

        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.cand.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(BASELINE_TEAM, self.target)
        # Make pre-install target distinct from raw baseline to prove rollback restores snapshot
        (self.target / "references" / "pre_install_only.md").write_text(
            "pre-install snapshot content\n", encoding="utf-8"
        )

        shutil.copytree(BASELINE_TEAM, self.cand)
        (self.cand / "SKILL.md").write_text(
            (self.cand / "SKILL.md").read_text(encoding="utf-8") + "\n<!-- candidate v2 -->\n",
            encoding="utf-8",
        )
        (self.cand / "scripts" / "new_feature.py").write_text(
            "# new candidate feature\n", encoding="utf-8"
        )

        switch.cmd_manifest(
            argparse.Namespace(source=str(self.target), output=str(self.v1_manifest), apply=True)
        )
        switch.cmd_manifest(
            argparse.Namespace(source=str(self.cand), output=str(self.cand_manifest), apply=True)
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()
        if self._old_env is None:
            os.environ.pop("TEAM_SWITCH_TEST_SANDBOX", None)
        else:
            os.environ["TEAM_SWITCH_TEST_SANDBOX"] = self._old_env

    def _install_ns(self, apply: bool = True, backup_root: Path | None = None) -> argparse.Namespace:
        return argparse.Namespace(
            target=str(self.target),
            candidate=str(self.cand),
            expected_target_manifest=str(self.v1_manifest),
            candidate_manifest=str(self.cand_manifest),
            backup_root=str(backup_root or self.backup_root),
            apply=apply,
        )

    def _rollback_ns(self, apply: bool = True, backup_id: str | None = None) -> argparse.Namespace:
        return argparse.Namespace(
            target=str(self.target),
            backup_root=str(self.backup_root),
            backup_id=backup_id,
            apply=apply,
        )

    def test_01_default_read_only_and_reject_tmp_backup(self) -> None:
        res = switch.cmd_install(self._install_ns(apply=False))
        self.assertTrue(res["dry_run"])
        self.assertFalse(self.backup_root.exists())
        self.assertTrue((self.target / "references" / "pre_install_only.md").exists())

        os.environ.pop("TEAM_SWITCH_TEST_SANDBOX", None)
        with self.assertRaisesRegex(switch.SwitchError, "禁止放在 /tmp 下"):
            switch.cmd_install(self._install_ns(apply=False, backup_root=Path("/tmp/illegal_backup")))

    def test_02_reject_post_precheck_parallel_change_and_preserve_unknown_file(self) -> None:
        """If a parallel file is added or modified AFTER pre-check, install must abort,
        restore the moved target directory intact, and NEVER delete the newly injected file.
        """
        injected_file = self.target / "references" / "late_parallel_work.md"

        def inject_after_precheck() -> None:
            injected_file.write_text("important parallel edit after precheck\n", encoding="utf-8")

        with self.assertRaisesRegex(switch.SwitchError, "移出后原目标目录二次校验"):
            switch.cmd_install(
                self._install_ns(apply=True),
                hooks={"after_precheck_before_move": inject_after_precheck},
            )

        # Target must still exist, have its original files, AND keep the late injected file!
        self.assertTrue(self.target.is_dir())
        self.assertTrue(injected_file.is_file())
        self.assertEqual(
            injected_file.read_text(encoding="utf-8"),
            "important parallel edit after precheck\n",
        )
        self.assertFalse((self.target / "scripts" / "new_feature.py").exists())

    def test_03_mid_staging_or_swap_failure_leaves_no_half_install(self) -> None:
        """Simulated failure during staging or before final swap must never leave a half-installed target."""
        def fail_mid_staging() -> None:
            raise switch.SwitchError("模拟同级暂存复制中途异常")

        with self.assertRaisesRegex(switch.SwitchError, "模拟同级暂存复制中途异常"):
            switch.cmd_install(
                self._install_ns(apply=True),
                hooks={"mid_staging": fail_mid_staging},
            )
        self.assertTrue((self.target / "references" / "pre_install_only.md").is_file())
        self.assertFalse((self.target / "scripts" / "new_feature.py").exists())

        def fail_after_swap() -> None:
            raise switch.SwitchError("模拟切换后验证异常触发自动回滚")

        with self.assertRaisesRegex(switch.SwitchError, "模拟切换后验证异常触发自动回滚"):
            switch.cmd_install(
                self._install_ns(apply=True),
                hooks={"after_final_swap": fail_after_swap},
            )
        # Must have atomically rolled back to moved_old_dir!
        self.assertTrue((self.target / "references" / "pre_install_only.md").is_file())
        self.assertFalse((self.target / "scripts" / "new_feature.py").exists())

    def test_04_install_and_rollback_with_post_precheck_parallel_protection(self) -> None:
        """Full install -> reject rollback if parallel change injected after pre-check (preserving it)
        -> clean rollback restores exact pre-install snapshot.
        """
        inst_res = switch.cmd_install(self._install_ns(apply=True))
        self.assertEqual(inst_res["status"], "installed")
        self.assertTrue((self.target / "scripts" / "new_feature.py").is_file())
        self.assertFalse((self.target / "references" / "pre_install_only.md").exists())

        # Inject a parallel file AFTER rollback pre-check; verify rollback aborts and preserves it!
        late_rb_file = self.target / "scripts" / "parallel_hotfix.py"

        def inject_during_rollback() -> None:
            late_rb_file.write_text("# hotfix added right after rollback precheck\n", encoding="utf-8")

        with self.assertRaisesRegex(switch.SwitchError, "移出后原目标目录二次校验"):
            switch.cmd_rollback(
                self._rollback_ns(apply=True),
                hooks={"after_precheck_before_move": inject_during_rollback},
            )
        self.assertTrue(late_rb_file.is_file())
        self.assertTrue((self.target / "scripts" / "new_feature.py").is_file())

        # Remove the parallel file and perform clean rollback
        late_rb_file.unlink()
        rb_res = switch.cmd_rollback(self._rollback_ns(apply=True))
        self.assertEqual(rb_res["status"], "rolled_back")
        self.assertFalse((self.target / "scripts" / "new_feature.py").exists())
        self.assertEqual(
            (self.target / "references" / "pre_install_only.md").read_text(encoding="utf-8"),
            "pre-install snapshot content\n",
        )

    def test_05_mutex_lock_and_index_symlink_protection(self) -> None:
        """Verify concurrent lock rejection and symlink protection on latest_backup.json / lockfile."""
        lock_path = self.target.parent / ".team_switch.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaisesRegex(switch.SwitchError, "检测到并发切换正在进行"):
                switch.cmd_install(self._install_ns(apply=True))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Symlinked latest_backup.json must be rejected on install and rollback
        self.backup_root.mkdir(parents=True, exist_ok=True)
        latest_link = self.backup_root / "latest_backup.json"
        latest_link.symlink_to(self.root / "outside.json")
        with self.assertRaisesRegex(switch.SwitchError, "符号链接"):
            switch.cmd_install(self._install_ns(apply=True))
        with self.assertRaisesRegex(switch.SwitchError, "符号链接"):
            switch.cmd_rollback(self._rollback_ns(apply=False))


    def test_06_frozen_candidate_full_isolated_install_and_rollback(self) -> None:
        """End-to-end isolated install & rollback under a temporary HOME/.codex/skills/team path."""
        real_cand = SKILLS_TEAM
        historical_cand_manifest = PROJECT_ROOT / "baseline" / "CANDIDATE_MANIFEST.json"
        real_base_manifest = PROJECT_ROOT / "baseline" / "MANIFEST.json"
        cur_cand_manifest = self.root / "manifests" / "current_candidate.json"
        mf_res = switch.cmd_manifest(
            argparse.Namespace(source=str(real_cand), output=str(cur_cand_manifest), apply=True)
        )
        self.assertEqual(mf_res["manifest"]["total_files"], 9)

        fake_home = self.root / "fake_home"
        mock_live = fake_home / ".codex" / "skills" / "team"
        mock_live.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(BASELINE_TEAM, mock_live)
        if not real_base_manifest.exists():
            real_base_manifest = self.root / "manifests" / "generated_base.json"
            switch.cmd_manifest(
                argparse.Namespace(source=str(mock_live), output=str(real_base_manifest), apply=True)
            )
        e2e_backups = self.root / "frozen_e2e_backups"

        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(fake_home)
        try:
            # Target == ~/.codex/skills itself must still be rejected
            with self.assertRaisesRegex(switch.SwitchError, "受保护的顶层路径"):
                switch.cmd_install(
                    argparse.Namespace(
                        target=str(fake_home / ".codex" / "skills"),
                        candidate=str(real_cand),
                        expected_target_manifest=str(real_base_manifest),
                        candidate_manifest=str(cur_cand_manifest),
                        backup_root=str(e2e_backups),
                        apply=False,
                    )
                )

            if historical_cand_manifest.exists():
                # Stale historical candidate manifest must be rejected on evolved team/
                with self.assertRaisesRegex(switch.SwitchError, "候选目录 与 候选清单 不一致"):
                    switch.cmd_install(
                        argparse.Namespace(
                            target=str(mock_live),
                            candidate=str(real_cand),
                            expected_target_manifest=str(real_base_manifest),
                            candidate_manifest=str(historical_cand_manifest),
                            backup_root=str(e2e_backups),
                            apply=False,
                        )
                    )

            # 1. Read-only check against current verified candidate manifest
            chk = switch.cmd_check(
                argparse.Namespace(
                    target=str(mock_live),
                    candidate=str(real_cand),
                    expected_target_manifest=str(real_base_manifest),
                    candidate_manifest=str(cur_cand_manifest),
                )
            )
            self.assertTrue(chk["target_matches_baseline"])
            self.assertTrue(chk["candidate_vs_candidate_manifest"]["matches"])

            # 2. Isolated install (--apply) under ~/.codex/skills/team
            inst = switch.cmd_install(
                argparse.Namespace(
                    target=str(mock_live),
                    candidate=str(real_cand),
                    expected_target_manifest=str(real_base_manifest),
                    candidate_manifest=str(cur_cand_manifest),
                    backup_root=str(e2e_backups),
                    apply=True,
                )
            )
            self.assertEqual(inst["status"], "installed")
            self.assertEqual(inst["files_count"], 9)
            installed_chk = switch.cmd_check(
                argparse.Namespace(
                    target=str(mock_live),
                    candidate=str(real_cand),
                    expected_target_manifest=str(cur_cand_manifest),
                    candidate_manifest=str(cur_cand_manifest),
                )
            )
            self.assertTrue(installed_chk["target_matches_baseline"])

            # 3. Isolated rollback (--apply) and verify 7/7 baseline match
            rb = switch.cmd_rollback(
                argparse.Namespace(
                    target=str(mock_live),
                    backup_root=str(e2e_backups),
                    backup_id=None,
                    apply=True,
                )
            )
            self.assertEqual(rb["status"], "rolled_back")
            self.assertEqual(rb["restored_files_count"], 7)
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

        post_chk = switch.cmd_check(
            argparse.Namespace(
                target=str(mock_live),
                candidate=str(real_cand),
                expected_target_manifest=str(real_base_manifest),
                candidate_manifest=str(cur_cand_manifest),
            )
        )
        self.assertTrue(post_chk["target_matches_baseline"])
        self.assertTrue(post_chk["candidate_vs_candidate_manifest"]["matches"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
