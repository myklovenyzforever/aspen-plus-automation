from __future__ import annotations

import importlib.util
import io
import json
import math
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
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
    optimizer = load_module("optimizer_adapter", "optimizer_adapter.py")
    IMPORT_ERROR = None
except (ModuleNotFoundError, FileNotFoundError) as exc:
    optimizer = None
    IMPORT_ERROR = exc


def make_spec():
    return {
        "variables": [{"name": "x", "lower": 0.0, "upper": 5.0, "integer": False}],
        "objective": {"name": "f", "sense": "minimize"},
        "constraints": [],
        "budget": {"max_evaluations": 30, "wall_time_seconds": 100.0},
        "failure_penalty": 1000000.0,
        "x_tolerance": 0.000001,
        "confirmation_tolerance": 0.000001,
        "seed": 23,
    }


class Evaluator:
    def __init__(self, function, constraints=None, failures=None):
        self.function = function
        self.constraints = constraints or {}
        self.failures = failures or set()
        self.calls = []

    def __call__(self, point):
        self.calls.append(dict(point))
        x = point["x"]
        run_id = f"run-{len(self.calls)}"
        outputs = {"f": {"value": self.function(x), "unit": ""}}
        for name, function in self.constraints.items():
            outputs[name] = {"value": function(x), "unit": ""}
        status = "FAILED" if x in self.failures else "PASS"
        return {
            "point_id": f"point-{len(self.calls)}",
            "run_id": run_id,
            "variables": dict(point),
            "status": status,
            "outputs": outputs,
            "error": "injected" if status == "FAILED" else None,
        }


class ModuleTests(unittest.TestCase):
    def setUp(self):
        if optimizer is None:
            self.fail(f"optimizer_adapter is unavailable: {IMPORT_ERROR}")


class OptimizationSpecTests(ModuleTests):
    def test_objective_constraints_integer_budget_and_penalty_are_explicit(self):
        spec = make_spec()
        spec["variables"][0].pop("integer")
        spec.pop("constraints")
        spec["budget"] = {}
        spec["failure_penalty"] = math.inf
        errors = "\n".join(optimizer.validate_optimization_spec(spec)).lower()
        for expected in ("integer", "constraints", "max_evaluations", "failure_penalty"):
            self.assertIn(expected, errors)

    def test_invalid_bounds_rounding_and_objective_are_rejected(self):
        spec = make_spec()
        spec["variables"][0].update({"lower": 6, "integer": True, "rounding": "silent"})
        spec["objective"]["sense"] = "best"
        spec["constraints"] = [{"name": "c", "comparator": "<=", "tolerance": 0}]
        errors = "\n".join(optimizer.validate_optimization_spec(spec)).lower()
        for expected in ("upper", "rounding", "sense", "value"):
            self.assertIn(expected, errors)


class BoundedSolverTests(ModuleTests):
    def test_scalar_bounded_solver_confirms_its_best_point(self):
        result = optimizer.bounded_minimize_1d(
            lambda x: (x - 1.0) ** 2,
            0.0,
            3.0,
            max_evaluations=20,
            failure_penalty=1000.0,
            x_tolerance=0.000001,
            confirmation_tolerance=0.000001,
        )
        self.assertEqual(result["status"], "CONFIRMED")
        self.assertAlmostEqual(result["best_point"]["x"], 1.0, places=3)
        self.assertTrue(result["best_point"]["confirmed"])
        self.assertEqual(result["best_point"]["label"], "best_point_of_this_search")
        self.assertLessEqual(result["evaluations"], 20)
        self.assertEqual(result["history"][-1]["purpose"], "confirmation")

    def test_scalar_solver_does_not_turn_exceptions_into_valid_best(self):
        result = optimizer.bounded_minimize_1d(
            lambda x: (_ for _ in ()).throw(RuntimeError("failed")),
            0.0,
            1.0,
            max_evaluations=4,
            failure_penalty=-1000.0,
        )
        self.assertEqual(result["status"], "NO_FEASIBLE_POINT")
        self.assertIsNone(result["best_point"])
        self.assertTrue(all(not row["valid"] for row in result["history"]))
        self.assertTrue(all(row["value"] == -1000.0 for row in result["history"]))


class OptimizationAdapterTests(ModuleTests):
    def test_continuous_minimum_is_independently_replayed(self):
        evaluator = Evaluator(lambda x: (x - 2.0) ** 2)
        result = optimizer.optimize_1d(make_spec(), evaluator)

        self.assertEqual(result["status"], "CONFIRMED")
        self.assertAlmostEqual(result["best_point"]["x"], 2.0, places=3)
        self.assertTrue(result["best_point"]["confirmed"])
        self.assertEqual(result["best_point"]["label"], "best_point_of_this_search")
        self.assertNotEqual(result["best_point"]["run_id"], result["best_point"]["confirmation_run_id"])
        self.assertEqual(result["history"][-1]["purpose"], "confirmation")
        self.assertEqual(result["search_scope"], "bounded_1d")
        self.assertLessEqual(result["evaluations"], 30)

    def test_constraints_exclude_otherwise_better_points(self):
        spec = make_spec()
        spec["budget"]["max_evaluations"] = 35
        spec["constraints"] = [{"name": "c", "comparator": "<=", "value": 0.0, "tolerance": 0.0}]
        evaluator = Evaluator(lambda x: (x - 4.0) ** 2, {"c": lambda x: x - 3.0})

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "CONFIRMED")
        self.assertLessEqual(result["best_point"]["x"], 3.000001)
        self.assertAlmostEqual(result["best_point"]["x"], 3.0, places=2)
        self.assertTrue(result["best_point"]["feasible"])

    def test_failed_point_cannot_win_even_with_a_lower_penalty(self):
        spec = make_spec()
        spec["failure_penalty"] = -1000000.0
        evaluator = Evaluator(lambda x: (x - 2.0) ** 2, failures={0.0})

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "CONFIRMED")
        self.assertNotEqual(result["best_point"]["x"], 0.0)
        self.assertTrue(result["best_point"]["feasible"])
        self.assertTrue(any(row["status"] == "FAILED" for row in result["history"]))

    def test_no_feasible_point_is_not_an_optimization_success(self):
        spec = make_spec()
        spec["budget"]["max_evaluations"] = 8
        spec["constraints"] = [{"name": "c", "comparator": "<=", "value": 0.0, "tolerance": 0.0}]
        evaluator = Evaluator(lambda x: 0.0, {"c": lambda x: 1.0})

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "NO_FEASIBLE_POINT")
        self.assertIsNone(result["best_point"])
        self.assertFalse(any(row["purpose"] == "confirmation" for row in result["history"]))

    def test_integer_space_uses_explicit_integer_values(self):
        spec = make_spec()
        spec["variables"][0].update({"upper": 4, "integer": True, "rounding": "nearest"})
        spec["budget"]["max_evaluations"] = 10
        evaluator = Evaluator(lambda x: (x - 3) ** 2)

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "CONFIRMED")
        self.assertEqual(result["best_point"]["x"], 3)
        self.assertIsInstance(result["best_point"]["x"], int)
        self.assertTrue(all(isinstance(row["x"], int) for row in result["history"]))

    def test_maximize_uses_the_declared_objective_sense(self):
        spec = make_spec()
        spec["variables"][0]["upper"] = 3.0
        spec["objective"]["sense"] = "maximize"
        spec["budget"]["max_evaluations"] = 6
        evaluator = Evaluator(lambda x: x)

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "CONFIRMED")
        self.assertEqual(result["best_point"]["x"], 3.0)
        self.assertEqual(result["best_point"]["objective"], 3.0)

    def test_evaluation_budget_includes_confirmation_and_preserves_history(self):
        spec = make_spec()
        spec["variables"][0].update({"lower": -1.0, "upper": 1.0})
        spec["budget"]["max_evaluations"] = 4
        evaluator = Evaluator(lambda x: x * x)

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "CONFIRMED")
        self.assertEqual(result["evaluations"], 4)
        self.assertEqual(len(result["history"]), 4)
        self.assertEqual(result["search"]["stop_reason"], "evaluation_budget_exhausted")
        self.assertEqual(result["history"][-1]["purpose"], "confirmation")

    def test_time_budget_prevents_unconfirmed_success(self):
        spec = make_spec()
        spec["budget"].update({"max_evaluations": 20, "wall_time_seconds": 2})
        now = [0.0]

        def clock():
            return now[0]

        def evaluator(point):
            now[0] += 1
            return Evaluator(lambda x: x * x)(point)

        result = optimizer.optimize_1d(spec, evaluator, monotonic=clock)

        self.assertEqual(result["status"], "BUDGET_EXHAUSTED")
        self.assertIsNone(result["best_point"])
        self.assertIsNotNone(result["candidate"])
        self.assertLessEqual(result["evaluations"], 3)

    def test_confirmation_mismatch_blocks_best_point(self):
        spec = make_spec()
        spec["variables"][0]["upper"] = 1.0
        spec["budget"]["max_evaluations"] = 3
        calls = []

        def evaluator(point):
            calls.append(dict(point))
            x = point["x"]
            value = 10.0 if len(calls) == 3 else x
            return {
                "point_id": f"point-{len(calls)}", "run_id": f"run-{len(calls)}",
                "variables": dict(point), "status": "PASS",
                "outputs": {"f": {"value": value, "unit": ""}}, "error": None,
            }

        result = optimizer.optimize_1d(spec, evaluator)

        self.assertEqual(result["status"], "CONFIRMATION_FAILED")
        self.assertIsNone(result["best_point"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(result["confirmation"]["objective"], 10.0)

    def test_generic_objective_protocol_applies_penalty_and_budget(self):
        spec = make_spec()
        spec["budget"]["max_evaluations"] = 2
        spec["failure_penalty"] = 123.0

        def failing_evaluator(point):
            raise RuntimeError("unavailable")

        adapter = optimizer.OptimizationAdapter(spec, failing_evaluator)
        self.assertEqual(adapter.objective(2.0), 123.0)
        evaluation = adapter.evaluate(2.0)
        self.assertEqual(evaluation["score"], 123.0)
        self.assertFalse(evaluation["feasible"])
        self.assertIsNone(evaluation["objective"])
        self.assertEqual(len(adapter.history), 2)
        with self.assertRaises(optimizer.OptimizationBudgetExceeded):
            adapter.evaluate(2.0)


class OptimizationSpecEntryTests(ModuleTests):
    def make_specs(self, root, penalty=1000000.0):
        source = root / "source.apwz"
        source.write_bytes(b"case")
        scenario_spec = {
            "name": "optimizer-cli",
            "base_case": str(source),
            "variables": [{
                "name": "x", "path": r"\Data\Input\X", "unit": "K",
                "lower": 0.0, "upper": 2.0,
            }],
            "points": [{"x": 0.0}],
            "outputs": [{"name": "f", "path": "f", "unit": "unit", "required": True}],
            "budget": {"max_points": 1},
        }
        optimization_spec = make_spec()
        optimization_spec["variables"][0].update({"lower": 0.0, "upper": 2.0})
        optimization_spec["budget"]["max_evaluations"] = 8
        optimization_spec["failure_penalty"] = penalty
        return scenario_spec, optimization_spec

    def test_spec_driven_entry_writes_json_and_confirms_independently(self):
        self.assertTrue(callable(getattr(optimizer, "run_optimization", None)), "spec entry is missing")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            scenario_spec, optimization_spec = self.make_specs(root)

            def fake_runner(context):
                x = context["variables"]["x"]["value"]
                return {"status": "PASS", "readback": {"values": {"f": {
                    "value": (x - 1.0) ** 2, "unit": "unit", "path": "f",
                }}}}

            result = optimizer.run_optimization(
                optimization_spec, scenario_spec, root / "out", fake_runner,
            )

            self.assertEqual(result["status"], "CONFIRMED")
            self.assertNotEqual(
                result["best_point"]["run_id"],
                result["best_point"]["confirmation_run_id"],
            )
            persisted = json.loads((root / "out" / "optimization.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["status"], "CONFIRMED")
            self.assertEqual(persisted["evaluations"], result["evaluations"])

    def test_cli_outputs_json_and_failure_cannot_become_best(self):
        self.assertTrue(callable(getattr(optimizer, "main", None)), "optimizer CLI is missing")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            scenario_spec, optimization_spec = self.make_specs(root, penalty=-1000000.0)
            scenario_path = root / "scenario.json"
            optimization_path = root / "optimization-spec.json"
            scenario_path.write_text(json.dumps(scenario_spec), encoding="utf-8")
            optimization_path.write_text(json.dumps(optimization_spec), encoding="utf-8")

            def fake_runner(context):
                x = context["variables"]["x"]["value"]
                failed = x == 0.0
                return {
                    "status": "FAILED" if failed else "PASS",
                    "readback": {"values": {"f": {
                        "value": -100.0 if failed else (x - 1.0) ** 2,
                        "unit": "unit", "path": "f",
                    }}},
                }

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                returncode = optimizer.main([
                    "--spec", str(optimization_path),
                    "--scenario-spec", str(scenario_path),
                    "--output-dir", str(root / "out"),
                    "--allow-run", "--timeout", "5",
                ], runner=fake_runner)

            self.assertEqual(returncode, 0, stderr.getvalue())
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["status"], "CONFIRMED")
            self.assertNotEqual(result["best_point"]["x"], 0.0)
            self.assertTrue(any(row["status"] == "FAILED" for row in result["history"]))
            self.assertNotEqual(
                result["best_point"]["run_id"],
                result["best_point"]["confirmation_run_id"],
            )
            self.assertEqual(
                json.loads((root / "out" / "optimization.json").read_text(encoding="utf-8")),
                result,
            )


if __name__ == "__main__":
    unittest.main()
