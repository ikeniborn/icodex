#!/usr/bin/env python3
"""Comprehensive tests for icodex Delivery Flow `--flow-auto` orchestrator."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FLOW_AUTO_DIR = ROOT / "lib" / "flow_auto"
if str(FLOW_AUTO_DIR) not in sys.path:
    sys.path.insert(0, str(FLOW_AUTO_DIR))

import autopilot as ap  # noqa: E402


class TestIcodexFlowAuto(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "project"
        self.state_dir = Path(self.tmp.name) / "flow_auto_state"
        self.root.mkdir(parents=True, exist_ok=True)

    def test_e2e_app_server_loop_with_00_pause_parallel_audit_fix_loop_and_hard_stop_before_04(self) -> None:
        # 1. Start at stage 00 -> execute_run runs 00 (read-only) and PAUSES at awaiting_research_approval
        st = ap.start_run(
            state_dir=self.state_dir,
            target_root=self.root,
            topic="orders-retry-engine",
            entry_stage="00",
            contour="PROD",
            mode="Full",
            problem_statement="Fix flaky retries on DEV",
        )
        self.assertTrue(st["ok"], st)
        self.assertTrue(st["title"].startswith("[AUTO] [00-research #1]"))
        run_id = st["run_id"]

        seen_calls: list[tuple[str, str, str]] = []  # (stage, sandbox, angle)
        audit_round = {"n": 0}

        def fake_runner(*, binary, target_root, prompt, schema, sandbox="read-only", model="", effort="", extra_env=None):
            env = dict(extra_env or {})
            stage = env.get("ICODEX_FLOW_AUTO_STAGE", "")
            angle = env.get("ICODEX_FLOW_AUTO_ANGLE", "")
            seen_calls.append((stage, sandbox, angle))
            # NEVER called for stage 04!
            self.assertNotEqual(stage, "04")
            if angle:
                # Parallel read-only audit angles!
                self.assertEqual(sandbox, "read-only")
                if audit_round["n"] == 0 and angle == "business_and_e2e":
                    return {
                        "angle": angle,
                        "status": "failed",
                        "blocking_findings": [{
                            "severity": "high",
                            "module": "ui.js",
                            "summary": "Badge shows NaN on 0 attempts",
                            "evidence": "GET /dev/orders/42 -> attempts=0",
                            "target_topic": "orders-retry-ui",
                            "fingerprint": "badge-nan-zero",
                        }],
                        "backlog_items": ["Tooltip spacing (Low)"],
                        "deferred_checks": [],
                        "summary": "Found NaN badge bug",
                    }
                return {
                    "angle": angle,
                    "status": "passed",
                    "blocking_findings": [],
                    "backlog_items": [],
                    "deferred_checks": ["Monitor 24h prod retry rate"],
                    "release_mode_hint": "backport",
                    "summary": "Clean",
                }
            if stage == "00":
                self.assertEqual(sandbox, "read-only")
                return {
                    "stage": "00",
                    "gate": "Research Ready",
                    "business_goal": "Zero dropped orders on upstream 503",
                    "tasks": [
                        {"topic": "orders-retry-worker", "title": "Worker backoff", "mode": "Full"},
                        {"topic": "orders-retry-ui", "title": "UI badge", "mode": "Lite"},
                    ],
                    "summary": "Research complete.",
                }
            if stage == "01":
                self.assertEqual(sandbox, "workspace-write")
                return {"stage": "01", "gate": "Review Ready", "mr_id": f"!{len(seen_calls)}", "commit_sha": f"sha{len(seen_calls):04d}", "summary": "Implemented"}
            if stage == "02":
                return {"stage": "02", "gate": "DEV Ready", "summary": "Reviewed"}
            if stage == "03":
                return {"stage": "03", "gate": "DEV Task Accepted", "summary": "Accepted on DEV"}
            if stage == "05":
                if audit_round["n"] == 0:
                    audit_round["n"] += 1
                    self.assertIn("badge-nan-zero", prompt)
                    return {
                        "stage": "05",
                        "gate": "DEV Audit Failed",
                        "blocking_findings": [{
                            "severity": "high",
                            "module": "ui.js",
                            "summary": "Badge shows NaN on 0 attempts",
                            "target_topic": "orders-retry-ui",
                            "fingerprint": "badge-nan-zero",
                        }],
                        "summary": "Verified NaN bug on DEV",
                    }
                return {
                    "stage": "05",
                    "gate": "DEV Audit Passed",
                    "release_mode": "backport",
                    "backlog_items": ["Tooltip spacing (Low)"],
                    "summary": "All DEV checks green; Runbook ready",
                }
            raise AssertionError(f"Unexpected stage={stage}")

        # Execute before approval -> MUST stop at awaiting_research_approval after stage 00
        res_p = ap.execute_run(
            state_dir=self.state_dir,
            run_id=run_id,
            binary=Path("/bin/false"),
            target_root=self.root,
            turn_runner=fake_runner,
        )
        self.assertTrue(res_p["ok"], res_p)
        self.assertEqual(res_p["status"], "awaiting_research_approval")
        self.assertEqual(len(seen_calls), 1)
        self.assertEqual(seen_calls[0][0], "00")

        # Premature advance before approval MUST fail closed
        bad_adv = ap.advance_run(state_dir=self.state_dir, run_id=run_id, stage_result={"stage": "01", "gate": "Review Ready", "summary": "x"})
        self.assertFalse(bad_adv["ok"])
        self.assertEqual(bad_adv["error"], "run_awaiting_research_approval_use_approve_or_resume")

        # User approves plan -> autonomous loop runs Task 1, Task 2, Parallel Audit #1 (fails), Fix Task, Parallel Audit #2 (passes) -> HARD STOP prod_ready!
        app_res = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=run_id, note="Approved")
        self.assertTrue(app_res["ok"], app_res)
        self.assertEqual(app_res["action"], "approve_research_and_launch_01")
        self.assertTrue(app_res["title"].startswith("[AUTO] [01-task #"))

        final_res = ap.execute_run(
            state_dir=self.state_dir,
            run_id=run_id,
            binary=Path("/bin/false"),
            target_root=self.root,
            turn_runner=fake_runner,
        )
        self.assertTrue(final_res["ok"], final_res)
        self.assertEqual(final_res["status"], "prod_ready")
        self.assertEqual(final_res["action"], "stop_prod_ready")
        self.assertTrue(final_res["title"].startswith("[AUTO] [04-prod #"))
        self.assertEqual(final_res["prod_handoff"]["next_command"], "$flow-04-prod")
        self.assertEqual(len(final_res["prod_handoff"]["merged_changes"]), 3)
        # Verify 3 parallel read-only audit angles ran TWICE (6 angle calls) and stage 04 NEVER executed
        angle_calls = [c for c in seen_calls if c[2]]
        self.assertEqual(len(angle_calls), 6)
        self.assertTrue(all(c[1] == "read-only" for c in angle_calls))
        self.assertFalse(any(c[0] == "04" for c in seen_calls))

    def test_dev_only_closes_cleanly_without_prod(self) -> None:
        st = ap.start_run(state_dir=self.state_dir, target_root=self.root, topic="dev-only-fix", entry_stage="01", contour="DEV-only", mode="Lite", enable_parallel_audit=False)
        rid = st["run_id"]
        for sr in (
            {"stage": "01", "gate": "Review Ready", "mr_id": "!10", "commit_sha": "aaa", "summary": "ok"},
            {"stage": "02", "gate": "DEV Ready", "summary": "ok"},
            {"stage": "03", "gate": "DEV Task Accepted", "summary": "ok"},
        ):
            r = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result=sr)
            self.assertTrue(r["ok"], r)
        fin = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result={"stage": "05", "gate": "DEV Audit Passed", "summary": "ok"})
        self.assertTrue(fin["ok"], fin)
        self.assertEqual(fin["action"], "closed_dev")
        self.assertEqual(fin["status"], "closed_dev")

    def test_circuit_breakers_hard_ban_04_idempotency_permissions_secrets_and_fail_closed_audit(self) -> None:
        # 1. Secret rejection
        with self.assertRaises(ValueError):
            ap.start_run(state_dir=self.state_dir, target_root=self.root, topic="sec-test", problem_statement="Bearer secret_token_123456789")

        # 2. Permissions 0600/0700 + symlink refusal + hard ban on stage 04
        st = ap.start_run(state_dir=self.state_dir, target_root=self.root, topic="breaker-case", entry_stage="01", max_task_fix_rounds=2, max_repeat_bug_count=2, max_total_tokens=100_000)
        rid = st["run_id"]
        rp = Path(st["run_path"])
        self.assertEqual(stat.S_IMODE(rp.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(rp.parent.stat().st_mode), 0o700)
        bad04 = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result={"stage": "04", "gate": "PROD: Success", "summary": "x"})
        self.assertFalse(bad04["ok"])
        self.assertIn("invalid_or_forbidden_stage:04", bad04["error"])

        # 3. Repeat bug 2x -> immediate escalation + resume with stage override (forbids 04)
        a1 = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result={"stage": "01", "gate": "Review Not Ready", "blocking_findings": [{"severity": "high", "module": "a.py", "summary": "Null pointer!"}], "summary": "f1"})
        self.assertEqual(a1["action"], "retry_task_01")
        # Forward/retry idempotency check
        a1_dup = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result={"stage": "01", "gate": "Review Not Ready", "blocking_findings": [{"severity": "high", "module": "a.py", "summary": "Null pointer!"}], "summary": "f1"})
        self.assertTrue(a1_dup["reused"])
        a2 = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result={"stage": "01", "gate": "Review Not Ready", "commit_sha": "222", "blocking_findings": [{"severity": "high", "module": "a.py", "summary": "null pointer"}], "summary": "f2"})
        self.assertEqual(a2["action"], "escalate")
        self.assertEqual(a2["escalation"]["code"], "repeat_bug_detected")
        bad_res04 = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=rid, stage_override="04")
        self.assertFalse(bad_res04["ok"])
        self.assertEqual(bad_res04["error"], "autopilot_prod_stage_04_forbidden")
        ok_res = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=rid, stage_override="01", reset_repeat_bugs=True, extend_task_rounds=2)
        self.assertTrue(ok_res["ok"], ok_res)

        # 4. Token budget + auto-extend on resume
        tok_esc = ap.advance_run(state_dir=self.state_dir, run_id=rid, stage_result={"stage": "01", "gate": "Review Ready", "tokens_used": 150_000, "summary": "heavy"})
        self.assertEqual(tok_esc["action"], "escalate")
        self.assertEqual(tok_esc["escalation"]["code"], "token_budget_exceeded")
        res_tok = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=rid)
        self.assertTrue(res_tok["ok"])
        after_tok = json.loads(rp.read_text(encoding="utf-8"))
        self.assertGreaterEqual(
            after_tok["limits"]["max_total_tokens"],
            after_tok["counters"]["cumulative_tokens"] + ap.DEFAULT_RESUME_TOKEN_HEADROOM,
        )
        self.assertEqual(ap.DEFAULT_MAX_TOTAL_TOKENS, 5_000_000)
        self.assertEqual(ap.DEFAULT_RESUME_TOKEN_HEADROOM, 2_500_000)
        self.assertEqual(ap.TOKEN_BUDGET_PRESETS, {"economy": 3_000_000, "standard": 5_000_000, "extended": 10_000_000})
        self.assertEqual(ap.FIX_CYCLES_PRESETS, {"strict": (1, 2), "standard": (3, 6), "extended": (5, 10)})

        # 4b. Interactive limit selector (presets, defaults, custom values)
        import io
        buf = io.StringIO()
        answers = iter(["3", "2"])
        self.assertEqual(
            ap.prompt_start_limits(need_budget=True, need_cycles=True, input_fn=lambda _p="": next(answers), out_stream=buf),
            (10_000_000, 1, 2),
        )
        answers_def = iter(["", ""])
        self.assertEqual(
            ap.prompt_start_limits(need_budget=True, need_cycles=True, input_fn=lambda _p="": next(answers_def), out_stream=buf),
            (5_000_000, 3, 6),
        )
        answers_custom = iter(["7500000", "2/5"])
        self.assertEqual(
            ap.prompt_start_limits(need_budget=True, need_cycles=True, input_fn=lambda _p="": next(answers_custom), out_stream=buf),
            (7_500_000, 2, 5),
        )

        # 5. Fail-closed parallel audit aggregation
        agg_fail = ap.aggregate_audit_results([{"angle": "health_and_logs", "status": "failed", "blocking_findings": [], "backlog_items": [], "deferred_checks": [], "summary": "Crash"}])
        self.assertEqual(agg_fail["overall_status"], "failed")
        self.assertEqual(len(agg_fail["blocking_findings"]), 1)
        agg_nv = ap.aggregate_audit_results([{"angle": "business_and_e2e", "status": "not_verified", "not_verified_reason": "", "blocking_findings": [], "backlog_items": [], "deferred_checks": [], "summary": "No access"}])
        self.assertEqual(agg_nv["overall_status"], "not_verified")
        self.assertTrue(agg_nv["not_verified_reasons"])

        # 6. Wall-clock budget + abort
        st_w = ap.start_run(state_dir=self.state_dir, target_root=self.root, topic="wall-check", entry_stage="01", max_wall_seconds=60)
        w_esc = ap.advance_run(state_dir=self.state_dir, run_id=st_w["run_id"], stage_result={"stage": "01", "gate": "Review Ready", "summary": "ok"}, now_ts_override=time.time() + 120)
        self.assertEqual(w_esc["escalation"]["code"], "wall_clock_budget_exceeded")
        ab = ap.abort_run(state_dir=self.state_dir, run_id=st_w["run_id"], reason="Stop")
        self.assertEqual(ab["status"], "aborted")
        self.assertFalse(ap.approve_or_resume_run(state_dir=self.state_dir, run_id=st_w["run_id"])["ok"])

        # 7. CLI subprocess smoke (presets + explicit override precedence)
        env = dict(os.environ, ICODEX_FLOW_AUTO_DIR=str(self.state_dir))
        p_preset = subprocess.run(
            [sys.executable, "-B", str(FLOW_AUTO_DIR / "autopilot.py"), "--start", "--target-root", str(self.root), "--topic", "cli-preset-check", "--entry-stage", "01", "--budget-preset", "extended", "--cycles-preset", "strict"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(p_preset.returncode, 0, p_preset.stderr)
        preset_run = json.loads(Path(json.loads(p_preset.stdout)["run_path"]).read_text(encoding="utf-8"))
        self.assertEqual(preset_run["limits"]["max_total_tokens"], 10_000_000)
        self.assertEqual(preset_run["limits"]["max_task_fix_rounds"], 1)
        self.assertEqual(preset_run["limits"]["max_total_fix_rounds"], 2)

        p_ov = subprocess.run(
            [sys.executable, "-B", str(FLOW_AUTO_DIR / "autopilot.py"), "--start", "--target-root", str(self.root), "--topic", "cli-ov-check", "--entry-stage", "01", "--budget-preset", "economy", "--max-total-tokens", "7500000", "--cycles-preset", "strict", "--max-total-rounds", "9"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(p_ov.returncode, 0, p_ov.stderr)
        ov_run = json.loads(Path(json.loads(p_ov.stdout)["run_path"]).read_text(encoding="utf-8"))
        self.assertEqual(ov_run["limits"]["max_total_tokens"], 7_500_000)
        self.assertEqual(ov_run["limits"]["max_task_fix_rounds"], 1)
        self.assertEqual(ov_run["limits"]["max_total_fix_rounds"], 9)

        p_st = subprocess.run([sys.executable, "-B", str(FLOW_AUTO_DIR / "autopilot.py"), "--status", "--all", "--target-root", str(self.root)], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(p_st.returncode, 0, p_st.stderr)
        self.assertGreaterEqual(json.loads(p_st.stdout)["count"], 4)

        # 8. Final-audit regressions: double --approve idempotency, stage-01 fail-closed findings, terminal-05 budget exemption, task_topic alias & _make_fix_topic
        self.assertEqual(ap._make_fix_topic("checkout-fix", {"checkout-fix"}, 2), "checkout-fix-2")
        st_ap = ap.start_run(state_dir=self.state_dir, target_root=self.root, topic="approve-idemp", entry_stage="00", contour="DEV-only", max_total_tokens=100_000)
        ap.advance_run(state_dir=self.state_dir, run_id=st_ap["run_id"], stage_result={"stage": "00", "gate": "Research Ready", "tasks": ["approve-idemp"], "summary": "ok"})
        a_ok1 = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=st_ap["run_id"], approve_only=True)
        a_ok2 = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=st_ap["run_id"], approve_only=True)
        self.assertTrue(a_ok1["ok"] and a_ok2["ok"] and a_ok2["reused"])
        # Stage 01 Review Ready with blocking_findings fails closed
        s01_fc = ap.advance_run(state_dir=self.state_dir, run_id=st_ap["run_id"], stage_result={"stage": "01", "gate": "Review Ready", "blocking_findings": [{"severity": "high", "task_topic": "approve-idemp", "summary": "Leak"}], "summary": "bad"})
        self.assertEqual(s01_fc["action"], "retry_task_01")
        # Late --approve after already moving on fails closed
        late_app = ap.approve_or_resume_run(state_dir=self.state_dir, run_id=st_ap["run_id"], approve_only=True)
        self.assertFalse(late_app["ok"])
        self.assertIn("run_not_awaiting_research_approval", late_app["error"])
        # Terminal stage 05 DEV Audit Passed succeeds even over token budget
        ap.advance_run(state_dir=self.state_dir, run_id=st_ap["run_id"], stage_result={"stage": "01", "gate": "Review Ready", "summary": "ok"})
        ap.advance_run(state_dir=self.state_dir, run_id=st_ap["run_id"], stage_result={"stage": "02", "gate": "DEV Ready", "summary": "ok"})
        ap.advance_run(state_dir=self.state_dir, run_id=st_ap["run_id"], stage_result={"stage": "03", "gate": "DEV Task Accepted", "summary": "ok"})
        fin_over = ap.advance_run(state_dir=self.state_dir, run_id=st_ap["run_id"], stage_result={"stage": "05", "gate": "DEV Audit Passed", "tokens_used": 250_000, "summary": "passed"})
        self.assertEqual(fin_over["action"], "closed_dev")
        self.assertEqual(fin_over["status"], "closed_dev")


if __name__ == "__main__":
    unittest.main()
