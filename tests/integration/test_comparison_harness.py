#!/usr/bin/env python3
"""Unit & integration test wrapper verifying the frozen A/B comparison suite."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

THIS_DIR = Path(__file__).resolve().parent
RUNNER = THIS_DIR / "run_comparison.py"

EXPECTED_SCENARIO_IDS = [
    "S01_small_task",
    "S02_multi_member_dependency",
    "S03_failure_rework",
    "S04_disconnect_recovery",
    "S05_duplicate_message",
    "S06_requirement_change",
    "S07_model_restrictions",
    "S08_final_aggregation",
]


class ComparisonHarnessTest(unittest.TestCase):
    def test_frozen_comparison_legacy_compat_and_missing_usage_contract(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="tbh_") as tmp:
            out_dir = Path(tmp)
            out_json = out_dir / "cmp.json"
            out_md = out_dir / "cmp.md"
            res = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER),
                    "--mode",
                    "both",
                    "--skip-external-unit",
                    "--out-json",
                    str(out_json),
                    "--out-md",
                    str(out_md),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            summary_line = json.loads(res.stdout.strip())
            self.assertTrue(summary_line["gate0_passed"])
            self.assertTrue(summary_line["candidate_legacy_compat_passed"])
            self.assertEqual(summary_line["baseline_pass_rate"], 1.0)
            self.assertEqual(summary_line["candidate_pass_rate"], 1.0)
            self.assertEqual(summary_line["candidate_optional_guards_builtin"], "6/6")

            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data["reused_baseline_selftest"]["tests_run"], 4)
            self.assertEqual([s["id"] for s in data["baseline"]["scenarios"]], EXPECTED_SCENARIO_IDS)
            self.assertEqual([s["id"] for s in data["candidate"]["scenarios"]], EXPECTED_SCENARIO_IDS)
            self.assertEqual(data["baseline"]["summary"]["unexpected_rework_count"], 0)
            self.assertEqual(data["candidate"]["summary"]["unexpected_rework_count"], 0)
            self.assertEqual(data["baseline"]["summary"]["fixture_rework_drills"], 1)
            usage = data["baseline"]["summary"]["usage_metrics"]
            self.assertIsNone(usage["leader_uncached_input_tokens"])
            self.assertIsNone(usage["leader_cached_input_tokens"])
            self.assertIsNone(usage["leader_output_tokens"])
            self.assertIsNone(usage["member_carbon_usage"])
            self.assertIsNone(usage["member_argon_usage"])
            md_text = out_md.read_text(encoding="utf-8")
            self.assertIn("缺失", md_text)
            self.assertIn("未提供自动拦截", md_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
