"""Compile a strict process specification to Aspen INP or golden BKP and optionally run it."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from flowsheet_spec import SpecError, build_plan, component_declaration, result_declarations, stream_roles  # noqa: E402
from block_registry import (  # noqa: E402
    canonical_port,
    validate_parameters as validate_registry_parameters,
    validate_ports,
)
from inp_lint import lint_inp_text  # noqa: E402
import rplug_com  # noqa: E402
from run_case_and_verify import run_case  # noqa: E402
from spec_types import ProcessSpecDict  # noqa: E402


Runner = Callable[..., dict[str, Any]]
_RUNTIME_OPS = {"reinitialize_and_run", "read_results", "save_and_verify"}


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value.strip()):
        raise SpecError(f"{label} must be an Aspen identifier without whitespace")
    return value.strip().upper()


def _format_number(value: int | float) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpecError("INP numeric value must be a real number")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SpecError("INP numeric value must be finite")
        if value == 0:
            return "0"
        return format(value, ".15g")
    return str(value)


def _unit_key(value: str) -> str:
    return value.strip().upper().replace(" ", "")


def _measurement(value: Any) -> tuple[int | float, str | None]:
    if isinstance(value, dict):
        return value["value"], _unit_key(value["unit"])
    return value, None


def _convert(value: Any, kind: str, label: str) -> int | float:
    number, unit = _measurement(value)
    if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
        raise SpecError(f"{label} must be finite and numeric")
    if unit is None:
        return number
    if kind == "temperature":
        if unit in {"K", "KELVIN"}:
            return number
        if unit in {"C", "°C", "CELSIUS", "DEGC"}:
            return number + 273.15
        if unit in {"F", "°F", "FAHRENHEIT", "DEGF"}:
            return (number - 32) * 5 / 9 + 273.15
        if unit in {"R", "RANKINE"}:
            return number * 5 / 9
    elif kind == "pressure":
        if unit == "BARG":
            return number + 1.01325
        factors = {
            "BAR": 1.0,
            "KPA": 0.01,
            "PA": 0.00001,
            "MPA": 10.0,
            "ATM": 1.01325,
            "PSI": 0.0689475729,
            "PSIA": 0.0689475729,
            "TORR": 0.001333223684,
            "MMHG": 0.001333223684,
        }
        if unit in factors:
            return number * factors[unit]
    elif kind == "flow":
        factors = {
            "KMOL/HR": 1.0,
            "KMOL/H": 1.0,
            "KMOL/S": 3600.0,
            "MOL/HR": 0.001,
            "MOL/H": 0.001,
            "MOL/S": 3.6,
        }
        if unit in factors:
            return number * factors[unit]
    elif kind == "mass_flow":
        factors = {
            "KG/HR": 1.0,
            "KG/H": 1.0,
            "KG/S": 3600.0,
            "G/S": 3.6,
            "T/HR": 1000.0,
            "LB/HR": 0.45359237,
        }
        if unit in factors:
            return number * factors[unit]
    elif kind == "stdvol_flow":
        factors = {
            "CUM/HR": 1.0, "CUM/H": 1.0, "M3/HR": 1.0, "M3/H": 1.0,
            "CUM/S": 3600.0, "M3/S": 3600.0,
            "L/MIN": 0.06, "L/HR": 0.001, "L/S": 3.6,
            "BBL/DAY": 0.158987294928 / 24.0, "BBL/HR": 0.158987294928,
            "GAL/HR": 0.003785411784,
        }
        if unit in factors:
            return number * factors[unit]
    elif kind in {"duty", "power"}:
        factors = {
            "W": 1.0,
            "WATT": 1.0,
            "J/S": 1.0,
            "KW": 1000.0,
            "KILOWATT": 1000.0,
            "KJ/S": 1000.0,
            "MW": 1000000.0,
            "MEGAWATT": 1000000.0,
            "HP": 745.6998715822702,
            "HORSEPOWER": 745.6998715822702,
        }
        if unit in factors:
            return number * factors[unit]
    elif kind == "delta_temperature":
        if unit in {"K", "KELVIN", "C", "°C", "CELSIUS", "DEGC"}:
            return number
        if unit in {"F", "°F", "FAHRENHEIT", "DEGF"}:
            return number * 5 / 9
    elif kind == "area":
        factors = {"M2": 1.0, "CM2": 0.0001, "MM2": 0.000001, "FT2": 0.09290304}
        if unit in factors:
            return number * factors[unit]
    elif kind == "length":
        factors = {"M": 1.0, "METER": 1.0, "CM": 0.01, "MM": 0.001, "FT": 0.3048}
        if unit in factors:
            return number * factors[unit]
    elif kind == "mass":
        factors = {"KG": 1.0, "G": 0.001, "T": 1000.0, "LB": 0.45359237}
        if unit in factors:
            return number * factors[unit]
    elif kind == "volume":
        factors = {"M3": 1.0, "CUM": 1.0, "L": 0.001}
        if unit in factors:
            return number * factors[unit]
    elif kind == "density":
        factors = {"KG/M3": 1.0, "G/CM3": 1000.0}
        if unit in factors:
            return number * factors[unit]
    elif kind == "activation_energy":
        factors = {
            "J/KMOL": 1.0,
            "KJ/KMOL": 1000.0,
            "MJ/KMOL": 1000000.0,
            "J/MOL": 1000.0,
            "KJ/MOL": 1000000.0,
            "MJ/MOL": 1000000000.0,
            "CAL/MOL": 4184.0,
            "KCAL/MOL": 4184000.0,
        }
        if unit in factors:
            return number * factors[unit]
    elif kind == "fraction":
        if unit in {"1", "-", "DIMENSIONLESS", "FRACTION"}:
            return number
        if unit == "%":
            return number / 100
    raise SpecError(f"{label} has unsupported {kind} unit: {unit}")


def _document(spec: ProcessSpecDict) -> dict[str, Any]:
    return {
        "spec": spec,
        "property_method": None,
        "henry_components": None,
        "chemistry": None,
        "property_options": {},
        "components": [],
        "pseudocomponents": [],
        "assays": [],
        "assay_blends": [],
        "streams": {},
        "stream_order": [],
        "blocks": {},
        "block_order": [],
        "connections": [],
        "design_specs": [],
        "reactions": [],
        "recycle": None,
        "recycles": [],
        "calculators": [],
        "inp": None,
    }


def _set_property_method(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["property_method"] = _identifier(operation["value"], "property_method")


def _set_components(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["components"] = [
        component_declaration(value)
        for value in operation["value"]
    ]


def _set_property_extensions(context: dict[str, Any], operation: dict[str, Any]) -> None:
    for key in ("henry_components", "chemistry", "property_options"):
        if key in operation:
            context["document"][key] = operation[key]


def _set_petroleum_extensions(context: dict[str, Any], operation: dict[str, Any]) -> None:
    for key in ("pseudocomponents", "assays", "assay_blends"):
        if key in operation:
            context["document"][key] = operation[key]


def _create_stream(context: dict[str, Any], operation: dict[str, Any]) -> None:
    stream_id = _identifier(operation["id"], "stream id")
    document = context["document"]
    document["streams"][stream_id] = {"id": stream_id}
    document["stream_order"].append(stream_id)


def _build_block(context: dict[str, Any], operation: dict[str, Any]) -> None:
    block_id = _identifier(operation["id"], "block id")
    block_type = operation["type"].upper()
    if block_type not in BLOCK_WRITERS:
        raise SpecError(f"no INP writer for block type: {block_type}")
    document = context["document"]
    document["blocks"][block_id] = {
        "id": block_id,
        "type": block_type,
        "parameters": {},
        "property_method": operation.get("property_method"),
    }
    document["block_order"].append(block_id)


def _connect(context: dict[str, Any], operation: dict[str, Any]) -> None:
    document = context["document"]
    source = operation["from"]
    target = operation["to"]
    source_id = source.partition(":")[0].strip().upper()
    target_id = target.partition(":")[0].strip().upper()
    if source_id in document["streams"]:
        stream_id = source_id
        block_id = target_id
        block_endpoint = target
        direction = "input"
    else:
        stream_id = target_id
        block_id = source_id
        block_endpoint = source
        direction = "output"
    port = block_endpoint.partition(":")[2]
    canonical = canonical_port(document["blocks"][block_id]["type"], port)
    if canonical is None or canonical[0] != direction:
        raise SpecError(f"invalid explicit connection: {source} -> {target}")
    document["connections"].append({
        "stream": stream_id,
        "block": block_id,
        "direction": direction,
        "port": canonical[1],
    })


def _set_stream(context: dict[str, Any], operation: dict[str, Any]) -> None:
    stream_id = operation["id"].strip().upper()
    stream = context["document"]["streams"][stream_id]
    for field in ("temperature", "pressure", "flow"):
        stream[field] = operation[field]
    stream["composition"] = {
        component.strip().upper(): value
        for component, value in operation["composition"].items()
    }
    stream["composition_basis"] = operation.get("composition_basis", "MOLE-FRAC").strip().upper()


def _set_block_parameters(context: dict[str, Any], operation: dict[str, Any]) -> None:
    block_id = operation["id"].strip().upper()
    parameters = {
        key.strip().upper(): value
        for key, value in operation["parameters"].items()
    }
    context["document"]["blocks"][block_id]["parameters"] = parameters


def _configure_recycle(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["recycle"] = operation["recycle"]


def _configure_recycles(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["recycles"] = operation["recycles"]


def _define_calculator(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["calculators"].append(operation["calculator"])


def _define_design_spec(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["design_specs"].append(operation["design_spec"])


def _define_reaction(context: dict[str, Any], operation: dict[str, Any]) -> None:
    context["document"]["reactions"].append(operation["reaction"])


def _block_connections(document: dict[str, Any], block_id: str, direction: str) -> list[dict[str, Any]]:
    connections = [
        connection
        for connection in document["connections"]
        if connection["block"] == block_id and connection["direction"] == direction
    ]
    return sorted(connections, key=lambda item: _port_sort_key(item["port"]))


def _port_sort_key(port: str) -> tuple[int, int, str]:
    special = {
        "VAP": 0, "LIQ": 1, "DIST": 0, "BOT": 1,
        "HOT-IN": 0, "COLD-IN": 1, "HOT-OUT": 0, "COLD-OUT": 1,
    }
    if port in special:
        return 0, special[port], port
    feed = re.fullmatch(r"FEED([1-9][0-9]*)", port)
    if feed:
        return 0, int(feed.group(1)), port
    if port == "STEAM":
        return 1, 0, port
    strip_steam = re.fullmatch(r"STRIP-STEAM([1-9][0-9]*)", port)
    if strip_steam:
        return 1, int(strip_steam.group(1)), port
    match = re.search(r"([0-9]+)$", port)
    return (1, int(match.group(1)) if match else 0, port)


def _require_ports(document: dict[str, Any], block: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    block_id = block["id"]
    block_type = block["type"]
    inputs = _block_connections(document, block_id, "input")
    outputs = _block_connections(document, block_id, "output")
    try:
        validate_ports(block_type, [item["port"] for item in inputs], [item["port"] for item in outputs])
    except ValueError as exc:
        raise SpecError(f"{block_type} block {block_id} {exc}") from exc
    return inputs, outputs


def _validate_parameters(
    document: dict[str, Any], block: dict[str, Any],
    inputs: list[dict[str, Any]], outputs: list[dict[str, Any]],
) -> None:
    block_id = block["id"]
    block_type = block["type"]
    parameters = block["parameters"]
    try:
        validate_registry_parameters(
            block_type, parameters,
            components={name.casefold() for name in document["spec"].get("components", []) if isinstance(name, str)}
            | {
                str(name.get("id", "")).casefold()
                for name in document["spec"].get("components", []) if isinstance(name, dict)
            },
            stream_ids={stream_id.casefold() for stream_id in document["streams"]},
            output_streams=[item["stream"] for item in outputs],
            input_streams=[item["stream"] for item in inputs],
        )
    except ValueError as exc:
        raise SpecError(f"block {block_id} {exc}") from exc
    if block_type in {"HEATER", "FLASH2", "RSTOIC"}:
        operating = [key for key in ("TEMP", "DUTY", "VFRAC") if key in parameters]
        if "PRES" not in parameters or len(operating) != 1:
            raise SpecError(f"{block_type} block {block_id} requires PRES and one of TEMP, DUTY, VFRAC")
    if block_type == "RSTOIC":
        stoic = parameters.get("STOIC")
        conv = parameters.get("CONV")
        if not stoic or not conv or len(stoic) != len(conv):
            raise SpecError(f"RSTOIC block {block_id} requires explicit STOIC and CONV reactions")
        for index, (reaction, conversion) in enumerate(zip(stoic, conv), start=1):
            coefficients = list(reaction.values())
            if not any(value < 0 for value in coefficients) or not any(value > 0 for value in coefficients):
                raise SpecError(f"RSTOIC block {block_id} reaction {index} needs reactants and products")
            component = conversion["component"].strip().upper()
            reaction_components = {name.strip().upper(): value for name, value in reaction.items()}
            if reaction_components.get(component, 0) >= 0:
                raise SpecError(f"RSTOIC block {block_id} CONV component must be a reactant")
    if block_type == "FSPLIT":
        specified = {
            stream.strip().upper()
            for name in ("MOLE-FRAC", "MOLE-FLOW")
            for stream in parameters.get(name, {})
        }
        output_streams = {item["stream"] for item in outputs}
        if len(specified) != len(outputs) - 1 or not specified <= output_streams:
            raise SpecError(f"FSPLIT block {block_id} requires exactly N-1 output split specifications")
        fractions = parameters.get("MOLE-FRAC", {})
        if fractions and math.fsum(fractions.values()) > 1 + 1e-12:
            raise SpecError(f"FSPLIT block {block_id} MOLE-FRAC values must not exceed 1")
    if block_type == "RADFRAC":
        expected_feeds = {record["stream"].strip().upper() for record in parameters["FEEDS"]}
        expected_products = {record["stream"].strip().upper() for record in parameters["PRODUCTS"]}
        actual_feeds = {item["stream"] for item in _block_connections(document, block_id, "input")}
        actual_products = {item["stream"] for item in outputs}
        if expected_feeds != actual_feeds or expected_products != actual_products:
            raise SpecError(f"RADFRAC block {block_id} FEEDS/PRODUCTS do not match explicit topology")


def _validate_design_spec_vary(document: dict[str, Any], design: dict[str, Any]) -> None:
    vary = design["vary"]
    variable = vary["variable"].strip().upper()
    if vary["kind"] == "STREAM-VAR":
        stream = document["streams"][vary["stream"].strip().upper()]
        fields = {"TEMP": "temperature", "PRES": "pressure", "MOLE-FLOW": "flow"}
        if variable not in fields or fields[variable] not in stream:
            raise SpecError(f"design spec {design['id']} VARY requires an explicit stream initial value")
        return
    block = document["blocks"][vary["block"].strip().upper()]
    sentence = vary["sentence"].strip().upper()
    if sentence == "PARAM":
        present = variable in block["parameters"]
    elif sentence == "COL-SPECS":
        present = variable in block["parameters"].get("COL-SPECS", {})
    elif sentence == "FRAC" and variable == "FRAC":
        outlet = vary.get("id1", "").strip().upper()
        present = outlet in {
            stream_id.strip().upper()
            for stream_id in block["parameters"].get("MOLE-FRAC", {})
        }
    else:
        present = False
    if not present:
        raise SpecError(f"design spec {design['id']} VARY requires an explicit {sentence} parameter initial value")


def _validate_before_run(context: dict[str, Any], operation: dict[str, Any]) -> None:
    document = context["document"]
    spec = document["spec"]
    roles = stream_roles(spec)
    if "FEED" not in roles.values() or "PRODUCT" not in roles.values():
        raise SpecError("INP build requires at least one external feed and one product stream")
    if len(document["connections"]) != len(spec.get("connections", [])):
        raise SpecError("not all explicit connections were executed")
    for stream_id in document["stream_order"]:
        if roles[stream_id] in {"FEED", "TEAR"}:
            stream = document["streams"][stream_id]
            missing = {"temperature", "pressure", "flow", "composition"} - set(stream)
            if missing:
                raise SpecError(f"input stream {stream_id} is missing inputs: {sorted(missing)}")
    for block_id in document["block_order"]:
        block = document["blocks"][block_id]
        inputs, outputs = _require_ports(document, block)
        _validate_parameters(document, block, inputs, outputs)
    for design in document["design_specs"]:
        _validate_design_spec_vary(document, design)
    if context.get("rplug_golden"):
        try:
            document["inp"] = rplug_com.render_bkp(
                document,
                convert=_convert,
                format_number=_format_number,
            )
        except rplug_com.RplugSpecError as exc:
            raise SpecError(str(exc)) from exc
    else:
        document["inp"] = _render_inp(document)
    if context.get("workspace") is not None:
        input_path = context["input_path"]
        input_path.parent.mkdir(parents=True, exist_ok=True)
        input_path.write_text(document["inp"], encoding="utf-8", newline="\n")
        advisory_path, advisory_warning_count = _write_engineering_advisory(spec, context["workspace"])
        context["advisory_path"] = advisory_path
        context["advisory_warning_count"] = advisory_warning_count


def _reinitialize_and_run(context: dict[str, Any], operation: dict[str, Any]) -> None:
    if not context.get("allow_run"):
        raise SpecError("allow_run=True is required before Aspen execution")
    runner = context["runner"]
    comparators = {
        "=": "==", "==": "==", "EQ": "==", "!=": "!=", "NE": "!=",
        "<": "<", "LT": "<", "<=": "<=", "LE": "<=",
        ">": ">", "GT": ">", ">=": ">=", "GE": ">=",
    }
    spec = context["document"]["spec"]
    targets = []
    for declaration in result_declarations(spec):
        target = dict(declaration)
        target["comparator"] = comparators[declaration["comparator"].strip().upper()]
        targets.append(target)
    kwargs: dict[str, Any] = {
        "allow_run": True,
        "timeout": context["timeout"],
        "targets": targets,
    }
    if spec.get("recycle"):
        kwargs["reconcile"] = spec["recycle"].get("reconcile", False)
    elif spec.get("recycles"):
        kwargs["reconcile"] = any(item.get("reconcile", False) for item in spec["recycles"])
    if context.get("app_factory") is not None:
        kwargs["app_factory"] = context["app_factory"]
    summary = runner(context["workspace"], context["input_path"], **kwargs)
    if not isinstance(summary, dict):
        raise SpecError("run_case must return a summary object")
    context["summary"] = dict(summary)
    context["summary"]["diagnostics"] = list(summary.get("diagnostics", []))


def _path_key(path: str) -> str:
    return re.sub(r"\\+", r"\\", path.strip().replace("/", "\\")).casefold()


def _readback_index(values: Any) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            path = value.get("path")
            if isinstance(path, str) and "value" in value:
                index[_path_key(path)] = value
            for key, item in value.items():
                if isinstance(key, str) and key.startswith(("\\", "/")) and isinstance(item, dict) and "value" in item:
                    index[_path_key(key)] = item
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(values)
    return index


def _compare(actual: float, comparator: str, target: float, tolerance: float) -> bool:
    comparator = comparator.strip().upper()
    if comparator in {"=", "==", "EQ"}:
        return abs(actual - target) <= tolerance
    if comparator in {"!=", "NE"}:
        return abs(actual - target) > tolerance
    if comparator in {"<", "LT"}:
        return actual < target
    if comparator in {"<=", "LE"}:
        return actual <= target
    if comparator in {">", "GT"}:
        return actual > target
    if comparator in {">=", "GE"}:
        return actual >= target
    raise SpecError(f"unsupported result comparator: {comparator}")


def _check_results(requested: list[dict[str, Any]], values: Any) -> list[dict[str, Any]]:
    index = _readback_index(values)
    checks: list[dict[str, Any]] = []
    for declaration in requested:
        path = declaration["path"]
        check: dict[str, Any] = {
            "path": path,
            "required": declaration["required"],
            "status": "FAIL",
            "actual": None,
        }
        record = index.get(_path_key(path))
        if record is None:
            check["message"] = "result path not found in same-run readback"
        else:
            actual = record.get("value")
            actual_unit = record.get("unit")
            check["actual"] = actual if isinstance(actual, (int, float)) and not isinstance(actual, bool) and math.isfinite(actual) else None
            check["unit"] = actual_unit
            if not isinstance(actual_unit, str) or actual_unit.strip().casefold() != declaration["unit"].strip().casefold():
                check["message"] = f"unit mismatch: expected {declaration['unit']}, got {actual_unit!r}"
            elif isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(actual):
                check["message"] = "result readback must be numeric and finite"
            elif _compare(actual, declaration["comparator"], declaration["value"], declaration["tolerance"]):
                check["status"] = "PASS"
                check["message"] = "result satisfies declaration"
            else:
                check["message"] = "result is outside the declared comparator/tolerance"
        checks.append(check)
    return checks


def _read_results(context: dict[str, Any], operation: dict[str, Any]) -> None:
    summary = context["summary"]
    requested = operation["requested"]
    runner_targets = summary.get("targets")
    targets_match = (
        isinstance(runner_targets, list)
        and len(runner_targets) == len(requested)
        and all(
            isinstance(check, dict)
            and isinstance(check.get("path"), str)
            and _path_key(check["path"]) == _path_key(declaration["path"])
            for check, declaration in zip(runner_targets, requested)
        )
    )
    if targets_match:
        checks = runner_targets
    else:
        readback = summary.get("readback", {})
        values = readback.get("values", {}) if isinstance(readback, dict) else {}
        checks = _check_results(requested, values)
    summary["result_checks"] = checks
    required_failed = any(check["required"] and check["status"] == "FAIL" for check in checks)
    if required_failed and summary.get("status") == "PASS":
        summary["status"] = "NOT_DELIVERABLE"
        summary["diagnostics"].append("required result acceptance failed")


def _save_and_verify(context: dict[str, Any], operation: dict[str, Any]) -> None:
    summary = context["summary"]
    summary["delivery_verified"] = summary.get("status") == "PASS"


OPERATION_EXECUTORS = {
    "set_property_method": _set_property_method,
    "set_components": _set_components,
    "set_petroleum_extensions": _set_petroleum_extensions,
    "set_property_extensions": _set_property_extensions,
    "create_stream": _create_stream,
    "build_block": _build_block,
    "connect": _connect,
    "set_stream": _set_stream,
    "set_block_parameters": _set_block_parameters,
    "configure_recycle": _configure_recycle,
    "configure_recycles": _configure_recycles,
    "define_calculator": _define_calculator,
    "define_design_spec": _define_design_spec,
    "define_reaction": _define_reaction,
    "validate_before_run": _validate_before_run,
    "reinitialize_and_run": _reinitialize_and_run,
    "read_results": _read_results,
    "save_and_verify": _save_and_verify,
}


def _render_properties(document: dict[str, Any]) -> list[str]:
    options = document.get("property_options") or {}
    values = [document["property_method"]]
    henry = document.get("henry_components")
    if henry:
        set_id = henry.get("id", "HC-1") if isinstance(henry, dict) else "HC-1"
        values.append(f"HENRY-COMPS={str(set_id).upper()}")
    chemistry = document.get("chemistry")
    if chemistry:
        chemistry_id = chemistry.get("id") if isinstance(chemistry, dict) else chemistry
        values.append(f"CHEMISTRY={str(chemistry_id).upper()}")
        if isinstance(chemistry, dict) and chemistry.get("true_comps"):
            values.append("TRUE-COMPS=YES")
    if options.get("free_water"):
        values.append(f"FREE-WATER={options['free_water']}")
    if "solu_water" in options:
        values.append(f"SOLU-WATER={options['solu_water']}")
    if options.get("true_comps"):
        values.append("TRUE-COMPS=YES")
    lines = [f"PROPERTIES {' '.join(values)}"]
    if options.get("secondary_method"):
        lines = [f"PROPERTIES {' '.join(values)} / &", f"    {options['secondary_method'].strip().upper()}"]
    return lines


def _render_henry_components(document: dict[str, Any]) -> list[str]:
    henry = document.get("henry_components")
    if not henry:
        return []
    set_id, components = (henry.get("id", "HC-1"), henry["components"]) if isinstance(henry, dict) else ("HC-1", henry)
    return ["", f"HENRY-COMPS {str(set_id).upper()} {' '.join(components)}"]


def _render_chemistry(document: dict[str, Any]) -> list[str]:
    chemistry = document.get("chemistry")
    if not isinstance(chemistry, dict) or not chemistry.get("reactions"):
        return []
    lines = ["", f"CHEMISTRY {chemistry['id'].upper()}"]
    for index, reaction in enumerate(chemistry["reactions"], start=1):
        terms = " / ".join(
            f"{component.strip().upper()} {_format_number(coefficient)}"
            for component, coefficient in reaction["stoichiometry"].items()
        )
        lines.append(f"    STOIC {index} {reaction['type'].upper()} {terms}")
    return lines


def _render_param_block(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    values = []
    kinds = {"TEMP": "temperature", "DUTY": "duty", "VFRAC": "fraction", "PRES": "pressure"}
    for key in ("TEMP", "DUTY", "VFRAC", "PRES"):
        if key in parameters:
            converted = _convert(parameters[key], kinds[key], f"block {block['id']} {key}")
            values.append(f"{key}={_format_number(converted)}")
    return [f"BLOCK {block['id']} {block['type']}", f"    PARAM {' '.join(values)}"]


def _render_rstoic(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    lines = _render_param_block(document, block)
    parameters = block["parameters"]
    for index, reaction in enumerate(parameters["STOIC"], start=1):
        terms = [
            f"{component.strip().upper()} {_format_number(coefficient)}"
            for component, coefficient in reaction.items()
        ]
        lines.append(f"    STOIC {index} MIXED {' / '.join(terms)}")
    for index, conversion in enumerate(parameters["CONV"], start=1):
        component = conversion["component"].strip().upper()
        fraction = _format_number(conversion["fraction"])
        lines.append(f"    CONV {index} MIXED {component} {fraction}")
    return lines


def _render_mixer(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    return [f"BLOCK {block['id']} MIXER"]


def _render_fsplit(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    lines = [f"BLOCK {block['id']} FSPLIT"]
    for name in ("MOLE-FRAC", "MOLE-FLOW"):
        sentence = "FRAC" if name == "MOLE-FRAC" else name
        for stream_id, value in block["parameters"].get(name, {}).items():
            lines.append(f"    {sentence} {stream_id.strip().upper()} {_format_number(value)}")
    return lines


def _render_heatx(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    spec_kind = {
        "T-HOT": "temperature",
        "T-COLD": "temperature",
        "DUTY": "duty",
        "VFRAC-HOT": "fraction",
        "VFRAC-COLD": "fraction",
    }[parameters["SPEC"]]
    def formatted(key: str, kind: str) -> str:
        value = _convert(parameters[key], kind, f"block {block['id']} {key}")
        return _format_number(value)

    values = [f"CALC-TYPE={parameters['CALC-TYPE']}"]
    if parameters["SPEC"] == "DUTY":
        values.append(f"DUTY={formatted('VALUE', 'duty')}")
    elif parameters["SPEC"] in {"T-HOT", "T-COLD", "VFRAC-HOT", "VFRAC-COLD"}:
        values.append(f"{parameters['SPEC']}={formatted('VALUE', spec_kind)}")
    else:
        values.extend([
            f"SPEC={parameters['SPEC']}",
            f"VALUE={formatted('VALUE', spec_kind)}",
        ])
    values.extend([
        f"PRES-HOT={formatted('PRES-HOT', 'pressure')}",
        f"PRES-COLD={formatted('PRES-COLD', 'pressure')}",
    ])
    if "MIN-TAPP" in parameters:
        values.append(f"MIN-TAPP={formatted('MIN-TAPP', 'delta_temperature')}")
    if "AREA" in parameters:
        values.append(f"AREA={formatted('AREA', 'area')}")
    for key in ("U-OPTION", "F-OPTION", "CALC-METHOD"):
        if key in parameters:
            values.append(f"{key}={parameters[key]}")
    lines = [f"BLOCK {block['id']} HEATX", f"    PARAM {' '.join(values)}"]
    inputs = {item["port"]: item["stream"] for item in _block_connections(document, block["id"], "input")}
    outputs = {item["port"]: item["stream"] for item in _block_connections(document, block["id"], "output")}
    lines.extend([
        f"    FEEDS HOT={inputs['HOT-IN']} COLD={inputs['COLD-IN']}",
        f"    OUTLETS-HOT {outputs['HOT-OUT']}",
        f"    OUTLETS-COLD {outputs['COLD-OUT']}",
    ])
    return lines


def _render_shortcut_column(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    block_type = block["type"]
    if block_type == "DSTWU":
        ptop = _convert(parameters['PTOP'], 'pressure', f"block {block['id']} PTOP")
        pbot = _convert(parameters['PBOT'], 'pressure', f"block {block['id']} PBOT")
        values = [
            f"LIGHTKEY={parameters['LIGHTKEY'].strip().upper()}",
            f"RECOVL={_format_number(parameters['RECOVL'])}",
            f"HEAVYKEY={parameters['HEAVYKEY'].strip().upper()}",
            f"RECOVH={_format_number(parameters['RECOVH'])}",
            f"PTOP={_format_number(ptop)}",
            f"PBOT={_format_number(pbot)}",
        ]
        if "NSTAGE" in parameters:
            values.append(f"NSTAGE={parameters['NSTAGE']}")
        else:
            values.append(f"RR={_format_number(parameters['RR'])}")
            values.append("OPT-NTRR=RR")
    else:
        ratio = parameters.get("D:F", parameters.get("D_OVER_F"))
        ptop = _convert(parameters['PTOP'], 'pressure', f"block {block['id']} PTOP")
        pbot = _convert(parameters['PBOT'], 'pressure', f"block {block['id']} PBOT")
        values = [
            f"NSTAGE={parameters['NSTAGE']}",
            f"FEED-LOC={parameters['FEED-LOC']}",
            f"RR={_format_number(parameters['RR'])}",
            f"PTOP={_format_number(ptop)}",
            f"PBOT={_format_number(pbot)}",
            f"D:F={_format_number(ratio)}",
        ]
    return [f"BLOCK {block['id']} {block_type}", f"    PARAM {' '.join(values)}"]


def _render_radfrac(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    param_values = [
        f"NSTAGE={parameters['NSTAGE']}",
        f"ALGORITHM={parameters['ALGORITHM']}",
        f"MAXOL={parameters['MAXOL']}",
    ]
    if "DAMPING" in parameters:
        param_values.append(f"DAMPING={parameters['DAMPING']}")
    lines = [
        f"BLOCK {block['id']} RADFRAC",
        f"    PARAM {' '.join(param_values)}",
        f"    COL-CONFIG CONDENSER={parameters['CONDENSER']} REBOILER={parameters['REBOILER']}",
    ]
    feed_terms = []
    for record in parameters["FEEDS"]:
        term = f"{record['stream'].strip().upper()} {record['stage']}"
        if record.get("on_stage"):
            term += " ON-STAGE"
        feed_terms.append(term)
    lines.append(f"    FEEDS {' / '.join(feed_terms)}")
    product_terms = [
        f"{record['stream'].strip().upper()} {record['stage']} {record['phase']}"
        for record in parameters["PRODUCTS"]
    ]
    lines.append(f"    PRODUCTS {' / '.join(product_terms)}")
    for record in parameters["PRESSURE"]:
        value = _convert({"value": record["value"], "unit": record["unit"]}, "pressure", f"block {block['id']} P-SPEC")
        lines.append(f"    P-SPEC {record['stage']} {_format_number(value)}")
    col_values = []
    kinds = {
        "MOLE-B": "flow", "MOLE-D": "flow", "MASS-D": "mass_flow", "MASS-B": "mass_flow",
        "MOLE-RR": "fraction", "MASS-RR": "fraction", "MOLE-BR": "fraction", "MASS-BR": "fraction",
        "D:F": "fraction", "B:F": "fraction", "Q1": "duty", "QN": "duty",
        "DP-STAGE": "pressure", "DP-COL": "pressure",
    }
    for key in ("MOLE-B", "MOLE-D", "MASS-D", "MASS-B", "MOLE-RR", "MASS-RR", "MOLE-BR", "MASS-BR", "D:F", "B:F", "Q1", "QN", "DP-STAGE", "DP-COL"):
        if key not in parameters.get("COL-SPECS", {}):
            continue
        value = _convert(parameters["COL-SPECS"][key], kinds[key], f"block {block['id']} {key}")
        suffix = " <bar>" if key in {"DP-STAGE", "DP-COL"} else ""
        col_values.append(f"{key}={_format_number(value)}{suffix}")
    if col_values:
        lines.append(f"    COL-SPECS {' '.join(col_values)}")
    for record in parameters.get("SPECS", []):
        spec_type = record["type"]
        if spec_type == "TEMP":
            value = _convert(record["value"], "temperature", f"block {block['id']} SPEC TEMP")
            lines.append(f"    SPEC {record['id']} TEMP {_format_number(value)} STAGE={record['stage']}")
            continue
        kind = {
            "MOLE-FRAC": "fraction", "MASS-FRAC": "fraction",
            "MOLE-RECOV": "fraction", "MASS-RECOV": "fraction",
            "MOLE-FLOW": "flow", "MASS-FLOW": "mass_flow",
        }[spec_type]
        value = _convert(record["value"], kind, f"block {block['id']} SPEC {spec_type}")
        components = " ".join(component.strip().upper() for component in record["components"])
        streams = " ".join(stream.strip().upper() for stream in record["streams"])
        lines.append(
            f"    SPEC {record['id']} {spec_type} {_format_number(value)} "
            f"COMPS={components} STREAMS={streams}"
        )
    for record in parameters.get("VARIES", []):
        lines.append(
            f"    VARY {record['id']} {record['variable']} "
            f"{_format_number(record['lower'])} {_format_number(record['upper'])}"
        )
    for record in parameters.get("REAC-STAGES", []):
        lines.append(
            f"    REAC-STAGES {record['stage1']} {record['stage2']} "
            f"{record['reaction_set'].strip().upper()}"
        )
    for record in parameters.get("HOLD-UP", []):
        kind = "volume" if record["basis"] == "VOL" else "mass"
        value = _convert(record["value"], kind, f"block {block['id']} HOLD-UP")
        unit = "cum" if record["basis"] == "VOL" else "kg"
        lines.append(
            f"    HOLD-UP {record['stage1']} {record['stage2']} "
            f"{record['basis']}={_format_number(value)} <{unit}>"
        )
    return lines


def _render_equilibrium_reactor(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    block_id = block["id"]
    values = []
    if block["type"] == "REQUIL":
        values.append(f"NREAC={len(parameters['STOIC'])}")
    for key in ("TEMP", "DUTY", "PRES"):
        if key not in parameters:
            continue
        kind = {"TEMP": "temperature", "DUTY": "duty", "PRES": "pressure"}[key]
        values.append(f"{key}={_format_number(_convert(parameters[key], kind, f'block {block_id} {key}'))}")
    if "T-EST" in parameters:
        values.append(f"T-EST={_format_number(_convert(parameters['T-EST'], 'temperature', f'block {block_id} T-EST'))}")
    if "NPHASE" in parameters:
        values.append(f"NPHASE={parameters['NPHASE']}")
    if "VALID-PHASES" in parameters:
        valid_phases = parameters["VALID-PHASES"]
        if valid_phases == "VAPOR-LIQUID-LIQUID":
            valid_phases = "VAP-LIQ-LIQ"
        values.append(f"VALID-PHASES={valid_phases}")
    lines = [f"BLOCK {block['id']} {block['type']}", f"    PARAM {' '.join(values)}"]
    if block["type"] == "RGIBBS":
        if parameters.get("INERTS"):
            inerts = parameters["INERTS"]
            records = inerts.items() if isinstance(inerts, dict) else ((component, 1.0) for component in inerts)
            lines.append("    INERTS " + " / ".join(
                f"{component.strip().upper()} {_format_number(fraction)}" for component, fraction in records
            ))
    elif block["type"] == "REQUIL":
        approach = parameters.get("TEMP-APPROACH")
        if isinstance(approach, dict):
            approach_records = approach.items()
        elif isinstance(approach, list):
            approach_records = enumerate(approach, start=1)
        else:
            approach_records = ((index, 0) for index in range(1, len(parameters["STOIC"]) + 1))
        approaches = {int(number): value for number, value in approach_records}
        for index, reaction in enumerate(parameters["STOIC"], start=1):
            terms = " / ".join(
                f"{component.strip().upper()} {_format_number(coefficient)} *"
                for component, coefficient in reaction.items()
            )
            lines.append(f"    STOIC {index} {terms}")
            delta = _convert(approaches.get(index, 0), "delta_temperature", f"block {block['id']} TEMP-APPROACH")
            lines.append(f"    TAPP-SPEC {index} {_format_number(delta)}")
            lines.append(f"    TAPP-CHECK {index} NONE")
    else:
        yields = parameters["MASS-YIELD"]
        components = " ".join(component.strip().upper() for component in yields)
        values = " ".join(_format_number(value) for value in yields.values())
        lines.append(f"    MASS-YIELD MIXED COMPS={components} YIELDS={values}")
    return lines


def _render_rplug(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]

    def formatted(key: str, kind: str) -> str:
        return _format_number(_convert(parameters[key], kind, f"block {block['id']} {key}"))

    values = [
        f"TYPE={parameters['TYPE']}",
        f"LENGTH={formatted('LENGTH', 'length')}",
        f"DIAM={formatted('DIAM', 'length')}",
        f"NTUBE={parameters['NTUBE']}",
        f"PHASE={parameters['PHASE']}",
        f"CAT-PRESENT={parameters['CAT-PRESENT']}",
    ]
    if "PRES" in parameters:
        values.append(f"PRES={formatted('PRES', 'pressure')}")
    if "PDROP" in parameters:
        pressure_drop = _convert(parameters["PDROP"], "pressure", f"block {block['id']} PDROP")
        values.append(f"PDROP={_format_number(pressure_drop)} <bar>")
    if "CAT-RHO" in parameters:
        values.append(f"CAT-RHO={formatted('CAT-RHO', 'density')}")
    if "BED-VOIDAGE" in parameters:
        values.append(f"BED-VOIDAGE={_format_number(parameters['BED-VOIDAGE'])}")
    lines = [
        f"BLOCK {block['id']} RPLUG",
        f"    PARAM {' '.join(values)}",
        f"    REACTIONS RXN-IDS={parameters['REACTION_SET'].strip().upper()}",
    ]
    if parameters.get("TYPE") == "T-SPEC":
        if "TEMP" in parameters:
            temperature = _format_number(_convert(parameters["TEMP"], "temperature", f"block {block['id']} TEMP"))
            profile = f"0 {temperature} / 1 {temperature}"
        else:
            profile_points = []
            for point in parameters["T-SPEC"]:
                temperature = _convert(point["temp"], "temperature", f"block {block['id']} T-SPEC")
                profile_points.append(f"{_format_number(point['location'])} {_format_number(temperature)}")
            profile = " / ".join(profile_points)
        lines.append(f"    T-SPEC {profile}")
    return lines


def _render_rcstr(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]

    def formatted(key: str, kind: str) -> str:
        return _format_number(_convert(parameters[key], kind, f"block {block['id']} {key}"))

    values = [
        f"VOL={formatted('VOL', 'volume')}",
        f"TEMP={formatted('TEMP', 'temperature')}",
        f"PRES={formatted('PRES', 'pressure')}",
        f"NPHASE={parameters['NPHASE']}",
        f"PHASE={parameters['PHASE']}",
    ]
    if "PHASE-VOL-FR" in parameters:
        values.append(f"PHASE-VOL-FR={_format_number(parameters['PHASE-VOL-FR'])}")
    return [
        f"BLOCK {block['id']} RCSTR",
        f"    PARAM {' '.join(values)}",
        f"    REACTIONS RXN-IDS={parameters['REACTION_SET'].strip().upper()}",
    ]


def _reaction_terms(reaction: dict[str, Any], key: str, *, repeated_mixed: bool) -> str:
    terms = []
    for component, value in reaction[key].items():
        prefix = "MIXED " if repeated_mixed else ""
        terms.append(f"{prefix}{component.strip().upper()} {_format_number(value)}")
    return " / ".join(terms)


def _equilibrium_sentence(name: str, index: int, equilibrium: dict[str, Any]) -> str:
    coefficients = " ".join(f"{key}={_format_number(equilibrium[key])}" for key in ("A", "B", "C", "D"))
    return f"    {name} REACNO={index} {coefficients}"


def _render_reaction_set(reaction_set: dict[str, Any]) -> list[str]:
    reaction_set_type = reaction_set["type"].strip().upper()
    lines = [f"REACTIONS {_identifier(reaction_set['id'], 'reaction set id')} {reaction_set_type}"]
    for index, reaction in enumerate(reaction_set["reactions"], start=1):
        if reaction_set_type == "REAC-DIST":
            reaction_type = reaction.get("reaction_type", "KINETIC")
            basis = {
                "MOLARITY": "MOLARITY", "MOLECONC": "MOLARITY", "MOLE-FRAC": "MOLEFRAC",
            }.get(reaction.get("concentration_basis", "MOLARITY"), "MOLARITY")
            lines.append(f"    REAC-DATA {index} PHASE={reaction.get('phase', 'L')} CBASIS={basis}")
            if reaction_type == "KINETIC":
                activation = _convert(
                    reaction["activation_energy"], "activation_energy",
                    f"reaction set {reaction_set['id']} activation_energy",
                )
                lines.append(
                    f"    RATE-CON {index} PRE-EXP={_format_number(reaction['pre_exponential'])} "
                    f"ACT-ENERGY={_format_number(activation)}"
                )
            elif "equilibrium" in reaction:
                coefficients = " ".join(
                    f"{key}={_format_number(reaction['equilibrium'][key])}"
                    for key in ("A", "B", "C", "D")
                )
                lines.append(f"    K-STOIC {index} {coefficients}")
            lines.append(f"    STOIC {index} MIXED {_reaction_terms(reaction, 'stoichiometry', repeated_mixed=False)}")
            if "exponents" in reaction:
                lines.append(f"    POWLAW-EXP {index} {_reaction_terms(reaction, 'exponents', repeated_mixed=True)}")
            continue
        basis = "MOLARITY" if reaction["concentration_basis"] in {"MOLECONC", "MOLARITY"} else "PARTIALPRES"
        lines.append(f"    REAC-DATA {index} PHASE={reaction['phase']} CBASIS={basis}")
        activation = _convert(reaction["activation_energy"], "activation_energy", f"reaction set {reaction_set['id']} activation_energy")
        reference = _convert(reaction["t_reference"], "temperature", f"reaction set {reaction_set['id']} t_reference")
        lines.append(
            f"    RATE-CON {index} PRE-EXP={_format_number(reaction['pre_exponential'])} "
            f"ACT-ENERGY={_format_number(activation)} T-REF={_format_number(reference)}"
        )
        lines.append(f"    STOIC {index} MIXED {_reaction_terms(reaction, 'stoichiometry', repeated_mixed=False)}")
        if reaction_set["type"].strip().upper() == "POWERLAW":
            lines.append(f"    POWLAW-EXP {index} {_reaction_terms(reaction, 'exponents', repeated_mixed=True)}")
        else:
            lines.append(f"    DFORCE-EXP-1 {index} {_reaction_terms(reaction, 'forward_exponents', repeated_mixed=True)}")
            lines.append(f"    DFORCE-EXP-2 {index} {_reaction_terms(reaction, 'reverse_exponents', repeated_mixed=True)}")
            lines.append(_equilibrium_sentence("DFORCE-EQ-1", index, reaction["forward_equilibrium"]))
            lines.append(_equilibrium_sentence("DFORCE-EQ-2", index, reaction["reverse_equilibrium"]))
    return lines


def _render_registered_param_block(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    kinds = {
        "TEMP": "temperature", "PRES": "pressure", "P-OUT": "pressure", "PRES": "pressure",
        "DUTY": "duty", "VFRAC": "fraction", "DELP": "pressure", "P-DROP": "pressure",
        "PRATIO": "fraction", "POWER": "power", "EFF": "fraction", "DEFF": "fraction",
        "SEFF": "fraction", "MEFF": "fraction", "L2-CUTOFF": "fraction",
        "TYPE": None, "VALID-PHASES": None,
    }
    order = (
        "TYPE", "TEMP", "DUTY", "VFRAC", "PRES", "P-OUT", "DELP", "P-DROP", "PRATIO", "POWER",
        "EFF", "DEFF", "SEFF", "MEFF", "VALID-PHASES", "L2-CUTOFF",
    )
    values = []
    if block["type"] == "COMPR" and "TYPE" not in parameters:
        values.append("TYPE=ISENTROPIC")
    for key in order:
        if key not in parameters:
            continue
        kind = kinds[key]
        value = _convert(parameters[key], kind, f"block {block['id']} {key}") if kind else parameters[key]
        formatted = value if isinstance(value, str) else _format_number(value)
        values.append(f"{key}={formatted}")
    lines = [f"BLOCK {block['id']} {block['type']}", f"    PARAM {' '.join(values)}"]
    if "L2-COMPS" in parameters:
        lines.append(f"    L2-COMPS {' '.join(parameters['L2-COMPS'])}")
    return lines


def _render_mcompr(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    values = [f"NSTAGE={parameters['NSTAGE']}", f"TYPE={parameters.get('TYPE', 'ISENTROPIC')}"]
    if "PRES" in parameters:
        values.append(f"PRES={_format_number(_convert(parameters['PRES'], 'pressure', 'MCOMPR PRES'))}")
    if "PRATIO" in parameters:
        values.append(f"PRATIO={_format_number(_convert(parameters['PRATIO'], 'fraction', 'MCOMPR PRATIO'))}")
    for key in ("SEFF", "MEFF"):
        if key in parameters:
            values.append(f"{key}={_format_number(_convert(parameters[key], 'fraction', f'MCOMPR {key}'))}")
    lines = [f"BLOCK {block['id']} MCOMPR", f"    PARAM {' '.join(values)}"]
    cooler = []
    if "COOLER-TEMP" in parameters:
        cooler.append(f"TEMP={_format_number(_convert(parameters['COOLER-TEMP'], 'temperature', 'MCOMPR COOLER-TEMP'))}")
    if "COOLER-PDROP" in parameters:
        pressure = _convert(parameters["COOLER-PDROP"], "pressure", "MCOMPR COOLER-PDROP")
        cooler.append(f"PDROP={_format_number(pressure)} <bar>")
    if cooler:
        lines.append(f"    COOLER {' '.join(cooler)}")
    outputs = {item["port"]: item["stream"] for item in _block_connections(document, block["id"], "output")}
    if "LIQ" in outputs:
        lines.append(f"    FLASH LIQ={outputs['LIQ']}")
    return lines


def _render_sep(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    lines = [f"BLOCK {block['id']} SEP"]
    for outlet, fractions in block["parameters"]["FRACS"].items():
        components = " ".join(component.strip().upper() for component in fractions)
        values = " ".join(_format_number(value) for value in fractions.values())
        lines.append(
            f"    FRAC STREAM={outlet.strip().upper()} SUBSTREAM=MIXED "
            f"COMPS={components} FRACS={values}"
        )
    return lines


def _render_sep2(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    fractions = block["parameters"]["FRACS"]
    components = " ".join(component.strip().upper() for component in fractions)
    values = " ".join(_format_number(value) for value in fractions.values())
    output = next(item["stream"] for item in _block_connections(document, block["id"], "output") if item["port"] == "TOP")
    return [
        f"BLOCK {block['id']} SEP2",
        f"    FRAC STREAM={output} SUBSTREAM=MIXED COMPS={components} FRACS={values}",
    ]


def _render_mheatx(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    lines = [f"BLOCK {block['id']} MHEATX"]
    inputs = {item["port"]: item["stream"] for item in _block_connections(document, block["id"], "input")}
    outputs = {item["port"]: item["stream"] for item in _block_connections(document, block["id"], "output")}
    expected = {
        (inputs[port], outputs[port.replace("-IN", "-OUT")], port.split("-", 1)[0])
        for port in inputs
    }
    actual_records = [(record["in"].upper(), record["out"].upper(), record["side"]) for record in parameters["STREAMS"]]
    actual = set(actual_records)
    if len(actual_records) != len(inputs) or expected != actual:
        raise SpecError(f"MHEATX block {block['id']} STREAMS do not match its explicit paired ports")
    kinds = {"TEMP": "temperature", "DELT": "delta_temperature", "VFRAC": "fraction", "DUTY": "duty"}
    for record in parameters["STREAMS"]:
        values = [f"IN={record['in'].upper()}", f"OUT={record['out'].upper()}"]
        for key, kind in kinds.items():
            if key in record:
                converted = _convert(record[key], kind, f"block {block['id']} {key}")
                values.append(f"{key}={_format_number(converted)}")
        if "PDROP" in record:
            pressure_drop = _convert(record["PDROP"], "pressure", f"block {block['id']} PDROP")
            values.append(f"PRES={_format_number(-pressure_drop)}")
        lines.append(f"    {record['side']}-SIDE {' '.join(values)}")
    if "MIN-TAPP" in parameters:
        value = _convert(parameters["MIN-TAPP"], "delta_temperature", "MHEATX MIN-TAPP")
        lines.append(f"    PARAM MIN-TAPP={_format_number(value)}")
    return lines


def _flow_text(value: Any, basis: str, label: str) -> str:
    basis = basis.strip().upper()
    key, kind = {
        "MOLE": ("MOLE-FLOW", "flow"),
        "MASS": ("MASS-FLOW", "mass_flow"),
        "STDVOL": ("STDVOL-FLOW", "stdvol_flow"),
    }[basis]
    converted = _convert(value, kind, label)
    suffix = " <cum/hr>" if basis == "STDVOL" else ""
    return f"{key}={_format_number(converted)}{suffix}"


def _render_petrofrac(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    values = [f"NSTAGE={parameters['NSTAGE']}"]
    for key in ("ALGORITHM", "MAXOL"):
        if key in parameters:
            values.append(f"{key}={parameters[key]}")
    lines = [f"BLOCK {block['id']} PETROFRAC", f"    PARAM {' '.join(values)}"]
    feed_terms = [
        f"{record['stream'].strip().upper()} {record['stage']} {record.get('convention', 'ON-STAGE').strip().upper()}"
        for record in parameters["FEEDS"]
    ]
    lines.append(f"    FEEDS {' / '.join(feed_terms)}")
    product_terms = []
    for record in parameters["PRODUCTS"]:
        term = f"{record['stream'].strip().upper()} {record['stage']} {record['phase']}"
        if "flow" in record:
            term += f" {_flow_text(record['flow'], record.get('flow_basis', 'MOLE'), 'block ' + block['id'] + ' product flow')}"
        product_terms.append(term)
    lines.append(f"    PRODUCTS {' / '.join(product_terms)}")
    for record in parameters["PRESSURE"]:
        measured = record["value"] if "unit" not in record else {"value": record["value"], "unit": record["unit"]}
        value = _convert(measured, "pressure", f"block {block['id']} P-SPEC")
        lines.append(f"    P-SPEC {record['stage']} {_format_number(value)}")
    col_values = []
    col_kinds = {
        "MOLE-RR": "fraction", "MOLE-RDV": "fraction", "QC": "duty", "QN": "duty",
        "DP-STAGE": "pressure", "DP-COL": "pressure",
    }
    for key in ("CTYPE", "CONDENSER", "MOLE-RR", "MOLE-RDV", "QC", "QN", "DP-STAGE", "DP-COL"):
        if key not in parameters.get("COL-SPECS", {}):
            continue
        raw = parameters["COL-SPECS"][key]
        if key in {"CTYPE", "CONDENSER"}:
            rendered = str(raw).strip().upper()
        else:
            rendered = _format_number(_convert(raw, col_kinds[key], f"block {block['id']} {key}"))
            if key in {"DP-STAGE", "DP-COL"}:
                rendered += " <bar>"
        col_values.append(f"{key}={rendered}")
    if col_values:
        lines.append(f"    COL-SPECS {' '.join(col_values)}")
    furnace = parameters.get("FURNACE")
    if furnace is not None:
        aliases = {
            "model": "FRN-MODEL", "FRN-MODEL": "FRN-MODEL",
            "pressure": "FRN-PRES", "FRN-PRES": "FRN-PRES",
            "temperature": "FRN-TEMP", "TEMP": "FRN-TEMP", "FRN-TEMP": "FRN-TEMP",
            "overflash": "BASIS-OVFL", "BASIS-OVFL": "BASIS-OVFL",
            "vfrac": "VFRAC", "VFRAC": "VFRAC", "duty": "DUTY", "DUTY": "DUTY",
        }
        normalized = {aliases[key]: value for key, value in furnace.items()}
        furnace_values = [f"FRN-MODEL={normalized.get('FRN-MODEL', 'FLASH')}"]
        pressure = _convert(normalized["FRN-PRES"], "pressure", f"block {block['id']} FRN-PRES")
        furnace_values.append(f"FRN-PRES={_format_number(pressure)}")
        for key, kind in (("FRN-TEMP", "temperature"), ("BASIS-OVFL", "fraction"), ("VFRAC", "fraction"), ("DUTY", "duty")):
            if key in normalized:
                furnace_values.append(f"{key}={_format_number(_convert(normalized[key], kind, 'block ' + block['id'] + ' ' + key))}")
        lines.append(f"    FURNACE {' '.join(furnace_values)}")
    for record in parameters.get("PUMPAROUNDS", []):
        values = [
            f"ID={record['id'].strip().upper()}", f"DRAW={record['draw_stage']}", f"RETURN={record['return_stage']}",
            _flow_text(record["flow"], record.get("flow_basis", "STDVOL"), f"block {block['id']} pumparound flow"),
        ]
        if "duty" in record:
            values.append(f"PA-DUTY={_format_number(_convert(record['duty'], 'duty', 'block ' + block['id'] + ' PA-DUTY'))}")
        else:
            temp = record.get("temp", record.get("temperature"))
            values.append(f"PA-TEMP={_format_number(_convert(temp, 'temperature', 'block ' + block['id'] + ' PA-TEMP'))}")
        lines.append(f"    PUMPAROUND {' '.join(values)}")
    for record in parameters.get("STRIPPERS", []):
        values = [
            f"ID={record['id'].strip().upper()}", f"ST-NSTAGE={record['nstages']}",
            f"LDRAW={record['liquid_draw_stage']}", f"VRETURN={record['vapor_return_stage']}",
            f"PRODUCT={record['product_stream'].strip().upper()}",
            f"BOTTOMS-FLOW={_format_number(_convert(record['bottoms_flow'], {'MOLE': 'flow', 'MASS': 'mass_flow', 'STDVOL': 'stdvol_flow'}[record.get('flow_basis', 'MOLE').strip().upper()], 'block ' + block['id'] + ' bottoms flow'))}",
        ]
        if record.get("flow_basis", "MOLE").strip().upper() == "STDVOL":
            values[-1] += " <cum/hr>"
        if "liquid_return_stage" in record:
            values.append(f"LRETURN={record['liquid_return_stage']}")
        if "steam_stream" in record:
            values.append(f"STEAM={record['steam_stream'].strip().upper()}")
        lines.append(f"    STRIPPER {' '.join(values)}")
    for record in parameters.get("DSPECS", []):
        dspec_kind = {
            "TEMP": "temperature", "D86T": "temperature", "MOLE-FLOW": "flow",
            "MASS-FLOW": "mass_flow", "STDVOL-FLOW": "stdvol_flow",
        }[record["type"]]
        rendered_value = _format_number(_convert(record["value"], dspec_kind, 'block ' + block['id'] + ' DSPEC'))
        if record["type"] == "STDVOL-FLOW":
            rendered_value += " <cum/hr>"
        values = [str(record["id"]), f"TYPE={record['type']}", f"VALUE={rendered_value}"]
        for key, native in (("stage", "STAGE"), ("stream", "STREAM"), ("pct", "PCT"), ("vary_type", "VARY-TYPE"), ("vary_target", "VARY-TARGET")):
            if key in record:
                values.append(f"{native}={str(record[key]).strip().upper()}")
        lines.append(f"    DSPEC {' '.join(values)}")
    return lines


def _render_multifrac(document: dict[str, Any], block: dict[str, Any]) -> list[str]:
    parameters = block["parameters"]
    algorithm = str(parameters.get("ALGORITHM", "SUM-RATES")).strip().upper()
    values = [f"NCOL={len(parameters['COLUMNS'])}", f"NIC-STREAM={len(parameters['CONNECT_STREAMS'])}", f'ALGORITHM="{algorithm}"']
    if "MAXOL" in parameters:
        values.append(f"MAXOL={parameters['MAXOL']}")
    lines = [f"BLOCK {block['id']} MULTIFRAC", f"    PARAM {' '.join(values)}"]
    columns = {record["index"]: record for record in parameters["COLUMNS"]}
    for index in sorted(columns):
        record = columns[index]
        lines.append(
            f"    COL-CONFIG CC-COL={index} CONDENSER={record.get('condenser', 'NONE').strip().upper()} "
            f"REBOILER={record.get('reboiler', 'NONE').strip().upper()}"
        )
        spec_values = [f"COLSP-COL={index}", f"COLSP-NSTAGE={record['nstages']}"]
        for key, native, kind in (
            ("rr", "RR", "fraction"), ("distillate_rate", "DIST-RATE", "flow"),
            ("bottoms_rate", "BOT-RATE", "flow"), ("condenser_duty", "COND-DUTY", "duty"),
            ("reboiler_duty", "REB-DUTY", "duty"),
        ):
            if key in record:
                spec_values.append(f"{native}={_format_number(_convert(record[key], kind, 'block ' + block['id'] + ' ' + key))}")
        lines.append(f"    COL-SPECS {' '.join(spec_values)}")
    feed_terms = [
        f"{record['stream'].strip().upper()} {record['column']} {record['stage']} {record.get('convention', 'ON-STAGE').strip().upper()}"
        for record in parameters["FEEDS"]
    ]
    lines.append(f"    FEEDS {' / '.join(feed_terms)}")
    product_terms = []
    for record in parameters["PRODUCTS"]:
        term = f"{record['stream'].strip().upper()} {record['column']} {record['stage']} {record['phase']}"
        if "flow" in record:
            term += f" {_flow_text(record['flow'], record.get('flow_basis', 'MOLE'), 'block ' + block['id'] + ' product flow')}"
        product_terms.append(term)
    lines.append(f"    PRODUCTS {' / '.join(product_terms)}")
    for record in parameters["CONNECT_STREAMS"]:
        if "pseudo_stream" in record:
            lines.append(
                f"    PSEUDO-STREA PSEUDO-SID={record['pseudo_stream'].strip().upper()} "
                f"P-IC-STREAM={record['id']} OPT-PSEUDO=\"IC-STREAM\""
            )
        values = [
            f"CO-IC-STREAM={record['id']}", f"SOURCE-COL={record['source_col']}",
            f"SOURCE-STAGE={record['source_stage']}", f"DEST-COL={record['dest_col']}",
            f"DEST-STAGE={record['dest_stage']}",
        ]
        if "phase" in record:
            values.append(f"CS-PHASE={record['phase']}")
        if "flow" in record:
            basis = record.get("flow_basis", "MOLE").strip().upper()
            flow_kind = {"MOLE": "flow", "MASS": "mass_flow", "STDVOL": "stdvol_flow"}[basis]
            flow = _convert(record["flow"], flow_kind, f"block {block['id']} interconnect flow")
            flow_suffix = " <cum/hr>" if basis == "STDVOL" else ""
            values.extend([f"CSFLOW-BASIS={basis}", f"BASIS-CSFLOW={_format_number(flow)}{flow_suffix}"])
        if "duty" in record:
            values.append(f"CS-DUTY={_format_number(_convert(record['duty'], 'duty', 'block ' + block['id'] + ' CS-DUTY'))}")
        if "temp" in record or "temperature" in record:
            temp = record.get("temp", record.get("temperature"))
            values.append(f"CS-TEMP={_format_number(_convert(temp, 'temperature', 'block ' + block['id'] + ' CS-TEMP'))}")
        lines.append(f"    CONNECT-STRE {' '.join(values)}")
    for index in sorted(columns):
        for record in columns[index]["pressure"]:
            measured = record["value"] if "unit" not in record else {"value": record["value"], "unit": record["unit"]}
            value = _convert(measured, "pressure", f"block {block['id']} P-SPEC")
            lines.append(f"    P-SPEC {index} {record['stage']} {_format_number(value)}")
    return lines


BLOCK_WRITERS = {
    "HEATER": _render_param_block,
    "FLASH2": _render_param_block,
    "RSTOIC": _render_rstoic,
    "MIXER": _render_mixer,
    "FSPLIT": _render_fsplit,
    "HEATX": _render_heatx,
    "RADFRAC": _render_radfrac,
    "DSTWU": _render_shortcut_column,
    "DISTL": _render_shortcut_column,
    "PETROFRAC": _render_petrofrac,
    "MULTIFRAC": _render_multifrac,
    "RGIBBS": _render_equilibrium_reactor,
    "REQUIL": _render_equilibrium_reactor,
    "RYIELD": _render_equilibrium_reactor,
    "RPLUG": _render_rplug,
    "RCSTR": _render_rcstr,
    "PUMP": _render_registered_param_block,
    "COMPR": _render_registered_param_block,
    "MCOMPR": _render_mcompr,
    "VALVE": _render_registered_param_block,
    "FLASH3": _render_registered_param_block,
    "DECANTER": _render_registered_param_block,
    "SEP": _render_sep,
    "SEP2": _render_sep2,
    "MHEATX": _render_mheatx,
}


def _render_recycle(recycle: dict[str, Any]) -> list[str]:
    method = recycle["method"].strip().upper()
    tolerance = _format_number(recycle["tolerance"])
    lines = [
        "",
        "CONV-OPTIONS",
        f"    PARAM TEAR-METHOD={method} TOL={tolerance}",
        f"    {method} MAXIT={recycle['max_iterations']}",
        "",
        f"CONVERGENCE {recycle.get('id', 'CV').strip().upper()} {method}",
    ]
    lines.extend(f"    TEAR {stream_id.strip().upper()}" for stream_id in recycle["tears"])
    return lines


def _render_recycles(recycles: list[dict[str, Any]]) -> list[str]:
    methods = []
    for recycle in recycles:
        method = recycle["method"].strip().upper()
        if method not in methods:
            methods.append(method)
    first_method = recycles[0]["method"].strip().upper()
    tolerance = min(recycle["tolerance"] for recycle in recycles)
    lines = [
        "",
        "CONV-OPTIONS",
        f"    PARAM TEAR-METHOD={first_method} TOL={_format_number(tolerance)}",
    ]
    for method in methods:
        max_iterations = max(
            recycle["max_iterations"] for recycle in recycles
            if recycle["method"].strip().upper() == method
        )
        lines.append(f"    {method} MAXIT={max_iterations}")
    for index, recycle in enumerate(recycles, start=1):
        method = recycle["method"].strip().upper()
        convergence_id = recycle.get("id", f"CV-{index}").strip().upper()
        lines.extend([
            "",
            f"CONVERGENCE {convergence_id} {method}",
        ])
        lines.extend(f"    TEAR {stream_id.strip().upper()}" for stream_id in recycle["tears"])
    return lines


def _inside_fortran_string(text: str) -> bool:
    quote: str | None = None
    index = 0
    while index < len(text):
        character = text[index]
        if quote is not None:
            if character == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif character in {"'", '"'}:
            quote = character
        index += 1
    return quote is not None


def _fortran_records(statement: str) -> list[str]:
    text = statement.strip()
    if not text:
        raise SpecError("Calculator Fortran statements must be non-empty")
    chunks: list[str] = []
    while len(text) > 66:
        cut = text.rfind(" ", 0, 67)
        while cut > 0 and _inside_fortran_string(text[:cut]):
            cut = text.rfind(" ", 0, cut)
        if cut <= 0:
            raise SpecError("Calculator Fortran statement has no safe split point outside a string literal within the fixed-format record budget")
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    chunks.append(text)
    return ["F     " + chunks[0], *("     &" + chunk for chunk in chunks[1:])]


def _render_calculator(calculator: dict[str, Any]) -> list[str]:
    lines = [f"CALCULATOR {_identifier(calculator['id'], 'calculator id')}"]
    read_names: list[str] = []
    write_names: list[str] = []
    for define in calculator["defines"]:
        name = _identifier(define["name"], "Calculator variable")
        kind = define["kind"].strip().upper()
        if kind == "BLOCK-VAR":
            sentence = (
                f"    DEFINE {name} BLOCK-VAR BLOCK={define['block'].strip().upper()} "
                f"SENTENCE={define['sentence'].strip().upper()} VARIABLE={define['variable'].strip().upper()}"
            )
            if define.get("id1"):
                sentence += f" ID1={define['id1'].strip().upper()}"
        elif kind == "STREAM-VAR":
            sentence = (
                f"    DEFINE {name} STREAM-VAR STREAM={define['stream'].strip().upper()} "
                f"SUBSTREAM=MIXED VARIABLE={define['variable'].strip().upper()}"
            )
        else:
            sentence = (
                f"    DEFINE {name} {kind} STREAM={define['stream'].strip().upper()} "
                f"SUBSTREAM=MIXED COMPONENT={define['component'].strip().upper()}"
            )
        lines.append(sentence)
        (read_names if define["mode"] == "READ" else write_names).append(name)
    for statement in calculator["fortran_lines"]:
        lines.extend(_fortran_records(statement))
    lines.append("    READ-VARS " + " ".join(read_names))
    lines.append("    WRITE-VARS " + " ".join(write_names))
    execute = calculator.get("execute")
    if execute:
        lines.append(f"    EXECUTE {execute['when'].strip().upper()} BLOCK {execute['block'].strip().upper()}")
    return lines


def _design_limits(limits: Any) -> tuple[int | float, int | float]:
    if isinstance(limits, dict):
        return limits["lower"], limits["upper"]
    return limits[0], limits[1]


def _render_design_spec(design: dict[str, Any]) -> list[str]:
    lines = [f"DESIGN-SPEC {_identifier(design['id'], 'design spec id')}"]
    for define in design["defines"]:
        define_type = define["type"].strip().upper()
        if define_type in {"TEMP", "PRES"}:
            sentence = (
                f"    DEFINE {_identifier(define['name'], 'DEFINE name')} STREAM-VAR "
                f"STREAM={define['stream'].strip().upper()} "
                f"SUBSTREAM={define['substream'].strip().upper()} VARIABLE={define_type}"
            )
        else:
            sentence = (
                f"    DEFINE {_identifier(define['name'], 'DEFINE name')} "
                f"{define_type} STREAM={define['stream'].strip().upper()} "
                f"SUBSTREAM={define['substream'].strip().upper()}"
            )
            if define.get("component"):
                sentence += f" COMPONENT={define['component'].strip().upper()}"
        lines.append(sentence)
    lines.extend([
        f"    SPEC \"{design['expression'].strip()}\" TO \"{_format_number(design['target'])}\"",
        f"    TOL-SPEC \"{_format_number(design['tolerance'])}\"",
    ])
    vary = design["vary"]
    if vary["kind"] == "BLOCK-VAR":
        sentence = (
            f"    VARY BLOCK-VAR BLOCK={vary['block'].strip().upper()} "
            f"SENTENCE={vary['sentence'].strip().upper()} VARIABLE={vary['variable'].strip().upper()}"
        )
    else:
        sentence = (
            f"    VARY STREAM-VAR STREAM={vary['stream'].strip().upper()} "
            f"SUBSTREAM={vary['substream'].strip().upper()} VARIABLE={vary['variable'].strip().upper()}"
        )
    if vary.get("id1"):
        sentence += f" ID1={vary['id1'].strip().upper()}"
    lines.append(sentence)
    lower, upper = _design_limits(design["limits"])
    lines.append(f"    LIMITS \"{_format_number(lower)}\" \"{_format_number(upper)}\"")
    return lines


def _temperature(value: Any, label: str) -> int | float:
    return _convert(value, "temperature", label)


def _delta_temperature(value: Any, label: str) -> int | float:
    if isinstance(value, dict):
        number, unit = value["value"], _unit_key(value["unit"])
        if unit in {"F", "°F", "FAHRENHEIT", "DEGF"}:
            return number * 5 / 9
        if unit in {"K", "KELVIN", "C", "°C", "CELSIUS", "DEGC"}:
            return number
        raise SpecError(f"{label} has unsupported temperature-difference unit: {unit}")
    return value


def _curve_text(points: list[Any], *, api: bool = False) -> str:
    records = []
    for point in points:
        if isinstance(point, dict):
            pct = point["pct"]
            datum = point.get("api", point.get("value")) if api else point.get("temp", point.get("temperature"))
        else:
            pct, datum = point
        value = datum if api else _temperature(datum, "assay curve temperature")
        records.append(f"{_format_number(pct)} {_format_number(value)}")
    return " / ".join(records)


def _cut_range_text(records: Any) -> str:
    items = records if isinstance(records, list) else [records]
    return " / ".join(
        f"{_format_number(_temperature(record['lower_temp'], 'cut lower_temp'))} "
        f"{_format_number(_temperature(record['upper_temp'], 'cut upper_temp'))} "
        f"{_format_number(_delta_temperature(record['increment'], 'cut increment'))}"
        for record in items
    )


def _render_petroleum(document: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if document["pseudocomponents"]:
        lines.extend(["", "PSEUDOS"])
        for index, pseudo in enumerate(document["pseudocomponents"]):
            nbp = _temperature(pseudo["nbp"], f"pseudocomponent {pseudo['id']} NBP")
            values = [f"PCID={pseudo['id'].strip().upper()}", f"NBP={_format_number(nbp)}"]
            for key, keyword in (("mw", "MW"), ("api", "API"), ("sg", "GRAV")):
                if key in pseudo:
                    values.append(f"{keyword}={_format_number(pseudo[key])}")
            suffix = " /" if index < len(document["pseudocomponents"]) - 1 else ""
            lines.append(f"    PC-DEF {' '.join(values)}{suffix}")
    for assay in document["assays"]:
        lines.extend(["", f"ASSAY {assay['id'].strip().upper()}"])
        density = f"API={_format_number(assay['api'])}" if "api" in assay else f"GRAV={_format_number(assay['sg'])}"
        lines.append(f"    ASSAY-DATA {density}")
        lines.append(f"    DIST-CURVE {assay['curve_type'].strip().upper()} {_curve_text(assay['distillation_curve'])}")
        if "api_curve" in assay:
            lines.append(f"    GRAV-CURVE API {_curve_text(assay['api_curve'], api=True)}")
        if "light_ends" in assay:
            terms = " / ".join(
                f"{component.strip().upper()} {_format_number(fraction)}"
                for component, fraction in assay["light_ends"].items()
            )
            lines.append(f"    LIGHT-ENDS {terms}")
        if "cut_ranges" in assay:
            lines.append(f"    CUT-RANGES {_cut_range_text(assay['cut_ranges'])}")
    for blend in document["assay_blends"]:
        lines.extend(["", f"BLEND {blend['id'].strip().upper()}"])
        terms = " / ".join(
            f"{assay_id.strip().upper()} {_format_number(weight)}"
            for assay_id, weight in blend["assays"].items()
        )
        lines.append(f"    ASSAYS {terms}")
        if "cut_ranges" in blend:
            lines.append(f"    CUT-RANGES {_cut_range_text(blend['cut_ranges'])}")
        lines.append("    PC-CALC")
    return lines


def _render_inp(document: dict[str, Any]) -> str:
    name = document["spec"]["name"].strip()
    if "\n" in name or "\r" in name:
        raise SpecError("name must fit one INP TITLE line")
    roles = stream_roles(document["spec"])
    component_records = list(document["components"])
    component_records.extend(
        {"id": pseudo["id"].strip().upper(), "name": pseudo["id"].strip().upper(), "type": "PSEUDO"}
        for pseudo in document["pseudocomponents"]
    )
    component_records.extend(
        {"id": assay["id"].strip().upper(), "name": assay["id"].strip().upper(), "type": "ASSAY"}
        for assay in document["assays"]
    )
    component_records.extend(
        {"id": blend["id"].strip().upper(), "name": blend["id"].strip().upper(), "type": "BLEND"}
        for blend in document["assay_blends"]
    )
    lines = [
        f"TITLE '{name.replace(chr(39), chr(39) * 2)}'",
        "",
        "IN-UNITS SI TEMP=K PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR' ENTHALPY-FLO='WATT'",
        "OUT-UNITS SI TEMP=K PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR' ENTHALPY-FLO='WATT'",
        "",
        *(["DATABANKS 'APV150 ASPENPCD'", ""] if document["calculators"] or any(
            document[key] for key in ("pseudocomponents", "assays", "assay_blends")
        ) else []),
        "DEF-STREAMS CONVEN ALL",
        "",
        "COMPONENTS",
    ]
    for index, component in enumerate(component_records):
        suffix = " /" if index < len(component_records) - 1 else ""
        fields = [component["id"], component["name"]]
        if "type" in component:
            fields.append(component["type"])
        lines.append(f"    {' '.join(fields)}{suffix}")
    lines.extend(_render_petroleum(document))
    lines.extend(_render_henry_components(document))
    lines.extend(["", *_render_properties(document)])
    if document["calculators"]:
        lines.extend(["", "SOLVE", "    RUN-MODE MODE=SIM"])
    lines.extend(["", "FLOWSHEET"])
    for block_id in document["block_order"]:
        block = document["blocks"][block_id]
        inputs, outputs = _require_ports(document, block)
        input_text = " ".join(item["stream"] for item in inputs)
        output_names = [item["stream"] for item in sorted(outputs, key=lambda item: item["port"] == "LIQ")]
        if block["type"] == "MULTIFRAC":
            for record in block["parameters"].get("CONNECT_STREAMS", []):
                pseudo = record.get("pseudo_stream")
                if isinstance(pseudo, str) and pseudo.strip():
                    pseudo_name = pseudo.strip().upper()
                    if pseudo_name not in output_names:
                        output_names.append(pseudo_name)
        output_text = " ".join(output_names)
        lines.append(f"    BLOCK {block_id} IN={input_text} OUT={output_text}")
    for stream_id in document["stream_order"]:
        if roles[stream_id] not in {"FEED", "TEAR"}:
            continue
        stream = document["streams"][stream_id]
        temperature = _convert(stream["temperature"], "temperature", f"stream {stream_id} temperature")
        pressure = _convert(stream["pressure"], "pressure", f"stream {stream_id} pressure")
        basis = stream.get("composition_basis", "MOLE-FRAC").strip().upper()
        if basis.startswith("MASS-"):
            flow_key, flow_kind, flow_unit = "MASS-FLOW", "mass_flow", ""
        elif basis.startswith("STDVOL-"):
            flow_key, flow_kind, flow_unit = "STDVOL-FLOW", "stdvol_flow", " <cum/hr>"
        else:
            flow_key, flow_kind, flow_unit = "MOLE-FLOW", "flow", ""
        flow = _convert(stream["flow"], flow_kind, f"stream {stream_id} flow")
        lines.extend([
            "",
            f"STREAM {stream_id}",
            f"    SUBSTREAM MIXED TEMP={_format_number(temperature)} PRES={_format_number(pressure)} "
            f"{flow_key}={_format_number(flow)}{flow_unit}",
        ])
        raw_flow = stream["flow"].get("value") if isinstance(stream["flow"], dict) else stream["flow"]
        flow_scale = flow / raw_flow if basis.endswith("-FLOW") and raw_flow not in (0, None) else 1
        composition = [
            f"{component.strip().upper()} {_format_number(value * flow_scale)}"
            for component, value in stream["composition"].items()
        ]
        lines.append(f"    {basis} {' / '.join(composition)}")
    if document.get("recycle"):
        lines.extend(_render_recycle(document["recycle"]))
    elif document.get("recycles"):
        lines.extend(_render_recycles(document["recycles"]))
    for block_id in document["block_order"]:
        block = document["blocks"][block_id]
        lines.append("")
        lines.extend(BLOCK_WRITERS[block["type"]](document, block))
        if block.get("property_method"):
            lines.append(f"    PROPERTIES {block['property_method'].upper()}")
    lines.extend(_render_chemistry(document))
    for design in document["design_specs"]:
        lines.append("")
        lines.extend(_render_design_spec(design))
    if document["design_specs"] or document["reactions"]:
        lines.extend(["", "EO-CONV-OPTI"])
    for reaction_set in document["reactions"]:
        lines.append("")
        lines.extend(_render_reaction_set(reaction_set))
    if document["calculators"]:
        for calculator in document["calculators"]:
            lines.append("")
            lines.extend(_render_calculator(calculator))
    text = "\n".join(lines) + "\n"
    issues = lint_inp_text(text)
    if issues:
        raise SpecError("\n".join(f"INP line {issue.line} {issue.code}: {issue.message}" for issue in issues))
    return text


def _preflight(plan: list[dict[str, Any]]) -> None:
    missing = sorted({operation["op"] for operation in plan} - set(OPERATION_EXECUTORS))
    if missing:
        raise SpecError(f"planned operations have no executor: {', '.join(missing)}")


def build_inp(spec: ProcessSpecDict) -> str:
    """Build a deterministic Aspen Plus INP without opening COM or writing files."""
    plan = build_plan(spec)
    _preflight(plan)
    context: dict[str, Any] = {"document": _document(spec), "workspace": None}
    for operation in plan:
        if operation["op"] in _RUNTIME_OPS:
            break
        OPERATION_EXECUTORS[operation["op"]](context, operation)
    if context["document"]["inp"] is None:
        raise SpecError("INP validation did not execute")
    return context["document"]["inp"]


def _input_path(workspace: Path, output_inp: str | Path, *, suffix: str = ".inp") -> Path:
    candidate = Path(output_inp)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(workspace)
    except ValueError as exc:
        raise SpecError(f"output {suffix[1:].upper()} must be inside workspace: {candidate}") from exc
    if candidate.suffix.lower() != suffix:
        raise SpecError(f"output {suffix[1:].upper()} path must use the {suffix} suffix")
    return candidate


def _write_engineering_advisory(spec: ProcessSpecDict, workspace: Path) -> tuple[str, int]:
    path = workspace / "engineering_advisory.json"
    try:
        from chem_kb import advise_spec

        advisory = advise_spec(spec)
    except Exception as exc:
        advisory = {
            "warnings": [{
                "severity": "INFO",
                "code": "ADVISORY_UNAVAILABLE",
                "message": f"Engineering advisory unavailable ({type(exc).__name__}); build continued.",
                "evidence": [],
            }],
            "property_check": {
                "selected_method": "", "recommended_method": "", "family": "unavailable",
                "compatible": False, "required_settings": [], "candidates": [], "conditions": {},
            },
            "block_pitfalls": [], "topology_checks": [], "matched_rules": [], "reference_cases": [],
        }
    temporary: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".engineering_advisory.", suffix=".tmp", dir=workspace)
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(advisory, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError:
        return "", 0
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return str(path), len(advisory["warnings"])


def build_from_spec(
    spec: ProcessSpecDict,
    workspace: str | Path,
    *,
    allow_run: bool = False,
    output_inp: str | Path = "build.inp",
    runner: Runner | None = None,
    timeout: int = 180,
    app_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Execute a spec plan, writing INP or golden BKP offline or running through ``run_case``."""
    if not isinstance(allow_run, bool):
        raise SpecError("allow_run must be boolean")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise SpecError("timeout must be a positive integer")
    workspace_path = Path(workspace).resolve()
    if not workspace_path.is_dir():
        raise FileNotFoundError(f"workspace does not exist: {workspace_path}")
    rplug_golden = rplug_com.uses_rplug(spec)
    selected_output = "build.bkp" if rplug_golden and str(output_inp) == "build.inp" else output_inp
    context: dict[str, Any] = {
        "document": _document(spec),
        "workspace": workspace_path,
        "input_path": _input_path(
            workspace_path,
            selected_output,
            suffix=".bkp" if rplug_golden else ".inp",
        ),
        "rplug_golden": rplug_golden,
        "allow_run": allow_run,
        "runner": runner or run_case,
        "timeout": timeout,
        "app_factory": app_factory,
    }
    plan = build_plan(spec)
    _preflight(plan)
    executed: list[str] = []
    for operation in plan:
        if operation["op"] in _RUNTIME_OPS and not allow_run:
            break
        OPERATION_EXECUTORS[operation["op"]](context, operation)
        executed.append(operation["op"])
    advisory_path = context["advisory_path"]
    advisory_warning_count = context["advisory_warning_count"]
    if not allow_run:
        return {
            "status": "BUILT",
            "input_path": str(context["input_path"]),
            "advisory_path": advisory_path,
            "advisory_warning_count": advisory_warning_count,
            "operations": plan,
            "executed_operations": executed,
            "pending_operations": [operation["op"] for operation in plan[len(executed):]],
        }
    summary = context["summary"]
    summary["input_path"] = str(context["input_path"])
    summary["advisory_path"] = advisory_path
    summary["advisory_warning_count"] = advisory_warning_count
    summary["builder"] = {
        "operations": plan,
        "executed_operations": executed,
        "delivery_verified": summary.get("status") == "PASS",
    }
    return summary
