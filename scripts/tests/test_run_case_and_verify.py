from __future__ import annotations

import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
SPEC = importlib.util.spec_from_file_location("run_case_and_verify", SCRIPT_DIR / "run_case_and_verify.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class _DataNode:
    def NextIncomplete(self, _):
        return 0


class _Tree:
    def FindNode(self, path):
        return _DataNode() if path == r"\Data" else object()


class FakeApp:
    IsRunning = False

    def __init__(self, history_text="RUN COMPLETED NORMALLY\n"):
        self.Tree = _Tree()
        self.history_text = history_text
        self.readback = {"FEED": {"TEMP": 50.0, "UNIT": "C"}}
        self.closed = False

    def InitFromFile2(self, path, _visible):
        self.case = Path(path)
        self.case.with_suffix(".his").write_text(self.history_text, encoding="utf-8")

    def Reinitialize(self):
        return None

    def Run2(self, asynchronous):
        assert asynchronous is False

    def SaveAs2(self, path, _overwrite):
        Path(path).write_bytes(b"fake apwz")

    def Export(self, _kind, path):
        Path(path).write_text("fake report", encoding="utf-8")

    def Quit(self):
        self.closed = True


class BkpFailApp(FakeApp):
    def InitFromArchive2(self, path):
        self.case = Path(path)
        for suffix in (".his", ".rep", ".inp"):
            self.case.with_suffix(suffix).write_text(f"leftover{suffix}", encoding="utf-8")

    def Run2(self, asynchronous):
        assert asynchronous is False
        raise RuntimeError("mock BKP run failure")


class NoHistoryApp(FakeApp):
    def InitFromFile2(self, path, _visible):
        self.case = Path(path)


class ColdFailApp(FakeApp):
    def __init__(self, cold=False):
        super().__init__()
        self.cold = cold

    def Run2(self, asynchronous):
        if self.cold:
            self.IsRunning = True
        assert asynchronous is False


class ReinitializeFailApp(FakeApp):
    def Reinitialize(self):
        raise RuntimeError("reinitialize failed")


class UnreadableStateApp(FakeApp):
    @property
    def IsRunning(self):
        raise RuntimeError("state unavailable")


class SlowApp(FakeApp):
    def Run2(self, asynchronous):
        # Use a margin large enough to remain deterministic on Windows hosts
        # whose short sleep can occasionally return without a measurable
        # monotonic-clock delta.
        time.sleep(0.05)
        assert asynchronous is False


class ExternalHistoryApp(FakeApp):
    def __init__(self, external):
        super().__init__()
        self.history_path = str(external)


class RunCaseTests(unittest.TestCase):
    def test_bkp_work_text_evidence_is_archived_out_of_work_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp).resolve() / "evidence"
            work = evidence / "work"
            work.mkdir(parents=True)
            bkp = work / "source.bkp"
            bkp.write_bytes(b"bkp")
            for name in ("source.his", "source.rep", "source.inp"):
                (work / name).write_text(name, encoding="utf-8")
            archived = MODULE._isolate_bkp_work_evidence(bkp, evidence)
            self.assertEqual(len(archived), 3)
            self.assertTrue(all(Path(path).parent == evidence for path in archived))
            self.assertEqual([path.name for path in work.iterdir()], ["source.bkp"])

    def test_bkp_exception_exit_still_isolates_work_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.bkp"
            source.write_bytes(b"bkp-source")
            app = BkpFailApp()
            result = MODULE.run_case(
                workspace, source, allow_run=True, acceptance="documented-transient",
                app_factory=lambda: app,
            )
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertTrue(app.closed)
            self.assertIn("mock BKP run failure", result["diagnostics"])
            evidence = Path(result["evidence_dir"])
            self.assertEqual([path.name for path in (evidence / "work").iterdir()], ["source.bkp"])
            self.assertEqual(len(result["bkp_evidence_isolation"]["archived"]), 3)
            self.assertTrue(all(Path(path).parent == evidence for path in result["bkp_evidence_isolation"]["archived"]))

    def test_strict_zero_requires_cold_reopen_and_writes_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"original case")
            apps = [FakeApp(), FakeApp()]

            result = MODULE.run_case(
                workspace,
                source,
                allow_run=True,
                app_factory=lambda: apps.pop(0),
            )

            self.assertEqual(result["status"], "PASS")
            self.assertTrue((workspace / "run_summary.json").is_file())
            self.assertTrue((workspace / "run_summary.md").is_file())
            self.assertTrue((workspace / "latest_run.his").is_file())
            self.assertTrue((workspace / "readback.json").is_file())
            self.assertEqual(json.loads((workspace / "readback.json").read_text()), {"FEED": {"TEMP": 50.0, "UNIT": "C"}})
            self.assertEqual(source.read_bytes(), b"original case")

    def test_diagnostics_are_not_formal_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"original case")
            apps = [FakeApp("SEVERE ERROR WHILE EXECUTING BLOCK X\n"), FakeApp()]
            result = MODULE.run_case(
                workspace,
                source,
                allow_run=True,
                acceptance="documented-transient",
                app_factory=lambda: apps.pop(0),
            )
            self.assertEqual(result["status"], "DIAGNOSTIC_ONLY")

    def test_documented_transient_skips_cold_reopen_by_default(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"original case")
            apps = [FakeApp("SEVERE ERROR WHILE EXECUTING BLOCK X\n")]
            result = MODULE.run_case(
                workspace,
                source,
                allow_run=True,
                acceptance="documented-transient",
                app_factory=lambda: apps.pop(0),
            )
            self.assertEqual(result["status"], "DIAGNOSTIC_ONLY")
            self.assertEqual(result["cold_reopen"]["status"], "SKIPPED_DIAGNOSTIC")
            self.assertFalse(result["cold_reopen"]["required"])
            self.assertEqual(apps, [])

    def test_documented_transient_can_request_cold_reopen(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"original case")
            apps = [FakeApp(), FakeApp()]
            result = MODULE.run_case(
                workspace,
                source,
                allow_run=True,
                acceptance="documented-transient",
                cold_reopen=True,
                app_factory=lambda: apps.pop(0),
            )
            self.assertEqual(result["status"], "DIAGNOSTIC_ONLY")
            self.assertTrue(result["cold_reopen"]["required"])
            self.assertEqual(result["cold_reopen"]["history"]["status"], "NO_ERROR_WARNING_LINES_FOUND")
            self.assertEqual(apps, [])

    def test_strict_zero_cannot_skip_cold_reopen(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"original case")
            with self.assertRaises(ValueError):
                MODULE.run_case(
                    workspace,
                    source,
                    allow_run=True,
                    cold_reopen=False,
                    app_factory=FakeApp,
                )

    def test_authorization_is_required_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            with self.assertRaises(PermissionError):
                MODULE.run_case(workspace, source, allow_run=False, app_factory=FakeApp)

    def test_missing_history_is_not_deliverable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            apps = [NoHistoryApp(), NoHistoryApp()]
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=lambda: apps.pop(0))
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["history"]["status"], "NO_HIS_FOUND")

    def test_cold_reopen_failure_is_not_deliverable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            apps = [FakeApp(), ColdFailApp(cold=True)]
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=lambda: apps.pop(0))
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertNotEqual(result["cold_reopen"]["status"], "PASS")

    def test_reinitialize_failure_is_not_deliverable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=ReinitializeFailApp)
            self.assertEqual(result["status"], "NOT_DELIVERABLE")

    def test_unreadable_running_state_and_timeout_are_not_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=UnreadableStateApp)
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            result = MODULE.run_case(workspace, source, allow_run=True, timeout=0.001, app_factory=SlowApp)
            self.assertEqual(result["status"], "NOT_DELIVERABLE")

    def test_all_generated_paths_stay_inside_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            apps = [FakeApp(), FakeApp()]
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=lambda: apps.pop(0))
            self.assertEqual(result["status"], "PASS")
            for path in (workspace / "run_summary.json", workspace / "latest_run.his", workspace / "readback.json", workspace / "result.apwz", workspace / "run.rep"):
                self.assertTrue(path.resolve().is_relative_to(workspace.resolve()))

    def test_cold_history_diagnostics_block_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            apps = [FakeApp(), FakeApp("WARNING WHILE EXECUTING BLOCK X\n")]
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=lambda: apps.pop(0))
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["cold_reopen"]["history"]["warnings"], 1)

    def test_missing_cold_history_blocks_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            apps = [FakeApp(), NoHistoryApp()]
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=lambda: apps.pop(0))
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["cold_reopen"]["history"]["status"], "NO_HIS_FOUND")

    def test_external_history_path_is_not_accepted_as_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            outside_his = root / "outside.his"
            outside_his.write_text("RUN COMPLETED NORMALLY\n", encoding="utf-8")
            result = MODULE.run_case(workspace, source, allow_run=True, app_factory=lambda: ExternalHistoryApp(outside_his))
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertFalse((workspace / "latest_run.his").exists())


class MissingOutputsApp(FakeApp):
    SaveAs2 = None
    Export = None

    def InitFromFile2(self, path, _visible):
        self.case = Path(path)


class NoSaveApp(FakeApp):
    SaveAs2 = None


class NoReportApp(FakeApp):
    Export = None


class EmptyReportApp(FakeApp):
    def Export(self, _kind, path):
        Path(path).write_bytes(b"")


class TrustedRunCaseTests(unittest.TestCase):
    def _prepare(self, root, suffix=".apwz"):
        root.mkdir(parents=True, exist_ok=True)
        workspace = root / "task"
        workspace.mkdir(exist_ok=True)
        source = root / f"source{suffix}"
        if not source.exists():
            source.write_bytes(b"original case")
        return workspace, source

    def _run(self, root, apps, **kwargs):
        workspace, source = self._prepare(root, kwargs.pop("suffix", ".apwz"))
        remaining = list(apps)
        result = MODULE.run_case(
            workspace,
            source,
            allow_run=True,
            app_factory=lambda: remaining.pop(0),
            **kwargs,
        )
        return workspace, result, remaining

    def test_each_run_has_isolated_evidence_and_hashed_artifacts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            results = []
            for index in range(3):
                history = f"RUN COMPLETED NORMALLY\nPOINT {index}\n"
                _workspace, result, _remaining = self._run(
                    root, [FakeApp(history), FakeApp(history)]
                )
                results.append(result)

            self.assertEqual([item["status"] for item in results], ["PASS"] * 3)
            self.assertEqual(len({item["run_id"] for item in results}), 3)
            self.assertEqual(len({item["evidence_dir"] for item in results}), 3)
            for result in results:
                evidence = Path(result["evidence_dir"])
                self.assertTrue(evidence.is_relative_to(root / "task"))
                self.assertIn(result["run_id"], evidence.name)
                for name in ("history", "result_case", "report", "readback"):
                    artifact = result["artifacts"][name]
                    self.assertEqual(artifact["run_id"], result["run_id"])
                    self.assertEqual(len(artifact["sha256"]), 64)
                    self.assertGreater(artifact["size"], 0)
                    self.assertTrue(Path(artifact["path"]).is_relative_to(evidence))

    def test_duplicate_run_id_preserves_old_evidence_but_clears_fixed_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace, first, _remaining = self._run(
                root, [FakeApp(), FakeApp()], run_id="duplicate"
            )
            self.assertEqual(first["status"], "PASS")
            old_summary = (Path(first["evidence_dir"]) / "run_summary.json").read_bytes()
            created = []

            second = MODULE.run_case(
                workspace,
                root / "source.apwz",
                allow_run=True,
                run_id="duplicate",
                app_factory=lambda: created.append(True),
            )

            self.assertEqual(second["status"], "NOT_DELIVERABLE")
            self.assertFalse(created)
            self.assertEqual((Path(first["evidence_dir"]) / "run_summary.json").read_bytes(), old_summary)
            for name in ("latest_run.his", "result.apwz", "run.rep", "readback.json"):
                self.assertFalse((workspace / name).exists(), name)

    def test_stale_fixed_outputs_are_not_used_for_current_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace, source = self._prepare(root)
            for name, content in (
                ("latest_run.his", "RUN COMPLETED NORMALLY\n"),
                ("result.apwz", "old result"),
                ("run.rep", "old report"),
                ("readback.json", '{"old": true}'),
            ):
                (workspace / name).write_text(content, encoding="utf-8")
            apps = [MissingOutputsApp(), FakeApp()]

            result = MODULE.run_case(
                workspace, source, allow_run=True, app_factory=lambda: apps.pop(0)
            )

            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["history"]["status"], "NO_HIS_FOUND")
            self.assertEqual(result["cold_reopen"]["status"], "NOT_RUN")
            for name in ("latest_run.his", "result.apwz", "run.rep"):
                self.assertFalse((workspace / name).exists(), name)
            current_readback = json.loads((workspace / "readback.json").read_text(encoding="utf-8"))
            self.assertNotEqual(current_readback, {"old": True})
            self.assertEqual(current_readback, MissingOutputsApp().readback)

    def test_normal_completion_and_final_convergence_are_required(self):
        histories = (
            "NO ERRORS OR WARNINGS GENERATED\n",
            "RUN COMPLETED NORMALLY\nCONVERGENCE BLOCK $OLVER01 METHOD: WEGSTEIN\n",
            "RUN COMPLETED NORMALLY\nLOOP $OLVER01 ITER 4: 1 VARS NOT CONVERGED\n",
        )
        for index, history in enumerate(histories):
            with self.subTest(history=history), tempfile.TemporaryDirectory() as temp:
                _workspace, result, _remaining = self._run(
                    Path(temp).resolve(), [FakeApp(history), FakeApp(history)]
                )
                self.assertEqual(result["status"], "NOT_DELIVERABLE")
                self.assertFalse(result["history"]["passed"])

    def test_transient_iterations_followed_by_convergence_can_pass(self):
        history = (
            "LOOP $OLVER01 ITER 1: 1 VARS NOT CONVERGED\n"
            "LOOP $OLVER01 ITER 2: *** CONVERGED ***\n"
            "RUN COMPLETED NORMALLY\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            _workspace, result, _remaining = self._run(
                Path(temp).resolve(), [FakeApp(history), FakeApp(history)]
            )
            self.assertEqual(result["status"], "PASS")

    def test_missing_or_empty_delivery_files_block_pass(self):
        for app_type in (NoSaveApp, NoReportApp, EmptyReportApp):
            with self.subTest(app_type=app_type.__name__), tempfile.TemporaryDirectory() as temp:
                _workspace, result, _remaining = self._run(
                    Path(temp).resolve(), [app_type(), app_type()]
                )
                self.assertEqual(result["status"], "NOT_DELIVERABLE")
                self.assertFalse(result["delivery_complete"])

    def test_non_finite_readback_never_passes_and_json_stays_standard(self):
        for value in (
            float("nan"), float("inf"), float("-inf"),
            "NaN", "Infinity", "+Infinity", "-Infinity", "inf",
        ):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                warm = FakeApp()
                cold = FakeApp()
                warm.readback = {"FEED": {"value": value, "unit": "C"}, "other": 1.0}
                cold.readback = {"FEED": {"value": value, "unit": "C"}, "other": 1.0}
                workspace, result, _remaining = self._run(Path(temp).resolve(), [warm, cold])

                self.assertEqual(result["status"], "NOT_DELIVERABLE")
                self.assertFalse(result["readback"]["quantitative"])
                self.assertTrue(result["readback"]["non_finite_paths"])
                json.loads((workspace / "readback.json").read_text(encoding="utf-8"))

    def test_cold_reopen_must_match_warm_numeric_results(self):
        with tempfile.TemporaryDirectory() as temp:
            warm = FakeApp()
            cold = FakeApp()
            warm.readback = {"FEED": {"value": 50.0, "unit": "C"}}
            cold.readback = {"FEED": {"value": 50.5, "unit": "C"}}
            _workspace, result, _remaining = self._run(Path(temp).resolve(), [warm, cold])

            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["cold_reopen"]["comparison"]["status"], "FAIL")
            self.assertTrue(result["cold_reopen"]["comparison"]["mismatches"])

    def test_ownership_record_failure_closes_already_created_app(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace, source = self._prepare(root)
            app = FakeApp()
            evidence = workspace / "evidence" / "run-ownership-failure"
            with (
                mock.patch.object(MODULE, "_aspen_pids", return_value=set()),
                mock.patch.object(
                    MODULE, "_record_owned_pids", side_effect=RuntimeError("record failed")
                ),
            ):
                result = MODULE.run_case(
                    workspace,
                    source,
                    allow_run=True,
                    run_id="ownership-failure",
                    app_factory=lambda: app,
                    ownership_path=evidence / "owned-pids.json",
                )

            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertIn("record failed", result["diagnostics"])
            self.assertTrue(app.closed)


class RunCaseCliSupervisionTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(MODULE, "supervise_worker", None)))

    def _paths(self, root):
        workspace = root / "task with space"
        workspace.mkdir()
        source = root / "源 case.apwz"
        source.write_bytes(b"case")
        return workspace, source

    def test_formal_cli_uses_independent_worker(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            workspace, source = self._paths(Path(temp).resolve())
            supervised = {
                "status": "COMPLETED",
                "returncode": 0,
                "stdout": '{"status": "PASS"}\n',
                "stderr": "",
            }
            with mock.patch.object(MODULE, "supervise_worker", return_value=supervised) as supervise:
                output = io.StringIO()
                with redirect_stdout(output):
                    returncode = MODULE.main(
                        [
                            "--workspace", str(workspace),
                            "--case", str(source),
                            "--allow-run",
                            "--run-id", "cli-run",
                            "--hard-timeout", "0.2",
                        ]
                    )

        self.assertEqual(returncode, 0)
        self.assertEqual(json.loads(output.getvalue()), {"status": "PASS"})
        command = supervise.call_args.args[0]
        self.assertIn("--worker", command)
        self.assertIn("cli-run", command)
        self.assertEqual(supervise.call_args.kwargs["timeout"], 0.2)
        self.assertEqual(supervise.call_args.kwargs["run_id"], "cli-run")

    def test_cli_timeout_is_persisted_as_failure(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            workspace, source = self._paths(Path(temp).resolve())
            supervised = {
                "status": "TIMEOUT",
                "timed_out": True,
                "returncode": -9,
                "stdout": "",
                "stderr": "",
                "cleanup": {"pending_cleanup": False, "terminated_aspen_pids": []},
            }
            with mock.patch.object(MODULE, "supervise_worker", return_value=supervised):
                output = io.StringIO()
                with redirect_stdout(output):
                    returncode = MODULE.main(
                        [
                            "--workspace", str(workspace),
                            "--case", str(source),
                            "--allow-run",
                            "--run-id", "cli-timeout",
                            "--hard-timeout", "0.1",
                        ]
                    )
            persisted = json.loads((workspace / "run_summary.json").read_text(encoding="utf-8"))
            evidence_summary = workspace / "evidence" / "run-cli-timeout" / "run_summary.json"
            evidence_exists = evidence_summary.is_file()

        self.assertEqual(returncode, 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "TIMEOUT")
        self.assertEqual(persisted["status"], "TIMEOUT")
        self.assertEqual(persisted["run_id"], "cli-timeout")
        self.assertTrue(evidence_exists)

    def test_missing_worker_returncode_is_not_success(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            workspace, source = self._paths(Path(temp).resolve())
            supervised = {
                "status": "FAILED",
                "returncode": None,
                "stdout": "",
                "stderr": "worker disappeared",
            }
            with mock.patch.object(MODULE, "supervise_worker", return_value=supervised):
                returncode = MODULE.main(
                    [
                        "--workspace", str(workspace),
                        "--case", str(source),
                        "--allow-run",
                        "--run-id", "missing-returncode",
                    ]
                )
        self.assertNotEqual(returncode, 0)


class _TargetLeaf:
    def __init__(self, value, unit):
        self.Value = value
        self.UnitString = unit


class _TargetTree:
    def __init__(self, value, unit, missing=False):
        self._leaf = None if missing else _TargetLeaf(value, unit)
        self._data = _DataNode()

    def FindNode(self, path):
        if path == r"\Data":
            return self._data
        return self._leaf if path == r"\Data\Streams\FEED\Output\RES_TEMP" else None


class TargetApp(FakeApp):
    def __init__(self, value=50.0, unit="C", missing=False):
        super().__init__()
        self.Tree = _TargetTree(value, unit, missing)


class TargetAcceptanceTests(unittest.TestCase):
    TARGET_PATH = r"\Data\Streams\FEED\Output\RES_TEMP"

    def setUp(self):
        self.assertIn("targets", MODULE.run_case.__code__.co_varnames)

    def _target(self, **changes):
        target = {
            "path": self.TARGET_PATH,
            "unit": "C",
            "comparator": "==",
            "value": 50.0,
            "tolerance": 0.0,
            "required": True,
        }
        target.update(changes)
        return target

    def _run(self, apps, targets):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            remaining = list(apps)
            return MODULE.run_case(
                workspace,
                source,
                allow_run=True,
                targets=targets,
                app_factory=lambda: remaining.pop(0),
            )

    def test_supported_comparators_and_tolerance_can_pass(self):
        targets = [
            self._target(),
            self._target(comparator=">=", value=50.0),
            self._target(comparator="<=", value=50.0),
            self._target(comparator=">", value=49.0),
            self._target(comparator="<", value=51.0),
            self._target(comparator="!=", value=49.0),
            self._target(value=49.95, tolerance=0.1),
        ]
        result = self._run([TargetApp(), TargetApp()], targets)
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(all(item["status"] == "PASS" for item in result["targets"]))

    def test_relational_comparators_use_tolerance_adjusted_boundaries(self):
        cases = (
            (49.95, ">=", "PASS"),
            (49.9, ">=", "PASS"),
            (49.89, ">=", "FAIL"),
            (50.05, "<=", "PASS"),
            (50.1, "<=", "PASS"),
            (50.11, "<=", "FAIL"),
            (49.95, ">", "PASS"),
            (49.9, ">", "FAIL"),
            (49.89, ">", "FAIL"),
            (50.05, "<", "PASS"),
            (50.1, "<", "FAIL"),
            (50.11, "<", "FAIL"),
        )
        for actual, comparator, expected in cases:
            with self.subTest(actual=actual, comparator=comparator):
                target = self._target(
                    comparator=comparator, value=50.0, tolerance=0.1
                )
                result = MODULE.evaluate_targets(TargetApp(value=actual), [target])[0]
                self.assertEqual(result["status"], expected)

    def test_zero_and_default_tolerance_preserve_comparison_boundaries(self):
        comparators = ("==", "!=", "<", "<=", ">", ">=")
        targets = [
            self._target(comparator=comparator, tolerance=0.0)
            for comparator in comparators
        ]

        results = MODULE.evaluate_targets(TargetApp(), targets)

        self.assertEqual(
            [item["status"] for item in results],
            ["PASS", "FAIL", "FAIL", "PASS", "FAIL", "PASS"],
        )
        default = self._target(comparator=">=")
        del default["tolerance"]
        below = MODULE.evaluate_targets(TargetApp(value=49.999), [default])[0]
        self.assertEqual(below["status"], "FAIL")

    def test_declared_purity_tolerance_accepts_radfrac_roundoff(self):
        target = self._target(
            unit="-", comparator=">=", value=0.99, tolerance=0.0001
        )

        result = MODULE.evaluate_targets(
            TargetApp(value=0.989999958, unit="-"), [target]
        )[0]

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["actual_value"], 0.989999958)

    def test_missing_node_unit_mismatch_non_finite_and_out_of_tolerance_fail(self):
        cases = (
            (TargetApp(missing=True), self._target()),
            (TargetApp(unit="K"), self._target()),
            (TargetApp(value=float("nan")), self._target()),
            (TargetApp(value=51.0), self._target(tolerance=0.1)),
        )
        for app, target in cases:
            with self.subTest(app=app, target=target):
                cold = TargetApp()
                result = self._run([app, cold], [target])
                self.assertEqual(result["status"], "NOT_DELIVERABLE")
                self.assertEqual(result["targets"][0]["status"], "FAIL")

    def test_optional_target_failure_is_recorded_without_blocking(self):
        result = self._run(
            [TargetApp(unit="K"), TargetApp(unit="K")],
            [self._target(unit="C", required=False)],
        )
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["targets"][0]["status"], "FAIL")
        self.assertFalse(result["targets"][0]["required"])

    def test_invalid_target_is_refused_before_creating_an_app(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            created = []
            with self.assertRaises(ValueError):
                MODULE.run_case(
                    workspace,
                    source,
                    allow_run=True,
                    targets=[self._target(tolerance=-1)],
                    app_factory=lambda: created.append(True),
                )
            self.assertFalse(created)


BASE_RECONCILE_HISTORY = (
    "*   WARNING WHILE EXECUTING BLOCK: TRANSIENT\n"
    "LOOP $OLVER01 ITER 1: 1 VARS NOT CONVERGED\n"
    "LOOP $OLVER01 ITER 2: *** CONVERGED ***\n"
    "RUN COMPLETED NORMALLY\n"
)
FINAL_RECONCILE_HISTORY = (
    "LOOP $OLVER01 ITER 2: *** CONVERGED ***\n"
    "RUN COMPLETED NORMALLY\n"
    "RECONCILED INPUTS\n"
)


class ReconcileApp(FakeApp):
    def __init__(self, base_history=BASE_RECONCILE_HISTORY, final_history=FINAL_RECONCILE_HISTORY):
        super().__init__(base_history)
        self.base_history = base_history
        self.final_history = final_history
        self.calls = []
        self.run_calls = 0
        self.reconciled = False

    def InitFromFile2(self, path, visible):
        self.calls.append("open")
        super().InitFromFile2(path, visible)

    def Reinitialize(self):
        self.calls.append("Reinitialize")
        return None

    def Run2(self, asynchronous):
        self.calls.append("Run2")
        self.run_calls += 1
        assert asynchronous is False
        if self.reconciled:
            self.case.with_suffix(".his").write_text(self.final_history, encoding="utf-8")

    def Reconcile(self, flags):
        self.calls.append(("Reconcile", flags))
        self.reconciled = True

    def SaveAs2(self, path, overwrite):
        self.calls.append("SaveAs2")
        super().SaveAs2(path, overwrite)


class MissingReconcileApp(ReconcileApp):
    Reconcile = None


class ReconcileRunCaseTests(unittest.TestCase):
    def setUp(self):
        self.assertIn("reconcile", MODULE.run_case.__code__.co_varnames)

    def _run(self, root, apps, **kwargs):
        workspace = root / "task"
        workspace.mkdir(parents=True, exist_ok=True)
        source = root / "source.apwz"
        source.write_bytes(b"case")
        remaining = list(apps)
        result = MODULE.run_case(
            workspace,
            source,
            allow_run=True,
            app_factory=lambda: remaining.pop(0),
            **kwargs,
        )
        return result, remaining

    def test_reconcile_runs_after_converged_base_and_before_final_run(self):
        with tempfile.TemporaryDirectory() as temp:
            warm = ReconcileApp()
            cold = ReconcileApp(base_history=FINAL_RECONCILE_HISTORY)
            result, _remaining = self._run(Path(temp).resolve(), [warm, cold], reconcile=True)

            self.assertEqual(result["status"], "PASS")
            self.assertEqual(warm.run_calls, 2)
            self.assertEqual(cold.run_calls, 1)
            first_run = warm.calls.index("Run2")
            reconcile_call = warm.calls.index(("Reconcile", MODULE.RECONCILE_TEAR_STREAM_FLAGS))
            second_run = warm.calls.index("Run2", first_run + 1)
            save_call = warm.calls.index("SaveAs2")
            self.assertLess(first_run, reconcile_call)
            self.assertLess(reconcile_call, second_run)
            self.assertLess(second_run, save_call)
            self.assertEqual(result["reconcile"]["status"], "COMPLETED")
            self.assertEqual(result["reconcile"]["base_history"]["warnings"], 1)
            self.assertEqual(result["history"]["warnings"], 0)
            self.assertEqual(result["cold_reopen"]["comparison"]["status"], "PASS")

    def test_missing_reconcile_fails_without_second_run_or_cold_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            warm = MissingReconcileApp()
            cold = ReconcileApp(base_history=FINAL_RECONCILE_HISTORY)
            result, remaining = self._run(Path(temp).resolve(), [warm, cold], reconcile=True)

            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["reconcile"]["status"], "FAILED")
            self.assertIn("Reconcile", result["reconcile"]["detail"])
            self.assertEqual(warm.run_calls, 1)
            self.assertEqual(remaining, [cold])
            self.assertEqual(result["cold_reopen"]["status"], "NOT_RUN")

    def test_unconverged_base_never_calls_reconcile(self):
        history = "LOOP $OLVER01 ITER 3: 1 VARS NOT CONVERGED\nRUN COMPLETED NORMALLY\n"
        with tempfile.TemporaryDirectory() as temp:
            warm = ReconcileApp(base_history=history)
            result, _remaining = self._run(Path(temp).resolve(), [warm, ReconcileApp()], reconcile=True)

            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(result["reconcile"]["status"], "BASE_NOT_CONVERGED")
            self.assertFalse(warm.reconciled)
            self.assertEqual(warm.run_calls, 1)

    def test_default_run_does_not_call_reconcile(self):
        with tempfile.TemporaryDirectory() as temp:
            warm = ReconcileApp(base_history=FINAL_RECONCILE_HISTORY)
            cold = ReconcileApp(base_history=FINAL_RECONCILE_HISTORY)
            result, _remaining = self._run(Path(temp).resolve(), [warm, cold])

            self.assertEqual(result["status"], "PASS")
            self.assertFalse(warm.reconciled)
            self.assertEqual(warm.run_calls, 1)
            self.assertNotIn("reconcile", result)

    def test_reconcile_still_requires_cold_numeric_match(self):
        with tempfile.TemporaryDirectory() as temp:
            warm = ReconcileApp()
            cold = ReconcileApp(base_history=FINAL_RECONCILE_HISTORY)
            cold.readback = {"FEED": {"TEMP": 50.5, "UNIT": "C"}}
            result, _remaining = self._run(Path(temp).resolve(), [warm, cold], reconcile=True)

            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertEqual(warm.run_calls, 2)
            self.assertEqual(cold.run_calls, 1)
            self.assertEqual(result["cold_reopen"]["comparison"]["status"], "FAIL")


class ReconcileCliTests(unittest.TestCase):
    def test_parent_command_and_worker_pass_reconcile_flag(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            supervised = {
                "status": "COMPLETED",
                "returncode": 0,
                "stdout": '{"status": "PASS"}\n',
                "stderr": "",
            }
            with mock.patch.object(MODULE, "supervise_worker", return_value=supervised) as supervise:
                MODULE.main(
                    [
                        "--workspace", str(workspace),
                        "--case", str(source),
                        "--allow-run",
                        "--run-id", "parent-reconcile",
                        "--reconcile",
                    ]
                )
            self.assertIn("--reconcile", supervise.call_args.args[0])

            with mock.patch.object(MODULE, "run_case", return_value={"status": "PASS"}) as run:
                with redirect_stdout(io.StringIO()):
                    returncode = MODULE.main(
                        [
                            "--workspace", str(workspace),
                            "--case", str(source),
                            "--allow-run",
                            "--run-id", "worker-reconcile",
                            "--reconcile",
                            "--worker",
                        ]
                    )
            self.assertEqual(returncode, 0)
            self.assertIs(run.call_args.kwargs["reconcile"], True)

    def test_reconcile_default_hard_timeout_covers_base_final_and_cold_runs(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            supervised = {
                "status": "COMPLETED",
                "returncode": 0,
                "stdout": '{"status": "PASS"}\n',
                "stderr": "",
            }
            with mock.patch.object(MODULE, "supervise_worker", return_value=supervised) as supervise:
                with redirect_stdout(io.StringIO()):
                    MODULE.main(
                        [
                            "--workspace", str(workspace),
                            "--case", str(source),
                            "--allow-run",
                            "--timeout", "5",
                            "--reconcile",
                        ]
                    )

        self.assertEqual(supervise.call_args.kwargs["timeout"], 45.0)


V15_CASE_HISTORY = (
    "Calculations begin                              time     0.00\n"
    "      UOS BLOCK H1 MODEL: HEATER                TIME = 0.01\n"
    "GENERATING RESULTS FOR UOS BLOCK H1 MODEL: HEATER\n"
)
V15_RECONCILE_BASE_HISTORY = (
    "LOOP $OLVER01 ITER 2: *** CONVERGED ***\n"
    "BASE ITERATION\n" + V15_CASE_HISTORY
)
V15_RECONCILE_FINAL_HISTORY = (
    "LOOP $OLVER01 ITER 2: *** CONVERGED ***\n"
    "RECONCILED INPUTS\n" + V15_CASE_HISTORY
)


class _RunStatusChild:
    def __init__(self, name, value):
        self.Name = name
        self.Value = value


class _RunStatusNode:
    def __init__(self, uosstat):
        self.Elements = [_RunStatusChild("UOSSTAT", uosstat)]


class _EngineEvidenceTree(_Tree):
    def __init__(self, uosstat):
        self._status = _RunStatusNode(uosstat)

    def FindNode(self, path):
        if path == r"\Data\Results Summary\Run-Status\Output":
            return self._status
        return super().FindNode(path)


class V15HeaterApp(FakeApp):
    def __init__(self, history_text=V15_CASE_HISTORY, uosstat=0):
        super().__init__(history_text)
        self.Tree = _EngineEvidenceTree(uosstat)


class V15ReconcileApp(ReconcileApp):
    def __init__(self, base_history, final_history, uosstat=0):
        super().__init__(base_history, final_history)
        self.Tree = _EngineEvidenceTree(uosstat)


class V15RunCaseEvidenceTests(unittest.TestCase):
    def _run(self, apps, **kwargs):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            remaining = list(apps)
            return MODULE.run_case(
                workspace,
                source,
                allow_run=True,
                app_factory=lambda: remaining.pop(0),
                **kwargs,
            )

    def test_v15_heater_initial_and_cold_use_current_engine_evidence(self):
        result = self._run([V15HeaterApp(), V15HeaterApp()])

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["history"]["completion_basis"], "RESULTS_GENERATED_WITH_ENGINE")
        self.assertEqual(
            result["cold_reopen"]["history"]["completion_basis"],
            "RESULTS_GENERATED_WITH_ENGINE",
        )

    def test_v15_heater_nonzero_uosstat_cannot_use_results_generated(self):
        result = self._run([V15HeaterApp(uosstat=1), V15HeaterApp()])

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertFalse(result["history"]["passed"])
        self.assertIsNone(result["history"]["completion_basis"])

    def test_initial_enthalpy_warning_still_blocks_correct_results(self):
        warning_history = "*   WARNING IN INITIAL ENTHALPY CALCULATION\n" + V15_CASE_HISTORY
        result = self._run(
            [V15HeaterApp(warning_history), V15HeaterApp()]
        )

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["history"]["warnings"], 1)
        self.assertFalse(result["history"]["passed"])

    def test_rstoic_flash_block_execution_initial_and_cold_can_pass(self):
        history = (
            "Calculations begin                              time     0.00\n"
            "      UOS BLOCK R1 MODEL: RSTOIC                TIME = 0.01\n"
            "      UOS BLOCK F1 MODEL: FLASH2                TIME = 0.02\n"
        )
        result = self._run(
            [V15HeaterApp(history), V15HeaterApp(history)]
        )

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["history"]["completion_basis"], "BLOCKS_COMPLETED_WITH_ENGINE")
        self.assertEqual(
            result["cold_reopen"]["history"]["completion_basis"],
            "BLOCKS_COMPLETED_WITH_ENGINE",
        )

    def test_radfrac_iteration_table_initial_and_cold_can_pass(self):
        history = (
            "      UOS BLOCK C1 MODEL: RADFRAC            TIME = 0.03\n"
            "Convergence iterations:\n"
            "  OL ML IL Err/Tol\n"
            "   1 1 3 4.6708\n"
            "   2 8 37 11.777\n"
            "   3 4 12 4.4401\n"
            "   4 3 8 0.41990\n"
            "RESULTS FOR MANIPULATED VARIABLES:\n"
        )
        result = self._run([V15HeaterApp(history), V15HeaterApp(history)])

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(
            result["history"]["convergence_basis"],
            "CONVERGENCE_ITERATIONS_FINAL",
        )
        self.assertEqual(
            result["cold_reopen"]["history"]["convergence_basis"],
            "CONVERGENCE_ITERATIONS_FINAL",
        )

    def test_reconcile_base_final_and_cold_each_use_their_execution(self):
        warm = V15ReconcileApp(
            V15_RECONCILE_BASE_HISTORY,
            V15_RECONCILE_FINAL_HISTORY,
        )
        cold = V15ReconcileApp(
            V15_RECONCILE_FINAL_HISTORY,
            V15_RECONCILE_FINAL_HISTORY,
        )
        result = self._run([warm, cold], reconcile=True)

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(warm.run_calls, 2)
        self.assertEqual(cold.run_calls, 1)
        self.assertEqual(
            result["reconcile"]["base_history"]["completion_basis"],
            "RESULTS_GENERATED_WITH_ENGINE",
        )
        self.assertEqual(result["history"]["completion_basis"], "RESULTS_GENERATED_WITH_ENGINE")
        self.assertEqual(
            result["cold_reopen"]["history"]["completion_basis"],
            "RESULTS_GENERATED_WITH_ENGINE",
        )


DS_REPORT_HEADER = (
    "CONVERGENCE STATUS SUMMARY\n"
    "  DESIGN-SPEC SUMMARY\n"
    "  DESIGN                                                            CONV\n"
    "  SPEC      ERROR        TOLERANCE    ERR/TOL      VARIABLE   STAT  BLOCK\n"
    "  ------    -----        ---------    -------      --------   ----  -----\n"
)


def make_ds_report(error="0.0000", marker="#", spec_id="DS1"):
    return DS_REPORT_HEADER + (
        f"{spec_id}        {error}      0.10000E-03   0.0000       350.00"
        f"     {marker}    $OLVER01\n"
    )


class DesignSpecReportApp(FakeApp):
    def __init__(self, report_text=None):
        super().__init__()
        self.report_text = make_ds_report() if report_text is None else report_text
        self.export_calls = []

    def Export(self, kind, path):
        self.export_calls.append((kind, str(path)))
        Path(path).write_text(self.report_text, encoding="utf-8")


class MissingColdReportApp(DesignSpecReportApp):
    Export = None


class DesignSpecReportTargetTests(unittest.TestCase):
    def setUp(self):
        self.assertIn("report_path", MODULE.evaluate_targets.__code__.co_varnames)

    def _target(self, **changes):
        target = {
            "path": "report:design-spec:DS1:error",
            "unit": "-",
            "comparator": "==",
            "value": 0.0,
            "tolerance": 0.0,
            "required": True,
        }
        target.update(changes)
        return target

    def _evaluate(self, report_text, target):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.rep"
            path.write_text(report_text, encoding="utf-8")
            return MODULE.evaluate_targets(None, [target], report_path=path)[0]

    def _run(self, apps, targets):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        workspace = root / "task"
        workspace.mkdir()
        source = root / "source.apwz"
        source.write_bytes(b"case")
        remaining = list(apps)
        result = MODULE.run_case(
            workspace,
            source,
            allow_run=True,
            targets=targets,
            app_factory=lambda: remaining.pop(0),
        )
        return result, workspace, remaining

    def test_example_and_d_exponent_targets_pass(self):
        for error, expected in (("0.0000", 0.0), ("0.10000D-03", 0.0001)):
            with self.subTest(error=error):
                result = self._evaluate(
                    make_ds_report(error=error),
                    self._target(value=expected),
                )
                self.assertEqual(result["status"], "PASS")
                self.assertEqual(result["actual_value"], expected)
                self.assertEqual(result["actual_unit"], "-")

    def test_out_of_tolerance_missing_id_and_missing_number_fail(self):
        out = self._evaluate(
            make_ds_report(error="0.001"),
            self._target(tolerance=0.000001),
        )
        self.assertEqual(out["status"], "FAIL")
        self.assertEqual(out["reason"], "OUT_OF_TOLERANCE")
        missing = self._evaluate(
            make_ds_report(),
            self._target(path="report:design-spec:DS404:error"),
        )
        self.assertEqual(missing["status"], "FAIL")
        self.assertEqual(missing["reason"], "DESIGN_SPEC_NOT_FOUND")
        malformed = self._evaluate(
            DS_REPORT_HEADER + "DS1 # $OLVER01\n",
            self._target(),
        )
        self.assertEqual(malformed["status"], "FAIL")
        self.assertIsNone(malformed["actual_value"])

    def test_nonconvergence_and_nonfinite_error_fail(self):
        nonconverged = self._evaluate(make_ds_report(marker="*"), self._target())
        self.assertEqual(nonconverged["status"], "FAIL")
        self.assertEqual(nonconverged["reason"], "DESIGN_SPEC_NOT_CONVERGED")
        for value in ("NaN", "Infinity", "1.0D999"):
            with self.subTest(value=value):
                result = self._evaluate(make_ds_report(error=value), self._target())
                self.assertEqual(result["status"], "FAIL")
                self.assertIsNone(result["actual_value"])

    def test_example_run_exports_and_passes_warm_and_cold_reports(self):
        warm = DesignSpecReportApp()
        cold = DesignSpecReportApp()
        result, _workspace, _remaining = self._run([warm, cold], [self._target()])

        self.assertEqual(result["status"], "PASS")
        self.assertTrue(warm.export_calls[0][1].endswith("run.rep"))
        self.assertTrue(cold.export_calls[0][1].endswith("cold_run.rep"))
        self.assertTrue(result["cold_reopen"]["report"]["complete"])
        self.assertEqual(result["cold_reopen"]["targets"][0]["status"], "PASS")

    def test_cold_report_target_values_are_in_numeric_comparison(self):
        warm = DesignSpecReportApp(make_ds_report(error="0.0000"))
        cold = DesignSpecReportApp(make_ds_report(error="0.2"))
        target = self._target(comparator="<=", value=1.0)
        result, _workspace, _remaining = self._run([warm, cold], [target])

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["targets"][0]["status"], "PASS")
        self.assertEqual(result["cold_reopen"]["targets"][0]["status"], "PASS")
        comparison = result["cold_reopen"]["comparison"]
        self.assertEqual(comparison["status"], "FAIL")
        self.assertTrue(
            any(item["path"] == "targets.0.value" for item in comparison["mismatches"])
        )

    def test_cold_missing_report_fails(self):
        warm = DesignSpecReportApp()
        cold = MissingColdReportApp()
        result, _workspace, _remaining = self._run([warm, cold], [self._target()])

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertFalse(result["cold_reopen"]["report"]["complete"])
        self.assertEqual(result["cold_reopen"]["targets"][0]["status"], "FAIL")

    def test_stale_root_report_cannot_satisfy_target(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        workspace = root / "task"
        workspace.mkdir()
        source = root / "source.apwz"
        source.write_bytes(b"case")
        (workspace / "run.rep").write_text(make_ds_report(), encoding="utf-8")
        apps = [NoReportApp(), NoReportApp()]
        result = MODULE.run_case(
            workspace,
            source,
            allow_run=True,
            targets=[self._target()],
            app_factory=lambda: apps.pop(0),
        )

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertIsNone(result["targets"][0]["actual_value"])
        self.assertFalse(result["artifacts"]["report"]["complete"])


HEATX_STREAMS = {
    "hot_in": "HOT-IN",
    "hot_out": "HOT-OUT",
    "cold_in": "COLD-IN",
    "cold_out": "COLD-OUT",
}
HEATX_TEMPERATURES = {
    "hot_in": 400.0,
    "hot_out": 350.0,
    "cold_in": 281.46,
    "cold_out": 338.64,
}


class _HeatXTree(_Tree):
    def __init__(self, temperatures, units=None):
        self._leaves = {}
        for role, stream in HEATX_STREAMS.items():
            if role not in temperatures:
                continue
            if isinstance(units, dict):
                unit = units.get(role, "K")
            else:
                unit = units or "K"
            path = rf"\Data\Streams\{stream}\Output\RES_TEMP"
            self._leaves[path] = _TargetLeaf(temperatures[role], unit)

    def FindNode(self, path):
        if path in self._leaves:
            return self._leaves[path]
        if path.startswith(r"\Data\Streams"):
            return None
        return super().FindNode(path)


class HeatXApp(FakeApp):
    def __init__(self, temperatures=None, units=None):
        super().__init__()
        self.Tree = _HeatXTree(
            HEATX_TEMPERATURES if temperatures is None else temperatures,
            units,
        )


class HeatXDerivedTargetTests(unittest.TestCase):
    def _target(self, kind="LMTD", **changes):
        target = {
            "path": f"derived:heatx:{kind}",
            "unit": "K",
            "comparator": "==",
            "value": 64.88 if kind == "LMTD" else 61.36,
            "tolerance": 0.01,
            "required": True,
            "streams": dict(HEATX_STREAMS),
        }
        target.update(changes)
        return target

    def _run(self, apps, targets):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        workspace = root / "task"
        workspace.mkdir()
        source = root / "source.apwz"
        source.write_bytes(b"case")
        remaining = list(apps)
        result = MODULE.run_case(
            workspace,
            source,
            allow_run=True,
            targets=targets,
            app_factory=lambda: remaining.pop(0),
        )
        return result

    def test_derived_heatx_example_and_equal_differences(self):
        results = MODULE.evaluate_targets(
            HeatXApp(), [self._target(), self._target("MIN_TAPP")]
        )
        self.assertEqual([item["status"] for item in results], ["PASS", "PASS"])
        self.assertAlmostEqual(results[0]["actual_value"], 64.88380232583842)
        self.assertAlmostEqual(results[1]["actual_value"], 61.36)
        self.assertEqual(results[0]["actual_unit"], "K")

        equal_temperatures = {
            "hot_in": 400.0,
            "hot_out": 350.0,
            "cold_in": 300.0,
            "cold_out": 350.0,
        }
        equal_targets = [
            self._target(value=50.0, tolerance=0.0),
            self._target("MIN_TAPP", value=50.0, tolerance=0.0),
        ]
        results = MODULE.evaluate_targets(HeatXApp(equal_temperatures), equal_targets)
        self.assertEqual([item["status"] for item in results], ["PASS", "PASS"])
        self.assertEqual([item["actual_value"] for item in results], [50.0, 50.0])

    def test_missing_mapping_nodes_units_and_nonfinite_values_fail(self):
        missing_mapping = self._target()
        del missing_mapping["streams"]
        result = MODULE.evaluate_targets(HeatXApp(), [missing_mapping])[0]
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["reason"], "DERIVED_STREAMS_REQUIRED")
        self.assertIsNone(result["actual_value"])

        missing_node_temperatures = dict(HEATX_TEMPERATURES)
        del missing_node_temperatures["cold_out"]
        result = MODULE.evaluate_targets(
            HeatXApp(missing_node_temperatures), [self._target()]
        )[0]
        self.assertEqual(result["status"], "FAIL")
        self.assertIsNone(result["actual_value"])

        result = MODULE.evaluate_targets(
            HeatXApp(units={"cold_in": "C"}), [self._target()]
        )[0]
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["reason"], "UNIT_MISMATCH")

        nonfinite = dict(HEATX_TEMPERATURES) | {"hot_in": float("nan")}
        result = MODULE.evaluate_targets(HeatXApp(nonfinite), [self._target()])[0]
        self.assertEqual(result["status"], "FAIL")
        self.assertIsNone(result["actual_value"])

    def test_countercurrent_crossover_fails(self):
        crossed = dict(HEATX_TEMPERATURES) | {"cold_out": 400.0}
        result = MODULE.evaluate_targets(HeatXApp(crossed), [self._target()])[0]

        self.assertEqual(result["status"], "FAIL")
        self.assertIsNone(result["actual_value"])

    def test_derived_heatx_run_and_cold_pass(self):
        result = self._run(
            [HeatXApp(), HeatXApp()],
            [self._target(), self._target("MIN_TAPP")],
        )

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["cold_reopen"]["comparison"]["status"], "PASS")
        self.assertAlmostEqual(
            result["cold_reopen"]["targets"][0]["actual_value"],
            64.88380232583842,
        )
        self.assertAlmostEqual(
            result["cold_reopen"]["targets"][1]["actual_value"],
            61.36,
        )

    def test_derived_heatx_cold_values_are_in_numeric_comparison(self):
        cold_temperatures = {
            "hot_in": 400.0,
            "hot_out": 350.0,
            "cold_in": 300.0,
            "cold_out": 350.0,
        }
        target = self._target(comparator="<=", value=100.0, tolerance=0.0)
        result = self._run(
            [HeatXApp(), HeatXApp(cold_temperatures)],
            [target],
        )

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["targets"][0]["status"], "PASS")
        self.assertEqual(result["cold_reopen"]["targets"][0]["status"], "PASS")
        comparison = result["cold_reopen"]["comparison"]
        self.assertEqual(comparison["status"], "FAIL")
        self.assertTrue(
            any(item["path"] == "targets.0.value" for item in comparison["mismatches"])
        )


HEATX_NATIVE_REPORT = """BLOCK: HX1      MODEL: HEATX
  LOG-MEAN TEMPERATURE DIFFERENCE:
    LMTD CORRECTION FACTOR                                  1.0000
    LMTD (CORRECTED)               K                       60.2617
                       ***  ZONE RESULTS  ***
  TEMPERATURE LEAVING EACH ZONE:
                                    HOT
        -------------------------------------------------------------
 HOT IN  |             VAP             |             COND            | HOT OUT
 ------> |                             |                             |------>
  400.0  |                        370.0|                             |  368.5
         |                             |                             |
 COLDOUT |             LIQ             |             LIQ             | COLDIN
 <------ |                             |                             |<------
  338.6  |                        313.0|                             |  300.0
         |                             |                             |
        -------------------------------------------------------------
                                    COLD
"""


class HeatXReportTargetTests(unittest.TestCase):
    def _target(self, metric="lmtd", **changes):
        target = {
            "path": f"report:heatx:HX1:{metric}",
            "unit": "K",
            "comparator": "==",
            "value": 60.2617 if metric == "lmtd" else 57.0,
            "tolerance": 0.0001,
            "required": True,
        }
        target.update(changes)
        return target

    def _evaluate(self, report_text, targets, *, report_path=True):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.rep"
            path.write_text(report_text, encoding="utf-8")
            return MODULE.evaluate_targets(
                None,
                targets,
                report_path=path if report_path else None,
            )

    def _run(self, apps, targets):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        workspace = root / "task"
        workspace.mkdir()
        source = root / "source.apwz"
        source.write_bytes(b"case")
        remaining = list(apps)
        return MODULE.run_case(
            workspace,
            source,
            allow_run=True,
            targets=targets,
            app_factory=lambda: remaining.pop(0),
        )

    def test_native_lmtd_and_internal_min_approach_pass(self):
        results = self._evaluate(
            HEATX_NATIVE_REPORT,
            [self._target(), self._target("min-tapproach")],
        )

        self.assertEqual([item["status"] for item in results], ["PASS", "PASS"])
        self.assertEqual([item["actual_value"] for item in results], [60.2617, 57.0])
        self.assertEqual([item["source"] for item in results], ["heatx-report", "heatx-report"])
        self.assertEqual(results[1]["zone_profile"]["approaches"][1], 57.0)

    def test_wrong_block_bad_report_and_missing_report_fail_without_values(self):
        wrong = self._evaluate(
            HEATX_NATIVE_REPORT,
            [self._target(path="report:heatx:OTHER:lmtd")],
        )[0]
        self.assertEqual(wrong["status"], "FAIL")
        self.assertEqual(wrong["reason"], "HEATX_BLOCK_NOT_FOUND")
        self.assertIsNone(wrong["actual_value"])

        malformed = self._evaluate(
            HEATX_NATIVE_REPORT.replace("370.0", "******", 1),
            [self._target("min-tapproach")],
        )[0]
        self.assertEqual(malformed["status"], "FAIL")
        self.assertIsNone(malformed["actual_value"])

        missing = self._evaluate(
            HEATX_NATIVE_REPORT,
            [self._target()],
            report_path=False,
        )[0]
        self.assertEqual(missing["status"], "FAIL")
        self.assertEqual(missing["reason"], "REPORT_NOT_AVAILABLE")
        self.assertIsNone(missing["actual_value"])

    def test_legacy_derived_metrics_are_explicit_endpoint_approximations(self):
        target = {
            "path": "derived:heatx:LMTD",
            "unit": "K",
            "comparator": ">",
            "value": 0,
            "tolerance": 0,
            "required": True,
            "streams": dict(HEATX_STREAMS),
        }
        result = MODULE.evaluate_targets(HeatXApp(), [target])[0]

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["source"], "derived-heatx-endpoint")
        self.assertEqual(result["approximation"], "endpoint_only")

    def test_report_targets_export_and_pass_warm_and_cold_reports(self):
        warm = DesignSpecReportApp(HEATX_NATIVE_REPORT)
        cold = DesignSpecReportApp(HEATX_NATIVE_REPORT)
        result = self._run([warm, cold], [self._target(), self._target("min-tapproach")])

        self.assertEqual(result["status"], "PASS")
        self.assertTrue(warm.export_calls[0][1].endswith("run.rep"))
        self.assertTrue(cold.export_calls[0][1].endswith("cold_run.rep"))
        self.assertTrue(result["cold_reopen"]["report"]["complete"])
        self.assertEqual(result["cold_reopen"]["comparison"]["status"], "PASS")
        self.assertEqual(
            [item["status"] for item in result["cold_reopen"]["targets"]],
            ["PASS", "PASS"],
        )

    def test_cold_native_values_are_in_numeric_comparison(self):
        warm = DesignSpecReportApp(HEATX_NATIVE_REPORT)
        cold = DesignSpecReportApp(HEATX_NATIVE_REPORT.replace("60.2617", "60.0000", 1))
        target = self._target(comparator="<=", value=100.0, tolerance=0.0)
        result = self._run([warm, cold], [target])

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["targets"][0]["status"], "PASS")
        self.assertEqual(result["cold_reopen"]["targets"][0]["status"], "PASS")
        comparison = result["cold_reopen"]["comparison"]
        self.assertEqual(comparison["status"], "FAIL")
        self.assertTrue(
            any(item["path"] == "targets.0.value" for item in comparison["mismatches"])
        )

    def test_cold_missing_or_incomplete_report_fails(self):
        warm = DesignSpecReportApp(HEATX_NATIVE_REPORT)
        cold = MissingColdReportApp(HEATX_NATIVE_REPORT)
        result = self._run([warm, cold], [self._target()])

        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertFalse(result["cold_reopen"]["report"]["complete"])
        self.assertEqual(result["cold_reopen"]["targets"][0]["status"], "FAIL")
        self.assertIsNone(result["cold_reopen"]["targets"][0]["actual_value"])

    def test_nonpositive_zone_approach_cannot_fake_warm_or_cold_target_pass(self):
        for cold_out, expected in (("400.0", 0.0), ("401.0", -1.0)):
            with self.subTest(cold_out=cold_out):
                report_text = HEATX_NATIVE_REPORT.replace("338.6", cold_out, 1)
                target = self._target(
                    "min-tapproach",
                    comparator="==",
                    value=expected,
                    tolerance=0.0,
                )
                result = self._run(
                    [DesignSpecReportApp(report_text), DesignSpecReportApp(report_text)],
                    [target],
                )

                self.assertEqual(
                    [
                        result["targets"][0]["status"],
                        result["cold_reopen"]["targets"][0]["status"],
                    ],
                    ["FAIL", "FAIL"],
                )
                self.assertEqual(result["status"], "NOT_DELIVERABLE")
                self.assertNotEqual(result["cold_reopen"]["status"], "PASS")
                for target_result in (
                    result["targets"][0], result["cold_reopen"]["targets"][0]
                ):
                    self.assertEqual(target_result["reason"], "REPORT_PARSE_FAILED")
                    self.assertIsNone(target_result["actual_value"])
                for report_path in (
                    result["artifacts"]["report"]["path"],
                    result["cold_reopen"]["report"]["path"],
                ):
                    parsed = MODULE.parse_heatx_report(report_path)
                    self.assertEqual(parsed["status"], "PARSE_ERRORS")
                    block = parsed["blocks"]["hx1"]
                    self.assertEqual(block["status"], "PARSE_ERRORS")
                    self.assertEqual(
                        block["zone_profile"]["approaches"][0], expected
                    )
                    self.assertEqual(block["min_tapproach"]["value"], expected)


if __name__ == "__main__":
    unittest.main()
