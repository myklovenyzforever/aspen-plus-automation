from __future__ import annotations

import csv
import importlib.util
import io
import json
import math
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPT_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


try:
    scenario = load_module("scenario_runner", "scenario_runner.py")
    IMPORT_ERROR = None
except (ModuleNotFoundError, FileNotFoundError) as exc:
    scenario = None
    IMPORT_ERROR = exc

run_case_module = load_module("scenario_test_run_case", "run_case_and_verify.py")

VARIABLE_PATH = r"\Data\Blocks\B1\Input\X"
OUTPUT_PATH = r"\Data\Blocks\B1\Output\Y"


def make_spec(base_case):
    return {
        "name": "温度扫描",
        "base_case": str(base_case),
        "variables": [{
            "name": "x",
            "path": VARIABLE_PATH,
            "unit": "K",
            "lower": 0.0,
            "upper": 2.0,
            "values": [0.0, 1.0, 2.0],
        }],
        "grid": {"type": "full_factorial"},
        "outputs": [{
            "name": "objective",
            "path": OUTPUT_PATH,
            "unit": "kW",
            "comparator": "<=",
            "value": 100.0,
            "tolerance": 0.0,
            "required": True,
        }],
        "acceptance": "strict-zero",
        "on_failure": "continue",
        "seed": 17,
        "budget": {"max_points": 10, "wall_time_seconds": 100.0},
        "resume": True,
    }


def passed_run(x, run_id="run"):
    return {
        "status": "PASS",
        "run_id": run_id,
        "readback": {"values": {"objective": {
            "value": 2.0 * x,
            "unit": "kW",
            "path": OUTPUT_PATH,
        }}},
    }


class ModuleTests(unittest.TestCase):
    def setUp(self):
        if scenario is None:
            self.fail(f"scenario_runner is unavailable: {IMPORT_ERROR}")


class ScenarioSpecTests(ModuleTests):
    def test_full_factorial_and_explicit_points_are_deterministic(self):
        spec = make_spec("unused.apwz")
        spec["variables"].append({
            "name": "y",
            "path": r"\Data\Blocks\B1\Input\Y",
            "unit": "bar",
            "lower": 10,
            "upper": 20,
            "values": [10, 20],
        })
        spec["budget"]["max_points"] = 6

        points = scenario.generate_points(spec)

        self.assertEqual(points, [
            {"x": 0.0, "y": 10}, {"x": 0.0, "y": 20},
            {"x": 1.0, "y": 10}, {"x": 1.0, "y": 20},
            {"x": 2.0, "y": 10}, {"x": 2.0, "y": 20},
        ])
        spec.pop("grid")
        spec["points"] = [{"x": 2, "y": 20}, {"x": 0, "y": 10}]
        self.assertEqual(scenario.generate_points(spec), [{"x": 2, "y": 20}, {"x": 0, "y": 10}])

    def test_spec_rejects_bad_paths_units_bounds_and_acceptance(self):
        spec = make_spec("unused.apwz")
        spec["variables"][0].pop("path")
        spec["variables"][0]["unit"] = " "
        spec["variables"][0]["lower"] = 3
        spec["outputs"][0]["comparator"] = "approximately"
        spec["outputs"][0]["tolerance"] = -1
        spec["seed"] = True

        errors = scenario.validate_scenario_spec(spec)
        text = "\n".join(errors).lower()

        for expected in ("path", "unit", "lower", "comparator", "tolerance", "seed"):
            self.assertIn(expected, text)

    def test_explicit_point_must_be_finite_unique_and_inside_bounds(self):
        spec = make_spec("unused.apwz")
        spec.pop("grid")
        spec["points"] = [{"x": 3}, {"x": math.nan}]
        errors = scenario.validate_scenario_spec(spec)
        text = "\n".join(errors).lower()
        self.assertIn("upper", text)
        self.assertIn("finite", text)
        spec["points"] = [{"x": 1}, {"x": 1}]
        self.assertIn("duplicate", "\n".join(scenario.validate_scenario_spec(spec)).lower())

    def test_max_points_rejects_an_oversized_plan_before_execution(self):
        spec = make_spec("unused.apwz")
        spec["budget"]["max_points"] = 2
        self.assertIn("max_points", "\n".join(scenario.validate_scenario_spec(spec)))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec["base_case"] = str(source)
            calls = []
            with self.assertRaises(scenario.ScenarioSpecError):
                scenario.ScenarioRunner(spec, root / "out", lambda context: calls.append(context)).run()
            self.assertEqual(calls, [])


class ScenarioExecutionTests(ModuleTests):
    def test_failure_isolation_jsonl_directories_summaries_and_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source case.apwz"
            source.write_bytes(b"original")
            spec = make_spec(source)
            output = root / "扫描输出"
            calls = []
            jsonl_lengths = []

            def fake_runner(context):
                self.assertFalse(list(context["workspace"].glob("*.his")))
                calls.append(context)
                x = context["variables"]["x"]["value"]
                (context["workspace"] / "current.his").write_text(context["run_id"], encoding="utf-8")
                if x == 1:
                    jsonl_lengths.append(len((output / "results.jsonl").read_text(encoding="utf-8").splitlines()))
                    return {"status": "NOT_DELIVERABLE", "diagnostics": ["injected failure"]}
                return passed_run(x)

            result = scenario.ScenarioRunner(spec, output, fake_runner).run()

            self.assertEqual([row["status"] for row in result["records"]], ["PASS", "FAILED", "PASS"])
            self.assertEqual(result["status"], "COMPLETED_WITH_FAILURES")
            self.assertEqual(result["counts"], {
                "planned": 3, "completed": 3, "succeeded": 2,
                "failed": 1, "pending": 0, "resumed": 0,
            })
            self.assertEqual(len(calls), 3)
            self.assertEqual(jsonl_lengths, [1])
            self.assertEqual(source.read_bytes(), b"original")
            run_ids = [row["run_id"] for row in result["records"]]
            self.assertEqual(len(set(run_ids)), 3)
            for row in result["records"]:
                run_dir = output / "runs" / row["run_id"]
                self.assertTrue(run_dir.is_dir())
                self.assertTrue((run_dir / "scenario_input.json").is_file())
                self.assertTrue((run_dir / "result.json").is_file())
            lines = (output / "results.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            with (output / "summary.csv").open(encoding="utf-8", newline="") as handle:
                csv_rows = list(csv.DictReader(handle))
            self.assertEqual(len(csv_rows), 3)
            self.assertEqual(csv_rows[1]["objective"], "")
            self.assertNotEqual(csv_rows[0]["objective"], "0")
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["seed"], 17)

            original_jsonl = (output / "results.jsonl").read_bytes()
            resumed = scenario.ScenarioRunner(
                spec, output, lambda context: self.fail("completed point was repeated")
            ).run()
            self.assertEqual(resumed["counts"]["resumed"], 3)
            self.assertEqual((output / "results.jsonl").read_bytes(), original_jsonl)

    def test_resume_refuses_terminal_record_without_run_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            output = root / "out"

            def fake_runner(context):
                return passed_run(context["variables"]["x"]["value"])

            result = scenario.ScenarioRunner(spec, output, fake_runner).run()
            missing_run = result["records"][0]["run_id"]
            (output / "runs" / missing_run).rename(root / "missing-run")

            with self.assertRaisesRegex(scenario.ScenarioSpecError, "evidence"):
                scenario.ScenarioRunner(
                    spec, output, lambda context: self.fail("incomplete point was repeated")
                ).run()

    def test_runner_exception_is_a_failure_not_a_zero_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)

            def fake_runner(context):
                if context["variables"]["x"]["value"] == 1:
                    raise RuntimeError("fake COM failed")
                return passed_run(context["variables"]["x"]["value"])

            result = scenario.ScenarioRunner(spec, root / "out", fake_runner).run()
            failed = result["records"][1]
            self.assertEqual(failed["status"], "FAILED")
            self.assertIn("fake COM failed", failed["error"])
            self.assertIsNone(failed["outputs"]["objective"]["value"])

    def test_stop_failure_policy_preserves_pending_points(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["on_failure"] = "stop"
            calls = []

            def fake_runner(context):
                calls.append(context)
                raise RuntimeError("stop here")

            result = scenario.ScenarioRunner(spec, root / "out", fake_runner).run()
            self.assertEqual(len(calls), 1)
            self.assertEqual(result["status"], "STOPPED")
            self.assertEqual(result["counts"]["pending"], 2)
            self.assertEqual([point["status"] for point in result["points"]], ["FAILED", "PENDING", "PENDING"])

    def test_resume_separates_a_complete_last_record_without_newline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["on_failure"] = "stop"
            output = root / "out"

            def interrupting_runner(context):
                raise RuntimeError("interrupted batch")

            scenario.ScenarioRunner(spec, output, interrupting_runner).run()
            results_path = output / "results.jsonl"
            results_path.write_bytes(results_path.read_bytes().rstrip(b"\r\n"))
            calls = []

            def fake_runner(context):
                calls.append(context)
                return passed_run(context["variables"]["x"]["value"])

            result = scenario.ScenarioRunner(spec, output, fake_runner).run()

            self.assertEqual(result["counts"]["resumed"], 1)
            self.assertEqual(len(calls), 2)
            lines = results_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual([json.loads(line)["status"] for line in lines], ["FAILED", "PASS", "PASS"])

    def test_wall_time_budget_stops_between_points_and_keeps_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["budget"]["wall_time_seconds"] = 3
            now = [0.0]
            calls = []

            def clock():
                return now[0]

            def fake_runner(context):
                calls.append(context)
                now[0] += 2
                return passed_run(context["variables"]["x"]["value"])

            result = scenario.ScenarioRunner(spec, root / "out", fake_runner, monotonic=clock).run()
            self.assertEqual(len(calls), 2)
            self.assertEqual(result["status"], "BUDGET_EXCEEDED")
            self.assertEqual(result["stop_reason"], "wall_time_exceeded")
            self.assertEqual(result["counts"]["completed"], 2)
            self.assertEqual(result["counts"]["pending"], 1)
            self.assertEqual(len((root / "out" / "results.jsonl").read_text().splitlines()), 2)

    def test_required_outputs_reject_bad_units_nonfinite_and_missing_values(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["variables"][0]["upper"] = 3
            spec.pop("grid")
            spec["points"] = [{"x": 0}, {"x": 1}, {"x": 2}, {"x": 3}]
            spec["outputs"].append({"name": "optional", "path": "optional", "unit": "kW", "required": False})

            def fake_runner(context):
                x = context["variables"]["x"]["value"]
                values = {}
                if x == 0:
                    values["objective"] = {"value": 1, "unit": "bar", "path": OUTPUT_PATH}
                elif x == 1:
                    values["objective"] = {"value": math.nan, "unit": "kW", "path": OUTPUT_PATH}
                elif x == 3:
                    values["objective"] = {"value": 1, "unit": "kW", "path": OUTPUT_PATH}
                return {"status": "PASS", "readback": {"values": values}}

            result = scenario.ScenarioRunner(spec, root / "out", fake_runner).run()
            self.assertEqual([row["status"] for row in result["records"]], ["FAILED", "FAILED", "FAILED", "PASS"])
            self.assertEqual(result["records"][0]["outputs"]["objective"]["status"], "UNIT_MISMATCH")
            self.assertEqual(result["records"][1]["outputs"]["objective"]["status"], "NON_FINITE")
            self.assertEqual(result["records"][2]["outputs"]["objective"]["status"], "MISSING")
            self.assertEqual(result["records"][3]["outputs"]["optional"]["status"], "MISSING")
            self.assertNotIn("NaN", (root / "out" / "summary.json").read_text(encoding="utf-8"))

    def test_comparator_and_tolerance_control_acceptance(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["outputs"][0].update({"comparator": "==", "value": 1.0, "tolerance": 0.1})
            values = iter([1.0, 1.2, 1.05])

            def fake_runner(context):
                value = next(values)
                return {"status": "PASS", "readback": {"values": {"objective": {
                    "value": value, "unit": "kW", "path": OUTPUT_PATH,
                }}}}

            result = scenario.ScenarioRunner(spec, root / "out", fake_runner).run()
            self.assertEqual([row["status"] for row in result["records"]], ["PASS", "FAILED", "PASS"])
            self.assertEqual(result["records"][1]["outputs"]["objective"]["status"], "OUT_OF_TOLERANCE")

    def test_relational_comparators_honor_tolerance_and_strict_boundaries(self):
        cases = (
            ("tolerance-inside", 49.95, ">=", 0.1, True),
            ("adjusted-boundary", 49.9, ">=", 0.1, True),
            ("tolerance-outside", 49.89, ">=", 0.1, False),
            ("tolerance-inside", 49.95, ">", 0.1, True),
            ("adjusted-boundary", 49.9, ">", 0.1, False),
            ("tolerance-outside", 49.89, ">", 0.1, False),
            ("tolerance-inside", 50.05, "<=", 0.1, True),
            ("adjusted-boundary", 50.1, "<=", 0.1, True),
            ("tolerance-outside", 50.11, "<=", 0.1, False),
            ("tolerance-inside", 50.05, "<", 0.1, True),
            ("adjusted-boundary", 50.1, "<", 0.1, False),
            ("tolerance-outside", 50.11, "<", 0.1, False),
            ("zero-below", 49.95, ">=", 0.0, False),
            ("zero-equal", 50.0, ">=", 0.0, True),
            ("zero-above", 50.05, ">", 0.0, True),
            ("zero-equal", 50.0, ">", 0.0, False),
            ("zero-above", 50.05, "<=", 0.0, False),
            ("zero-equal", 50.0, "<=", 0.0, True),
            ("zero-below", 49.95, "<", 0.0, True),
            ("zero-equal", 50.0, "<", 0.0, False),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            for index, (boundary, actual, comparator, tolerance, passed) in enumerate(cases):
                with self.subTest(boundary=boundary, actual=actual, comparator=comparator, tolerance=tolerance):
                    spec = make_spec(source)
                    spec.pop("grid")
                    spec["points"] = [{"x": 0.0}]
                    spec["outputs"][0].update({
                        "comparator": comparator, "value": 50.0, "tolerance": tolerance,
                    })

                    def fake_runner(_context, value=actual):
                        return {"status": "PASS", "readback": {"values": {"objective": {
                            "value": value, "unit": "kW", "path": OUTPUT_PATH,
                        }}}}

                    result = scenario.ScenarioRunner(spec, root / f"out-{index}", fake_runner).run()
                    record = result["records"][0]
                    self.assertEqual(
                        record["outputs"]["objective"]["status"],
                        "PASS" if passed else "OUT_OF_TOLERANCE",
                    )
                    self.assertEqual(record["status"], "PASS" if passed else "FAILED")
                    self.assertEqual(result["status"], "PASS" if passed else "COMPLETED_WITH_FAILURES")

    def test_seed_and_inputs_reproduce_run_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)

            def fake_runner(context):
                return passed_run(context["variables"]["x"]["value"])

            first = scenario.ScenarioRunner(spec, root / "one", fake_runner).run()
            second = scenario.ScenarioRunner(spec, root / "two", fake_runner).run()
            self.assertEqual(first["scenario_fingerprint"], second["scenario_fingerprint"])
            self.assertEqual(
                [row["run_id"] for row in first["records"]],
                [row["run_id"] for row in second["records"]],
            )


class _DataNode:
    def NextIncomplete(self, _path):
        return 0


class _ValueNode:
    def __init__(self, unit="K"):
        self.Value = 0.0
        self.UnitString = unit


class _Tree:
    def __init__(self, unit="K"):
        self.data = _DataNode()
        self.variable = _ValueNode(unit)

    def FindNode(self, path):
        if path == r"\Data":
            return self.data
        if path == VARIABLE_PATH:
            return self.variable
        return None


class _FakeApp:
    IsRunning = False

    def __init__(self, unit="K"):
        self.Tree = _Tree(unit)
        self.readback = {"objective": {"value": 1.0, "unit": "kW", "path": OUTPUT_PATH}}

    def InitFromFile2(self, path, _visible):
        Path(path).with_suffix(".his").write_text("RUN COMPLETED NORMALLY\n", encoding="utf-8")

    def Reinitialize(self):
        return None

    def Run2(self, asynchronous):
        assert asynchronous is False

    def SaveAs2(self, path, _overwrite):
        Path(path).write_bytes(b"fake apwz")

    def Export(self, _kind, path):
        Path(path).write_text("fake report", encoding="utf-8")

    def Quit(self):
        return None


class RunCaseAdapterTests(ModuleTests):
    def context(self, root, unit="K"):
        source = root / "source.apwz"
        source.write_bytes(b"case")
        workspace = root / "run"
        workspace.mkdir()
        return {
            "workspace": workspace,
            "source_case": source,
            "variables": {"x": {"path": VARIABLE_PATH, "unit": unit, "value": 320.0}},
            "acceptance": "strict-zero",
            "run_id": "run-x",
        }

    def test_adapter_runs_existing_run_case_and_sets_variables_after_open(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            apps = []

            def factory():
                app = _FakeApp()
                apps.append(app)
                return app

            runner = scenario.adapt_run_case(
                run_case_module.run_case,
                app_factory=factory,
                allow_run=True,
                timeout=10,
            )
            result = runner(self.context(root))

            self.assertEqual(result["status"], "PASS", result.get("diagnostics"))
            self.assertEqual(len(apps), 2)
            self.assertTrue(all(app.Tree.variable.Value == 320.0 for app in apps))

    def test_adapter_rejects_actual_unit_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            runner = scenario.adapt_run_case(
                run_case_module.run_case,
                app_factory=lambda: _FakeApp(unit="bar"),
                allow_run=True,
            )
            result = runner(self.context(root))
            self.assertEqual(result["status"], "NOT_DELIVERABLE")
            self.assertIn("unit", " ".join(result["diagnostics"]).lower())

    def test_adapter_accepts_legacy_run_case_signature(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()

            def legacy_run_case(workspace, source_case, *, allow_run, acceptance, timeout, app_factory):
                app_factory()
                return {"status": "PASS"}

            runner = scenario.adapt_run_case(
                legacy_run_case,
                app_factory=object,
                allow_run=True,
            )
            result = runner(self.context(root))
            self.assertEqual(result["status"], "PASS")


class HardBudgetLibraryTests(ModuleTests):
    def test_stop_request_finishes_current_point_and_preserves_pending(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            stopped = [False]

            def fake_runner(context):
                stopped[0] = True
                return passed_run(context["variables"]["x"]["value"])

            try:
                runner = scenario.ScenarioRunner(
                    spec, root / "out", fake_runner,
                    stop_requested=lambda: stopped[0],
                )
            except TypeError as exc:
                self.fail(f"ScenarioRunner stop-request contract is missing: {exc}")
            result = runner.run()

            self.assertEqual(result["status"], "STOPPED")
            self.assertEqual(result["stop_reason"], "stop_requested")
            self.assertEqual(result["counts"]["completed"], 1)
            self.assertEqual(result["counts"]["pending"], 2)
            self.assertEqual(len((root / "out" / "results.jsonl").read_text().splitlines()), 1)

    def test_adapter_records_ownership_before_run_and_forwards_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            events = []
            recorded = []
            forwarded = {}

            def fake_run_case(workspace, source_case, *, allow_run, acceptance, timeout,
                              app_factory, run_id=None, stop_requested=None):
                forwarded.update({"run_id": run_id, "allow_run": allow_run})
                app_factory()
                events.append("run")
                return {"status": "PASS", "stop_seen": stop_requested()}

            def factory():
                events.append("factory")
                return object()

            def recorder(path, run_id, before):
                events.append("record")
                recorded.append((Path(path), run_id, before))

            try:
                runner = scenario.adapt_run_case(
                    fake_run_case,
                    app_factory=factory,
                    allow_run=True,
                    ownership_path=root / "supervision" / "owned-pids.json",
                    ownership_run_id="scenario-parent",
                    pid_snapshot=lambda: events.append("snapshot") or {99},
                    ownership_recorder=recorder,
                    stop_requested=lambda: True,
                )
            except TypeError as exc:
                self.fail(f"run_case ownership adapter contract is missing: {exc}")
            result = runner({
                "workspace": root / "run",
                "source_case": root / "source.apwz",
                "variables": {},
                "acceptance": "strict-zero",
                "run_id": "run-x",
            })

            self.assertEqual(result["status"], "PASS")
            self.assertTrue(result["stop_seen"])
            self.assertEqual(forwarded, {"run_id": "run-x", "allow_run": True})
            self.assertEqual(recorded, [(
                root / "supervision" / "owned-pids.json", "scenario-parent", {99},
            )])
            self.assertEqual(events, ["snapshot", "factory", "record", "run"])


class ScenarioCliTests(ModuleTests):
    def setUp(self):
        super().setUp()
        self.assertTrue(callable(getattr(scenario, "main", None)), "scenario CLI is missing")

    def write_spec(self, root, spec):
        path = root / "scenario.json"
        path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        return path

    def base_args(self, spec_path, output):
        return [
            "--spec", str(spec_path), "--output-dir", str(output),
            "--allow-run", "--timeout", "12",
        ]

    def test_parent_supervises_worker_and_enforces_minimum_hard_deadline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["budget"]["wall_time_seconds"] = 5
            spec_path = self.write_spec(root, spec)
            output = root / "out"
            calls = []
            connection = sys.modules["aspen_connection"]

            class FakeWorker:
                pid = 901

                def __init__(self):
                    self.killed = False
                    self.returncode = None
                    self.stdout = io.BytesIO()
                    self.stderr = io.BytesIO()

                def communicate(self, timeout=None):
                    if self.killed:
                        return b"out", b"err"
                    raise subprocess.TimeoutExpired("worker", timeout)

                def kill(self):
                    self.killed = True
                    self.returncode = -9

            process = FakeWorker()

            def supervised_with_fake_worker(command, **kwargs):
                calls.append((command, kwargs))
                (kwargs["evidence_dir"] / "owned-pids.json").write_text(json.dumps({
                    "run_id": kwargs["run_id"], "owned_pids": [201], "complete": True,
                }), encoding="utf-8")
                return connection.supervise_worker(
                    command,
                    popen_factory=lambda *_args, **_kwargs: process,
                    **kwargs,
                )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(connection, "aspen_pid_snapshot", return_value={200, 201, 202}),
                mock.patch.object(connection, "_terminate_pid", return_value=(True, "")) as terminate,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                returncode = scenario.main(
                    self.base_args(spec_path, output) + ["--hard-timeout", "2", "--stop-grace", "0.1"],
                    supervisor=supervised_with_fake_worker,
                )

            self.assertEqual(returncode, 1, stderr.getvalue())
            self.assertEqual(len(calls), 1)
            command, kwargs = calls[0]
            self.assertIn("--worker", command)
            self.assertIn("--allow-run", command)
            self.assertEqual(kwargs["timeout"], 2.0)
            self.assertEqual(kwargs["stop_grace"], 0.1)
            self.assertEqual(kwargs["evidence_dir"], output / "supervision" / kwargs["run_id"])
            self.assertTrue(process.killed)
            self.assertEqual([call.args[0] for call in terminate.call_args_list], [201])
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "TIMEOUT")
            self.assertEqual(payload["supervision"]["cleanup"]["terminated_aspen_pids"], [201])
            self.assertTrue((kwargs["evidence_dir"] / "supervision.json").is_file())
            self.assertTrue((kwargs["evidence_dir"] / "timeout.json").is_file())

    def test_spec_wall_time_is_the_parent_deadline_without_override(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec = make_spec(source)
            spec["budget"]["wall_time_seconds"] = 5
            spec_path = self.write_spec(root, spec)
            calls = []

            def fake_supervisor(command, **kwargs):
                calls.append(kwargs)
                return {
                    "status": "COMPLETED", "timed_out": False, "returncode": 0,
                    "stdout": json.dumps({"status": "PASS"}), "stderr": "", "cleanup": None,
                }

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                returncode = scenario.main(
                    self.base_args(spec_path, root / "out"), supervisor=fake_supervisor,
                )

            self.assertEqual(returncode, 0)
            self.assertEqual(calls[0]["timeout"], 5.0)

    def test_worker_cli_resume_does_not_repeat_completed_points(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.apwz"
            source.write_bytes(b"case")
            spec_path = self.write_spec(root, make_spec(source))
            output = root / "out"
            calls = []

            def fake_runner(context):
                calls.append(context)
                return passed_run(context["variables"]["x"]["value"])

            def invoke(parent_id):
                evidence = output / "supervision" / parent_id
                args = self.base_args(spec_path, output) + [
                    "--worker", "--run-id", parent_id, "--evidence-dir", str(evidence),
                ]
                stdout = io.StringIO()
                stderr = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    returncode = scenario.main(args, worker_runner=fake_runner)
                return returncode, stdout.getvalue(), stderr.getvalue()

            first_code, first_out, first_err = invoke("parent-one")
            second_code, second_out, second_err = invoke("parent-two")

            self.assertEqual(first_code, 0, first_err)
            self.assertEqual(second_code, 0, second_err)
            self.assertEqual(json.loads(first_out)["counts"]["completed"], 3)
            self.assertEqual(json.loads(second_out)["counts"]["resumed"], 3)
            self.assertEqual(len(calls), 3)
            self.assertEqual(len((output / "results.jsonl").read_text().splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
