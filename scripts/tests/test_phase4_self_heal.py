"""Offline deterministic coverage for Phase 4 diagnostics and self-healing."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
if str(SCRIPT) not in sys.path:
    sys.path.insert(0, str(SCRIPT))

import error_taxonomy  # noqa: E402
import repair_planner  # noqa: E402
import self_heal  # noqa: E402


def _load_builder():
    spec = importlib.util.spec_from_file_location("phase4_build_from_input", SCRIPT / "build_from_input.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _summary(code_text: str, *, errors: int = 1, residual: float = 2.0, status: str = "NOT_DELIVERABLE") -> dict:
    return {
        "status": status, "delivery_complete": status == "PASS", "errors": errors,
        "history": {"errors": errors, "last_iteration_err_tol": residual},
        "diagnostics": [code_text],
    }


def _patch_applier(conn, case_path, patch, workspace):
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    work = workspace / f"work{Path(case_path).suffix}"
    work.write_text("patched", encoding="utf-8")
    return {"status": "APPLIED", "work_copy": str(work)}


class ErrorTaxonomyTests(unittest.TestCase):
    def test_all_22_fingerprints_are_recognized(self):
        samples = {
            "INP_TRANSLATION_ERROR": "ERRORS IN INPUT TRANSLATION",
            "INPUT_INCOMPLETE": "INPUT FILE INCOMPLETE",
            "MISSING_PARAMETERS_BINARY": "MISSING BINARY INTERACTION PARAMETERS",
            "TEAR_MAXIT_CONTRACTING": "LOOP L1 TEAR MAXIMUM ITERATIONS REACHED; RESIDUALS CONTRACTING",
            "TEAR_OSCILLATION_WEGSTEIN": "TEAR WEGSTEIN OSCILLATION",
            "TEAR_DIVERGING": "TEAR RESIDUAL DIVERGING",
            "MASS_BALANCE_UNCLOSED_PURGE": "MASS BALANCE NOT CLOSED; INERT ACCUMULATION",
            "RADFRAC_MAXOL_CONTRACTING": "COLUMN C1 RADFRAC MAXOL REACHED; RESIDUALS CONTRACTING",
            "RADFRAC_OSCILLATION_OR_DAMPING": "RADFRAC COLUMN C1 OSCILLATION; DAMPING REQUIRED",
            "RADFRAC_DRY_STAGE_OR_FLOOD": "RADFRAC ZERO LIQUID FLOW DRY STAGE",
            "RADFRAC_NONIDEAL_ALGORITHM": "RADFRAC STANDARD NONIDEAL NOT CONVERGED",
            "DESIGN_SPEC_BRACKET_HIT": "DESIGN-SPEC DS1 MANIPULATED VARIABLE UPPER BOUND REACHED",
            "DESIGN_SPEC_FLAT_JACOBIAN": "SPEC FUNCTION NOT CHANGING",
            "DESIGN_SPEC_MAXIT": "DESIGN-SPEC DS1 MAXIT REACHED",
            "HEATX_TEMPERATURE_CROSSOVER": "BLOCK H1 TEMPERATURE CROSSOVER DETECTED",
            "FLASH_PHASE_OR_EOS_MISMATCH": "BLOCK F1 MODEL: FLASH3 PROPERTY METHOD PR",
            "PROPERTY_T_P_OUT_OF_RANGE": "TEMPERATURE OUT OF RANGE",
            "REACTOR_RUNAWAY_OR_INTEGRATION": "REACTOR INTEGRATION FAILED; RUNAWAY",
            "GIBBS_EQUIL_NO_SOLUTION": "GIBBS EQUILIBRIUM NO SOLUTION",
            "WORKER_TIMEOUT_OR_CRASH": "WORKER TIMEOUT",
        }
        for code, text in samples.items():
            with self.subTest(code=code):
                diagnosis = error_taxonomy.diagnose_failure(history_text=text)
                self.assertEqual(diagnosis["primary_code"], code)
                self.assertEqual(diagnosis["findings"][0]["code"], code)
        cold = error_taxonomy.diagnose_failure(run_summary={"status": "NOT_DELIVERABLE", "cold_reopen": {"status": "FAIL"}})
        target = error_taxonomy.diagnose_failure(run_summary={"status": "NOT_DELIVERABLE", "targets": [{"status": "FAIL"}]})
        self.assertEqual(cold["primary_code"], "COLD_REOPEN_DRIFT")
        self.assertEqual(target["primary_code"], "TARGET_NOT_MET")
        self.assertEqual(set(samples) | {"COLD_REOPEN_DRIFT", "TARGET_NOT_MET"}, set(error_taxonomy.ERROR_CODES))

    def test_trends_and_affected_ids(self):
        def trend(values):
            text = "LOOP L1\nCONVERGENCE ITERATIONS:\nIter Err/Tol\n" + "\n".join(f"{i} {v}" for i, v in enumerate(values, 1))
            return error_taxonomy.diagnose_failure(history_text=text)
        self.assertEqual(trend([10, 5, 2, 1])["trend"], "CONTRACTING")
        self.assertEqual(trend([2, 8, 2, 8])["trend"], "OSCILLATING")
        self.assertEqual(trend([2, 2, 2, 2])["trend"], "FLAT")
        self.assertEqual(trend([1, 2, 4, 16])["trend"], "DIVERGING")
        self.assertEqual(trend([1, 2, 4, 16])["affected_ids"], [])
        self.assertEqual(error_taxonomy.diagnose_failure(history_text="LOOP L1 TEAR DIVERGING")["affected_ids"], ["L1"])
        self.assertEqual(error_taxonomy.diagnose_failure()["trend"], "NONE")

    def test_residual_score_is_finite_monotonic_and_zero_only_for_complete_pass(self):
        clean = error_taxonomy.compute_residual_score(run_summary={"status": "PASS", "delivery_complete": True})
        self.assertEqual(clean, 0.0)
        scores = [error_taxonomy.compute_residual_score(run_summary=_summary("", errors=errors, residual=residual))
                  for errors, residual in [(0, 0.001), (1, 0.001), (2, 0.001), (2, 100)]]
        self.assertEqual(scores, sorted(scores))
        self.assertTrue(all(score > 0 and score < float("inf") for score in scores))
        self.assertGreater(error_taxonomy.compute_residual_score(run_summary={"status": "PASS", "delivery_complete": False}), 0)

    def test_nonhealable_and_conditional_healable_codes(self):
        for text in ("ERRORS IN INPUT TRANSLATION", "SPEC FUNCTION NOT CHANGING", "TEMPERATURE CROSSOVER DETECTED"):
            self.assertFalse(error_taxonomy.diagnose_failure(history_text=text)["healable"])
        self.assertTrue(error_taxonomy.diagnose_failure(history_text="TEAR WEGSTEIN OSCILLATION")["healable"])
        self.assertFalse(error_taxonomy.diagnose_failure(run_summary={"targets": [{"status": "FAIL"}]})["healable"])


class RepairPlannerTests(unittest.TestCase):
    def diagnosis(self, code, ids=()):
        return {"primary_code": code, "affected_ids": list(ids), "healable": True}

    def test_tear_repairs_jump_directly_to_bounded_caps(self):
        cap = repair_planner.plan_repairs(self.diagnosis("TEAR_MAXIT_CONTRACTING"), kb=False)
        self.assertEqual(cap["patch"]["operations"], [{"op": "update_tear", "max_iterations": 200}])
        oscillation = repair_planner.plan_repairs(self.diagnosis("TEAR_OSCILLATION_WEGSTEIN"), kb=False)
        self.assertEqual(oscillation["patch"]["operations"], [{"op": "update_tear", "method": "BROYDEN", "max_iterations": 150}])
        self.assertFalse(repair_planner.plan_repairs(self.diagnosis("TEAR_MAXIT_CONTRACTING"), kb=False,
                                                    attempted_keys=[cap["strategy_key"]])["healable"])

    def test_radfrac_repairs_target_the_affected_column(self):
        cap = repair_planner.plan_repairs(self.diagnosis("RADFRAC_MAXOL_CONTRACTING", ["C1"]), kb=False)
        self.assertEqual(cap["patch"]["operations"][0]["block"], "C1")
        self.assertEqual(cap["patch"]["operations"][0]["specs"], {"MAXOL": 200, "DAMPING": "MEDIUM"})
        damping = repair_planner.plan_repairs(self.diagnosis("RADFRAC_OSCILLATION_OR_DAMPING", ["C2"]), kb=False)
        self.assertEqual(damping["patch"]["operations"][0]["specs"], {"MAXOL": 200, "DAMPING": "SEVERE"})

    def test_design_spec_expands_only_search_bounds(self):
        snapshot = {"design_specs": {"DS1": {"lower": 10, "upper": 20, "target": 15, "tolerance": 0.01}}}
        plan = repair_planner.plan_repairs(self.diagnosis("DESIGN_SPEC_BRACKET_HIT", ["DS1"]), case_snapshot=snapshot, kb=False)
        operation = plan["patch"]["operations"][0]
        self.assertEqual(operation, {"op": "upsert_design_spec", "id": "DS1", "lower": 5.0, "upper": 30.0})
        self.assertNotIn("target", operation)
        self.assertNotIn("tolerance", operation)
        missing = repair_planner.plan_repairs(self.diagnosis("DESIGN_SPEC_BRACKET_HIT", ["DS1"]), kb=False)
        self.assertFalse(missing["healable"])

    def test_flash_requires_identified_cubic_inheritance(self):
        diagnosis = self.diagnosis("FLASH_PHASE_OR_EOS_MISMATCH", ["F1"])
        diagnosis["flash_candidates"] = [{"block": "F1", "model": "FLASH3", "property_method": "PR"}]
        plan = repair_planner.plan_repairs(diagnosis, kb=False)
        self.assertEqual(plan["patch"]["operations"], [{"op": "set_block_property_method", "block": "F1", "property_method": "NRTL"}])
        self.assertFalse(repair_planner.plan_repairs(self.diagnosis("FLASH_PHASE_OR_EOS_MISMATCH", ["F1"]), kb=False)["healable"])

    def test_cold_reopen_requires_loop_and_requests_reconcile(self):
        diagnosis = self.diagnosis("COLD_REOPEN_DRIFT")
        plan = repair_planner.plan_repairs(diagnosis, case_snapshot={"tear_loops": ["L1"], "reconcile": False}, kb=False)
        self.assertEqual(plan["action_kind"], "ENABLE_RECONCILE")
        self.assertTrue(plan["reconcile"])
        self.assertIsNone(plan["patch"])
        self.assertFalse(repair_planner.plan_repairs(diagnosis, case_snapshot={"reconcile": False}, kb=False)["healable"])

    def test_chemkb_top_three_and_unavailable_degradation(self):
        class KB:
            def search_rules(self, **kwargs):
                self.query = kwargs["query"]
                return [{"id": f"R{i}", "title": f"Rule {i}", "summary": "evidence", "source_path": f"{i}.md"} for i in range(5)]
        kb = KB()
        plan = repair_planner.plan_repairs(self.diagnosis("TEAR_MAXIT_CONTRACTING"), kb=kb)
        self.assertEqual(len(plan["kb_rules"]), 3)
        self.assertIn("TEAR MAXIT CONTRACTING", kb.query)
        self.assertEqual(repair_planner.plan_repairs(self.diagnosis("TARGET_NOT_MET"), kb=False)["kb_rules"], [])

    def test_integrity_rejects_all_five_cheating_classes(self):
        valid = {"acceptance": "strict-zero", "operations": [{"op": "update_tear", "max_iterations": 200}]}
        repair_planner.assert_patch_integrity(valid)
        bad = [
            {"acceptance": "documented-transient", "operations": valid["operations"]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\EXPR2", "value": 2}]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\TOL", "value": 2}]},
            {"acceptance": "strict-zero", "operations": [{"op": "update_tear", "tolerance": 1e-3}]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"\Data\Streams\FEED\Input\TEMP\MIXED", "value": 100}]},
            {"acceptance": "strict-zero", "operations": valid["operations"], "targets": []},
            {"acceptance": "strict-zero", "operations": [{"op": "upsert_design_spec", "id": "DS1", "target": 2}]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"\Data\Convergence\Conv-Options\Input\TOL", "value": 1e-3}]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"\Data\Convergence\Convergence\C1\Input\TOL", "value": 1e-3}]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"  \\Data\\\\Flowsheeting Options\\Design-Spec\\DS1\\Input\\EXPR2  ", "value": 2}]},
            {"acceptance": "strict-zero", "operations": [{"op": "set", "path": r"\\Data\\Streams\\FEED\\Input\\TEMP\\MIXED  ", "value": 2}]},
        ]
        for patch in bad:
            with self.subTest(patch=patch), self.assertRaises(repair_planner.RepairIntegrityError):
                repair_planner.assert_patch_integrity(patch)


class SelfHealTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name).resolve()
        self.source = self.workspace / "source.inp"
        self.source.write_text("original", encoding="utf-8")
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def assert_source_unchanged(self):
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), self.source_hash)

    def test_requires_authorization_and_bounded_attempts(self):
        with self.assertRaises(PermissionError):
            self_heal.run_with_self_heal(self.workspace, self.source)
        for value in (0, 4, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, max_attempts=value)

    def test_baseline_pass_uses_zero_repairs_and_writes_ledger(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(kwargs)
            return {"status": "PASS", "delivery_complete": True}
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, runner=runner)
        self.assertEqual((result["status"], result["heal_outcome"], result["attempts_used"]), ("PASS", "NO_HEAL_NEEDED", 0))
        self.assertEqual(len(calls), 1)
        ledger = json.loads((self.workspace / "self_heal" / "heal_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["events"][0]["decision"], "BASELINE_PASS")
        self.assertTrue((self.workspace / "self_heal" / "heal_ledger.md").is_file())
        self.assert_source_unchanged()

    def test_one_step_heal_reaches_strict_zero_pass(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _summary("TEAR MAXIMUM ITERATIONS REACHED; RESIDUALS CONTRACTING")
            return {"status": "PASS", "delivery_complete": True}
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, runner=runner,
                                               patch_applier=_patch_applier)
        self.assertEqual((result["heal_outcome"], result["attempts_used"]), ("HEALED", 1))
        self.assertTrue(Path(result["deliverable"]).is_file())
        ledger = json.loads(Path(result["heal_ledger"]).read_text(encoding="utf-8"))
        self.assertEqual(ledger["events"][1]["decision"], "ACCEPTED_PASS")
        self.assertTrue(all(call["acceptance"] == "strict-zero" for call in calls))
        self.assert_source_unchanged()

    def test_two_step_improvement_then_pass(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _summary("TEAR MAXIMUM ITERATIONS REACHED; RESIDUALS CONTRACTING", errors=2, residual=10)
            if len(calls) == 2:
                return _summary("COLUMN C1 RADFRAC MAXOL REACHED; RESIDUALS CONTRACTING", errors=1, residual=2)
            return {"status": "PASS", "delivery_complete": True}
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, runner=runner,
                                               patch_applier=_patch_applier, snapshot_reader=lambda conn, path: {"blocks": [{"id": "C1", "type": "RADFRAC"}]})
        self.assertEqual((result["heal_outcome"], result["attempts_used"]), ("HEALED", 2))
        ledger = json.loads(Path(result["heal_ledger"]).read_text(encoding="utf-8"))
        self.assertEqual([event["decision"] for event in ledger["events"]], ["BASELINE_FAILED", "KEPT_IMPROVED", "ACCEPTED_PASS"])
        self.assert_source_unchanged()

    def test_worse_residual_rolls_back_by_checkpoint_hash(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(kwargs)
            return _summary("TEAR MAXIMUM ITERATIONS REACHED; RESIDUALS CONTRACTING", errors=1 if len(calls) == 1 else 2)
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, max_attempts=1,
                                               runner=runner, patch_applier=_patch_applier)
        self.assertEqual(result["heal_outcome"], "EXHAUSTED")
        self.assertFalse(result["delivery_complete"])
        active = self.workspace / "self_heal" / "work" / "active_case.inp"
        self.assertEqual(active.read_text(encoding="utf-8"), "original")
        ledger = json.loads((self.workspace / "self_heal" / "heal_ledger.json").read_text(encoding="utf-8"))
        event = ledger["events"][1]
        self.assertEqual(event["decision"], "ROLLED_BACK")
        self.assertEqual(event["active_sha256_after"], event["checkpoint_sha256"])
        self.assert_source_unchanged()

    def test_runner_exception_also_rolls_back(self):
        calls = []
        def runner(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _summary("TEAR WEGSTEIN OSCILLATION")
            raise RuntimeError("mock worker crash")
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, max_attempts=1,
                                               runner=runner, patch_applier=_patch_applier)
        self.assertNotEqual(result["status"], "PASS")
        ledger = json.loads((self.workspace / "self_heal" / "heal_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["events"][1]["decision"], "ROLLED_BACK")
        self.assert_source_unchanged()

    def test_nonhealable_failures_stop_without_patch_attempt(self):
        for text in ("SPEC FUNCTION NOT CHANGING", "ERRORS IN INPUT TRANSLATION"):
            with self.subTest(text=text):
                calls = []
                def runner(*args, **kwargs):
                    calls.append(kwargs)
                    return _summary(text)
                result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, runner=runner,
                                                       patch_applier=mock.Mock(side_effect=AssertionError("must not patch")))
                self.assertEqual(result["heal_outcome"], "STOPPED_NON_HEALABLE")
                self.assertEqual(result["attempts_used"], 0)
                self.assertEqual(len(calls), 1)
        target = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True,
                                               runner=lambda *a, **k: {"status": "NOT_DELIVERABLE", "delivery_complete": False, "targets": [{"status": "FAIL"}]})
        self.assertEqual(target["heal_outcome"], "STOPPED_NON_HEALABLE")

    def test_bkp_is_isolated_in_case_store(self):
        source = self.workspace / "source.bkp"
        source.write_bytes(b"bkp-original")
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        result = self_heal.run_with_self_heal(self.workspace, source, allow_run=True,
                                               runner=lambda *a, **k: {"status": "PASS", "delivery_complete": True})
        self.assertEqual(result["heal_outcome"], "NO_HEAL_NEEDED")
        active = self.workspace / "self_heal" / "case_store" / "active_case.bkp"
        self.assertTrue(active.is_file())
        self.assertFalse(list((self.workspace / "self_heal").rglob("*.inp")))
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)

    def test_default_patch_applier_owns_and_closes_connection(self):
        owned = object()
        with (
            mock.patch("aspen_connection.AspenConnection") as connection,
            mock.patch("flowsheet_patch.apply_patch", return_value={"status": "APPLIED"}) as apply,
        ):
            connection.return_value.__enter__.return_value = owned
            result = self_heal._default_patch_applier(None, self.source, {"operations": []}, self.workspace)
            self.assertEqual(result["status"], "APPLIED")
            apply.assert_called_once_with(owned, self.source, {"operations": []}, self.workspace)
            connection.return_value.__exit__.assert_called_once()
        reused = object()
        with mock.patch("flowsheet_patch.apply_patch", return_value={"status": "APPLIED"}) as apply:
            self_heal._default_patch_applier(reused, self.source, {"operations": []}, self.workspace)
            apply.assert_called_once_with(reused, self.source, {"operations": []}, self.workspace)

    def test_bkp_patch_upgrades_active_suffix_to_apwz(self):
        source = self.workspace / "source.bkp"
        source.write_bytes(b"bkp-original")
        cases = []
        def runner(workspace, case, **kwargs):
            cases.append(Path(case))
            if len(cases) == 1:
                return _summary("TEAR MAXIMUM ITERATIONS REACHED; RESIDUALS CONTRACTING")
            return {"status": "PASS", "delivery_complete": True}
        def patch(conn, case, patch_spec, workspace):
            work = Path(workspace) / "work.apwz"
            work.parent.mkdir(parents=True, exist_ok=True)
            work.write_bytes(b"apwz-patched")
            return {"status": "APPLIED", "work_copy": str(work)}
        result = self_heal.run_with_self_heal(self.workspace, source, allow_run=True,
                                               runner=runner, patch_applier=patch)
        self.assertEqual(result["heal_outcome"], "HEALED")
        self.assertEqual(cases[1].suffix, ".apwz")
        self.assertEqual(cases[1].read_bytes(), b"apwz-patched")
        self.assertTrue((self.workspace / "self_heal" / "case_store" / "active_case.apwz").is_file())
        self.assertEqual(source.read_bytes(), b"bkp-original")

    def test_bkp_apwz_candidate_rollback_restores_suffix_and_removes_candidate(self):
        source = self.workspace / "source.bkp"
        source.write_bytes(b"bkp-original")
        calls = []
        def runner(workspace, case, **kwargs):
            calls.append(Path(case))
            return _summary("TEAR MAXIMUM ITERATIONS REACHED; RESIDUALS CONTRACTING", errors=1 if len(calls) == 1 else 2)
        def patch(conn, case, patch_spec, workspace):
            work = Path(workspace) / "work.apwz"
            work.parent.mkdir(parents=True, exist_ok=True)
            work.write_bytes(b"apwz-candidate")
            return {"status": "APPLIED", "work_copy": str(work)}
        result = self_heal.run_with_self_heal(self.workspace, source, allow_run=True, max_attempts=1,
                                               runner=runner, patch_applier=patch)
        self.assertEqual(result["heal_outcome"], "EXHAUSTED")
        store = self.workspace / "self_heal" / "case_store"
        self.assertEqual((store / "active_case.bkp").read_bytes(), b"bkp-original")
        self.assertFalse((store / "active_case.apwz").exists())
        ledger = json.loads((self.workspace / "self_heal" / "heal_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["active_case"], str(store / "active_case.bkp"))
        self.assertEqual(ledger["events"][1]["active_sha256_after"], ledger["events"][1]["checkpoint_sha256"])

    def test_disk_history_drives_diagnosis_and_healing(self):
        history = self.workspace / "latest_run.his"
        history.write_text(
            "LOOP L1\nCONVERGENCE ITERATIONS:\nIter Err/Tol\n1 10\n2 5\n3 2\n"
            "TEAR MAXIMUM ITERATIONS REACHED\n", encoding="utf-8")
        calls = []
        def runner(workspace, case, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                summary = _summary("", errors=0)
                summary["artifacts"] = {"history": {"path": str(history)}}
                return summary
            return {"status": "PASS", "delivery_complete": True}
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True,
                                               runner=runner, patch_applier=_patch_applier)
        self.assertEqual(result["heal_outcome"], "HEALED")
        ledger = json.loads((self.workspace / "self_heal" / "heal_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["events"][0]["diagnosis"]["primary_code"], "TEAR_MAXIT_CONTRACTING")

    def test_reconcile_rollback_is_not_retried(self):
        spec = {"recycle": {"reconcile": False}}
        calls = []
        def runner(workspace, case, **kwargs):
            calls.append(kwargs)
            summary = _summary("", errors=1)
            summary["cold_reopen"] = {"status": "FAIL"}
            return summary
        result = self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True, max_attempts=3,
                                               runner=runner, spec=spec,
                                               patch_applier=mock.Mock(side_effect=AssertionError("no patch expected")))
        self.assertEqual(result["heal_outcome"], "EXHAUSTED")
        self.assertEqual(result["attempts_used"], 1)
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0]["reconcile"])
        self.assertTrue(calls[1]["reconcile"])
        ledger = json.loads((self.workspace / "self_heal" / "heal_ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["events"][1]["decision"], "ROLLED_BACK")
        self.assertEqual(ledger["events"][2]["decision"], "EXHAUSTED")

    def test_case_store_rejects_text_evidence(self):
        store = self.workspace / "self_heal" / "case_store"
        store.mkdir(parents=True)
        (store / "stray.his").write_text("bad", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "REPO002"):
            self_heal.run_with_self_heal(self.workspace, self.source, allow_run=True,
                                          runner=lambda *a, **k: {"status": "PASS", "delivery_complete": True})

    def test_build_from_input_rebuilds_spec_targets_and_replaces_summary(self):
        builder = _load_builder()
        built = self.workspace / "build.inp"
        built.write_text("built", encoding="utf-8")
        spec = {
            "results": [{"path": r"\Data\Streams\P\Output\MOLEFLOW\MIXED", "unit": "kmol/hr",
                         "comparator": ">=", "value": 12.5, "tolerance": 0.0}],
            "recycle": {"reconcile": True},
        }
        initial = {
            "status": "NOT_DELIVERABLE", "delivery_complete": False, "input_path": str(built),
            "advisory_path": str(self.workspace / "advisory.json"), "advisory_warning_count": 2,
            "builder": {"delivery_verified": False}, "diagnostics": ["worker timeout"],
        }
        healed_summary = {
            "status": "PASS", "delivery_complete": True,
            "targets": [{"status": "PASS", "actual_value": 13.0}],
            "cold_reopen": {"status": "PASS"}, "formal_cli_returncode": 0,
        }
        healed = {"status": "PASS", "heal_outcome": "HEALED", "attempts_used": 1,
                  "heal_ledger": str(self.workspace / "self_heal" / "heal_ledger.json"),
                  "run_summary": healed_summary}
        with (
            mock.patch.object(builder, "load_spec", return_value=spec),
            mock.patch.object(builder, "build_from_spec", return_value=initial),
            mock.patch.object(self_heal, "run_with_self_heal", return_value=healed) as heal,
            mock.patch("builtins.print") as printed,
        ):
            code = builder.main(["--spec", "unused.json", "--workspace", str(self.workspace),
                                 "--allow-run", "--self-heal", "--max-heal-attempts", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(heal.call_args.kwargs["max_attempts"], 2)
        self.assertTrue(heal.call_args.kwargs["reconcile"])
        self.assertEqual(heal.call_args.kwargs["targets"][0]["comparator"], ">=")
        self.assertEqual(heal.call_args.kwargs["targets"][0]["value"], 12.5)
        final_summary = printed.call_args.args[0]
        self.assertEqual(final_summary["targets"], healed_summary["targets"])
        self.assertEqual(final_summary["cold_reopen"], {"status": "PASS"})
        self.assertEqual(final_summary["input_path"], str(built))
        self.assertEqual(final_summary["advisory_warning_count"], 2)
        self.assertTrue(final_summary["builder"]["delivery_verified"])
        self.assertEqual(final_summary["self_heal"]["heal_outcome"], "HEALED")
        self.assertNotIn("diagnostics", final_summary)

    def test_self_heal_publishes_new_outputs_before_save_and_report(self):
        builder = _load_builder()
        built = self.workspace / "build.inp"
        built.write_text("built", encoding="utf-8")
        export_dir = self.workspace / "export"
        export_dir.mkdir()
        stale = {
            "result.apwz": b"old-result", "run.rep": b"old-report",
            "latest_run.his": b"old-history", "readback.json": b"old-readback",
            "input_snapshot.json": b"old-snapshot", "run_summary.json": b"old-summary",
        }
        for name, content in stale.items():
            (self.workspace / name).write_bytes(content)
        healed_dir = self.workspace / "self_heal" / "runs" / "healed"
        healed_dir.mkdir(parents=True)
        artifacts = {}
        for key, name, content in (
            ("result_case", "result.apwz", b"new-result"),
            ("report", "run.rep", b"new-report"),
            ("history", "latest_run.his", b"new-history"),
            ("readback", "readback.json", b"new-readback"),
            ("input_snapshot", "input_snapshot.json", b"new-snapshot"),
        ):
            path = healed_dir / name
            path.write_bytes(content)
            artifacts[key] = {"path": str(path), "complete": True}
        healed_summary = {"status": "PASS", "delivery_complete": True, "artifacts": artifacts}
        healed = {
            "status": "PASS", "heal_outcome": "HEALED", "attempts_used": 1,
            "deliverable_path": str(healed_dir / "result.apwz"),
            "heal_ledger": str(self.workspace / "self_heal" / "heal_ledger.json"),
            "run_summary": healed_summary,
        }
        initial = {"status": "NOT_DELIVERABLE", "delivery_complete": False, "input_path": str(built)}
        with (
            mock.patch.object(builder, "load_spec", return_value={}),
            mock.patch.object(builder, "build_from_spec", return_value=initial),
            mock.patch.object(self_heal, "run_with_self_heal", return_value=healed),
            mock.patch("builtins.print"),
        ):
            code = builder.main([
                "--spec", "unused.json", "--workspace", str(self.workspace),
                "--allow-run", "--self-heal", "--save", str(export_dir / "saved.apwz"),
                "--report", str(export_dir / "saved.rep"),
            ])
        self.assertEqual(code, 0)
        self.assertEqual((export_dir / "saved.apwz").read_bytes(), b"new-result")
        self.assertEqual((export_dir / "saved.rep").read_bytes(), b"new-report")
        self.assertEqual((self.workspace / "result.apwz").read_bytes(), b"new-result")
        self.assertEqual((self.workspace / "run.rep").read_bytes(), b"new-report")
        self.assertEqual((self.workspace / "latest_run.his").read_bytes(), b"new-history")
        self.assertEqual((self.workspace / "readback.json").read_bytes(), b"new-readback")
        self.assertEqual((self.workspace / "input_snapshot.json").read_bytes(), b"new-snapshot")
        published = json.loads((self.workspace / "run_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(published["status"], "PASS")
        self.assertEqual(published["self_heal"]["heal_outcome"], "HEALED")


if __name__ == "__main__":
    unittest.main()
