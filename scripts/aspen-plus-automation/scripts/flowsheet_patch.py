"""Apply ordered, read-back-verified patches to an Aspen working copy."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from aspen_connection import (  # noqa: E402
    AspenConnection,
    iter_element_names,
    next_incomplete,
    open_case,
)
from aspen_plus_bridge import run_case_via_formal_cli  # noqa: E402
from block_registry import LEGAL_PROPERTY_METHODS  # noqa: E402
from flowsheet_spec import ALLOWED_BLOCK_TYPES  # noqa: E402
from run_case_and_verify import run_case as _run_case  # noqa: E402
from workspace_contract import require_inside  # noqa: E402


BLOCKS_PATH = r"\Data\Blocks"
STREAMS_PATH = r"\Data\Streams"
SUPPORTED_CASE_SUFFIXES = frozenset({".bkp", ".apw", ".apwz", ".inp"})
SUPPORTED_STREAM_TYPES = frozenset({"MATERIAL", "HEAT", "WORK"})
SUPPORTED_OPERATIONS = frozenset(
    {
        "set",
        "add_block",
        "remove_block",
        "add_stream",
        "remove_stream",
        "connect",
        "disconnect",
        "set_block_property_method",
        "update_column_spec",
        "update_tear",
        "upsert_design_spec",
    }
)
_PARAMETER_OPERATIONS = frozenset({
    "set", "set_block_property_method", "update_column_spec", "update_tear", "upsert_design_spec",
})
_COLUMN_SPEC_NODES = {
    "MOLE-RR": "BASIS_RR", "BASIS_RR": "BASIS_RR",
    "MOLE-D": "BASIS_D", "BASIS_D": "BASIS_D",
    "MOLE-B": "BASIS_B", "BASIS_B": "BASIS_B",
    "Q1": "Q1", "QN": "QN", "NSTAGE": "NSTAGE", "MAXOL": "MAXOL", "DAMPING": "DAMPING",
}
_PATCH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class PatchSpecError(ValueError):
    pass


class PatchApplyError(RuntimeError):
    def __init__(self, message: str, report: dict[str, Any]):
        super().__init__(message)
        self.report = report


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PatchSpecError(f"{label} must be a non-empty string")
    return value.strip()


def _element_id(value: Any, label: str) -> str:
    text = _required_text(value, label)
    if any(character in text for character in ("\\", "/", "!")):
        raise PatchSpecError(f"{label} contains a reserved path or Add delimiter")
    if any(ord(character) < 32 for character in text):
        raise PatchSpecError(f"{label} contains a control character")
    return text


def _data_path(value: Any, label: str) -> str:
    text = _required_text(value, label)
    if not text.upper().startswith("\\DATA\\") or len(text) <= 6:
        raise PatchSpecError(f"{label} must be an absolute path below \\Data")
    return text


def _validate_json_value(value: Any, label: str, errors: list[str]) -> None:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"{label} must be finite JSON data: {exc}")


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_fields(value: dict[str, Any], allowed: set[str], label: str, errors: list[str]) -> None:
    for key in value:
        if key not in allowed:
            errors.append(f"{label} has unsupported field: {key}")


def _validate_semantic_operation(operation: dict[str, Any], label: str, errors: list[str]) -> None:
    op = operation["op"]
    if op == "set_block_property_method":
        _check_fields(operation, {"op", "block", "property_method"}, label, errors)
        _element_id(operation.get("block"), f"{label}.block")
        method = operation.get("property_method")
        if not isinstance(method, str) or method.strip().upper() not in LEGAL_PROPERTY_METHODS:
            errors.append(f"{label}.property_method must be a legal Aspen property method")
        return
    if op == "update_column_spec":
        _check_fields(operation, {"op", "block", "specs", "units"}, label, errors)
        _element_id(operation.get("block"), f"{label}.block")
        specs = operation.get("specs")
        if not isinstance(specs, dict) or not specs:
            errors.append(f"{label}.specs must be a non-empty object")
            return
        for key, value in specs.items():
            if key not in _COLUMN_SPEC_NODES:
                errors.append(f"{label}.specs has unsupported key: {key}")
                continue
            if key == "DAMPING":
                if not isinstance(value, str) or not value.strip():
                    errors.append(f"{label}.specs.DAMPING must be a non-empty string")
            elif not _finite_number(value):
                errors.append(f"{label}.specs.{key} must be finite and numeric")
            elif key in {"NSTAGE", "MAXOL"} and (not isinstance(value, int) or value <= 0):
                errors.append(f"{label}.specs.{key} must be a positive integer")
            elif key not in {"NSTAGE", "MAXOL", "Q1", "QN"} and value < 0:
                errors.append(f"{label}.specs.{key} must be non-negative")
        units = operation.get("units", {})
        if not isinstance(units, dict):
            errors.append(f"{label}.units must be an object")
        else:
            for key, unit in units.items():
                if key not in specs:
                    errors.append(f"{label}.units references unspecified spec: {key}")
                _required_text(unit, f"{label}.units.{key}")
        return
    if op == "update_tear":
        _check_fields(operation, {"op", "convergence_id", "method", "max_iterations", "tolerance"}, label, errors)
        if "convergence_id" in operation:
            _element_id(operation["convergence_id"], f"{label}.convergence_id")
        if not any(key in operation for key in ("method", "max_iterations", "tolerance")):
            errors.append(f"{label} requires at least one of method, max_iterations, or tolerance")
        if "method" in operation and (
            not isinstance(operation["method"], str)
            or operation["method"].strip().upper() not in {"WEGSTEIN", "BROYDEN", "NEWTON", "SECANT", "DIRECT"}
        ):
            errors.append(f"{label}.method is unsupported")
        if "max_iterations" in operation and (
            isinstance(operation["max_iterations"], bool)
            or not isinstance(operation["max_iterations"], int)
            or operation["max_iterations"] <= 0
        ):
            errors.append(f"{label}.max_iterations must be a positive integer")
        if "tolerance" in operation and (not _finite_number(operation["tolerance"]) or operation["tolerance"] <= 0):
            errors.append(f"{label}.tolerance must be a positive finite number")
        return
    if op == "upsert_design_spec":
        _check_fields(operation, {"op", "id", "target", "tolerance", "lower", "upper"}, label, errors)
        _element_id(operation.get("id"), f"{label}.id")
        numeric_fields = [key for key in ("target", "tolerance", "lower", "upper") if key in operation]
        if not numeric_fields:
            errors.append(f"{label} requires at least one numeric field")
        for key in numeric_fields:
            if not _finite_number(operation[key]):
                errors.append(f"{label}.{key} must be finite and numeric")
        if "tolerance" in operation and _finite_number(operation["tolerance"]) and operation["tolerance"] <= 0:
            errors.append(f"{label}.tolerance must be positive")
        if "lower" in operation and "upper" in operation and _finite_number(operation["lower"]) and _finite_number(operation["upper"]):
            if operation["lower"] >= operation["upper"]:
                errors.append(f"{label}.lower must be less than upper")


def _metric_specs(patch: dict[str, Any]) -> Any:
    metrics = patch.get("metrics")
    if metrics is None:
        metrics = patch.get("results", [])
    return metrics


def validate_patch(patch: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(patch, dict):
        return ["patch root must be an object"]

    supplied_id = patch.get("patch_id", patch.get("id"))
    if supplied_id is not None:
        try:
            text = _required_text(supplied_id, "patch_id")
            if not _PATCH_ID.fullmatch(text):
                errors.append("patch_id must be a safe ASCII file-name component")
        except PatchSpecError as exc:
            errors.append(str(exc))

    if "rollback_on_run_failure" in patch and not isinstance(patch["rollback_on_run_failure"], bool):
        errors.append("rollback_on_run_failure must be boolean")
    if patch.get("metrics") is not None and patch.get("results") is not None:
        errors.append("use only one of metrics or results")
    metrics = _metric_specs(patch)
    if not isinstance(metrics, list):
        errors.append("metrics must be a list")
    else:
        for index, metric in enumerate(metrics):
            if not isinstance(metric, dict):
                errors.append(f"metrics[{index}] must be an object")
                continue
            try:
                _data_path(metric.get("path"), f"metrics[{index}].path")
                if "unit" in metric:
                    _required_text(metric["unit"], f"metrics[{index}].unit")
                if "name" in metric:
                    _required_text(metric["name"], f"metrics[{index}].name")
            except PatchSpecError as exc:
                errors.append(str(exc))

    run = patch.get("run")
    if run is not None:
        if not isinstance(run, dict):
            errors.append("run must be an object")
        elif "allow_run" in run and not isinstance(run["allow_run"], bool):
            errors.append("run.allow_run must be boolean")
    acceptance = patch.get("acceptance", "strict-zero")
    if not isinstance(acceptance, str) or acceptance not in {
        "strict-zero",
        "documented-transient",
    }:
        errors.append("acceptance must be strict-zero or documented-transient")
    if "targets" in patch:
        _validate_json_value(patch["targets"], "targets", errors)
        if not isinstance(patch["targets"], (list, dict)):
            errors.append("targets must be a list or an object containing targets")
    if "reconcile" in patch:
        _validate_json_value(patch["reconcile"], "reconcile", errors)

    operations = patch.get("operations")
    if not isinstance(operations, list) or not operations:
        errors.append("operations must be a non-empty list")
        return errors

    for index, operation in enumerate(operations):
        label = f"operations[{index}]"
        if not isinstance(operation, dict):
            errors.append(f"{label} must be an object")
            continue
        op = operation.get("op")
        if op not in SUPPORTED_OPERATIONS:
            errors.append(f"{label} has unsupported operation: {op or '<empty>'}")
            continue
        try:
            if op == "set":
                _data_path(operation.get("path"), f"{label}.path")
                if "value" not in operation:
                    errors.append(f"{label}.value is required")
                else:
                    _validate_json_value(operation["value"], f"{label}.value", errors)
                if "unit" in operation:
                    _required_text(operation["unit"], f"{label}.unit")
            elif op in {"add_block", "remove_block", "add_stream", "remove_stream"}:
                _element_id(operation.get("id"), f"{label}.id")
                if op == "add_block":
                    model = _required_text(operation.get("type"), f"{label}.type").upper()
                    if model not in ALLOWED_BLOCK_TYPES:
                        errors.append(f"{label} has unsupported block model: {model}")
                elif op == "add_stream":
                    stream_type = _required_text(
                        operation.get("type"), f"{label}.type"
                    ).upper()
                    if stream_type not in SUPPORTED_STREAM_TYPES:
                        errors.append(
                            f"{label} has unsupported stream type: {stream_type}"
                        )
            elif op in {"set_block_property_method", "update_column_spec", "update_tear", "upsert_design_spec"}:
                _validate_semantic_operation(operation, label, errors)
            else:
                _element_id(operation.get("block"), f"{label}.block")
                _element_id(operation.get("stream"), f"{label}.stream")
                _required_text(operation.get("port"), f"{label}.port")
        except PatchSpecError as exc:
            errors.append(str(exc))
    return errors


def load_patch(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        patch = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PatchSpecError(f"cannot read patch: {exc}") from exc
    errors = validate_patch(patch)
    if errors:
        raise PatchSpecError("; ".join(errors))
    return patch


def _patch_digest(patch: dict[str, Any]) -> str:
    try:
        payload = json.dumps(
            patch,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PatchSpecError(f"patch must be finite JSON data: {exc}") from exc
    return hashlib.sha256(payload).hexdigest()


def patch_identifier(patch: dict[str, Any]) -> str:
    if not isinstance(patch, dict):
        raise PatchSpecError("patch root must be an object")
    supplied = patch.get("patch_id", patch.get("id"))
    if supplied is not None:
        text = _required_text(supplied, "patch_id")
        if not _PATCH_ID.fullmatch(text):
            raise PatchSpecError("patch_id must be a safe ASCII file-name component")
        return text
    return _patch_digest(patch)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite COM readback: {value!r}")
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    return str(value)


def _values_equal(actual: Any, expected: Any) -> bool:
    if (
        isinstance(actual, (int, float))
        and not isinstance(actual, bool)
        and isinstance(expected, (int, float))
        and not isinstance(expected, bool)
    ):
        return math.isfinite(float(actual)) and math.isfinite(float(expected)) and actual == expected
    if isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple)):
        return len(actual) == len(expected) and all(
            _values_equal(left, right) for left, right in zip(actual, expected)
        )
    try:
        return bool(actual == expected)
    except Exception:
        return False


def _app_handle(conn: Any) -> Any:
    app = getattr(conn, "app", conn)
    if app is None:
        raise PatchSpecError("an injected Aspen session or app handle is required")
    return app


def _open(conn: Any, app: Any, path: Path) -> Any:
    if (
        hasattr(conn, "case")
        and conn.case is not None
        and Path(conn.case).resolve() != path.resolve()
        and getattr(conn, "_owns_app", True)
    ):
        conn.close()
        conn.connect()
        app = conn.app
    open_case(app, path)
    if hasattr(conn, "case"):
        conn.case = path.resolve()
    return app


def _save_as(app: Any, path: Path) -> None:
    app.SaveAs2(str(path.resolve()), True)
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"SaveAs2 did not create a non-empty file: {path}")


def _node(app: Any, path: str) -> Any:
    try:
        node = app.Tree.FindNode(path)
    except Exception as exc:
        raise RuntimeError(f"Tree.FindNode failed for {path}: {exc}") from exc
    if node is None:
        raise RuntimeError(f"unknown Tree path: {path}")
    return node


def _child(container: Any, name: str) -> Any:
    try:
        elements = container.Elements
    except Exception as exc:
        raise RuntimeError(f"cannot access Elements below {name}: {exc}") from exc
    try:
        if callable(elements):
            node = elements(name)
        else:
            node = elements.Item(name)
        if node is not None:
            return node
    except Exception:
        pass
    try:
        for node in elements:
            if str(node.Name).casefold() == name.casefold():
                return node
    except Exception:
        pass
    raise RuntimeError(f"tree child not found: {name}")


def _names(elements: Any) -> list[str]:
    names = iter_element_names(elements)
    folded = [name.casefold() for name in names]
    if len(folded) != len(set(folded)):
        raise RuntimeError("case-insensitive duplicate element names in Aspen collection")
    return sorted(names, key=lambda name: (name.casefold(), name))


def _existing_name(names: list[str], requested: str, kind: str) -> str:
    matches = [name for name in names if name.casefold() == requested.casefold()]
    if len(matches) != 1:
        raise RuntimeError(f"unknown {kind}: {requested}")
    return matches[0]


def _port(block_node: Any, block: str, requested: str) -> tuple[str, Any]:
    ports = _child(block_node, "Ports")
    names = _names(ports.Elements)
    port = _existing_name(names, requested, f"port on block {block}")
    return port, _child(ports, port)


def _connection_key(connection: dict[str, str]) -> tuple[str, str, str]:
    return (
        connection["block"].casefold(),
        connection["port"].casefold(),
        connection["stream"].casefold(),
    )


def _snapshot(app: Any) -> dict[str, Any]:
    blocks_node = _node(app, BLOCKS_PATH)
    streams_node = _node(app, STREAMS_PATH)
    block_names = _names(blocks_node.Elements)
    stream_names = _names(streams_node.Elements)
    connections: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for block_name in block_names:
        block = _child(blocks_node, block_name)
        ports = _child(block, "Ports")
        for port_name in _names(ports.Elements):
            port = _child(ports, port_name)
            for stream_name in _names(port.Elements):
                connection = {
                    "block": block_name,
                    "port": port_name,
                    "stream": stream_name,
                }
                key = _connection_key(connection)
                if key in seen:
                    raise RuntimeError(f"duplicate live connection: {connection}")
                seen.add(key)
                connections.append(connection)
    connections.sort(key=_connection_key)
    return {
        "blocks": block_names,
        "streams": stream_names,
        "connections": connections,
    }


def _name_diff(before: list[str], after: list[str]) -> dict[str, list[str]]:
    before_map = {name.casefold(): name for name in before}
    after_map = {name.casefold(): name for name in after}
    added = [after_map[key] for key in after_map.keys() - before_map.keys()]
    removed = [before_map[key] for key in before_map.keys() - after_map.keys()]
    return {
        "added": sorted(added, key=lambda name: (name.casefold(), name)),
        "removed": sorted(removed, key=lambda name: (name.casefold(), name)),
    }


def topology_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_connections = {_connection_key(item): item for item in before["connections"]}
    after_connections = {_connection_key(item): item for item in after["connections"]}
    added = [
        after_connections[key]
        for key in after_connections.keys() - before_connections.keys()
    ]
    removed = [
        before_connections[key]
        for key in before_connections.keys() - after_connections.keys()
    ]
    return {
        "blocks": _name_diff(before["blocks"], after["blocks"]),
        "streams": _name_diff(before["streams"], after["streams"]),
        "connections": {
            "added": sorted(added, key=_connection_key),
            "removed": sorted(removed, key=_connection_key),
        },
    }


def _empty_diff() -> dict[str, Any]:
    return {
        "blocks": {"added": [], "removed": []},
        "streams": {"added": [], "removed": []},
        "connections": {"added": [], "removed": []},
    }


def _canonical_diff(diff: dict[str, Any]) -> dict[str, Any]:
    return {
        "blocks": {
            "added": {name.casefold() for name in diff["blocks"]["added"]},
            "removed": {name.casefold() for name in diff["blocks"]["removed"]},
        },
        "streams": {
            "added": {name.casefold() for name in diff["streams"]["added"]},
            "removed": {name.casefold() for name in diff["streams"]["removed"]},
        },
        "connections": {
            "added": {_connection_key(item) for item in diff["connections"]["added"]},
            "removed": {_connection_key(item) for item in diff["connections"]["removed"]},
        },
    }


def _same_snapshot(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return _canonical_diff(topology_diff(left, right)) == _canonical_diff(_empty_diff())


def _expected_diff(
    *,
    add_blocks: list[str] | None = None,
    remove_blocks: list[str] | None = None,
    add_streams: list[str] | None = None,
    remove_streams: list[str] | None = None,
    add_connections: list[dict[str, str]] | None = None,
    remove_connections: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "blocks": {"added": add_blocks or [], "removed": remove_blocks or []},
        "streams": {"added": add_streams or [], "removed": remove_streams or []},
        "connections": {
            "added": add_connections or [],
            "removed": remove_connections or [],
        },
    }


def _verify_topology(before: dict[str, Any], after: dict[str, Any], expected: dict[str, Any]) -> None:
    actual = topology_diff(before, after)
    if _canonical_diff(actual) != _canonical_diff(expected):
        raise RuntimeError(
            "topology write readback mismatch: "
            f"expected={json.dumps(expected, ensure_ascii=False, sort_keys=True)}, "
            f"actual={json.dumps(actual, ensure_ascii=False, sort_keys=True)}"
        )


def _read_parameter(app: Any, path: str) -> tuple[Any, Any, str]:
    node = _node(app, path)
    try:
        value = node.Value
        unit = str(getattr(node, "UnitString", "") or "")
    except Exception as exc:
        raise RuntimeError(f"cannot read parameter {path}: {exc}") from exc
    _plain(value)
    return node, value, unit


def _write_parameter(app: Any, path: str, value: Any, requested_unit: str | None = None) -> dict[str, Any]:
    node, old_value, old_unit = _read_parameter(app, path)
    if requested_unit is not None and old_unit.casefold() != requested_unit.casefold():
        raise RuntimeError(
            f"parameter unit mismatch at {path}: {old_unit!r} != {requested_unit!r}"
        )
    try:
        node.Value = value
        new_value = node.Value
        new_unit = str(getattr(node, "UnitString", "") or "")
    except Exception as exc:
        raise RuntimeError(f"parameter write failed at {path}: {exc}") from exc
    if not _values_equal(new_value, value):
        raise RuntimeError(
            f"parameter write readback mismatch at {path}: "
            f"{new_value!r} != {value!r}"
        )
    if requested_unit is not None and new_unit.casefold() != requested_unit.casefold():
        raise RuntimeError(
            f"parameter unit readback mismatch at {path}: "
            f"{new_unit!r} != {requested_unit!r}"
        )
    _plain(new_value)
    return {
        "path": path,
        "old": {"value": _plain(old_value), "unit": old_unit},
        "new": {"value": _plain(new_value), "unit": new_unit},
    }


def _parameter_records(change: dict[str, Any]) -> list[dict[str, Any]]:
    if change["op"] == "set":
        return [change]
    return list(change.get("parameters", []))


def _execute_operation(app: Any, operation: dict[str, Any], patch_id: str) -> dict[str, Any] | None:
    op = operation["op"]
    before = _snapshot(app)
    expected = _empty_diff()
    change: dict[str, Any] | None = None

    if op == "set":
        record = _write_parameter(app, operation["path"], operation["value"], operation.get("unit"))
        change = {"patch_id": patch_id, "op": op, **record}

    elif op == "set_block_property_method":
        block_name = _existing_name(before["blocks"], operation["block"], "block")
        path = f"{BLOCKS_PATH}\\{block_name}\\Input\\OPSETNAME"
        record = _write_parameter(app, path, operation["property_method"].strip().upper())
        change = {"patch_id": patch_id, "op": op, "block": block_name, **record}

    elif op == "update_column_spec":
        block_name = _existing_name(before["blocks"], operation["block"], "block")
        records = []
        units = operation.get("units", {})
        for key, value in operation["specs"].items():
            node_name = _COLUMN_SPEC_NODES[key]
            path = f"{BLOCKS_PATH}\\{block_name}\\Input\\{node_name}"
            records.append(_write_parameter(app, path, value, units.get(key)))
        change = {"patch_id": patch_id, "op": op, "block": block_name, "parameters": records}

    elif op == "update_tear":
        convergence_id = operation.get("convergence_id")
        if convergence_id:
            base = f"\\Data\\Convergence\\Convergence\\{convergence_id.strip()}\\Input"
            method_node = "METHOD"
        else:
            base = r"\Data\Convergence\Conv-Options\Input"
            method_node = "TEAR_METHOD"
        records = []
        if "method" in operation:
            method = operation["method"].strip().upper()
            records.append(_write_parameter(app, f"{base}\\{method_node}", method))
        if "max_iterations" in operation:
            if convergence_id:
                max_node = "MAXIT"
            else:
                method = operation.get("method")
                if method is None:
                    _method_node, current_method, _unit = _read_parameter(app, f"{base}\\{method_node}")
                    if not isinstance(current_method, str) or not current_method.strip():
                        raise RuntimeError(f"cannot resolve current tear method from {base}\\{method_node}")
                    method = current_method
                method = method.strip().upper()
                max_nodes = {
                    "WEGSTEIN": "WEG_MAXIT", "BROYDEN": "BR_MAXIT",
                    "NEWTON": "NEW_MAXIT", "SECANT": "SEC_MAXIT", "DIRECT": "DIR_MAXIT",
                }
                if method not in max_nodes:
                    raise RuntimeError(f"unsupported current tear method for max_iterations: {method}")
                max_node = max_nodes[method]
                if method == "NEWTON" and app.Tree.FindNode(f"{base}\\{max_node}") is None:
                    fallback = "NEWTON_MAXIT"
                    if app.Tree.FindNode(f"{base}\\{fallback}") is not None:
                        max_node = fallback
            records.append(_write_parameter(app, f"{base}\\{max_node}", operation["max_iterations"]))
        if "tolerance" in operation:
            records.append(_write_parameter(app, f"{base}\\TOL", operation["tolerance"]))
        change = {
            "patch_id": patch_id, "op": op,
            "convergence_id": convergence_id.strip() if convergence_id else None,
            "parameters": records,
        }

    elif op == "upsert_design_spec":
        design_id = operation["id"].strip()
        base = f"\\Data\\Flowsheeting Options\\Design-Spec\\{design_id}\\Input"
        records = []
        for key, node_name in (("target", "EXPR2"), ("tolerance", "TOL"), ("lower", "LOWER"), ("upper", "UPPER")):
            if key in operation:
                records.append(_write_parameter(app, f"{base}\\{node_name}", operation[key]))
        change = {"patch_id": patch_id, "op": op, "id": design_id, "parameters": records}

    elif op in {"add_block", "remove_block"}:
        container = _node(app, BLOCKS_PATH)
        requested = operation["id"]
        if op == "add_block":
            if any(name.casefold() == requested.casefold() for name in before["blocks"]):
                raise RuntimeError(f"block already exists: {requested}")
            model = operation["type"].upper()
            container.Elements.Add(f"{requested}!{model}")
            expected = _expected_diff(add_blocks=[requested])
            change = {
                "patch_id": patch_id,
                "op": op,
                "old": None,
                "new": {"id": requested, "type": model},
            }
        else:
            actual = _existing_name(before["blocks"], requested, "block")
            connected = [
                item for item in before["connections"]
                if item["block"].casefold() == actual.casefold()
            ]
            if connected:
                raise RuntimeError(
                    f"cannot remove connected block {actual}; disconnect first: {connected}"
                )
            container.Elements.Remove(actual)
            expected = _expected_diff(remove_blocks=[actual])
            change = {
                "patch_id": patch_id,
                "op": op,
                "old": {"id": actual},
                "new": None,
            }

    elif op in {"add_stream", "remove_stream"}:
        container = _node(app, STREAMS_PATH)
        requested = operation["id"]
        if op == "add_stream":
            if any(name.casefold() == requested.casefold() for name in before["streams"]):
                raise RuntimeError(f"stream already exists: {requested}")
            stream_type = operation["type"].upper()
            container.Elements.Add(f"{requested}!{stream_type}")
            expected = _expected_diff(add_streams=[requested])
            change = {
                "patch_id": patch_id,
                "op": op,
                "old": None,
                "new": {"id": requested, "type": stream_type},
            }
        else:
            actual = _existing_name(before["streams"], requested, "stream")
            connected = [
                item for item in before["connections"]
                if item["stream"].casefold() == actual.casefold()
            ]
            if connected:
                raise RuntimeError(
                    f"cannot remove connected stream {actual}; disconnect first: {connected}"
                )
            container.Elements.Remove(actual)
            expected = _expected_diff(remove_streams=[actual])
            change = {
                "patch_id": patch_id,
                "op": op,
                "old": {"id": actual},
                "new": None,
            }

    else:
        blocks = _node(app, BLOCKS_PATH)
        streams = _node(app, STREAMS_PATH)
        block_name = _existing_name(before["blocks"], operation["block"], "block")
        stream_name = _existing_name(before["streams"], operation["stream"], "stream")
        block = _child(blocks, block_name)
        port_name, port = _port(block, block_name, operation["port"])
        connection = {"block": block_name, "port": port_name, "stream": stream_name}
        key = _connection_key(connection)
        existing = {_connection_key(item): item for item in before["connections"]}
        if op == "connect":
            if key in existing:
                raise RuntimeError(f"connection already exists: {connection}")
            if stream_name.casefold() not in {name.casefold() for name in _names(streams.Elements)}:
                raise RuntimeError(f"unknown stream: {stream_name}")
            port.Elements.Add(stream_name)
            expected = _expected_diff(add_connections=[connection])
            change = {
                "patch_id": patch_id,
                "op": op,
                "old": None,
                "new": connection,
            }
        else:
            if key not in existing:
                on_port = [
                    item for item in before["connections"]
                    if item["block"].casefold() == block_name.casefold()
                    and item["port"].casefold() == port_name.casefold()
                ]
                raise RuntimeError(
                    f"connection does not exist: {connection}; existing on port: {on_port}"
                )
            port.Elements.Remove(stream_name)
            expected = _expected_diff(remove_connections=[connection])
            change = {
                "patch_id": patch_id,
                "op": op,
                "old": connection,
                "new": None,
            }

    after = _snapshot(app)
    _verify_topology(before, after, expected)
    return change


def _read_metric_values(app: Any, metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    values = []
    for metric in metrics:
        _node, value, unit = _read_parameter(app, metric["path"])
        expected_unit = metric.get("unit")
        if expected_unit is not None and unit.casefold() != expected_unit.casefold():
            raise RuntimeError(
                f"metric unit mismatch at {metric['path']}: {unit!r} != {expected_unit!r}"
            )
        values.append({"value": _plain(value), "unit": unit})
    return values


def _metric_changes(
    metrics: list[dict[str, Any]],
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    patch_id: str,
) -> list[dict[str, Any]]:
    changes = []
    for metric, old, new in zip(metrics, before, after):
        change = {
            "patch_id": patch_id,
            "path": metric["path"],
            "old": old,
            "new": new,
        }
        if "name" in metric:
            change["name"] = metric["name"]
        old_value = old["value"]
        new_value = new["value"]
        if (
            isinstance(old_value, (int, float))
            and not isinstance(old_value, bool)
            and isinstance(new_value, (int, float))
            and not isinstance(new_value, bool)
        ):
            change["delta"] = new_value - old_value
        changes.append(change)
    return changes


def _write_report(path: Path, report: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def _restore(
    conn: Any,
    app: Any,
    checkpoint: Path,
    work: Path,
    before: dict[str, Any] | None,
    changes: list[dict[str, Any]],
    checkpoint_sha256: str | None,
) -> dict[str, Any]:
    recovery: dict[str, Any] = {
        "attempted": checkpoint.is_file(),
        "checkpoint": str(checkpoint),
        "checkpoint_sha256": checkpoint_sha256,
        "checkpoint_verified": False,
        "work_copy_restored": False,
        "session_restored": False,
        "topology_restored": False,
        "parameters_restored": False,
        "verified": False,
        "errors": [],
    }
    if not recovery["attempted"]:
        return recovery

    if checkpoint_sha256 is None:
        recovery["errors"].append("checkpoint SHA-256 was not recorded; refusing restore")
        return recovery
    try:
        actual_checkpoint_sha256 = _sha256(checkpoint)
        if actual_checkpoint_sha256 != checkpoint_sha256:
            recovery["errors"].append(
                f"checkpoint SHA-256 mismatch: expected {checkpoint_sha256}, got {actual_checkpoint_sha256}"
            )
            return recovery
        shutil.copy2(checkpoint, work)
        recovery["checkpoint_verified"] = _sha256(work) == checkpoint_sha256
        recovery["work_copy_restored"] = recovery["checkpoint_verified"]
        if recovery["checkpoint_verified"]:
            restore_from = work
        else:
            recovery["errors"].append("working-copy SHA-256 does not match checkpoint SHA-256")
            return recovery
    except Exception as exc:
        recovery["errors"].append(f"checkpoint verification or working-copy restore failed: {exc}")
        return recovery

    try:
        app = _open(conn, app, restore_from)
        restored = _snapshot(app)
        recovery["session_restored"] = True
        recovery["restored_snapshot"] = restored
        recovery["topology_restored"] = before is not None and _same_snapshot(before, restored)
        parameter_checks = []
        for change in changes:
            for record in _parameter_records(change):
                try:
                    _node, value, unit = _read_parameter(app, record["path"])
                    parameter_checks.append(
                        _values_equal(value, record["old"]["value"])
                        and unit.casefold() == record["old"]["unit"].casefold()
                    )
                except Exception as exc:
                    recovery["errors"].append(f"parameter restore check failed: {exc}")
                    parameter_checks.append(False)
        recovery["parameters_restored"] = all(parameter_checks)
    except Exception as exc:
        recovery["errors"].append(f"session restore failed: {exc}")

    recovery["verified"] = all(
        recovery[key]
        for key in (
            "work_copy_restored",
            "session_restored",
            "topology_restored",
            "parameters_restored",
        )
    )
    return recovery


def _run_requested(patch: dict[str, Any]) -> bool:
    return patch.get("run", {}).get("allow_run") is True


def _run_kwargs(patch: dict[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"allow_run": True}
    for name in ("targets", "acceptance", "reconcile"):
        if name in patch:
            kwargs[name] = patch[name]
    return kwargs


def _summary_delivery_problems(summary: dict[str, Any]) -> list[str]:
    problems = []
    if summary.get("delivery_complete") is not True:
        problems.append("delivery_complete is not true")
    readback = summary.get("readback")
    if not isinstance(readback, dict) or readback.get("quantitative") is not True:
        problems.append("quantitative readback evidence is missing")
    targets = summary.get("targets")
    if not isinstance(targets, list):
        problems.append("target results are missing")
    else:
        for index, target in enumerate(targets):
            if not isinstance(target, dict):
                problems.append(f"targets[{index}] is not an object")
            elif target.get("required", True) and target.get("status") != "PASS":
                problems.append(f"required targets[{index}] did not pass")
    cold = summary.get("cold_reopen")
    if not isinstance(cold, dict) or cold.get("status") != "PASS":
        problems.append("cold reopen did not pass")
        comparison = None
    else:
        comparison = cold.get("comparison")
    if not isinstance(comparison, dict) or comparison.get("status") != "PASS":
        problems.append("cold-reopen numeric comparison did not pass")
    return problems


def _force_run_not_deliverable(
    report: dict[str, Any],
    summary: dict[str, Any],
    verification: str,
    messages: list[str],
) -> None:
    summary["status"] = "NOT_DELIVERABLE"
    diagnostics = summary.setdefault("diagnostics", [])
    if not isinstance(diagnostics, list):
        diagnostics = [str(diagnostics)]
        summary["diagnostics"] = diagnostics
    diagnostics.extend(messages)
    report["status"] = "NOT_DELIVERABLE"
    report["run_verification"] = verification
    report["deliverable"] = False


def _run_after_patch(
    report: dict[str, Any],
    patch: dict[str, Any],
    run_dir: Path,
    work: Path,
    source: Path,
    source_hash_before: str,
    runner: Any,
) -> None:
    run_workspace = run_dir / "run"
    summary_path = run_workspace / "run_summary.json"
    report["run_workspace"] = str(run_workspace)
    report["run_summary_path"] = str(summary_path)
    report["run_verification"] = "PENDING"
    try:
        run_workspace.mkdir(parents=True, exist_ok=False)
        raw_summary = runner(run_workspace, work, **_run_kwargs(patch))
        if not isinstance(raw_summary, dict):
            raise TypeError("run_case must return a summary object")
        summary = _plain(raw_summary)
    except Exception as exc:
        report["run_error"] = {"type": type(exc).__name__, "message": str(exc)}
        summary = {
            "status": "NOT_DELIVERABLE",
            "delivery_complete": False,
            "targets": [],
            "cold_reopen": {
                "status": "NOT_RUN",
                "comparison": {"status": "NOT_RUN", "mismatches": []},
            },
            "diagnostics": [f"run_case invocation failed: {type(exc).__name__}: {exc}"],
        }
        report["status"] = "NOT_DELIVERABLE"
        report["run_verification"] = "ERROR"
        report["deliverable"] = False
    else:
        status = summary.get("status")
        if status == "PASS":
            problems = _summary_delivery_problems(summary)
            if problems:
                _force_run_not_deliverable(
                    report,
                    summary,
                    "INVALID_SUMMARY",
                    [f"run summary rejected: {problem}" for problem in problems],
                )
            else:
                report["status"] = "PASS"
                report["run_verification"] = "PASS"
                report["deliverable"] = True
        elif isinstance(status, str) and status:
            report["status"] = status
            report["run_verification"] = status
            report["deliverable"] = False
        else:
            _force_run_not_deliverable(
                report,
                summary,
                "INVALID_SUMMARY",
                ["run summary rejected: status is missing"],
            )

    summary["patch_id"] = report["patch_id"]
    summary["patch_sha256"] = report["patch_sha256"]
    summary["patch_work_copy"] = str(work)
    try:
        report["source_sha256_after"] = _sha256(source)
        if report["source_sha256_after"] != source_hash_before:
            _force_run_not_deliverable(
                report,
                summary,
                "SOURCE_CHANGED",
                ["source case SHA-256 changed during formal run"],
            )
    except Exception as exc:
        report["source_hash_error"] = str(exc)
        _force_run_not_deliverable(
            report,
            summary,
            "SOURCE_HASH_ERROR",
            [f"source case SHA-256 read failed: {exc}"],
        )
    report["run_summary"] = summary
    _write_report(summary_path, summary)


def apply_patch(
    conn: Any,
    case_path: str | Path,
    patch: dict[str, Any],
    workspace: str | Path,
    *,
    run_case_func: Any = None,
    rollback_on_run_failure: bool = False,
) -> dict[str, Any]:
    if not isinstance(rollback_on_run_failure, bool):
        raise PatchSpecError("rollback_on_run_failure must be boolean")
    errors = validate_patch(patch)
    if errors:
        raise PatchSpecError("; ".join(errors))
    rollback_requested = rollback_on_run_failure or patch.get("rollback_on_run_failure", False)

    source = Path(case_path).expanduser().resolve()
    if not source.is_file():
        raise PatchSpecError(f"source case does not exist: {source}")
    if source.suffix.lower() not in SUPPORTED_CASE_SUFFIXES:
        raise PatchSpecError(f"unsupported source case suffix: {source.suffix}")
    output_root = Path(workspace).expanduser().resolve()
    if not output_root.is_dir():
        raise PatchSpecError(f"workspace is not a directory: {output_root}")
    app = _app_handle(conn)
    patch_id = patch_identifier(patch)
    run_dir = require_inside(output_root, output_root / "patches" / patch_id, "patch output")
    if run_dir.exists():
        raise PatchSpecError(f"patch output already exists: {run_dir}")

    source_hash_before = _sha256(source)
    run_dir.mkdir(parents=True)
    source_copy = run_dir / f"source-copy{source.suffix.lower()}"
    checkpoint = run_dir / "checkpoint.apwz"
    work = run_dir / "work.apwz"
    report_path = run_dir / "patch_result.json"
    report: dict[str, Any] = {
        "status": "FAILED",
        "patch_status": "FAILED",
        "deliverable": False,
        "patch_id": patch_id,
        "patch_sha256": _patch_digest(patch),
        "patch_spec": _plain(patch),
        "source_case": str(source),
        "source_sha256_before": source_hash_before,
        "source_sha256_after": None,
        "work_copy": str(work),
        "checkpoint": str(checkpoint),
        "checkpoint_sha256": None,
        "report_path": str(report_path),
        "before": None,
        "after": None,
        "topology_diff": _empty_diff(),
        "input_completeness": {"before": None, "after": None},
        "changes": [],
        "parameter_changes": [],
        "metrics": [],
        "operations": [],
        "run_verification": "NOT_RUN",
        "run_workspace": None,
        "run_summary_path": None,
        "run_summary": None,
        "run_error": None,
        "post_run_rollback": None,
    }

    before: dict[str, Any] | None = None
    before_metrics: list[dict[str, Any]] = []
    active_index: int | None = None
    try:
        shutil.copy2(source, source_copy)
        app = _open(conn, app, source_copy)
        _save_as(app, checkpoint)
        report["checkpoint_sha256"] = _sha256(checkpoint)
        shutil.copy2(checkpoint, work)
        app = _open(conn, app, work)

        before = _snapshot(app)
        report["before"] = before
        before_incomplete = next_incomplete(app)
        report["input_completeness"]["before"] = before_incomplete
        metrics = _metric_specs(patch)
        before_metrics = _read_metric_values(app, metrics)

        for index, operation in enumerate(patch["operations"]):
            log = {"index": index, "op": operation["op"], "status": "PENDING"}
            report["operations"].append(log)
            active_index = index
            try:
                change = _execute_operation(app, operation, patch_id)
            except Exception as exc:
                log["status"] = "FAILED"
                log["error"] = f"{type(exc).__name__}: {exc}"
                raise
            active_index = None
            log["status"] = "APPLIED"
            if change is not None:
                report["changes"].append(change)
                if change["op"] in _PARAMETER_OPERATIONS:
                    report["parameter_changes"].append(change)

        after_incomplete = next_incomplete(app)
        report["input_completeness"]["after"] = after_incomplete
        topology_operations = {"add_block", "remove_block", "add_stream", "remove_stream", "connect", "disconnect"}
        topology_changed = any(op["op"] in topology_operations for op in patch["operations"])
        if topology_changed and after_incomplete != 0:
            raise RuntimeError(
                f"input incomplete after topology patch: NextIncomplete={after_incomplete}"
            )
        if before_incomplete == 0 and after_incomplete != 0:
            raise RuntimeError(
                f"patch made input incomplete: NextIncomplete={after_incomplete}"
            )

        after = _snapshot(app)
        after_metrics = _read_metric_values(app, metrics)
        report["after"] = after
        report["topology_diff"] = topology_diff(before, after)
        report["metrics"] = _metric_changes(metrics, before_metrics, after_metrics, patch_id)
        _save_as(app, work)
        report["source_sha256_after"] = _sha256(source)
        if report["source_sha256_after"] != source_hash_before:
            raise RuntimeError("source case SHA-256 changed during patch")
        report["patch_status"] = "APPLIED"
        report["status"] = "BUILT"

    except Exception as exc:
        report["status"] = "FAILED"
        error: dict[str, Any] = {"type": type(exc).__name__, "message": str(exc)}
        if active_index is not None:
            error["operation_index"] = active_index
        report["error"] = error
        try:
            report["source_sha256_after"] = _sha256(source)
        except Exception as hash_exc:
            report["source_hash_error"] = str(hash_exc)
        if before is not None:
            try:
                failed = _snapshot(app)
                report["after"] = failed
                report["topology_diff"] = topology_diff(before, failed)
            except Exception as snapshot_exc:
                report["failed_snapshot_error"] = str(snapshot_exc)
        report["recovery"] = _restore(
            conn, app, checkpoint, work, before, report["changes"], report["checkpoint_sha256"]
        )
        try:
            _write_report(report_path, report)
        except Exception as report_exc:
            report["report_write_error"] = str(report_exc)
        raise PatchApplyError(str(exc), report) from exc

    _write_report(report_path, report)
    if _run_requested(patch):
        runner = run_case_func if run_case_func is not None else _run_case
        _run_after_patch(
            report,
            patch,
            run_dir,
            work,
            source,
            source_hash_before,
            runner,
        )
        if rollback_requested and report["deliverable"] is False:
            recovery = _restore(
                conn, app, checkpoint, work, before, report["changes"], report["checkpoint_sha256"]
            )
            try:
                source_hash_after = _sha256(source)
            except Exception as exc:
                source_hash_after = None
                recovery["errors"].append(f"source hash read failed after rollback: {exc}")
            recovery["source_sha256_after"] = source_hash_after
            recovery["source_hash_unchanged"] = source_hash_after == source_hash_before
            recovery["trigger"] = "RUN_NOT_DELIVERABLE"
            report["post_run_rollback"] = recovery
        _write_report(report_path, report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate = subparsers.add_parser("validate", help="validate patch JSON without COM")
    validate.add_argument("patch", type=Path)
    apply = subparsers.add_parser("apply", help="apply patch through the canonical COM session")
    apply.add_argument("--case", required=True, type=Path)
    apply.add_argument("--patch", required=True, type=Path)
    apply.add_argument("--workspace", required=True, type=Path)
    apply.add_argument("--hard-timeout", type=float, help="deadline for the independent post-patch run worker")
    apply.add_argument("--stop-grace", type=float, default=0.5)
    apply.add_argument("--run-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        patch = load_patch(args.patch)
        if args.command == "validate":
            print(
                f"VALID patch_id={patch_identifier(patch)} "
                f"operations={len(patch['operations'])}"
            )
            return 0

        runner = None
        if _run_requested(patch):
            def runner(*run_args, **run_kwargs):
                run_kwargs.update({
                    "hard_timeout": args.hard_timeout,
                    "stop_grace": args.stop_grace,
                    "run_id": args.run_id,
                })
                return run_case_via_formal_cli(*run_args, **run_kwargs)

        with AspenConnection() as connection:
            result = apply_patch(
                connection,
                args.case,
                patch,
                args.workspace,
                run_case_func=runner,
            )
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        run_summary = result.get("run_summary") or {}
        formal_returncode = run_summary.get(
            "formal_cli_returncode", run_summary.get("worker_returncode")
        )
        if isinstance(formal_returncode, int) and not isinstance(formal_returncode, bool) and formal_returncode != 0:
            return formal_returncode
        return 0 if result["status"] == "PASS" and result["deliverable"] else 1
    except PatchSpecError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 2
    except PatchApplyError as exc:
        print(json.dumps(exc.report, ensure_ascii=False, indent=2, sort_keys=True))
        return 1
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
