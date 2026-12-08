"""Controlled serial scenario scans with resumable, per-point evidence.

The injected runner receives one context dictionary and returns a run summary.
Use ``adapt_run_case`` for the project's existing ``run_case`` function.  This
module does not create COM objects itself; the default adapter obtains them
through ``aspen_connection`` only when a run is explicitly authorized.
Library wall-time budgets are checked between synchronous point calls.  The
formal CLI additionally supervises the whole worker with a parent-enforced
hard deadline and run-owned process cleanup.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import inspect
import itertools
import json
import math
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping


class ScenarioSpecError(ValueError):
    pass


_TOP_LEVEL = {
    "name", "base_case", "variables", "points", "grid", "outputs",
    "acceptance", "on_failure", "seed", "budget", "resume",
}
_VARIABLE_KEYS = {"name", "path", "unit", "lower", "upper", "values", "integer"}
_OUTPUT_KEYS = {"name", "path", "unit", "comparator", "value", "target", "tolerance", "required"}
_BUDGET_KEYS = {"max_points", "wall_time_seconds"}
_COMPARATORS = {"==", "!=", "<", "<=", ">", ">="}
_RESERVED_NAMES = {"point_id", "point_index", "run_id", "status", "error", "run_status"}
_TERMINAL = {"PASS", "FAILED"}


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _unknown_keys(value: Mapping[str, Any], allowed: set[str], label: str, errors: list[str]) -> None:
    for key in value:
        if key not in allowed:
            errors.append(f"{label} has unknown field: {key}")


def _validate_number(value: Any, label: str, errors: list[str]) -> None:
    if not _finite(value):
        errors.append(f"{label} must be a finite numeric value")


def _validate_point_value(value: Any, variable: Mapping[str, Any], label: str, errors: list[str]) -> None:
    if not _finite(value):
        errors.append(f"{label} must be finite")
        return
    lower = variable.get("lower")
    upper = variable.get("upper")
    if _finite(lower) and value < lower:
        errors.append(f"{label} must be >= lower bound {lower}")
    if _finite(upper) and value > upper:
        errors.append(f"{label} must be <= upper bound {upper}")
    if variable.get("integer", False) and not float(value).is_integer():
        errors.append(f"{label} must be an integer")


def _grid_definition(spec: Mapping[str, Any], errors: list[str]) -> tuple[str | None, Any]:
    has_points = "points" in spec
    has_grid = "grid" in spec
    if has_points == has_grid:
        errors.append("exactly one of points or grid is required")
        return None, None
    if has_points:
        return "explicit", spec.get("points")
    grid = spec.get("grid")
    if isinstance(grid, list):
        return "explicit", grid
    if not isinstance(grid, dict):
        errors.append("grid must be an object or an explicit point list")
        return None, None
    _unknown_keys(grid, {"type", "points"}, "grid", errors)
    kind = grid.get("type")
    if kind == "full_factorial":
        if "points" in grid:
            errors.append("full_factorial grid does not accept points")
        return kind, None
    if kind == "explicit":
        return kind, grid.get("points")
    errors.append("grid.type must be full_factorial or explicit")
    return None, None


def validate_scenario_spec(spec: dict[str, Any]) -> list[str]:
    if not isinstance(spec, dict):
        return ["scenario_spec root must be an object"]
    errors: list[str] = []
    _unknown_keys(spec, _TOP_LEVEL, "scenario_spec", errors)
    for field in ("name", "base_case"):
        value = spec.get(field)
        if field == "base_case" and isinstance(value, Path):
            continue
        if not _text(value):
            errors.append(f"{field} must be a non-empty string")

    variables = spec.get("variables")
    variable_names: list[str] = []
    if not isinstance(variables, list) or not variables:
        errors.append("variables must be a non-empty list")
        variables = []
    for index, variable in enumerate(variables):
        label = f"variables[{index}]"
        if not isinstance(variable, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(variable, _VARIABLE_KEYS, label, errors)
        for field in ("name", "path", "unit"):
            if not _text(variable.get(field)):
                errors.append(f"{label}.{field} must be a non-empty string")
        name = variable.get("name")
        if _text(name):
            folded = name.strip().casefold()
            if folded in {item.casefold() for item in variable_names}:
                errors.append(f"duplicate variable name: {name}")
            if folded in _RESERVED_NAMES:
                errors.append(f"variable name is reserved: {name}")
            variable_names.append(name.strip())
        lower = variable.get("lower")
        upper = variable.get("upper")
        _validate_number(lower, f"{label}.lower", errors)
        _validate_number(upper, f"{label}.upper", errors)
        if _finite(lower) and _finite(upper) and lower > upper:
            errors.append(f"{label}.lower must be <= upper")
        if "integer" in variable and not isinstance(variable["integer"], bool):
            errors.append(f"{label}.integer must be boolean")

    outputs = spec.get("outputs")
    output_names: set[str] = set()
    if not isinstance(outputs, list) or not outputs:
        errors.append("outputs must be a non-empty list")
        outputs = []
    for index, output in enumerate(outputs):
        label = f"outputs[{index}]"
        if not isinstance(output, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(output, _OUTPUT_KEYS, label, errors)
        for field in ("name", "path"):
            if not _text(output.get(field)):
                errors.append(f"{label}.{field} must be a non-empty string")
        name = output.get("name")
        if _text(name):
            folded = name.strip().casefold()
            if folded in output_names or folded in {item.casefold() for item in variable_names}:
                errors.append(f"duplicate or colliding output name: {name}")
            if folded in _RESERVED_NAMES:
                errors.append(f"output name is reserved: {name}")
            output_names.add(folded)
        if "unit" in output and not isinstance(output["unit"], str):
            errors.append(f"{label}.unit must be a string")
        if "required" in output and not isinstance(output["required"], bool):
            errors.append(f"{label}.required must be boolean")
        comparator = output.get("comparator")
        has_target = "value" in output or "target" in output
        if "value" in output and "target" in output:
            errors.append(f"{label} cannot contain both value and target")
        if comparator is not None and comparator not in _COMPARATORS:
            errors.append(f"{label}.comparator is unsupported")
        if comparator is not None and not has_target:
            errors.append(f"{label} comparator requires a target value")
        if has_target and comparator is None:
            errors.append(f"{label} target value requires a comparator")
        if has_target:
            _validate_number(output.get("value", output.get("target")), f"{label}.value", errors)
        tolerance = output.get("tolerance", 0.0)
        _validate_number(tolerance, f"{label}.tolerance", errors)
        if _finite(tolerance) and tolerance < 0:
            errors.append(f"{label}.tolerance must be non-negative")

    acceptance = spec.get("acceptance", "strict-zero")
    if acceptance not in {"strict-zero", "documented-transient"}:
        errors.append("acceptance must be strict-zero or documented-transient")
    if spec.get("on_failure", "continue") not in {"continue", "stop"}:
        errors.append("on_failure must be continue or stop")
    seed = spec.get("seed", 0)
    if not isinstance(seed, int) or isinstance(seed, bool):
        errors.append("seed must be an integer")
    if "resume" in spec and not isinstance(spec["resume"], bool):
        errors.append("resume must be boolean")

    budget = spec.get("budget", {})
    if not isinstance(budget, dict):
        errors.append("budget must be an object")
        budget = {}
    else:
        _unknown_keys(budget, _BUDGET_KEYS, "budget", errors)
    max_points = budget.get("max_points", 1000)
    if not isinstance(max_points, int) or isinstance(max_points, bool) or max_points <= 0:
        errors.append("budget.max_points must be a positive integer")
        max_points = None
    wall_time = budget.get("wall_time_seconds")
    if wall_time is not None:
        _validate_number(wall_time, "budget.wall_time_seconds", errors)
        if _finite(wall_time) and wall_time <= 0:
            errors.append("budget.wall_time_seconds must be positive")

    kind, definition = _grid_definition(spec, errors)
    point_count: int | None = None
    if kind == "full_factorial":
        point_count = 1
        for index, variable in enumerate(variables):
            if not isinstance(variable, dict):
                point_count = None
                continue
            values = variable.get("values")
            if not isinstance(values, list) or not values:
                errors.append(f"variables[{index}].values must be a non-empty list for full_factorial")
                point_count = None
                continue
            seen = set()
            for value_index, value in enumerate(values):
                _validate_point_value(value, variable, f"variables[{index}].values[{value_index}]", errors)
                if _finite(value) and value in seen:
                    errors.append(f"variables[{index}].values contains duplicate value: {value}")
                if _finite(value):
                    seen.add(value)
            if point_count is not None:
                point_count *= len(values)
    elif kind == "explicit":
        if not isinstance(definition, list) or not definition:
            errors.append("explicit points must be a non-empty list")
        else:
            point_count = len(definition)
            names = [item.get("name") for item in variables if isinstance(item, dict)]
            seen_points = set()
            for index, point in enumerate(definition):
                if not isinstance(point, dict):
                    errors.append(f"points[{index}] must be an object")
                    continue
                expected = {name for name in names if _text(name)}
                actual = set(point)
                if actual != expected:
                    errors.append(f"points[{index}] must define exactly: {sorted(expected)}")
                key = []
                for variable in variables:
                    if not isinstance(variable, dict):
                        continue
                    name = variable.get("name")
                    if name not in point:
                        continue
                    value = point[name]
                    _validate_point_value(value, variable, f"points[{index}].{name}", errors)
                    key.append((name, value) if _finite(value) else (name, repr(value)))
                frozen = tuple(key)
                if frozen in seen_points:
                    errors.append(f"points[{index}] is a duplicate point")
                seen_points.add(frozen)
    if point_count is not None and max_points is not None and point_count > max_points:
        errors.append(f"planned point count {point_count} exceeds budget.max_points {max_points}")
    return errors


def _normalize_spec(spec: dict[str, Any]) -> dict[str, Any]:
    errors = validate_scenario_spec(spec)
    if errors:
        raise ScenarioSpecError("; ".join(errors))
    result = copy.deepcopy(spec)
    result["name"] = result["name"].strip()
    result["base_case"] = str(result["base_case"])
    result["acceptance"] = result.get("acceptance", "strict-zero")
    result["on_failure"] = result.get("on_failure", "continue")
    result["seed"] = result.get("seed", 0)
    result["resume"] = result.get("resume", True)
    budget = dict(result.get("budget", {}))
    budget.setdefault("max_points", 1000)
    budget.setdefault("wall_time_seconds", None)
    result["budget"] = budget
    for variable in result["variables"]:
        variable["name"] = variable["name"].strip()
        variable["path"] = variable["path"].strip()
        variable["unit"] = variable["unit"].strip()
        variable["integer"] = variable.get("integer", False)
    for output in result["outputs"]:
        output["name"] = output["name"].strip()
        output["path"] = output["path"].strip()
        if "unit" in output:
            output["unit"] = output["unit"].strip()
        output["required"] = output.get("required", True)
        target = output.pop("target", output.pop("value", None))
        if target is not None:
            output["target"] = target
        output["tolerance"] = output.get("tolerance", 0.0)
    if "points" in result:
        result["grid"] = {"type": "explicit", "points": result.pop("points")}
    elif isinstance(result["grid"], list):
        result["grid"] = {"type": "explicit", "points": result["grid"]}
    return result


def load_scenario_spec(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    if source.suffix.lower() not in {".json", ".jsn"}:
        raise ScenarioSpecError("scenario_spec must be a JSON file")
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScenarioSpecError(f"cannot read scenario_spec: {exc}") from exc
    if not isinstance(value, dict):
        raise ScenarioSpecError("scenario_spec root must be an object")
    if "base_case" in value and isinstance(value["base_case"], str):
        base = Path(value["base_case"]).expanduser()
        if not base.is_absolute():
            value["base_case"] = str((source.resolve().parent / base).resolve())
    _normalize_spec(value)
    return value


def generate_points(spec: dict[str, Any]) -> list[dict[str, Any]]:
    normalized = _normalize_spec(spec)
    grid = normalized["grid"]
    if grid["type"] == "explicit":
        return copy.deepcopy(grid["points"])
    variables = normalized["variables"]
    return [
        {variable["name"]: value for variable, value in zip(variables, values)}
        for values in itertools.product(*(variable["values"] for variable in variables))
    ]


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return repr(value)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(_json_safe(payload), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _compare(value: float, comparator: str, target: float, tolerance: float) -> bool:
    if comparator == "==":
        return abs(value - target) <= tolerance
    if comparator == "!=":
        return abs(value - target) > tolerance
    if comparator == "<":
        return value < target + tolerance
    if comparator == "<=":
        return value <= target + tolerance
    if comparator == ">":
        return value > target - tolerance
    if comparator == ">=":
        return value >= target - tolerance
    raise ScenarioSpecError(f"unsupported comparator: {comparator}")


def _find_output(summary: Mapping[str, Any], output: Mapping[str, Any]) -> Any:
    roots = [
        summary.get("outputs"),
        (summary.get("readback") or {}).get("values") if isinstance(summary.get("readback"), dict) else None,
        summary.get("readback"),
        summary,
    ]
    name = output["name"]
    path = output["path"]
    for root in roots:
        if not isinstance(root, Mapping):
            continue
        if name in root:
            return root[name]
        if path in root:
            return root[path]
    seen: set[int] = set()

    def walk(value: Any) -> Any:
        if not isinstance(value, Mapping) or id(value) in seen:
            return None
        seen.add(id(value))
        if value.get("path") == path and "value" in value:
            return value
        for child in value.values():
            found = walk(child)
            if found is not None:
                return found
        return None

    for root in roots:
        found = walk(root)
        if found is not None:
            return found
    return None


def extract_outputs(run_summary: Mapping[str, Any], outputs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for output in outputs:
        name = output["name"]
        record: dict[str, Any] = {
            "name": name,
            "path": output["path"],
            "value": None,
            "unit": None,
            "expected_unit": output.get("unit"),
            "required": output.get("required", True),
            "comparator": output.get("comparator"),
            "target": output.get("target"),
            "tolerance": output.get("tolerance", 0.0),
            "status": "MISSING",
            "error": "output was not found",
        }
        raw = _find_output(run_summary, output)
        if raw is None:
            records[name] = record
            continue
        if isinstance(raw, Mapping) and "value" in raw:
            value = raw["value"]
            actual_unit = raw.get("unit", raw.get("UnitString"))
            actual_path = raw.get("path", output["path"])
        else:
            value = raw
            actual_unit = None
            actual_path = output["path"]
        record["unit"] = actual_unit
        record["path"] = actual_path
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            record["status"] = "INVALID"
            record["error"] = "output value is not numeric"
            records[name] = record
            continue
        if not math.isfinite(value):
            record["status"] = "NON_FINITE"
            record["error"] = "output value is not finite"
            records[name] = record
            continue
        record["value"] = value
        expected_unit = output.get("unit")
        if expected_unit is not None and (not isinstance(actual_unit, str) or actual_unit.strip() != expected_unit):
            record["status"] = "UNIT_MISMATCH"
            record["error"] = f"expected unit {expected_unit!r}, got {actual_unit!r}"
            records[name] = record
            continue
        comparator = output.get("comparator")
        if comparator is None:
            record["status"] = "PRESENT"
            record["error"] = None
        elif _compare(value, comparator, output["target"], output.get("tolerance", 0.0)):
            record["status"] = "PASS"
            record["error"] = None
        else:
            record["status"] = "OUT_OF_TOLERANCE"
            record["error"] = f"{value} does not satisfy {comparator} {output['target']}"
        records[name] = record
    return records


class _VariableApp:
    def __init__(
        self,
        app: Any,
        variables: Mapping[str, Any],
        errors: list[str] | None = None,
    ):
        self._app = app
        self._variables = variables
        self._errors = errors

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app, name)

    def _apply_variables(self) -> None:
        for name, variable in self._variables.items():
            node = self._app.Tree.FindNode(variable["path"])
            if node is None:
                raise RuntimeError(f"variable {name} path not found: {variable['path']}")
            expected_unit = variable["unit"]
            actual_unit = getattr(node, "UnitString", None)
            if not isinstance(actual_unit, str) or actual_unit.strip() != expected_unit:
                raise RuntimeError(
                    f"variable {name} unit mismatch: expected {expected_unit!r}, got {actual_unit!r}"
                )
            expected_value = variable["value"]
            node.Value = expected_value
            actual_value = node.Value
            if isinstance(expected_value, (int, float)) and not isinstance(expected_value, bool):
                matches = _finite(actual_value) and math.isclose(
                    float(actual_value), float(expected_value), rel_tol=1e-9, abs_tol=1e-12
                )
            else:
                matches = actual_value == expected_value
            if not matches:
                raise RuntimeError(
                    f"variable {name} readback mismatch: {actual_value!r} != {expected_value!r}"
                )

    def _apply_after_open(self) -> None:
        try:
            self._apply_variables()
        except Exception as exc:
            if self._errors is not None:
                self._errors.append(str(exc))
            raise

    def InitFromFile2(self, *args: Any) -> Any:
        result = self._app.InitFromFile2(*args)
        self._apply_after_open()
        return result

    def InitFromArchive2(self, *args: Any) -> Any:
        result = self._app.InitFromArchive2(*args)
        self._apply_after_open()
        return result


def adapt_run_case(
    run_case_func: Callable[..., dict[str, Any]] | None = None,
    *,
    app_factory: Callable[[], Any] | None = None,
    allow_run: bool = False,
    timeout: float = 180,
    ownership_path: str | Path | None = None,
    ownership_run_id: str | None = None,
    pid_snapshot: Callable[[], set[int]] | None = None,
    ownership_recorder: Callable[[str | Path, str, set[int]], Any] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    if run_case_func is None:
        from run_case_and_verify import run_case as run_case_func
    if ownership_path is not None and not ownership_run_id:
        raise ValueError("ownership_run_id is required when ownership_path is set")
    if ownership_run_id is not None and ownership_path is None:
        raise ValueError("ownership_path is required when ownership_run_id is set")

    def default_factory() -> Any:
        from aspen_connection import dispatch_document
        return dispatch_document()[0]

    def default_snapshot() -> set[int]:
        from aspen_connection import aspen_pid_snapshot
        return aspen_pid_snapshot()

    def default_recorder(path: str | Path, run_id: str, before: set[int]) -> Any:
        from aspen_connection import record_new_aspen_pids
        return record_new_aspen_pids(path, run_id, before)

    factory = app_factory or default_factory
    snapshot = pid_snapshot or default_snapshot
    recorder = ownership_recorder or default_recorder

    def runner(context: dict[str, Any]) -> dict[str, Any]:
        variables = context.get("variables") or {}
        variable_errors: list[str] = []

        def wrapped_factory() -> Any:
            if ownership_path is None:
                return _VariableApp(factory(), variables, variable_errors)
            before = snapshot()
            try:
                app = factory()
            except Exception:
                try:
                    recorder(ownership_path, ownership_run_id, before)
                except Exception as record_exc:
                    variable_errors.append(f"ownership recording failed: {record_exc}")
                raise
            try:
                recorder(ownership_path, ownership_run_id, before)
            except Exception:
                from aspen_connection import quit_app
                quit_app(app)
                raise
            return _VariableApp(app, variables, variable_errors)

        kwargs = {
            "allow_run": allow_run,
            "acceptance": context.get("acceptance", "strict-zero"),
            "timeout": timeout,
            "app_factory": wrapped_factory,
        }
        try:
            parameters = inspect.signature(run_case_func).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        optional = {
            "run_id": context.get("run_id"),
            "stop_requested": stop_requested,
        }
        for name, value in optional.items():
            if accepts_kwargs or name in parameters:
                kwargs[name] = value
        result = run_case_func(
            Path(context["workspace"]),
            Path(context["source_case"]),
            **kwargs,
        )
        diagnostics = result.setdefault("diagnostics", [])
        for message in variable_errors:
            if message not in diagnostics:
                diagnostics.append(message)
        return result

    return runner


class ScenarioRunner:
    def __init__(
        self,
        spec: dict[str, Any],
        output_dir: str | Path,
        runner: Callable[[dict[str, Any]], Mapping[str, Any]],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        stop_requested: Callable[[], bool] | None = None,
    ):
        self.spec = _normalize_spec(spec)
        self.base_case = Path(self.spec["base_case"]).expanduser().resolve()
        if not self.base_case.is_file():
            raise FileNotFoundError(f"base case does not exist: {self.base_case}")
        self.spec["base_case"] = str(self.base_case)
        self.points = generate_points(self.spec)
        self.output_dir = Path(output_dir).expanduser().resolve()
        self.runs_dir = self.output_dir / "runs"
        self.results_path = self.output_dir / "results.jsonl"
        self.runner = runner
        self.monotonic = monotonic
        self.stop_requested = stop_requested
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        identity = copy.deepcopy(self.spec)
        for key in ("budget", "resume", "on_failure"):
            identity.pop(key, None)
        identity["source_sha256"] = _sha256(self.base_case)
        encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
        self.scenario_fingerprint = hashlib.sha256(encoded).hexdigest()

    def _point_id(self, variables: Mapping[str, Any]) -> str:
        payload = json.dumps(
            {"scenario": self.scenario_fingerprint, "variables": variables},
            ensure_ascii=False, sort_keys=True, allow_nan=False,
        ).encode("utf-8")
        return "point-" + hashlib.sha256(payload).hexdigest()[:20]

    def _new_run_directory(self, point_id: str) -> tuple[str, Path]:
        stem = "run-" + point_id.removeprefix("point-")[:16]
        attempts = [0]
        for path in self.runs_dir.iterdir():
            if path.is_dir() and path.name.startswith(stem + "-a"):
                try:
                    attempts.append(int(path.name.rsplit("-a", 1)[1]))
                except ValueError:
                    continue
        run_id = f"{stem}-a{max(attempts) + 1:04d}"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(exist_ok=False)
        return run_id, run_dir

    def _validate_single_point(self, variables: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(variables, Mapping):
            raise ScenarioSpecError("point variables must be a mapping")
        expected = {variable["name"] for variable in self.spec["variables"]}
        if set(variables) != expected:
            raise ScenarioSpecError(f"point must define exactly: {sorted(expected)}")
        errors: list[str] = []
        for variable in self.spec["variables"]:
            name = variable["name"]
            _validate_point_value(variables.get(name), variable, f"point.{name}", errors)
        if errors:
            raise ScenarioSpecError("; ".join(errors))
        return dict(variables)

    def _execute_point(
        self,
        variables: Mapping[str, Any],
        point_index: int | None,
        purpose: str,
    ) -> dict[str, Any]:
        variables = self._validate_single_point(variables)
        point_id = self._point_id(variables)
        run_id, run_dir = self._new_run_directory(point_id)
        input_dir = run_dir / "input"
        input_dir.mkdir()
        snapshot = input_dir / self.base_case.name
        shutil.copy2(self.base_case, snapshot)
        payload = {}
        for variable in self.spec["variables"]:
            name = variable["name"]
            payload[name] = {
                "path": variable["path"],
                "unit": variable["unit"],
                "lower": variable["lower"],
                "upper": variable["upper"],
                "value": variables[name],
            }
        input_snapshot = {
            "run_id": run_id,
            "point_id": point_id,
            "source_case": str(self.base_case),
            "source_sha256": _sha256(self.base_case),
            "snapshot": str(snapshot),
            "snapshot_sha256": _sha256(snapshot),
            "variables": payload,
            "seed": self.spec["seed"],
        }
        _write_json(run_dir / "scenario_input.json", input_snapshot)
        context = {
            "run_id": run_id,
            "point_id": point_id,
            "point_index": point_index,
            "purpose": purpose,
            "workspace": run_dir,
            "source_case": snapshot,
            "variables": payload,
            "acceptance": self.spec["acceptance"],
            "seed": self.spec["seed"],
        }
        error = None
        try:
            summary = self.runner(context)
            if not isinstance(summary, Mapping):
                raise TypeError("runner must return a run summary mapping")
            summary = dict(summary)
            run_status = str(summary.get("status", "UNKNOWN"))
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            summary = {"status": "EXCEPTION", "diagnostics": [error]}
            run_status = "EXCEPTION"
        outputs = extract_outputs(summary, self.spec["outputs"])
        failed_outputs = [
            f"{name}:{record['status']}"
            for name, record in outputs.items()
            if record["required"] and record["status"] not in {"PASS", "PRESENT"}
        ]
        status = "PASS" if run_status == "PASS" and not failed_outputs else "FAILED"
        diagnostics = summary.get("diagnostics", [])
        if isinstance(diagnostics, str):
            diagnostics = [diagnostics]
        elif not isinstance(diagnostics, (list, tuple)):
            diagnostics = [repr(diagnostics)]
        messages = [str(item) for item in diagnostics]
        if error:
            messages.insert(0, error)
        if run_status != "PASS" and not messages:
            messages.append(f"runner status: {run_status}")
        messages.extend(failed_outputs)
        record = {
            "scenario_fingerprint": self.scenario_fingerprint,
            "point_id": point_id,
            "point_index": point_index,
            "run_id": run_id,
            "purpose": purpose,
            "status": status,
            "run_status": run_status,
            "variables": dict(variables),
            "outputs": outputs,
            "error": "; ".join(messages) if messages else None,
            "diagnostics": messages,
            "workspace": str(run_dir),
            "source_case": str(snapshot),
            "input_snapshot": str(run_dir / "scenario_input.json"),
            "run_summary": str(run_dir / "run_summary.json") if (run_dir / "run_summary.json").is_file() else None,
        }
        _write_json(run_dir / "result.json", record)
        return _json_safe(record)

    def evaluate_point(self, variables: Mapping[str, Any], *, purpose: str = "evaluation") -> dict[str, Any]:
        """Run one isolated point for an optimizer or other serial caller."""
        return self._execute_point(variables, None, purpose)

    def _read_resume(self) -> dict[str, dict[str, Any]]:
        if not self.results_path.exists() or self.results_path.stat().st_size == 0:
            return {}
        if not self.spec["resume"]:
            raise ScenarioSpecError("resume is disabled but results.jsonl already contains records")
        data = self.results_path.read_bytes()
        chunks = data.splitlines(keepends=True)
        records: dict[str, dict[str, Any]] = {}
        offset = 0
        planned = {self._point_id(point) for point in self.points}
        for index, chunk in enumerate(chunks):
            if not chunk.strip():
                offset += len(chunk)
                continue
            try:
                record = json.loads(chunk.decode("utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("record is not an object")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                if index == len(chunks) - 1 and not chunk.endswith((b"\n", b"\r")):
                    with self.results_path.open("r+b") as handle:
                        handle.truncate(offset)
                    break
                raise ScenarioSpecError(f"invalid results.jsonl record {index + 1}: {exc}") from exc
            if record.get("scenario_fingerprint") != self.scenario_fingerprint:
                raise ScenarioSpecError("results.jsonl belongs to a different scenario or base-case hash")
            point_id = record.get("point_id")
            if point_id not in planned:
                raise ScenarioSpecError(f"results.jsonl contains unknown point: {point_id}")
            if point_id in records:
                raise ScenarioSpecError(f"results.jsonl contains duplicate point: {point_id}")
            if record.get("status") not in _TERMINAL:
                raise ScenarioSpecError(f"results.jsonl contains non-terminal point: {point_id}")
            run_id = record.get("run_id")
            if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
                raise ScenarioSpecError(f"results.jsonl contains invalid run evidence id: {run_id}")
            run_dir = self.runs_dir / run_id
            if not run_dir.is_dir() or not (run_dir / "result.json").is_file() or not (run_dir / "scenario_input.json").is_file():
                raise ScenarioSpecError(f"run evidence is incomplete for point: {point_id}")
            records[point_id] = record
            offset += len(chunk)
            if index == len(chunks) - 1 and not chunk.endswith((b"\n", b"\r")):
                with self.results_path.open("ab") as handle:
                    handle.write(b"\n")
        return records

    def _append_record(self, record: Mapping[str, Any]) -> None:
        line = json.dumps(_json_safe(record), ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        with self.results_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _summary(
        self,
        records_by_id: Mapping[str, Mapping[str, Any]],
        resumed: int,
        stop_reason: str | None,
    ) -> dict[str, Any]:
        records = []
        points = []
        for index, variables in enumerate(self.points):
            point_id = self._point_id(variables)
            if point_id in records_by_id:
                record = dict(records_by_id[point_id])
                records.append(record)
                points.append(record)
            else:
                points.append({
                    "scenario_fingerprint": self.scenario_fingerprint,
                    "point_id": point_id,
                    "point_index": index,
                    "run_id": None,
                    "status": "PENDING",
                    "variables": dict(variables),
                    "outputs": {},
                    "error": None,
                })
        succeeded = sum(record["status"] == "PASS" for record in records)
        failed = sum(record["status"] == "FAILED" for record in records)
        pending = len(self.points) - len(records)
        if stop_reason == "wall_time_exceeded":
            status = "BUDGET_EXCEEDED"
        elif stop_reason in {"point_failed", "stop_requested"}:
            status = "STOPPED"
        elif pending:
            status = "INCOMPLETE"
        elif failed:
            status = "COMPLETED_WITH_FAILURES"
        else:
            status = "PASS"
        return {
            "name": self.spec["name"],
            "status": status,
            "stop_reason": stop_reason,
            "seed": self.spec["seed"],
            "scenario_fingerprint": self.scenario_fingerprint,
            "base_case": str(self.base_case),
            "budget": self.spec["budget"],
            "on_failure": self.spec["on_failure"],
            "counts": {
                "planned": len(self.points),
                "completed": len(records),
                "succeeded": succeeded,
                "failed": failed,
                "pending": pending,
                "resumed": resumed,
            },
            "records": records,
            "points": points,
        }

    def _write_summary(self, summary: Mapping[str, Any]) -> None:
        _write_json(self.output_dir / "summary.json", summary)
        variable_names = [item["name"] for item in self.spec["variables"]]
        output_names = [item["name"] for item in self.spec["outputs"]]
        fields = ["point_id", "point_index", "run_id", "status", *variable_names, *output_names, "error"]
        temporary = self.output_dir / "summary.csv.tmp"
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for point in summary["points"]:
                row = {key: point.get(key) for key in ("point_id", "point_index", "run_id", "status", "error")}
                row.update({name: point["variables"].get(name) for name in variable_names})
                row.update({
                    name: (point.get("outputs", {}).get(name) or {}).get("value")
                    for name in output_names
                })
                writer.writerow(row)
        os.replace(temporary, self.output_dir / "summary.csv")

    def run(self) -> dict[str, Any]:
        records = self._read_resume()
        resumed = len(records)
        started = self.monotonic()
        wall_time = self.spec["budget"]["wall_time_seconds"]
        stop_reason = None
        for index, variables in enumerate(self.points):
            point_id = self._point_id(variables)
            if point_id in records:
                continue
            if self.stop_requested is not None and self.stop_requested():
                stop_reason = "stop_requested"
                break
            if wall_time is not None and self.monotonic() - started >= wall_time:
                stop_reason = "wall_time_exceeded"
                break
            record = self._execute_point(variables, index, "scenario")
            records[point_id] = record
            self._append_record(record)
            self._write_summary(self._summary(records, resumed, None))
            if record["status"] == "FAILED" and self.spec["on_failure"] == "stop":
                stop_reason = "point_failed"
                break
            if self.stop_requested is not None and self.stop_requested():
                stop_reason = "stop_requested"
                break
            if wall_time is not None and self.monotonic() - started >= wall_time:
                stop_reason = "wall_time_exceeded"
                break
        summary = self._summary(records, resumed, stop_reason)
        self._write_summary(summary)
        return summary


def run_scenario(
    spec: dict[str, Any],
    output_dir: str | Path,
    runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    *,
    allow_run: bool = False,
    app_factory: Callable[[], Any] | None = None,
    timeout: float = 180,
    monotonic: Callable[[], float] = time.monotonic,
    stop_requested: Callable[[], bool] | None = None,
    ownership_path: str | Path | None = None,
    ownership_run_id: str | None = None,
    pid_snapshot: Callable[[], set[int]] | None = None,
    ownership_recorder: Callable[[str | Path, str, set[int]], Any] | None = None,
) -> dict[str, Any]:
    if runner is None:
        runner = adapt_run_case(
            app_factory=app_factory,
            allow_run=allow_run,
            timeout=timeout,
            ownership_path=ownership_path,
            ownership_run_id=ownership_run_id,
            pid_snapshot=pid_snapshot,
            ownership_recorder=ownership_recorder,
            stop_requested=stop_requested,
        )
    return ScenarioRunner(
        spec,
        output_dir,
        runner,
        monotonic=monotonic,
        stop_requested=stop_requested,
    ).run()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--allow-run", action="store_true")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--hard-timeout", type=float)
    parser.add_argument("--stop-grace", type=float, default=0.5)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    parser.add_argument("--evidence-dir", type=Path, help=argparse.SUPPRESS)
    return parser


def _stop_request_check(evidence_dir: Path, run_id: str) -> Callable[[], bool]:
    stop_path = evidence_dir / "stop-request.json"

    def requested() -> bool:
        try:
            payload = json.loads(stop_path.read_text(encoding="utf-8"))
            return payload.get("run_id") == run_id
        except Exception:
            return False

    return requested


def _hard_deadline(args: argparse.Namespace, spec: Mapping[str, Any]) -> float:
    timeout = float(args.timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    wall_time = (spec.get("budget") or {}).get("wall_time_seconds")
    planned = len(generate_points(dict(spec)))
    fallback = max(30.0, planned * (2.0 * timeout + 30.0))
    deadline = wall_time if wall_time is not None else fallback
    if args.hard_timeout is not None:
        hard_timeout = float(args.hard_timeout)
        if not math.isfinite(hard_timeout) or hard_timeout <= 0:
            raise ValueError("hard-timeout must be positive and finite")
        deadline = min(deadline, hard_timeout)
    if not math.isfinite(deadline) or deadline <= 0:
        raise ValueError("scenario hard deadline must be positive and finite")
    return float(deadline)


def _scenario_cli_worker(
    args: argparse.Namespace,
    spec: dict[str, Any],
    evidence_dir: Path,
    run_id: str,
    worker_runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None,
) -> int:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    stop_requested = _stop_request_check(evidence_dir, run_id)
    summary = run_scenario(
        spec,
        args.output_dir,
        runner=worker_runner,
        allow_run=True,
        timeout=args.timeout,
        stop_requested=stop_requested,
        ownership_path=evidence_dir / "owned-pids.json",
        ownership_run_id=run_id,
    )
    print(json.dumps(_json_safe(summary), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
    return 0 if summary.get("status") == "PASS" else 1


def main(
    argv: list[str] | None = None,
    *,
    supervisor: Callable[..., dict[str, Any]] | None = None,
    worker_runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.spec = args.spec.resolve()
        args.output_dir = args.output_dir.resolve()
        if not args.allow_run:
            raise PermissionError("--allow-run is required before Aspen execution")
        spec = load_scenario_spec(args.spec)
        run_id = args.run_id or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
            raise ValueError(f"invalid run-id: {run_id!r}")
        evidence_dir = (
            args.evidence_dir.resolve()
            if args.evidence_dir is not None
            else args.output_dir / "supervision" / run_id
        )
        expected_evidence = args.output_dir / "supervision" / run_id
        if evidence_dir != expected_evidence:
            raise ValueError(f"evidence directory must be {expected_evidence}")
        if args.worker:
            return _scenario_cli_worker(args, spec, evidence_dir, run_id, worker_runner)
        deadline = _hard_deadline(args, spec)
        if not math.isfinite(args.stop_grace) or args.stop_grace < 0:
            raise ValueError("stop-grace must be non-negative and finite")
        evidence_dir.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--spec", str(args.spec),
            "--output-dir", str(args.output_dir),
            "--allow-run",
            "--timeout", str(args.timeout),
            "--worker",
            "--run-id", run_id,
            "--evidence-dir", str(evidence_dir),
        ]
        if supervisor is None:
            from aspen_connection import supervise_worker
            supervisor = supervise_worker
        supervision = supervisor(
            command,
            timeout=deadline,
            stop_grace=args.stop_grace,
            evidence_dir=evidence_dir,
            run_id=run_id,
        )
        _write_json(evidence_dir / "supervision.json", supervision)
        if supervision["status"] == "TIMEOUT":
            summary_path = args.output_dir / "summary.json"
            payload = {
                "name": spec["name"],
                "status": "TIMEOUT",
                "stop_reason": "hard_timeout_exceeded",
                "run_id": run_id,
                "hard_timeout": deadline,
                "evidence_dir": str(evidence_dir),
                "scenario_summary_path": str(summary_path) if summary_path.is_file() else None,
                "supervision": supervision,
            }
            _write_json(evidence_dir / "timeout.json", payload)
            print(json.dumps(_json_safe(payload), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
            return 1
        if supervision.get("stdout"):
            sys.stdout.write(supervision["stdout"])
        else:
            print(json.dumps(_json_safe({
                "name": spec["name"],
                "status": supervision["status"],
                "run_id": run_id,
                "supervision": supervision,
            }), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
        if supervision.get("stderr"):
            sys.stderr.write(supervision["stderr"])
        returncode = supervision.get("returncode")
        return int(returncode) if returncode is not None else 2
    except Exception as exc:
        print(f"scenario refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
