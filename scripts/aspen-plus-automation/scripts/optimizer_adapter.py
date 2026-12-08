"""Dependency-free bounded search and a generic optimization evaluation protocol.

``OptimizationAdapter`` accepts an evaluator callable taking a decision-variable
mapping and returning a ScenarioRunner-compatible point record.  Scores are
always minimized internally; a maximize objective is negated.  ``failure_penalty``
is expressed in that internal score space and never makes a failed or infeasible
point eligible as the best point.  Wall-time budgets are checked between
synchronous evaluations and are not hard interruption of a blocked evaluator.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


class OptimizationSpecError(ValueError):
    pass


class OptimizationBudgetExceeded(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason.replace("_", " "))


_TOP_LEVEL = {
    "variables", "variable", "objective", "constraints", "budget",
    "failure_penalty", "x_tolerance", "confirmation_tolerance", "seed",
}
_VARIABLE_KEYS = {"name", "lower", "upper", "integer", "rounding", "unit"}
_COMPARATORS = {"==", "!=", "<", "<=", ">", ">="}
_ROUNDING = {"nearest", "floor", "ceil"}


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _unknown_keys(value: Mapping[str, Any], allowed: set[str], label: str, errors: list[str]) -> None:
    for key in value:
        if key not in allowed:
            errors.append(f"{label} has unknown field: {key}")


def validate_optimization_spec(spec: dict[str, Any]) -> list[str]:
    if not isinstance(spec, dict):
        return ["optimization_spec root must be an object"]
    errors: list[str] = []
    _unknown_keys(spec, _TOP_LEVEL, "optimization_spec", errors)
    if ("variables" in spec) == ("variable" in spec):
        errors.append("exactly one of variables or variable is required")
    variables = spec.get("variables", [spec.get("variable")] if "variable" in spec else [])
    if not isinstance(variables, list) or not variables:
        errors.append("variables must be a non-empty list")
        variables = []
    names = set()
    for index, variable in enumerate(variables):
        label = f"variables[{index}]"
        if not isinstance(variable, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(variable, _VARIABLE_KEYS, label, errors)
        name = variable.get("name")
        if not _text(name):
            errors.append(f"{label}.name must be a non-empty string")
        elif name.strip().casefold() in names:
            errors.append(f"duplicate variable name: {name}")
        else:
            names.add(name.strip().casefold())
        lower = variable.get("lower")
        upper = variable.get("upper")
        if not _finite(lower):
            errors.append(f"{label}.lower must be finite")
        if not _finite(upper):
            errors.append(f"{label}.upper must be finite")
        if _finite(lower) and _finite(upper) and lower >= upper:
            errors.append(f"{label}.lower must be < upper")
        if "integer" not in variable or not isinstance(variable.get("integer"), bool):
            errors.append(f"{label}.integer must be explicitly boolean")
        integer = variable.get("integer")
        if integer:
            rounding = variable.get("rounding")
            if rounding not in _ROUNDING:
                errors.append(f"{label}.rounding must be nearest, floor, or ceil")
            if _finite(lower) and not float(lower).is_integer():
                errors.append(f"{label}.lower must be integral for an integer variable")
            if _finite(upper) and not float(upper).is_integer():
                errors.append(f"{label}.upper must be integral for an integer variable")
        elif "rounding" in variable:
            errors.append(f"{label}.rounding is only valid for an integer variable")
        if "unit" in variable and not isinstance(variable["unit"], str):
            errors.append(f"{label}.unit must be a string")

    objective = spec.get("objective")
    if not isinstance(objective, dict):
        errors.append("objective must be an object")
    else:
        _unknown_keys(objective, {"name", "sense", "unit"}, "objective", errors)
        if not _text(objective.get("name")):
            errors.append("objective.name must be a non-empty string")
        if objective.get("sense") not in {"minimize", "maximize"}:
            errors.append("objective.sense must be minimize or maximize")
        if "unit" in objective and not isinstance(objective["unit"], str):
            errors.append("objective.unit must be a string")

    if "constraints" not in spec:
        errors.append("constraints must be explicitly declared, even when empty")
        constraints = []
    else:
        constraints = spec["constraints"]
    if not isinstance(constraints, list):
        errors.append("constraints must be a list")
        constraints = []
    constraint_names = set()
    for index, constraint in enumerate(constraints):
        label = f"constraints[{index}]"
        if not isinstance(constraint, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(constraint, {"name", "unit", "comparator", "value", "tolerance"}, label, errors)
        name = constraint.get("name")
        if not _text(name):
            errors.append(f"{label}.name must be a non-empty string")
        elif name.strip().casefold() in constraint_names:
            errors.append(f"duplicate constraint name: {name}")
        else:
            constraint_names.add(name.strip().casefold())
        if constraint.get("comparator") not in _COMPARATORS:
            errors.append(f"{label}.comparator is unsupported")
        if "value" not in constraint or not _finite(constraint.get("value")):
            errors.append(f"{label}.value must be finite")
        tolerance = constraint.get("tolerance", 0.0)
        if not _finite(tolerance):
            errors.append(f"{label}.tolerance must be finite")
        elif tolerance < 0:
            errors.append(f"{label}.tolerance must be non-negative")
        if "unit" in constraint and not isinstance(constraint["unit"], str):
            errors.append(f"{label}.unit must be a string")

    budget = spec.get("budget")
    if not isinstance(budget, dict):
        errors.append("budget must be an object")
    else:
        _unknown_keys(budget, {"max_evaluations", "wall_time_seconds"}, "budget", errors)
        maximum = budget.get("max_evaluations")
        if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 2:
            errors.append("budget.max_evaluations must be an integer >= 2, including confirmation")
        wall_time = budget.get("wall_time_seconds")
        if wall_time is not None and (not _finite(wall_time) or wall_time <= 0):
            errors.append("budget.wall_time_seconds must be positive and finite")
    if "failure_penalty" not in spec or not _finite(spec.get("failure_penalty")):
        errors.append("failure_penalty must be explicitly finite")
    x_tolerance = spec.get("x_tolerance", 1e-6)
    if not _finite(x_tolerance) or x_tolerance <= 0:
        errors.append("x_tolerance must be positive and finite")
    confirmation_tolerance = spec.get("confirmation_tolerance", 1e-9)
    if not _finite(confirmation_tolerance) or confirmation_tolerance < 0:
        errors.append("confirmation_tolerance must be non-negative and finite")
    seed = spec.get("seed", 0)
    if not isinstance(seed, int) or isinstance(seed, bool):
        errors.append("seed must be an integer")
    return errors


def _normalize_spec(spec: dict[str, Any]) -> dict[str, Any]:
    errors = validate_optimization_spec(spec)
    if errors:
        raise OptimizationSpecError("; ".join(errors))
    result = copy.deepcopy(spec)
    if "variable" in result:
        result["variables"] = [result.pop("variable")]
    for variable in result["variables"]:
        variable["name"] = variable["name"].strip()
        if "unit" in variable:
            variable["unit"] = variable["unit"].strip()
    result["objective"]["name"] = result["objective"]["name"].strip()
    if "unit" in result["objective"]:
        result["objective"]["unit"] = result["objective"]["unit"].strip()
    for constraint in result["constraints"]:
        constraint["name"] = constraint["name"].strip()
        constraint["tolerance"] = constraint.get("tolerance", 0.0)
        if "unit" in constraint:
            constraint["unit"] = constraint["unit"].strip()
    result["budget"].setdefault("wall_time_seconds", None)
    result["x_tolerance"] = result.get("x_tolerance", 1e-6)
    result["confirmation_tolerance"] = result.get("confirmation_tolerance", 1e-9)
    result["seed"] = result.get("seed", 0)
    return result


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return repr(value)


def _compare(value: float, comparator: str, target: float, tolerance: float) -> bool:
    if comparator == "==":
        return abs(value - target) <= tolerance
    if comparator == "!=":
        return abs(value - target) > tolerance
    if comparator == "<":
        return value < target
    if comparator == "<=":
        return value <= target + tolerance
    if comparator == ">":
        return value > target
    return value >= target - tolerance


def _rounded(value: float, mode: str) -> int:
    if mode == "floor":
        return math.floor(value)
    if mode == "ceil":
        return math.ceil(value)
    return int(round(value))


def _output_value(record: Mapping[str, Any], name: str, expected_unit: str | None) -> dict[str, Any]:
    outputs = record.get("outputs")
    if not isinstance(outputs, Mapping) or name not in outputs:
        return {"value": None, "unit": None, "status": "MISSING"}
    raw = outputs[name]
    if isinstance(raw, Mapping):
        value = raw.get("value")
        unit = raw.get("unit", raw.get("UnitString"))
        prior_status = raw.get("status")
    else:
        value = raw
        unit = None
        prior_status = None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        status = prior_status if prior_status in {"MISSING", "NON_FINITE", "INVALID"} else "INVALID"
        return {"value": None, "unit": unit, "status": status}
    if not math.isfinite(value):
        return {"value": None, "unit": unit, "status": "NON_FINITE"}
    if expected_unit is not None and (not isinstance(unit, str) or unit.strip() != expected_unit):
        return {"value": value, "unit": unit, "status": "UNIT_MISMATCH"}
    return {"value": value, "unit": unit, "status": "PRESENT"}


def _bounded_search(
    evaluate: Callable[[float], Mapping[str, Any]],
    lower: float,
    upper: float,
    *,
    max_evaluations: int,
    integer: bool,
    rounding: str,
    x_tolerance: float,
) -> dict[str, Any]:
    history: list[dict[str, Any]] = []
    stop_reason = None

    def coerce(value: float) -> float | int:
        return _rounded(value, rounding) if integer else float(value)

    def visit(value: float) -> float | None:
        nonlocal stop_reason
        if len(history) >= max_evaluations:
            stop_reason = "evaluation_budget_exhausted"
            return None
        point = coerce(value)
        try:
            result = evaluate(point)
        except OptimizationBudgetExceeded as exc:
            stop_reason = exc.reason
            return None
        entry = {
            "x": point,
            "value": result["score"],
            "valid": bool(result["feasible"]),
            "purpose": "search",
            "error": result.get("error"),
        }
        history.append(entry)
        return entry["value"]

    if integer:
        count = int(upper) - int(lower) + 1
        if count <= max_evaluations:
            for point in range(int(lower), int(upper) + 1):
                visit(point)
            stop_reason = "space_exhausted"
            return {
                "history": history,
                "stop_reason": stop_reason,
                "bracket": [lower, upper],
                "evaluations": len(history),
            }

    a = float(lower)
    b = float(upper)
    ratio = (math.sqrt(5.0) - 1.0) / 2.0
    fa = visit(a)
    if stop_reason is None:
        fb = visit(b)
    if stop_reason is None:
        c = b - ratio * (b - a)
        d = a + ratio * (b - a)
        fc = visit(c)
    if stop_reason is None:
        fd = visit(d)
    while stop_reason is None and abs(b - a) > x_tolerance:
        if fc <= fd:
            b, fb = d, fd
            d, fd = c, fc
            c = b - ratio * (b - a)
            fc = visit(c)
        else:
            a, fa = c, fc
            c, fc = d, fd
            d = a + ratio * (b - a)
            fd = visit(d)
        if stop_reason is None and integer and abs(b - a) < 1.0:
            stop_reason = "integer_bracket_exhausted"
    if stop_reason is None:
        stop_reason = "x_tolerance_reached"
    return {
        "history": history,
        "stop_reason": stop_reason,
        "bracket": [a, b],
        "evaluations": len(history),
    }


def bounded_minimize_1d(
    objective: Callable[[float], float],
    lower: float,
    upper: float,
    *,
    max_evaluations: int,
    failure_penalty: float,
    integer: bool = False,
    rounding: str = "nearest",
    x_tolerance: float = 1e-6,
    wall_time_seconds: float | None = None,
    confirmation_tolerance: float = 1e-9,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Minimize a scalar function on a bounded bracket and rerun its best point."""
    if not _finite(lower) or not _finite(upper) or lower >= upper:
        raise OptimizationSpecError("lower and upper must be finite with lower < upper")
    if not isinstance(max_evaluations, int) or isinstance(max_evaluations, bool) or max_evaluations < 2:
        raise OptimizationSpecError("max_evaluations must be >= 2, including confirmation")
    if not _finite(failure_penalty):
        raise OptimizationSpecError("failure_penalty must be finite")
    if not isinstance(integer, bool) or rounding not in _ROUNDING:
        raise OptimizationSpecError("integer and rounding declaration is invalid")
    if integer and (not float(lower).is_integer() or not float(upper).is_integer()):
        raise OptimizationSpecError("integer bounds must be integral")
    if not _finite(x_tolerance) or x_tolerance <= 0:
        raise OptimizationSpecError("x_tolerance must be positive and finite")
    if wall_time_seconds is not None and (not _finite(wall_time_seconds) or wall_time_seconds <= 0):
        raise OptimizationSpecError("wall_time_seconds must be positive and finite")
    if not _finite(confirmation_tolerance) or confirmation_tolerance < 0:
        raise OptimizationSpecError("confirmation_tolerance must be non-negative and finite")

    started = monotonic()

    def evaluate(point: float) -> dict[str, Any]:
        if wall_time_seconds is not None and monotonic() - started >= wall_time_seconds:
            raise OptimizationBudgetExceeded("wall_time_exceeded")
        try:
            value = objective(point)
            valid = _finite(value)
            score = float(value) if valid else failure_penalty
            error = None if valid else "objective returned a non-finite or non-numeric value"
        except Exception as exc:
            valid = False
            score = failure_penalty
            error = f"{type(exc).__name__}: {exc}"
        return {"score": score, "feasible": valid, "error": error}

    search = _bounded_search(
        evaluate,
        lower,
        upper,
        max_evaluations=max_evaluations - 1,
        integer=integer,
        rounding=rounding,
        x_tolerance=x_tolerance,
    )
    history = search["history"]
    if wall_time_seconds is not None and monotonic() - started >= wall_time_seconds:
        search["stop_reason"] = "wall_time_exceeded"
    valid = [entry for entry in history if entry["valid"]]
    candidate = min(valid, key=lambda entry: entry["value"]) if valid else None
    base = {
        "search_scope": "bounded_1d",
        "search": {key: value for key, value in search.items() if key != "history"},
        "candidate": copy.deepcopy(candidate),
        "confirmation": None,
    }
    if candidate is None:
        status = "BUDGET_EXHAUSTED" if search["stop_reason"] == "wall_time_exceeded" else "NO_FEASIBLE_POINT"
        return {
            **base,
            "status": status,
            "best_point": None,
            "history": history,
            "evaluations": len(history),
        }
    try:
        confirmation_result = evaluate(candidate["x"])
    except OptimizationBudgetExceeded:
        return {
            **base,
            "status": "BUDGET_EXHAUSTED",
            "best_point": None,
            "history": history,
            "evaluations": len(history),
        }
    confirmation = {
        "x": candidate["x"],
        "value": confirmation_result["score"],
        "valid": confirmation_result["feasible"],
        "purpose": "confirmation",
        "error": confirmation_result.get("error"),
    }
    history.append(confirmation)
    base["confirmation"] = confirmation
    over_time = wall_time_seconds is not None and monotonic() - started >= wall_time_seconds
    matches = (
        confirmation["valid"]
        and math.isclose(
            confirmation["value"], candidate["value"],
            rel_tol=0.0, abs_tol=confirmation_tolerance,
        )
    )
    if over_time:
        status = "BUDGET_EXHAUSTED"
        best = None
    elif matches:
        status = "CONFIRMED"
        best = {
            "x": candidate["x"],
            "value": candidate["value"],
            "confirmed": True,
            "label": "best_point_of_this_search",
            "confirmation_value": confirmation["value"],
        }
    else:
        status = "CONFIRMATION_FAILED"
        best = None
    return {
        **base,
        "status": status,
        "best_point": best,
        "history": history,
        "evaluations": len(history),
    }


class OptimizationAdapter:
    """Adapt point evaluators to a budgeted, penalized objective protocol."""

    def __init__(
        self,
        spec: dict[str, Any],
        evaluator: Callable[[dict[str, Any]], Mapping[str, Any]],
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.spec = _normalize_spec(spec)
        self.evaluator = evaluator
        self.monotonic = monotonic
        self.history: list[dict[str, Any]] = []
        self._started = monotonic()

    def _check_budget(self) -> None:
        if len(self.history) >= self.spec["budget"]["max_evaluations"]:
            raise OptimizationBudgetExceeded("evaluation_budget_exhausted")
        wall_time = self.spec["budget"]["wall_time_seconds"]
        if wall_time is not None and self.monotonic() - self._started >= wall_time:
            raise OptimizationBudgetExceeded("wall_time_exceeded")

    def _normalize_point(self, point: Mapping[str, Any] | float | int) -> dict[str, Any]:
        variables = self.spec["variables"]
        if len(variables) == 1 and _finite(point):
            point = {variables[0]["name"]: point}
        if not isinstance(point, Mapping):
            raise OptimizationSpecError("evaluation point must be a decision-variable mapping")
        expected = {variable["name"] for variable in variables}
        if set(point) != expected:
            raise OptimizationSpecError(f"evaluation point must define exactly: {sorted(expected)}")
        normalized = {}
        for variable in variables:
            name = variable["name"]
            value = point[name]
            if not _finite(value):
                raise OptimizationSpecError(f"{name} must be finite")
            if value < variable["lower"] or value > variable["upper"]:
                raise OptimizationSpecError(f"{name} is outside its declared bounds")
            if variable["integer"]:
                value = _rounded(value, variable["rounding"])
            normalized[name] = value
        return normalized

    def _assess(
        self,
        record: Mapping[str, Any],
        point: dict[str, Any],
        purpose: str,
        evaluator_error: str | None,
    ) -> dict[str, Any]:
        objective_spec = self.spec["objective"]
        run_status = str(record.get("status", "EXCEPTION" if evaluator_error else "UNKNOWN"))
        objective = _output_value(record, objective_spec["name"], objective_spec.get("unit"))
        run_ok = run_status == "PASS" and evaluator_error is None
        objective_ok = objective["status"] == "PRESENT"
        objective_value = objective["value"] if run_ok and objective_ok else None
        constraints = []
        constraints_ok = True
        for constraint_spec in self.spec["constraints"]:
            actual = _output_value(record, constraint_spec["name"], constraint_spec.get("unit"))
            satisfied = False
            status = actual["status"]
            if run_ok and actual["status"] == "PRESENT":
                satisfied = _compare(
                    actual["value"], constraint_spec["comparator"],
                    constraint_spec["value"], constraint_spec["tolerance"],
                )
                status = "PASS" if satisfied else "VIOLATED"
            elif not run_ok:
                status = "NOT_EVALUATED"
            constraints_ok = constraints_ok and satisfied
            constraints.append({
                "name": constraint_spec["name"],
                "value": actual["value"] if run_ok else None,
                "unit": actual["unit"],
                "comparator": constraint_spec["comparator"],
                "target": constraint_spec["value"],
                "tolerance": constraint_spec["tolerance"],
                "status": status,
                "satisfied": satisfied,
            })
        feasible = run_ok and objective_ok and constraints_ok
        if not run_ok:
            status = "FAILED"
        elif not objective_ok:
            status = "FAILED"
        elif not constraints_ok:
            status = "INFEASIBLE"
        else:
            status = "PASS"
        if objective_value is None:
            score = self.spec["failure_penalty"]
        elif objective_spec["sense"] == "maximize":
            score = -float(objective_value)
        else:
            score = float(objective_value)
        if not feasible:
            score = self.spec["failure_penalty"]
        errors = []
        if evaluator_error:
            errors.append(evaluator_error)
        elif not run_ok:
            errors.append(str(record.get("error") or f"runner status: {run_status}"))
        if run_ok and not objective_ok:
            errors.append(f"objective {objective_spec['name']}:{objective['status']}")
        errors.extend(
            f"constraint {item['name']}:{item['status']}"
            for item in constraints if not item["satisfied"] and run_ok
        )
        evaluation = {
            "evaluation": len(self.history) + 1,
            "purpose": purpose,
            "point": dict(point),
            "variables": dict(point),
            "x": next(iter(point.values())) if len(point) == 1 else None,
            "point_id": record.get("point_id"),
            "run_id": record.get("run_id"),
            "workspace": record.get("workspace"),
            "run_status": run_status,
            "status": status,
            "feasible": feasible,
            "objective": objective_value,
            "objective_unit": objective["unit"],
            "score": score,
            "penalized": not feasible,
            "constraints": constraints,
            "error": "; ".join(errors) if errors else None,
            "record": _json_safe(record),
        }
        return _json_safe(evaluation)

    def evaluate(
        self,
        point: Mapping[str, Any] | float | int,
        *,
        purpose: str = "search",
    ) -> dict[str, Any]:
        normalized = self._normalize_point(point)
        self._check_budget()
        evaluator_error = None
        try:
            record = self.evaluator(dict(normalized))
            if not isinstance(record, Mapping):
                raise TypeError("evaluator must return a point record mapping")
        except Exception as exc:
            evaluator_error = f"{type(exc).__name__}: {exc}"
            record = {
                "point_id": None,
                "run_id": None,
                "variables": dict(normalized),
                "status": "EXCEPTION",
                "outputs": {},
                "error": evaluator_error,
            }
        evaluation = self._assess(record, normalized, purpose, evaluator_error)
        self.history.append(evaluation)
        return copy.deepcopy(evaluation)

    def objective(self, point: Mapping[str, Any] | float | int) -> float:
        return self.evaluate(point)["score"]

    def _confirmation_matches(self, candidate: Mapping[str, Any], confirmation: Mapping[str, Any]) -> bool:
        if not confirmation["feasible"]:
            return False
        tolerance = self.spec["confirmation_tolerance"]
        if not math.isclose(
            float(candidate["objective"]), float(confirmation["objective"]),
            rel_tol=0.0, abs_tol=tolerance,
        ):
            return False
        confirmed_constraints = {item["name"]: item for item in confirmation["constraints"]}
        for original in candidate["constraints"]:
            repeated = confirmed_constraints.get(original["name"])
            if repeated is None or not repeated["satisfied"]:
                return False
            if not math.isclose(
                float(original["value"]), float(repeated["value"]),
                rel_tol=0.0, abs_tol=tolerance,
            ):
                return False
        return True

    def optimize(self) -> dict[str, Any]:
        if len(self.spec["variables"]) != 1:
            raise OptimizationSpecError("bounded_1d requires exactly one decision variable")
        variable = self.spec["variables"][0]

        def evaluate(point: float) -> dict[str, Any]:
            return self.evaluate({variable["name"]: point})

        remaining = self.spec["budget"]["max_evaluations"] - 1 - len(self.history)
        search = _bounded_search(
            evaluate,
            variable["lower"],
            variable["upper"],
            max_evaluations=max(0, remaining),
            integer=variable["integer"],
            rounding=variable.get("rounding", "nearest"),
            x_tolerance=self.spec["x_tolerance"],
        )
        wall_time = self.spec["budget"]["wall_time_seconds"]
        if wall_time is not None and self.monotonic() - self._started >= wall_time:
            search["stop_reason"] = "wall_time_exceeded"
        candidates = [
            item for item in self.history
            if item["purpose"] == "search" and item["feasible"]
        ]
        candidate = min(candidates, key=lambda item: item["score"]) if candidates else None
        base = {
            "search_scope": "bounded_1d",
            "seed": self.spec["seed"],
            "search": {key: value for key, value in search.items() if key != "history"},
            "candidate": copy.deepcopy(candidate),
            "confirmation": None,
        }
        if candidate is None:
            status = "BUDGET_EXHAUSTED" if search["stop_reason"] == "wall_time_exceeded" else "NO_FEASIBLE_POINT"
            return {
                **base,
                "status": status,
                "best_point": None,
                "history": copy.deepcopy(self.history),
                "evaluations": len(self.history),
            }
        try:
            confirmation = self.evaluate({variable["name"]: candidate["x"]}, purpose="confirmation")
        except OptimizationBudgetExceeded:
            return {
                **base,
                "status": "BUDGET_EXHAUSTED",
                "best_point": None,
                "history": copy.deepcopy(self.history),
                "evaluations": len(self.history),
            }
        base["confirmation"] = confirmation
        over_time = wall_time is not None and self.monotonic() - self._started >= wall_time
        if over_time:
            status = "BUDGET_EXHAUSTED"
            best = None
        elif self._confirmation_matches(candidate, confirmation):
            status = "CONFIRMED"
            best = copy.deepcopy(candidate)
            best.update({
                "confirmed": True,
                "label": "best_point_of_this_search",
                "confirmation_run_id": confirmation["run_id"],
            })
        else:
            status = "CONFIRMATION_FAILED"
            best = None
        return {
            **base,
            "status": status,
            "best_point": best,
            "history": copy.deepcopy(self.history),
            "evaluations": len(self.history),
        }


def optimize_1d(
    spec: dict[str, Any],
    evaluator: Callable[[dict[str, Any]], Mapping[str, Any]],
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    return OptimizationAdapter(spec, evaluator, monotonic=monotonic).optimize()


def load_optimization_spec(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    if source.suffix.lower() not in {".json", ".jsn"}:
        raise OptimizationSpecError("optimization_spec must be a JSON file")
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OptimizationSpecError(f"cannot read optimization_spec: {exc}") from exc
    if not isinstance(value, dict):
        raise OptimizationSpecError("optimization_spec root must be an object")
    _normalize_spec(value)
    return value


def _write_optimization_json(path: Path, result: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(_json_safe(result), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def run_optimization(
    spec: dict[str, Any],
    scenario_spec: dict[str, Any],
    output_dir: str | Path,
    runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    *,
    allow_run: bool = False,
    app_factory: Callable[[], Any] | None = None,
    timeout: float = 180,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    from scenario_runner import ScenarioRunner, adapt_run_case

    if runner is None:
        runner = adapt_run_case(
            app_factory=app_factory,
            allow_run=allow_run,
            timeout=timeout,
        )
    scenario = ScenarioRunner(scenario_spec, output_dir, runner)
    result = optimize_1d(spec, scenario.evaluate_point, monotonic=monotonic)
    _write_optimization_json(scenario.output_dir / "optimization.json", result)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path, help="optimization spec JSON")
    parser.add_argument("--scenario-spec", required=True, type=Path, help="ScenarioRunner spec JSON")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--allow-run", action="store_true")
    parser.add_argument("--timeout", type=float, default=180)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    app_factory: Callable[[], Any] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not args.allow_run:
            raise PermissionError("--allow-run is required before Aspen execution")
        from scenario_runner import load_scenario_spec

        spec = load_optimization_spec(args.spec.resolve())
        scenario_spec = load_scenario_spec(args.scenario_spec.resolve())
        result = run_optimization(
            spec,
            scenario_spec,
            args.output_dir.resolve(),
            runner=runner,
            allow_run=True,
            app_factory=app_factory,
            timeout=args.timeout,
        )
        print(json.dumps(_json_safe(result), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
        return 0 if result.get("status") == "CONFIRMED" else 1
    except Exception as exc:
        print(f"optimization refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
