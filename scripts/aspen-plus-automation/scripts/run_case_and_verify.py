"""Run one Aspen case inside a task workspace and collect delivery evidence.

The library entry point remains synchronous and accepts fake ``app_factory``
objects.  The formal CLI adds process supervision; neither path treats a
returned ``Run2`` call as delivery evidence by itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from run_evidence import (
    assess_history,
    heatx_derived_metrics,
    parse_design_spec_report,
    parse_heatx_report,
    write_run_summary,
)
from workspace_contract import WorkspaceContractError, copy_source_to_work, require_inside

from aspen_connection import (  # noqa: E402
    RECONCILE_TEAR_STREAM_FLAGS,
    aspen_pid_snapshot,
    co_uninitialize_all,
    dispatch_document,
    hide_ui as _hide_ui_shared,
    next_incomplete as _next_incomplete_shared,
    open_case as _open_case_shared,
    quit_app as _quit_app_shared,
    reconcile as _reconcile_shared,
    reinitialize as _reinitialize_shared,
    run_status_codes,
    supervise_worker,
)


class NodeNotFoundError(RuntimeError):
    """A requested Aspen tree node was not available."""

    def __init__(self, path: str, operation: str, case: Path, workspace: Path):
        self.path = path
        self.operation = operation
        self.case = str(Path(case).resolve())
        self.workspace = str(Path(workspace).resolve())
        super().__init__(
            f"Aspen node not found (operation={operation}): {path} "
            f"(case={self.case}, workspace={self.workspace})"
        )


def _default_app_factory():
    return dispatch_document()[0]


def _uninitialize_com() -> None:
    co_uninitialize_all()


def _call(app: Any, method: str, *args: Any) -> Any:
    func = getattr(app, method, None)
    if not callable(func):
        raise RuntimeError(f"Aspen object does not provide {method}()")
    return func(*args)


def _hide_aspen_ui(app: Any) -> None:
    _hide_ui_shared(app)


def _reinitialize(app: Any) -> str:
    return "PASS" if _reinitialize_shared(app) else "UNAVAILABLE"


def _next_incomplete(app: Any) -> int | None:
    return _next_incomplete_shared(app)


_DEFAULT_COMPONENTS = ("H2", "H2O", "CH4", "CO", "CO2", "N2", "AR", "MEOH")
_BLOCK_METRIC_PATHS = {
    "HX2.duty": r"\Data\Blocks\HX2\Output\DUTY",
    "HX2.duty2": r"\Data\Blocks\HX2\Output\DUTY2",
    "HX2.duty3": r"\Data\Blocks\HX2\Output\DUTY3",
    "HX2.cold_temp": r"\Data\Blocks\HX2\Output\COLD_TEMP",
    "HX2.cold_temp2": r"\Data\Blocks\HX2\Output\COLD_TEMP2",
    "HX2.cold_temp3": r"\Data\Blocks\HX2\Output\COLD_TEMP3",
    "HX2.hot_temp": r"\Data\Blocks\HX2\Output\HOT_TEMP",
    "HX2.hot_temp2": r"\Data\Blocks\HX2\Output\HOT_TEMP2",
    "HX2.hot_temp3": r"\Data\Blocks\HX2\Output\HOT_TEMP3",
    "N2DC1.work": r"\Data\Blocks\N2DC1\Output\WORK",
    "N2DC2.work": r"\Data\Blocks\N2DC2\Output\WORK",
    "NEXP2.work": r"\Data\Blocks\NEXP2\Output\WORK",
    "MRCOMP.work": r"\Data\Blocks\MRCOMP\Output\WORK",
    "SYCOMP.work": r"\Data\Blocks\SYCOMP\Output\WORK",
}
_RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_COMPARATORS = {
    "==": "==",
    "=": "==",
    "eq": "==",
    "!=": "!=",
    "ne": "!=",
    "<": "<",
    "<=": "<=",
    "lte": "<=",
    ">": ">",
    ">=": ">=",
    "gte": ">=",
}
_COMPATIBILITY_OUTPUTS = (
    "latest_run.his",
    "result.apwz",
    "run.rep",
    "readback.json",
    "input_snapshot.json",
)


def new_run_id() -> str:
    return uuid.uuid4().hex


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid run-id: {run_id!r}")
    return run_id


def _json_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (tuple, list)):
        return [_json_scalar(item) for item in value]
    try:
        return float(value)
    except (TypeError, ValueError):
        return repr(value)


def _json_safe(value: Any, path: str = "$", non_finite: list[str] | None = None) -> Any:
    if non_finite is None:
        non_finite = []
    if isinstance(value, float) and not math.isfinite(value):
        non_finite.append(path)
        return str(value)
    if isinstance(value, str):
        if value.strip().casefold() in {
            "nan", "+nan", "-nan", "inf", "+inf", "-inf",
            "infinity", "+infinity", "-infinity",
        }:
            non_finite.append(path)
        return value
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, dict):
        return {
            str(key): _json_safe(item, f"{path}.{key}", non_finite)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [
            _json_safe(item, f"{path}[{index}]", non_finite)
            for index, item in enumerate(value)
        ]
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        return repr(value)
    if not math.isfinite(converted):
        non_finite.append(path)
        return repr(value)
    return converted


def _has_numeric_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    if isinstance(value, dict):
        return any(_has_numeric_value(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_numeric_value(item) for item in value)
    return False


def _readback_from_tree(app: Any) -> tuple[dict[str, Any], bool]:
    payload: dict[str, Any] = {"source": "Aspen COM Tree", "streams": {}, "errors": []}
    try:
        streams_node = app.Tree.FindNode(r"\Data\Streams")
        count = int(streams_node.Elements.Count)
    except Exception as exc:
        payload["errors"].append(f"stream enumeration failed: {exc}")
        payload["quantitative"] = False
        return payload, False

    output_leaves = (
        ("temperature", "Output\\RES_TEMP"),
        ("pressure", "Output\\RES_PRES"),
        ("mass_flow", "Output\\RES_MASSFLOW"),
    )
    for index in range(0, count + 1):
        try:
            element = streams_node.Elements.Item(index)
            if element is None:
                continue
            name = str(element.Name or "").strip()
        except Exception as exc:
            payload["errors"].append(f"stream {index} name read failed: {exc}")
            continue
        if not name:
            continue
        record: dict[str, Any] = {}
        for label, suffix in output_leaves:
            path = "\\Data\\Streams\\" + name + "\\" + suffix
            try:
                node = app.Tree.FindNode(path)
                record[label] = {
                    "value": _json_scalar(node.Value),
                    "unit": str(getattr(node, "UnitString", "") or ""),
                    "path": path,
                }
            except Exception as exc:
                payload["errors"].append(f"{path}: {exc}")
        component_flows: dict[str, Any] = {}
        for component in _DEFAULT_COMPONENTS:
            path = "\\Data\\Streams\\" + name + "\\Output\\MOLEFLOW\\MIXED\\" + component
            try:
                node = app.Tree.FindNode(path)
                component_flows[component] = {
                    "value": _json_scalar(node.Value),
                    "unit": str(getattr(node, "UnitString", "") or ""),
                    "path": path,
                }
            except Exception:
                continue
        if component_flows:
            record["mole_flow_mixed"] = component_flows
        payload["streams"][name] = record

    payload["stream_count"] = len(payload["streams"])
    block_metrics: dict[str, Any] = {}
    for label, path in _BLOCK_METRIC_PATHS.items():
        try:
            node = app.Tree.FindNode(path)
            if node is None:
                continue
            block_metrics[label] = {
                "value": _json_scalar(node.Value),
                "unit": str(getattr(node, "UnitString", "") or ""),
                "path": path,
            }
        except Exception:
            continue
    if block_metrics:
        payload["block_metrics"] = block_metrics
    quantitative = bool(
        payload["stream_count"]
        and any(
            any(
                key in record
                for key in ("temperature", "pressure", "mass_flow", "mole_flow_mixed")
            )
            for record in payload["streams"].values()
        )
    )
    payload["quantitative"] = quantitative
    return payload, quantitative


def _collect_readback(app: Any) -> tuple[dict[str, Any], bool, str]:
    explicit = getattr(app, "readback", None)
    if isinstance(explicit, dict):
        return explicit, bool(explicit), "app.readback"
    values, quantitative = _readback_from_tree(app)
    return values, quantitative, "tree"


def _running_state(app: Any) -> str:
    try:
        value = getattr(app, "IsRunning")
    except AttributeError:
        return "UNKNOWN" if hasattr(type(app), "IsRunning") else "COMPLETED"
    except Exception:
        return "UNKNOWN"
    try:
        return "RUNNING" if bool(value) else "COMPLETED"
    except Exception:
        return "UNKNOWN"


def _history_stat(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def _find_history(
    boundary: Path,
    app: Any,
    before: dict[Path, tuple[int, int]] | None = None,
) -> Path | None:
    def fresh(candidate: Path) -> bool:
        if not candidate.is_file():
            return False
        resolved = candidate.resolve()
        return before is None or resolved not in before or _history_stat(candidate) != before[resolved]

    for attr in ("history_path", "HistoryPath", "HisPath"):
        try:
            value = getattr(app, attr, None)
        except Exception:
            continue
        if value:
            raw = Path(value)
            if not raw.is_absolute():
                raw = boundary / raw
            candidate = require_inside(boundary, raw, "history")
            if fresh(candidate):
                return candidate
    candidates = [
        path
        for path in boundary.rglob("*.his")
        if path.is_file() and path.name not in {"latest_run.his", "cold_run.his"} and fresh(path)
    ]
    return max(candidates, key=lambda path: path.stat().st_mtime_ns) if candidates else None


def _write_markdown(path: Path, summary: dict[str, Any]) -> None:
    lines = [
        "# Aspen run summary",
        "",
        f"- run-id: `{summary.get('run_id')}`",
        f"- status: `{summary.get('status')}`",
    ]
    for key in ("execution", "history", "cold_reopen", "authorization", "supervision"):
        value = summary.get(key)
        if value is not None:
            lines.extend(
                [f"- {key}: `{json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)}`"]
            )
    if summary.get("diagnostics"):
        lines.extend(["", "## Diagnostics", ""])
        lines.extend(f"- {item}" for item in summary["diagnostics"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _safe_output(workspace: Path, name: str) -> Path:
    return require_inside(workspace, workspace / name, name)


def _run_engine(
    app: Any,
    timeout: float,
    *,
    started: float | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if started is None:
        started = time.monotonic()
    _call(app, "Run2", False)
    elapsed = time.monotonic() - started
    state = _running_state(app)
    stopped = None
    if stop_requested is not None and stop_requested() and state == "RUNNING":
        try:
            app.Engine.Stop()
            stopped = True
        except Exception:
            stopped = False
        state = "STOPPED" if stopped else "STOP_FAILED"
    if elapsed > timeout:
        state = "TIMEOUT"
    incomplete = _next_incomplete(app)
    declared = hasattr(type(app), "IsRunning") or "IsRunning" in getattr(app, "__dict__", {})
    result = {
        "status": state,
        "next_incomplete": incomplete,
        "state_source": "IsRunning" if declared else "Run2(False)_synchronous",
        "elapsed_seconds": round(elapsed, 3),
        "run_status": run_status_codes(app),
    }
    if stopped is not None:
        result["stopped"] = stopped
    return result


def _run_once(
    app: Any,
    case: Path,
    timeout: float,
    *,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    _hide_aspen_ui(app)
    _open_case_shared(app, case)
    _hide_aspen_ui(app)
    reinit = _reinitialize(app)
    result = _run_engine(app, timeout, started=started, stop_requested=stop_requested)
    result["reinitialize"] = reinit
    return result


def _history_snapshot(boundary: Path) -> dict[Path, tuple[int, int]]:
    return {
        path.resolve(): _history_stat(path)
        for path in boundary.rglob("*.his")
        if path.is_file()
    }


def _capture_base_history(
    boundary: Path,
    app: Any,
    before: dict[Path, tuple[int, int]],
    execution: dict[str, Any],
) -> tuple[Path, dict[str, Any]]:
    history = _find_history(boundary, app, before)
    base_path = require_inside(boundary, boundary / "base_run.his", "base history")
    if history is not None and history.resolve() != base_path.resolve():
        shutil.copy2(history, base_path)
    elif history is not None:
        base_path = history
    return base_path, assess_history(base_path, execution=execution)


def _base_is_converged(execution: dict[str, Any], history: dict[str, Any]) -> bool:
    uosstat = (execution.get("run_status") or {}).get("uosstat")
    return bool(
        execution.get("status") == "COMPLETED"
        and execution.get("reinitialize") == "PASS"
        and execution.get("next_incomplete") == 0
        and uosstat in (None, 0)
        and history.get("completion_basis")
        and history.get("converged")
        and not history.get("convergence_failures")
    )


def _artifact(path: Path, run_id: str) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": run_id,
        "path": str(path),
        "exists": path.is_file(),
        "size": 0,
        "sha256": None,
        "complete": False,
    }
    if not record["exists"]:
        return record
    size = path.stat().st_size
    record["size"] = size
    if size:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        record["sha256"] = digest.hexdigest()
        record["complete"] = True
    return record


def _clear_compatibility_outputs(workspace: Path) -> None:
    for name in _COMPATIBILITY_OUTPUTS:
        path = _safe_output(workspace, name)
        if path.exists():
            if not path.is_file():
                raise WorkspaceContractError(f"generated output is not a file: {path}")
            path.unlink()


def _publish_compatibility_outputs(workspace: Path, artifacts: dict[str, Any]) -> None:
    for key, name in (
        ("history", "latest_run.his"),
        ("result_case", "result.apwz"),
        ("report", "run.rep"),
        ("readback", "readback.json"),
        ("input_snapshot", "input_snapshot.json"),
    ):
        record = artifacts.get(key)
        if not record:
            continue
        source = Path(record["path"])
        if source.is_file():
            shutil.copy2(source, _safe_output(workspace, name))


def _isolate_bkp_work_evidence(work_case: Path, evidence_dir: Path) -> list[str]:
    """Move generated text evidence out of a directory containing an open BKP."""
    if work_case.suffix.lower() != ".bkp":
        return []
    work_directory = work_case.parent
    archived: list[str] = []
    for index, candidate in enumerate(sorted(
        (path for path in work_directory.rglob("*") if path.is_file() and path.suffix.lower() in {".his", ".rep", ".inp"}),
        key=lambda path: path.as_posix().casefold(),
    )):
        destination = require_inside(evidence_dir, evidence_dir / f"work-{candidate.name}", "archived BKP evidence")
        if destination.exists():
            destination = require_inside(evidence_dir, evidence_dir / f"work-{index}-{candidate.name}", "archived BKP evidence")
        shutil.move(str(candidate), str(destination))
        archived.append(str(destination))
    remaining = [path for path in work_directory.rglob("*") if path.is_file() and path.suffix.lower() in {".his", ".rep", ".inp"}]
    if remaining:
        raise WorkspaceContractError(f"REPO002 isolation failed for BKP work directory: {remaining}")
    return archived


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


_UNIT_ALIASES = {
    "w": "w", "watt": "w", "j/s": "w", "j/sec": "w",
    "kw": "kw", "kj/s": "kw", "kj/sec": "kw",
    "k": "k", "kelvin": "k", "bar": "bar",
    "kmol/hr": "kmol/hr", "kmol/h": "kmol/hr",
    "kg/hr": "kg/hr", "kg/h": "kg/hr",
    "": "", "-": "", "1": "", "dimensionless": "",
}


def _canonical_unit(value: Any) -> str:
    text = str(value or "").strip().casefold().replace(" ", "")
    return _UNIT_ALIASES.get(text, text)


def _units_match(actual: Any, expected: Any) -> bool:
    return _canonical_unit(actual) == _canonical_unit(expected)


def _design_spec_target_id(path: str) -> str | None:
    match = re.fullmatch(r"report:design-spec:([^:]+):error", path, re.IGNORECASE)
    return match.group(1) if match else None


def _heatx_report_target(path: str) -> tuple[str, str] | None:
    match = re.fullmatch(
        r"report:heatx:([^:]+):(lmtd|min-tapproach)",
        path,
        re.IGNORECASE,
    )
    return (match.group(1), match.group(2).lower()) if match else None


def _is_report_target(path: str) -> bool:
    return _design_spec_target_id(path) is not None or _heatx_report_target(path) is not None


def _derived_heatx_kind(path: str) -> str | None:
    match = re.fullmatch(r"derived:heatx:(LMTD|MIN_TAPP)", path, re.IGNORECASE)
    return match.group(1).upper() if match else None


def _normalize_targets(targets: Any) -> list[dict[str, Any]]:
    if targets is None:
        return []
    if isinstance(targets, dict):
        targets = targets.get("targets")
    if not isinstance(targets, (list, tuple)):
        raise ValueError("targets must be a list or an object containing targets")
    normalized = []
    for index, declaration in enumerate(targets):
        if not isinstance(declaration, dict):
            raise ValueError(f"targets[{index}] must be an object")
        path = declaration.get("path")
        unit = declaration.get("unit")
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"targets[{index}].path is required")
        if path.casefold().startswith("report:") and not _is_report_target(path):
            raise ValueError(f"targets[{index}].path is not a supported report target")
        if path.casefold().startswith("derived:") and _derived_heatx_kind(path) is None:
            raise ValueError(f"targets[{index}].path is not a supported derived target")
        if not isinstance(unit, str):
            raise ValueError(f"targets[{index}].unit must be a string")
        comparator = _COMPARATORS.get(str(declaration.get("comparator", "")).lower())
        if comparator is None:
            raise ValueError(f"targets[{index}].comparator is unsupported")
        value = _finite_number(declaration.get("value"), f"targets[{index}].value")
        tolerance = _finite_number(
            declaration.get("tolerance", 0.0), f"targets[{index}].tolerance"
        )
        if tolerance < 0:
            raise ValueError(f"targets[{index}].tolerance must be non-negative")
        required = declaration.get("required", True)
        if not isinstance(required, bool):
            raise ValueError(f"targets[{index}].required must be boolean")
        normalized_declaration = {
            "path": path,
            "unit": unit,
            "comparator": comparator,
            "value": value,
            "tolerance": tolerance,
            "required": required,
        }
        if "streams" in declaration:
            normalized_declaration["streams"] = declaration["streams"]
        normalized.append(normalized_declaration)
    return normalized


def _target_passed(actual: float, declaration: dict[str, Any]) -> bool:
    expected = declaration["value"]
    tolerance = declaration["tolerance"]
    comparator = declaration["comparator"]
    if comparator == "==":
        return abs(actual - expected) <= tolerance
    if comparator == "!=":
        return abs(actual - expected) > tolerance
    if comparator == "<":
        return actual < expected + tolerance
    if comparator == "<=":
        return actual <= expected + tolerance
    if comparator == ">":
        return actual > expected - tolerance
    return actual >= expected - tolerance


def _evaluate_derived_heatx(
    app: Any,
    declaration: dict[str, Any],
    kind: str,
) -> dict[str, Any]:
    if declaration["unit"].strip() != "K":
        return {"reason": "UNIT_MISMATCH", "actual_unit": declaration["unit"]}
    mapping = declaration.get("streams")
    roles = ("hot_in", "hot_out", "cold_in", "cold_out")
    if not isinstance(mapping, dict) or any(
        not isinstance(mapping.get(role), str) or not mapping[role].strip()
        for role in roles
    ):
        return {"reason": "DERIVED_STREAMS_REQUIRED"}

    temperatures = {}
    units = {}
    for role in roles:
        stream = mapping[role]
        path = rf"\Data\Streams\{stream}\Output\RES_TEMP"
        try:
            node = app.Tree.FindNode(path)
        except Exception as exc:
            return {"reason": f"DERIVED_NODE_READ_FAILED: {role}: {exc}"}
        if node is None:
            return {"reason": f"DERIVED_NODE_NOT_FOUND: {role}"}
        actual_unit = str(getattr(node, "UnitString", "") or "")
        if actual_unit.strip() != declaration["unit"].strip():
            return {"reason": "UNIT_MISMATCH", "actual_unit": actual_unit}
        try:
            temperatures[role] = _finite_number(
                node.Value, f"{role} temperature at {path}"
            )
            units[role] = actual_unit
        except Exception as exc:
            return {"reason": f"VALUE_NOT_FINITE_OR_READABLE: {exc}"}
    try:
        metrics = heatx_derived_metrics(**temperatures)
    except ValueError as exc:
        return {"reason": f"INVALID_TEMPERATURE_APPROACH: {exc}"}
    return {
        "value": metrics[kind],
        "actual_unit": declaration["unit"],
        "derived_metrics": metrics,
        "stream_values": temperatures,
        "stream_units": units,
    }


def evaluate_targets(
    app: Any,
    targets: Any,
    *,
    report_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Evaluate COM and current-report targets without substituting stale evidence.

    ``report:heatx`` reads native corrected LMTD and internal zone approach;
    ``derived:heatx`` remains an explicitly labeled endpoint-only approximation.
    """
    declarations = _normalize_targets(targets)
    design_spec_analysis = None
    if any(_design_spec_target_id(item["path"]) for item in declarations):
        design_spec_analysis = parse_design_spec_report(report_path)
    heatx_analysis = None
    if any(_heatx_report_target(item["path"]) for item in declarations):
        heatx_analysis = parse_heatx_report(report_path)
    results = []
    for declaration in declarations:
        record = dict(declaration)
        record.update({"status": "FAIL", "actual_value": None, "actual_unit": None, "reason": ""})
        derived_kind = _derived_heatx_kind(declaration["path"])
        design_spec_id = _design_spec_target_id(declaration["path"])
        heatx_target = _heatx_report_target(declaration["path"])
        if derived_kind is not None:
            record["source"] = "derived-heatx-endpoint"
            record["approximation"] = "endpoint_only"
            record["derived_metric"] = derived_kind
            derived = _evaluate_derived_heatx(app, declaration, derived_kind)
            record["actual_unit"] = derived.get("actual_unit")
            if "reason" in derived:
                record["reason"] = derived["reason"]
                results.append(record)
                continue
            actual = derived["value"]
            record["actual_value"] = actual
            record["derived_metrics"] = derived["derived_metrics"]
            record["stream_values"] = derived["stream_values"]
            record["stream_units"] = derived["stream_units"]
        elif design_spec_id is not None:
            record["source"] = "design-spec-report"
            record["actual_unit"] = declaration["unit"]
            record["report_path"] = str(report_path) if report_path is not None else None
            record["design_spec"] = design_spec_id
            if design_spec_analysis["status"] != "OK":
                record["reason"] = (
                    "REPORT_NOT_AVAILABLE"
                    if design_spec_analysis["status"] in {"NO_REPORT", "EMPTY_REPORT"}
                    else "REPORT_PARSE_FAILED"
                )
                results.append(record)
                continue
            spec = design_spec_analysis["design_specs"].get(design_spec_id.casefold())
            if spec is None:
                record["reason"] = "DESIGN_SPEC_NOT_FOUND"
                results.append(record)
                continue
            record["convergence_marker"] = spec["marker"]
            if not spec["converged"]:
                record["reason"] = "DESIGN_SPEC_NOT_CONVERGED"
                results.append(record)
                continue
            try:
                actual = _finite_number(spec["error"], "design-spec report error")
                record["actual_value"] = actual
            except Exception as exc:
                record["reason"] = f"VALUE_NOT_FINITE_OR_READABLE: {exc}"
                results.append(record)
                continue
        elif heatx_target is not None:
            block_id, metric = heatx_target
            record["source"] = "heatx-report"
            record["report_path"] = str(report_path) if report_path is not None else None
            record["heatx_block"] = block_id
            record["heatx_metric"] = metric
            if heatx_analysis["status"] != "OK":
                record["reason"] = (
                    "REPORT_NOT_AVAILABLE"
                    if heatx_analysis["status"] in {"NO_REPORT", "EMPTY_REPORT"}
                    else "REPORT_PARSE_FAILED"
                )
                record["report_errors"] = list(heatx_analysis["errors"])
                results.append(record)
                continue
            block = heatx_analysis["blocks"].get(block_id.casefold())
            if block is None:
                record["reason"] = "HEATX_BLOCK_NOT_FOUND"
                results.append(record)
                continue
            if block["status"] != "OK":
                record["reason"] = "HEATX_REPORT_INCOMPLETE"
                record["report_errors"] = list(block["errors"])
                results.append(record)
                continue
            metric_key = "min_tapproach" if metric == "min-tapproach" else metric
            metric_record = block[metric_key]
            if metric_record is None:
                record["reason"] = "HEATX_METRIC_NOT_FOUND"
                results.append(record)
                continue
            actual_unit = metric_record["unit"]
            record["actual_unit"] = actual_unit
            if not _units_match(actual_unit, declaration["unit"]):
                record["reason"] = "UNIT_MISMATCH"
                results.append(record)
                continue
            try:
                actual = _finite_number(metric_record["value"], "HeatX report value")
                record["actual_value"] = actual
            except Exception as exc:
                record["reason"] = f"VALUE_NOT_FINITE_OR_READABLE: {exc}"
                results.append(record)
                continue
            if metric == "min-tapproach":
                record["zone_profile"] = block["zone_profile"]
        else:
            record["source"] = "com"
            try:
                node = app.Tree.FindNode(declaration["path"])
            except Exception as exc:
                record["reason"] = f"NODE_READ_FAILED: {exc}"
                results.append(record)
                continue
            if node is None:
                record["reason"] = "NODE_NOT_FOUND"
                results.append(record)
                continue
            try:
                actual_unit = str(getattr(node, "UnitString", "") or "")
                record["actual_unit"] = actual_unit
                if not _units_match(actual_unit, declaration["unit"]):
                    record["reason"] = "UNIT_MISMATCH"
                    results.append(record)
                    continue
                actual = _finite_number(node.Value, "target actual value")
                record["actual_value"] = actual
            except Exception as exc:
                record["reason"] = f"VALUE_NOT_FINITE_OR_READABLE: {exc}"
                results.append(record)
                continue

        passed = _target_passed(actual, declaration)
        record["status"] = "PASS" if passed else "FAIL"
        record["reason"] = "" if passed else "OUT_OF_TOLERANCE"
        results.append(record)
    return results


def _required_targets_pass(results: list[dict[str, Any]]) -> bool:
    return all(item["status"] == "PASS" for item in results if item["required"])


def _flatten_metrics(
    value: Any,
    prefix: str = "",
    numeric: dict[str, float] | None = None,
    units: dict[str, str] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    if numeric is None:
        numeric = {}
    if units is None:
        units = {}
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if str(key).lower() in {"unit", "unitstring"} and isinstance(item, str):
                units[path] = item
            else:
                _flatten_metrics(item, path, numeric, units)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _flatten_metrics(item, f"{prefix}[{index}]", numeric, units)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        converted = float(value)
        if math.isfinite(converted):
            numeric[prefix] = converted
    return numeric, units


def compare_numeric_readback(
    warm: Any,
    cold: Any,
    *,
    relative_tolerance: float = 1e-6,
    absolute_tolerance: float = 1e-9,
) -> dict[str, Any]:
    warm_numeric, warm_units = _flatten_metrics(warm)
    cold_numeric, cold_units = _flatten_metrics(cold)
    mismatches = []
    for path in sorted(set(warm_numeric) | set(cold_numeric)):
        if path not in warm_numeric or path not in cold_numeric:
            mismatches.append({"path": path, "reason": "METRIC_MISSING"})
            continue
        before = warm_numeric[path]
        after = cold_numeric[path]
        if not math.isclose(
            before,
            after,
            rel_tol=relative_tolerance,
            abs_tol=absolute_tolerance,
        ):
            difference = after - before
            mismatches.append(
                {
                    "path": path,
                    "reason": "VALUE_MISMATCH",
                    "warm": before,
                    "cold": after,
                    "difference": _json_safe(difference),
                }
            )
    unit_mismatches = []
    for path in sorted(set(warm_units) | set(cold_units)):
        if warm_units.get(path) != cold_units.get(path):
            unit_mismatches.append(
                {
                    "path": path,
                    "warm": warm_units.get(path),
                    "cold": cold_units.get(path),
                }
            )
    passed = bool(warm_numeric) and not mismatches and not unit_mismatches
    return {
        "status": "PASS" if passed else "FAIL",
        "metric_count": len(warm_numeric),
        "relative_tolerance": relative_tolerance,
        "absolute_tolerance": absolute_tolerance,
        "mismatches": mismatches,
        "unit_mismatches": unit_mismatches,
    }


def _comparison_payload(readback: Any, targets: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "readback": readback,
        "targets": {
            str(index): {
                "value": item.get("actual_value"),
                "unit": item.get("actual_unit"),
            }
            for index, item in enumerate(targets)
        },
    }


def _aspen_pids() -> set[int]:
    return aspen_pid_snapshot()


def _record_owned_pids(path: Path, run_id: str, before: set[int]) -> None:
    owned = sorted(_aspen_pids() - before)
    existing: set[int] = set()
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("run_id") == run_id:
                existing = {int(pid) for pid in payload.get("owned_pids", [])}
        except (ValueError, TypeError, json.JSONDecodeError):
            existing = set()
    owned = sorted(existing | set(owned))
    write_run_summary(path, {"run_id": run_id, "owned_pids": owned, "complete": True})


def run_case(
    workspace: Path,
    source_case: Path,
    *,
    allow_run: bool,
    acceptance: str = "strict-zero",
    reconcile: bool = False,
    timeout: float = 180,
    app_factory: Callable[[], Any] | None = None,
    run_id: str | None = None,
    targets: Any = None,
    reopen_tolerance: float = 1e-6,
    reopen_absolute_tolerance: float = 1e-9,
    ownership_path: Path | None = None,
    stop_requested: Callable[[], bool] | None = None,
    cold_reopen: bool | None = None,
) -> dict[str, Any]:
    """Execute and verify a case, returning a persisted run summary."""
    workspace = Path(workspace).resolve()
    source_case = Path(source_case).resolve()
    if acceptance not in {"strict-zero", "documented-transient"}:
        raise ValueError(f"unknown acceptance profile: {acceptance}")
    if cold_reopen is not None and not isinstance(cold_reopen, bool):
        raise ValueError("cold_reopen must be boolean or None")
    if acceptance == "strict-zero" and cold_reopen is False:
        raise ValueError("strict-zero requires cold reopen")
    reopen_required = acceptance == "strict-zero" if cold_reopen is None else cold_reopen
    if not isinstance(allow_run, bool) or not allow_run:
        raise PermissionError("allow_run=True is required before Aspen execution")
    if not isinstance(reconcile, bool):
        raise ValueError("reconcile must be boolean")
    if not workspace.is_dir():
        raise FileNotFoundError(f"workspace does not exist: {workspace}")
    if not source_case.is_file():
        raise FileNotFoundError(f"source case does not exist: {source_case}")
    timeout = _finite_number(timeout, "timeout")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    reopen_tolerance = _finite_number(reopen_tolerance, "reopen_tolerance")
    reopen_absolute_tolerance = _finite_number(
        reopen_absolute_tolerance, "reopen_absolute_tolerance"
    )
    if reopen_tolerance < 0 or reopen_absolute_tolerance < 0:
        raise ValueError("cold-reopen tolerances must be non-negative")
    target_declarations = _normalize_targets(targets)
    run_id = _validate_run_id(run_id or new_run_id())
    evidence_dir = require_inside(
        workspace, workspace / "evidence" / f"run-{run_id}", "run evidence"
    )
    if ownership_path is not None:
        ownership_path = require_inside(evidence_dir, Path(ownership_path), "ownership record")

    root_summary_path = _safe_output(workspace, "run_summary.json")
    root_summary_md = _safe_output(workspace, "run_summary.md")
    diagnostics: list[str] = []
    summary: dict[str, Any] = {
        "status": "NOT_DELIVERABLE",
        "run_id": run_id,
        "evidence_dir": str(evidence_dir),
        "acceptance": acceptance,
        "authorization": {"allow_run": True},
        "source_case": str(source_case),
        "workspace": str(workspace),
        "delivery_complete": False,
        "artifacts": {},
        "diagnostics": diagnostics,
    }
    app_factory = app_factory or _default_app_factory
    app = None
    work_case: Path | None = None
    evidence_created = False
    try:
        _clear_compatibility_outputs(workspace)
        evidence_dir.mkdir(parents=True, exist_ok=False)
        evidence_created = True

        def create_app() -> Any:
            if ownership_path is None:
                return app_factory()
            before = _aspen_pids()
            try:
                created_app = app_factory()
            except Exception:
                try:
                    _record_owned_pids(ownership_path, run_id, before)
                except Exception:
                    pass
                raise
            try:
                _record_owned_pids(ownership_path, run_id, before)
            except Exception:
                _quit_app_shared(created_app)
                raise
            return created_app

        work_case, source_hash, work_hash = copy_source_to_work(source_case, evidence_dir)
        summary["input_snapshot"] = {
            "path": str(work_case),
            "source_sha256": source_hash,
            "work_sha256": work_hash,
        }
        input_snapshot_path = require_inside(
            evidence_dir, evidence_dir / "input_snapshot.json", "input snapshot"
        )
        write_run_summary(input_snapshot_path, summary["input_snapshot"])
        summary["artifacts"]["input_snapshot"] = _artifact(input_snapshot_path, run_id)

        history_before = _history_snapshot(evidence_dir)
        app = create_app()
        execution = _run_once(app, work_case, timeout, stop_requested=stop_requested)
        summary["execution"] = execution

        reconcile_succeeded = not reconcile
        if reconcile:
            reconcile_record: dict[str, Any] = {
                "requested": True,
                "status": "PENDING",
                "flags": RECONCILE_TEAR_STREAM_FLAGS,
                "tear_input_initialization": False,
            }
            summary["reconcile"] = reconcile_record
            base_path, base_history = _capture_base_history(
                evidence_dir, app, history_before, execution
            )
            base_converged = _base_is_converged(execution, base_history)
            reconcile_record.update(
                {
                    "base_converged": base_converged,
                    "base_history": base_history,
                    "base_history_path": str(base_path),
                    "base_artifact": _artifact(base_path, run_id),
                }
            )
            if not base_converged:
                reconcile_record["status"] = "BASE_NOT_CONVERGED"
                reconcile_record["detail"] = (
                    "base run lacks normal-completion or final-convergence evidence"
                )
            else:
                final_started = time.monotonic()
                reconcile_record["stage"] = "RECONCILE"
                try:
                    invocation = _reconcile_shared(app, base_converged=True)
                    reconcile_record.update(invocation)
                    reconcile_record["final_reinitialize"] = _reinitialize(app)
                    history_before = _history_snapshot(evidence_dir)
                    reconcile_record["stage"] = "FINAL_RUN"
                    final_execution = _run_engine(
                        app,
                        timeout,
                        started=final_started,
                        stop_requested=stop_requested,
                    )
                    final_execution["reinitialize"] = execution["reinitialize"]
                    final_execution["base_status"] = execution["status"]
                    execution = final_execution
                    summary["execution"] = execution
                except Exception as exc:
                    reconcile_record["status"] = "FAILED"
                    reconcile_record["detail"] = (
                        f"{reconcile_record['stage']}: {exc}"
                    )
                    diagnostics.append(reconcile_record["detail"])

        history = _find_history(evidence_dir, app, history_before)
        latest_his = require_inside(evidence_dir, evidence_dir / "latest_run.his", "history copy")
        if history is not None and history.resolve() != latest_his.resolve():
            shutil.copy2(history, latest_his)
        elif history is not None:
            latest_his = history
        history_summary = assess_history(latest_his, execution=execution)
        summary["history"] = history_summary
        summary["artifacts"]["history"] = _artifact(latest_his, run_id)
        if reconcile and summary["reconcile"]["status"] not in {
            "BASE_NOT_CONVERGED",
            "FAILED",
        }:
            final_ready = _base_is_converged(execution, history_summary) and bool(
                history_summary.get("passed")
            )
            if final_ready:
                summary["reconcile"]["status"] = "COMPLETED"
                reconcile_succeeded = True
            else:
                summary["reconcile"]["status"] = "FAILED"
                summary["reconcile"]["detail"] = (
                    "post-Reconcile run or final history was not accepted"
                )
                diagnostics.append(summary["reconcile"]["detail"])

        result_case = require_inside(evidence_dir, evidence_dir / "result.apwz", "result case")
        save_as = getattr(app, "SaveAs2", None)
        if callable(save_as):
            save_as(str(result_case), True)
        else:
            diagnostics.append("Aspen object does not provide SaveAs2; no APWZ output")
        summary["artifacts"]["result_case"] = _artifact(result_case, run_id)

        report = require_inside(evidence_dir, evidence_dir / "run.rep", "report")
        export = getattr(app, "Export", None)
        if callable(export):
            export(2, str(report))
        else:
            diagnostics.append("Aspen object does not provide Export; no REP output")
        summary["artifacts"]["report"] = _artifact(report, run_id)
        if work_case.suffix.lower() == ".bkp":
            summary["bkp_evidence_isolation"] = {
                "archived": _isolate_bkp_work_evidence(work_case, evidence_dir)
            }

        raw_readback, readback_quantitative, readback_source = _collect_readback(app)
        non_finite_paths: list[str] = []
        readback = _json_safe(raw_readback, non_finite=non_finite_paths)
        readback_quantitative = bool(
            readback_quantitative and not non_finite_paths and _has_numeric_value(readback)
        )
        readback_path = require_inside(evidence_dir, evidence_dir / "readback.json", "readback")
        write_run_summary(readback_path, readback)
        summary["readback"] = {
            "path": str(readback_path),
            "values": readback,
            "quantitative": readback_quantitative,
            "source": readback_source,
            "non_finite_paths": non_finite_paths,
        }
        summary["artifacts"]["readback"] = _artifact(readback_path, run_id)
        target_results = evaluate_targets(
            app, target_declarations, report_path=report
        )
        summary["targets"] = target_results

        delivery_complete = all(
            summary["artifacts"][key]["complete"]
            for key in ("history", "result_case", "report", "readback")
        )
        summary["delivery_complete"] = delivery_complete
        cold: dict[str, Any] = {
            "status": "NOT_RUN",
            "required": reopen_required,
            "comparison": {"status": "NOT_RUN", "mismatches": [], "unit_mismatches": []},
        }
        if not reopen_required:
            cold.update({"status": "SKIPPED_DIAGNOSTIC", "reason": acceptance})
        elif summary["artifacts"]["result_case"]["complete"] and reconcile_succeeded:
            cold_app = None
            try:
                cold_dir = require_inside(evidence_dir, evidence_dir / "cold-reopen", "cold reopen")
                cold_dir.mkdir(parents=True, exist_ok=False)
                cold_case = require_inside(cold_dir, cold_dir / result_case.name, "cold reopen case")
                shutil.copy2(result_case, cold_case)
                cold_history_before = {
                    path.resolve(): _history_stat(path)
                    for path in cold_dir.rglob("*.his")
                    if path.is_file()
                }
                cold_app = create_app()
                cold_execution = _run_once(
                    cold_app, cold_case, timeout, stop_requested=stop_requested
                )
                cold.update(cold_execution)
                cold["case"] = str(cold_case)
                cold_history = _find_history(cold_dir, cold_app, cold_history_before)
                cold_his_path = require_inside(cold_dir, cold_dir / "cold_run.his", "cold history")
                if cold_history is not None and cold_history.resolve() != cold_his_path.resolve():
                    shutil.copy2(cold_history, cold_his_path)
                elif cold_history is not None:
                    cold_his_path = cold_history
                cold_history_summary = assess_history(
                    cold_his_path, execution=cold_execution
                )
                cold["history"] = cold_history_summary
                cold["history_path"] = str(cold_his_path)

                raw_cold_readback, cold_quantitative, cold_source = _collect_readback(cold_app)
                cold_non_finite: list[str] = []
                cold_readback = _json_safe(raw_cold_readback, non_finite=cold_non_finite)
                cold_quantitative = bool(
                    cold_quantitative and not cold_non_finite and _has_numeric_value(cold_readback)
                )
                cold_readback_path = require_inside(
                    cold_dir, cold_dir / "readback.json", "cold readback"
                )
                write_run_summary(cold_readback_path, cold_readback)
                cold["readback"] = {
                    "path": str(cold_readback_path),
                    "values": cold_readback,
                    "quantitative": cold_quantitative,
                    "source": cold_source,
                    "non_finite_paths": cold_non_finite,
                }
                has_report_targets = any(
                    _is_report_target(item["path"])
                    for item in target_declarations
                )
                cold_report = None
                cold_report_ready = True
                if has_report_targets:
                    cold_report = require_inside(
                        cold_dir, cold_dir / "cold_run.rep", "cold report"
                    )
                    cold_report_ready = False
                    cold["report_path"] = str(cold_report)
                    cold_export = getattr(cold_app, "Export", None)
                    if callable(cold_export):
                        try:
                            cold_export(2, str(cold_report))
                        except Exception as exc:
                            cold["report_error"] = str(exc)
                    else:
                        cold["report_error"] = (
                            "Aspen object does not provide Export; no cold REP output"
                        )
                    cold["report"] = _artifact(cold_report, run_id)
                    cold_report_ready = cold["report"]["complete"]
                cold_targets = evaluate_targets(
                    cold_app, target_declarations, report_path=cold_report
                )
                cold["targets"] = cold_targets
                comparison = compare_numeric_readback(
                    _comparison_payload(readback, target_results),
                    _comparison_payload(cold_readback, cold_targets),
                    relative_tolerance=reopen_tolerance,
                    absolute_tolerance=reopen_absolute_tolerance,
                )
                cold["comparison"] = comparison
                cold_uosstat = (cold_execution.get("run_status") or {}).get("uosstat")
                cold_ready = bool(
                    cold_execution.get("status") == "COMPLETED"
                    and cold_execution.get("reinitialize") == "PASS"
                    and cold_execution.get("next_incomplete") == 0
                    and cold_uosstat in (None, 0)
                    and cold_history_summary.get("passed")
                    and cold_quantitative
                    and cold_report_ready
                    and _required_targets_pass(cold_targets)
                    and comparison["status"] == "PASS"
                )
                cold["status"] = "PASS" if cold_ready else (
                    cold_execution.get("status")
                    if cold_execution.get("status") != "COMPLETED"
                    else "NOT_DELIVERABLE"
                )
            finally:
                if cold_app is not None:
                    _quit_app_shared(cold_app)
        else:
            if not summary["artifacts"]["result_case"]["complete"]:
                diagnostics.append("new non-empty result.apwz is missing; cold reopen was not attempted")
            else:
                diagnostics.append("Reconcile did not complete; cold reopen was not attempted")
        summary["cold_reopen"] = cold

        uosstat = (execution.get("run_status") or {}).get("uosstat")
        strict_ready = bool(
            execution.get("status") == "COMPLETED"
            and execution.get("reinitialize") == "PASS"
            and execution.get("next_incomplete") == 0
            and uosstat in (None, 0)
            and history_summary.get("passed")
            and delivery_complete
            and readback_quantitative
            and _required_targets_pass(target_results)
            and reconcile_succeeded
            and cold.get("status") == "PASS"
        )
        if acceptance == "strict-zero" and strict_ready:
            summary["status"] = "PASS"
        elif (
            acceptance == "documented-transient"
            and execution.get("status") == "COMPLETED"
            and summary["artifacts"]["history"]["complete"]
            and reconcile_succeeded
        ):
            summary["status"] = "DIAGNOSTIC_ONLY"
        else:
            summary["status"] = "NOT_DELIVERABLE"
            if execution.get("next_incomplete") != 0:
                diagnostics.append(f"NextIncomplete is not proven zero: {execution.get('next_incomplete')}")
            if not history_summary.get("passed"):
                diagnostics.append(f"history acceptance failed: {history_summary.get('status')}")
            if not delivery_complete:
                diagnostics.append("one or more required delivery artifacts are missing or empty")
            if not readback_quantitative:
                diagnostics.append("quantitative finite readback is unavailable")
            if not _required_targets_pass(target_results):
                diagnostics.append("one or more required targets failed")
            if not reconcile_succeeded:
                diagnostics.append("Reconcile acceptance did not complete")
            if cold.get("status") != "PASS":
                diagnostics.append(f"cold reopen acceptance failed: {cold.get('status')}")
    except Exception as exc:
        diagnostics.append(str(exc))
        summary["status"] = "NOT_DELIVERABLE"
    finally:
        if app is not None:
            _quit_app_shared(app)
        _uninitialize_com()
        if work_case is not None:
            try:
                archived = _isolate_bkp_work_evidence(work_case, evidence_dir)
                if archived:
                    previous = summary.get("bkp_evidence_isolation", {})
                    summary["bkp_evidence_isolation"] = {
                        "archived": list(previous.get("archived", [])) + archived
                    }
            except Exception as exc:
                diagnostics.append(f"BKP evidence isolation failed: {exc}")
        if evidence_created:
            _publish_compatibility_outputs(workspace, summary["artifacts"])
            evidence_summary = require_inside(
                evidence_dir, evidence_dir / "run_summary.json", "run summary"
            )
            evidence_summary_md = require_inside(
                evidence_dir, evidence_dir / "run_summary.md", "run summary markdown"
            )
            write_run_summary(evidence_summary, summary)
            _write_markdown(evidence_summary_md, summary)
        write_run_summary(root_summary_path, summary)
        _write_markdown(root_summary_md, summary)
    return summary


def _load_targets(path: Path | None) -> Any:
    if path is None:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _stop_request_check(evidence_dir: Path, run_id: str) -> Callable[[], bool]:
    stop_path = evidence_dir / "stop-request.json"

    def requested() -> bool:
        try:
            payload = json.loads(stop_path.read_text(encoding="utf-8"))
            return payload.get("run_id") == run_id
        except Exception:
            return False

    return requested


def _run_case_cli_worker(args: argparse.Namespace, evidence_dir: Path, run_id: str) -> int:
    summary = run_case(
        args.workspace,
        args.case,
        allow_run=args.allow_run,
        acceptance=args.acceptance,
        reconcile=args.reconcile,
        timeout=args.timeout,
        run_id=run_id,
        targets=_load_targets(args.targets),
        ownership_path=evidence_dir / "owned-pids.json",
        stop_requested=_stop_request_check(evidence_dir, run_id),
        cold_reopen=args.cold_reopen,
    )
    if getattr(args, "tea_lca", None) is not None and summary.get("status") == "PASS" and (args.workspace / "run.rep").is_file():
        from deliver_tea_lca import deliver_tea_lca
        summary["tea_lca"] = deliver_tea_lca(
            workspace=args.workspace,
            inp=Path(summary["input_snapshot"]["path"]) if summary.get("input_snapshot") else None,
            config=args.tea_lca or None,
            output_dir=args.workspace / "tea_lca",
        )
        write_run_summary(args.workspace / "run_summary.json", summary)
        write_run_summary(evidence_dir / "run_summary.json", summary)
        _write_markdown(args.workspace / "run_summary.md", summary)
        _write_markdown(evidence_dir / "run_summary.md", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
    return 0 if summary.get("status") == "PASS" else 1


def _timeout_summary(
    args: argparse.Namespace,
    evidence_dir: Path,
    run_id: str,
    supervision: dict[str, Any],
) -> dict[str, Any]:
    summary = {
        "status": "TIMEOUT",
        "run_id": run_id,
        "evidence_dir": str(evidence_dir),
        "acceptance": args.acceptance,
        "authorization": {"allow_run": True},
        "source_case": str(args.case.resolve()),
        "workspace": str(args.workspace.resolve()),
        "delivery_complete": False,
        "diagnostics": ["independent worker exceeded the formal hard deadline"],
        "supervision": supervision,
    }
    evidence_dir.mkdir(parents=True, exist_ok=True)
    write_run_summary(evidence_dir / "supervision.json", supervision)
    write_run_summary(evidence_dir / "run_summary.json", summary)
    _write_markdown(evidence_dir / "run_summary.md", summary)
    _clear_compatibility_outputs(args.workspace.resolve())
    write_run_summary(args.workspace.resolve() / "run_summary.json", summary)
    _write_markdown(args.workspace.resolve() / "run_summary.md", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--case", required=True, type=Path)
    parser.add_argument("--allow-run", action="store_true")
    parser.add_argument(
        "--acceptance",
        choices=("strict-zero", "documented-transient"),
        default="strict-zero",
    )
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--hard-timeout", type=float)
    parser.add_argument("--stop-grace", type=float, default=0.5)
    parser.add_argument("--run-id")
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="reconcile tear inputs after a converged base run, then verify again",
    )
    parser.add_argument("--targets", type=Path, help="JSON target declaration file")
    parser.add_argument("--tea-lca", nargs="?", const="", metavar="CONFIG_JSON",
                        help="after PASS, generate tea_lca/ XLSX, Markdown and JSON; optional config JSON")
    parser.add_argument(
        "--cold-reopen",
        action="store_true",
        default=None,
        help="also reopen/rerun for a documented-transient diagnostic; strict-zero always requires it",
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.workspace = args.workspace.resolve()
    args.case = args.case.resolve()
    try:
        if not args.allow_run:
            raise PermissionError("allow_run=True is required before Aspen execution")
        if not args.workspace.is_dir():
            raise FileNotFoundError(f"workspace does not exist: {args.workspace}")
        if not args.case.is_file():
            raise FileNotFoundError(f"source case does not exist: {args.case}")
        run_id = _validate_run_id(args.run_id or new_run_id())
        evidence_dir = require_inside(
            args.workspace,
            args.workspace / "evidence" / f"run-{run_id}",
            "run evidence",
        )
        if args.worker:
            return _run_case_cli_worker(args, evidence_dir, run_id)
        timeout = float(args.timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        hard_timeout = args.hard_timeout
        if hard_timeout is None:
            run_count = 3.0 if args.reconcile else 2.0
            hard_timeout = max(30.0, run_count * timeout + 30.0)
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--workspace", str(args.workspace),
            "--case", str(args.case),
            "--allow-run",
            "--acceptance", args.acceptance,
            "--timeout", str(args.timeout),
            "--run-id", run_id,
            "--worker",
        ]
        if args.reconcile:
            command.append("--reconcile")
        if args.cold_reopen:
            command.append("--cold-reopen")
        if args.targets is not None:
            command.extend(["--targets", str(args.targets.resolve())])
        if args.tea_lca is not None:
            command.extend(["--tea-lca", str(Path(args.tea_lca).resolve()) if args.tea_lca else ""])
        supervision = supervise_worker(
            command,
            timeout=hard_timeout,
            stop_grace=args.stop_grace,
            evidence_dir=evidence_dir,
            run_id=run_id,
        )
        if supervision["status"] == "TIMEOUT":
            summary = _timeout_summary(args, evidence_dir, run_id, supervision)
            print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
            return 1
        if evidence_dir.is_dir():
            write_run_summary(evidence_dir / "supervision.json", supervision)
        sys.stdout.write(supervision["stdout"])
        sys.stderr.write(supervision["stderr"])
        returncode = supervision["returncode"]
        return int(returncode) if returncode is not None else 2
    except Exception as exc:
        print(f"run refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
