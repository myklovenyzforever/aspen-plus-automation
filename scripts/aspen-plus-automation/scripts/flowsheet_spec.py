"""Offline validation and planning for natural-language Aspen workflows."""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Mapping
from itertools import pairwise
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, cast

from spec_types import ProcessSpecDict
from block_registry import (
    ALLOWED_BLOCK_TYPES,
    LEGAL_PROPERTY_METHODS,
    PARAMETER_KEYS as _PARAMETER_KEYS,
    canonical_port,
    validate_parameters as validate_registry_parameters,
)


STREAM_ROLES = {"FEED", "INTERMEDIATE", "PRODUCT", "TEAR"}
RESULT_COMPARATORS = {"=", "==", "!=", "<", "<=", ">", ">=", "EQ", "NE", "LT", "LE", "GT", "GE"}

_ROOT_KEYS = {
    "name",
    "property_method",
    "components",
    "streams",
    "blocks",
    "connections",
    "results",
    "assumptions",
    "authorization",
    "reactions",
    "pseudocomponents",
    "assays",
    "assay_blends",
    "design_specs",
    "recycle",
    "recycles",
    "calculators",
    "rplug_backend",
    "tear",
    "tears",
    "henry_components",
    "chemistry",
    "property_options",
}
_STREAM_KEYS = {"id", "role", "temperature", "pressure", "flow", "composition", "composition_basis"}
_BLOCK_KEYS = {"id", "type", "parameters", "outputs", "property_method"}
_RESULT_KEYS = {"path", "unit", "comparator", "value", "tolerance", "required", "streams"}


class SpecError(ValueError):
    """Raised when a process specification cannot be planned safely."""


def load_spec(path: str | Path) -> ProcessSpecDict:
    source = Path(path)
    if source.suffix.lower() not in {".json", ".jsn"}:
        raise SpecError("spec must be a JSON file")
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpecError(f"cannot read spec: {exc}") from exc
    if not isinstance(value, dict):
        raise SpecError("spec root must be an object")
    return cast(ProcessSpecDict, value)


def _key(value: str) -> str:
    return value.strip().casefold()


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{label} must be a non-empty string")
    return value.strip()


def component_declaration(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        identifier = value.strip().upper()
        return {"id": identifier, "name": identifier}
    if isinstance(value, dict):
        declaration = {
            "id": value.get("id", "").strip().upper() if isinstance(value.get("id"), str) else "",
            "name": value.get("name", "").strip().upper() if isinstance(value.get("name"), str) else "",
        }
        if "type" in value:
            declaration["type"] = value["type"].strip().upper() if isinstance(value["type"], str) else ""
        return declaration
    return {"id": "", "name": ""}


def _validate_component(value: Any, index: int, errors: list[str]) -> dict[str, str]:
    label = f"components[{index}]"
    if not isinstance(value, (str, dict)):
        errors.append(f"{label} must be a component string or an object with id/name")
        return {"id": "", "name": ""}
    if isinstance(value, dict):
        _unknown_keys(value, {"id", "name", "type"}, label, errors)
    declaration = component_declaration(value)
    component_id = declaration["id"]
    if not component_id:
        errors.append(f"{label}.id must be a non-empty Aspen identifier")
    elif not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", component_id):
        errors.append(f"{label}.id must be an Aspen identifier without whitespace")
    if len(component_id) > 8:
        if isinstance(value, str):
            errors.append(
                f"{label} id {component_id!r} exceeds Aspen's 8-character limit; "
                "use an object with a shorter id and the long database name in name"
            )
        else:
            errors.append(
                f"{label}.id must be at most 8 characters for Aspen; "
                "choose a shorter Aspen ID and keep the long database name in .name"
            )
    name = declaration["name"]
    if not name:
        errors.append(f"{label}.name must be a non-empty database name")
    elif any(character.isspace() for character in name):
        errors.append(f"{label}.name must not contain whitespace")
    if "type" in declaration and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", declaration["type"]):
        errors.append(f"{label}.type must be an Aspen component type")
    return declaration


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


_COMPOSITION_BASES = {
    "MOLE-FRAC", "MOLE-FLOW", "MASS-FRAC", "MASS-FLOW", "STDVOL-FRAC", "STDVOL-FLOW",
}


def _unit_token(value: str) -> str:
    return value.strip().upper().replace(" ", "")


def _converted_number(value: Any, kind: str) -> float | None:
    if isinstance(value, dict):
        number = value.get("value")
        unit = value.get("unit")
    else:
        number, unit = value, None
    if not _finite_number(number):
        return None
    if unit is None:
        return float(number)
    unit = _unit_token(unit)
    factors: dict[str, float]
    if kind == "temperature":
        if unit in {"K", "KELVIN"}:
            return float(number)
        if unit in {"C", "°C", "CELSIUS", "DEGC"}:
            return float(number) + 273.15
        if unit in {"F", "°F", "FAHRENHEIT", "DEGF"}:
            return (float(number) - 32) * 5 / 9 + 273.15
        if unit in {"R", "RANKINE"}:
            return float(number) * 5 / 9
    elif kind == "pressure":
        factors = {
            "BAR": 1.0, "KPA": 0.01, "PA": 0.00001, "MPA": 10.0, "ATM": 1.01325,
            "PSI": 0.0689475729, "PSIA": 0.0689475729, "TORR": 0.001333223684,
            "MMHG": 0.001333223684,
        }
        if unit in factors:
            return float(number) * factors[unit]
    elif kind == "volume":
        factors = {"M3": 1.0, "CUM": 1.0, "L": 0.001, "ML": 0.000001}
        if unit in factors:
            return float(number) * factors[unit]
    elif kind == "mass":
        factors = {"KG": 1.0, "G": 0.001, "T": 1000.0, "LB": 0.45359237}
        if unit in factors:
            return float(number) * factors[unit]
    return None


def _unknown_keys(value: dict[str, Any], allowed: set[str], label: str, errors: list[str]) -> None:
    for key in value:
        if key not in allowed:
            errors.append(f"{label} has unsupported field: {key}")


def _collect_ids(items: Any, label: str, errors: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    if not isinstance(items, list):
        return result
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        try:
            item_id = _require_text(item.get("id"), f"{label}[{index}].id")
        except SpecError as exc:
            errors.append(str(exc))
            continue
        folded = _key(item_id)
        if folded in result:
            errors.append(f"duplicate {label} id after case folding: {item_id}")
        else:
            result[folded] = item_id
    return result


def _endpoint(value: Any, label: str) -> tuple[str, str | None, bool]:
    text = _require_text(value, label)
    endpoint_id, separator, port = text.partition(":")
    endpoint_id = endpoint_id.strip()
    if not endpoint_id:
        raise SpecError(f"{label} must include an endpoint id")
    if separator and not port.strip():
        raise SpecError(f"{label} port must be a non-empty string")
    if ":" in port:
        raise SpecError(f"{label} must contain only one port separator")
    return endpoint_id, (port.strip() if separator else None), bool(separator)


def _roles_by_key(spec: Mapping[str, Any]) -> dict[str, str]:
    streams = spec.get("streams") if isinstance(spec.get("streams"), list) else []
    blocks = spec.get("blocks") if isinstance(spec.get("blocks"), list) else []
    stream_ids = {
        _key(item["id"])
        for item in streams
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    block_ids = {
        _key(item["id"])
        for item in blocks
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    producers = {item: 0 for item in stream_ids}
    consumers = {item: 0 for item in stream_ids}
    connections = spec.get("connections") if isinstance(spec.get("connections"), list) else []
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        source = connection.get("from")
        target = connection.get("to")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        source_id = _key(source.partition(":")[0])
        target_id = _key(target.partition(":")[0])
        if source_id in stream_ids and target_id in block_ids:
            consumers[source_id] += 1
        elif source_id in block_ids and target_id in stream_ids:
            producers[target_id] += 1
    roles: dict[str, str] = {}
    for stream_id in stream_ids:
        if producers[stream_id] and consumers[stream_id]:
            roles[stream_id] = "INTERMEDIATE"
        elif producers[stream_id]:
            roles[stream_id] = "PRODUCT"
        elif consumers[stream_id]:
            roles[stream_id] = "FEED"
        else:
            roles[stream_id] = "UNCONNECTED"
    return roles


def stream_roles(spec: Mapping[str, Any]) -> dict[str, str]:
    """Return effective roles keyed by upper-case stream ID."""
    roles = _roles_by_key(spec)
    return {
        item["id"].strip().upper(): (
            "TEAR"
            if isinstance(item.get("role"), str) and item["role"].strip().upper() == "TEAR"
            else roles.get(_key(item["id"]), "UNCONNECTED")
        )
        for item in spec.get("streams", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
    }


def _validate_measurement(value: Any, label: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{label} needs value and unit")
        return
    _unknown_keys(value, {"value", "unit"}, label, errors)
    number = value.get("value")
    if not _finite_number(number):
        errors.append(f"{label}.value must be a finite numeric value")
    unit = value.get("unit")
    if not isinstance(unit, str) or not unit.strip():
        errors.append(f"{label}.unit must be a non-empty string")


def _validate_composition(
    value: Any,
    label: str,
    components: set[str],
    errors: list[str],
    basis: str = "MOLE-FRAC",
    total_flow: Any = None,
) -> None:
    if not isinstance(value, dict) or not value:
        errors.append(f"{label} must be a non-empty object")
        return
    seen: set[str] = set()
    values: list[float] = []
    for component, number in value.items():
        if not isinstance(component, str) or not component.strip():
            errors.append(f"{label} has an invalid component id")
            continue
        folded = _key(component)
        if folded in seen:
            errors.append(f"{label} has duplicate component after case folding: {component}")
        seen.add(folded)
        if folded not in components:
            errors.append(f"{label} has unknown component: {component}")
        if not _finite_number(number):
            errors.append(f"{label} value for {component} must be numeric and finite")
        elif number < 0:
            errors.append(f"{label} value for {component} must be non-negative")
        else:
            values.append(number)
    fraction_bases = {"MOLE-FRAC", "MASS-FRAC", "STDVOL-FRAC"}
    flow_bases = {"MOLE-FLOW", "MASS-FLOW", "STDVOL-FLOW"}
    expected = 1.0 if basis in fraction_bases else total_flow
    if len(values) == len(value) and _finite_number(expected):
        if not math.isclose(math.fsum(values), expected, rel_tol=1e-9, abs_tol=1e-6):
            requirement = "1" if basis in fraction_bases else f"total flow for {basis}"
            errors.append(f"{label} must sum to {requirement}")
    elif basis in flow_bases:
        errors.append(f"{label} requires a finite total flow for {basis}")


def _petroleum_id(value: Any, label: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value.strip()):
        errors.append(f"{label} must be an Aspen identifier without whitespace")
        return ""
    identifier = value.strip().upper()
    if len(identifier) > 8:
        errors.append(f"{label} must be at most 8 characters")
    return identifier


def _curve_point(value: Any, label: str, errors: list[str]) -> tuple[float, float] | None:
    if isinstance(value, dict):
        pct = value.get("pct")
        temperature = value.get("temp", value.get("temperature"))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        pct, temperature = value
    else:
        errors.append(f"{label} must be an object with pct/temp or a two-item array")
        return None
    if not _finite_number(pct) or not 0 <= pct <= 100:
        errors.append(f"{label}.pct must be between 0 and 100")
        return None
    kelvin = _converted_number(temperature, "temperature")
    if kelvin is None:
        errors.append(f"{label}.temp must be a finite temperature measurement")
        return None
    return float(pct), kelvin


def _validate_curve(value: Any, label: str, errors: list[str], *, api: bool = False) -> None:
    if not isinstance(value, list) or len(value) < 2:
        errors.append(f"{label} must contain at least two points")
        return
    points: list[tuple[float, float]] = []
    for index, raw_point in enumerate(value):
        point_label = f"{label}[{index}]"
        if api:
            if isinstance(raw_point, dict):
                pct, datum = raw_point.get("pct"), raw_point.get("api", raw_point.get("value"))
            elif isinstance(raw_point, (list, tuple)) and len(raw_point) == 2:
                pct, datum = raw_point
            else:
                errors.append(f"{point_label} must be an object with pct/api or a two-item array")
                continue
            if not _finite_number(pct) or not 0 <= pct <= 100 or not _finite_number(datum):
                errors.append(f"{point_label} has invalid pct/api values")
                continue
            points.append((float(pct), float(datum)))
        else:
            point = _curve_point(raw_point, point_label, errors)
            if point is not None:
                points.append(point)
    if len(points) != len(value):
        return
    if any(current[0] <= previous[0] for previous, current in pairwise(points)):
        errors.append(f"{label} percentages must be strictly increasing")
    if not api and any(current[1] <= previous[1] for previous, current in pairwise(points)):
        errors.append(f"{label} values must be strictly increasing")


def _validate_cut_ranges(value: Any, label: str, errors: list[str]) -> None:
    records = value if isinstance(value, list) else [value]
    if not records:
        errors.append(f"{label} must not be empty")
        return
    for index, record in enumerate(records):
        record_label = f"{label}[{index}]" if isinstance(value, list) else label
        if not isinstance(record, dict):
            errors.append(f"{record_label} must be an object")
            continue
        _unknown_keys(record, {"lower_temp", "upper_temp", "increment"}, record_label, errors)
        lower = _converted_number(record.get("lower_temp"), "temperature")
        upper = _converted_number(record.get("upper_temp"), "temperature")
        if lower is None or upper is None or lower >= upper:
            errors.append(f"{record_label} requires lower_temp < upper_temp")
        increment = record.get("increment")
        if isinstance(increment, dict):
            increment = increment.get("value")
            unit = _unit_token(record["increment"].get("unit", ""))
            if unit in {"F", "°F", "FAHRENHEIT", "DEGF"} and _finite_number(increment):
                increment = float(increment) * 5 / 9
        if not _finite_number(increment) or increment <= 0:
            errors.append(f"{record_label}.increment must be positive")


def _validate_petroleum_extensions(
    spec: Mapping[str, Any], components: set[str], errors: list[str],
) -> set[str]:
    declared = set(components)
    assay_ids: set[str] = set()

    def claim(identifier: str, label: str) -> bool:
        folded = _key(identifier)
        if folded in declared:
            errors.append(f"duplicate component/assay/blend id after case folding: {identifier}")
            return False
        declared.add(folded)
        return True

    pseudos = spec.get("pseudocomponents", [])
    if not isinstance(pseudos, list):
        errors.append("pseudocomponents must be a list")
        pseudos = []
    for index, pseudo in enumerate(pseudos):
        label = f"pseudocomponents[{index}]"
        if not isinstance(pseudo, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(pseudo, {"id", "nbp", "mw", "api", "sg"}, label, errors)
        identifier = _petroleum_id(pseudo.get("id"), f"{label}.id", errors)
        if identifier:
            claim(identifier, label)
        nbp = _converted_number(pseudo.get("nbp"), "temperature")
        if nbp is None or not 100 <= nbp <= 1500:
            errors.append(f"{label}.nbp must convert to 100..1500 K")
        properties = [key for key in ("mw", "api", "sg") if key in pseudo]
        if not properties:
            errors.append(f"{label} requires at least one of mw, api, or sg")
        if "mw" in pseudo and (not _finite_number(pseudo["mw"]) or pseudo["mw"] <= 0):
            errors.append(f"{label}.mw must be positive")
        if "api" in pseudo and (not _finite_number(pseudo["api"]) or not -50 <= pseudo["api"] <= 150):
            errors.append(f"{label}.api must be between -50 and 150")
        if "sg" in pseudo and (not _finite_number(pseudo["sg"]) or not 0.2 <= pseudo["sg"] <= 3.0):
            errors.append(f"{label}.sg must be between 0.2 and 3.0")

    assays = spec.get("assays", [])
    if not isinstance(assays, list):
        errors.append("assays must be a list")
        assays = []
    for index, assay in enumerate(assays):
        label = f"assays[{index}]"
        if not isinstance(assay, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(
            assay,
            {"id", "curve_type", "api", "sg", "distillation_curve", "api_curve", "light_ends", "cut_ranges"},
            label, errors,
        )
        identifier = _petroleum_id(assay.get("id"), f"{label}.id", errors)
        if identifier:
            claim(identifier, label)
            assay_ids.add(_key(identifier))
        curve_type = assay.get("curve_type")
        if not isinstance(curve_type, str) or curve_type.strip().upper() not in {"TBPLV", "D86", "TBPWT"}:
            errors.append(f"{label}.curve_type must be TBPLV, D86, or TBPWT")
        if ("api" in assay) == ("sg" in assay):
            errors.append(f"{label} requires exactly one of api or sg")
        if "api" in assay and (not _finite_number(assay["api"]) or not -50 <= assay["api"] <= 150):
            errors.append(f"{label}.api must be between -50 and 150")
        if "sg" in assay and (not _finite_number(assay["sg"]) or not 0.2 <= assay["sg"] <= 3.0):
            errors.append(f"{label}.sg must be between 0.2 and 3.0")
        _validate_curve(assay.get("distillation_curve"), f"{label}.distillation_curve", errors)
        if "api_curve" in assay:
            _validate_curve(assay["api_curve"], f"{label}.api_curve", errors, api=True)
        if "light_ends" in assay:
            light_ends = assay["light_ends"]
            if not isinstance(light_ends, dict) or not light_ends:
                errors.append(f"{label}.light_ends must be a non-empty object")
            else:
                total = 0.0
                for component, fraction in light_ends.items():
                    if not isinstance(component, str) or _key(component) not in components:
                        errors.append(f"{label}.light_ends references unknown regular component: {component}")
                    if not _finite_number(fraction) or fraction < 0:
                        errors.append(f"{label}.light_ends.{component} must be non-negative")
                    else:
                        total += fraction
                if total >= 1:
                    errors.append(f"{label}.light_ends fractions must sum to less than 1")
        if "cut_ranges" in assay:
            _validate_cut_ranges(assay["cut_ranges"], f"{label}.cut_ranges", errors)

    blends = spec.get("assay_blends", [])
    if not isinstance(blends, list):
        errors.append("assay_blends must be a list")
        blends = []
    for index, blend in enumerate(blends):
        label = f"assay_blends[{index}]"
        if not isinstance(blend, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(blend, {"id", "assays", "cut_ranges"}, label, errors)
        identifier = _petroleum_id(blend.get("id"), f"{label}.id", errors)
        if identifier:
            claim(identifier, label)
        weights = blend.get("assays")
        if not isinstance(weights, dict) or not weights:
            errors.append(f"{label}.assays must be a non-empty object")
        else:
            values: list[float] = []
            for assay_id, weight in weights.items():
                if not isinstance(assay_id, str) or _key(assay_id) not in assay_ids:
                    errors.append(f"{label}.assays references unknown assay: {assay_id}")
                if not _finite_number(weight) or weight <= 0:
                    errors.append(f"{label}.assays.{assay_id} must be positive")
                else:
                    values.append(float(weight))
            if values and abs(math.fsum(values) - 1.0) > 1e-6:
                errors.append(f"{label}.assays weights must sum to 1 within 1e-6")
        if "cut_ranges" in blend:
            _validate_cut_ranges(blend["cut_ranges"], f"{label}.cut_ranges", errors)
    return declared


def _validate_finite_tree(value: Any, label: str, errors: list[str]) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        errors.append(f"{label} must be finite")
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_finite_tree(item, f"{label}.{key}", errors)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_finite_tree(item, f"{label}[{index}]", errors)


def _validate_parameters(
    block: dict[str, Any],
    block_type: str,
    components: set[str],
    stream_ids: set[str],
    errors: list[str],
    reaction_sets: dict[str, dict[str, Any]] | None = None,
    feed_total: float | None = None,
    output_streams: set[str] | None = None,
    input_streams: set[str] | None = None,
) -> None:
    block_id = block.get("id", "<unknown>")
    label = f"block {block_id} parameters"
    parameters = block.get("parameters", {})
    if not isinstance(parameters, dict):
        errors.append(f"{label} must be an object")
        return
    _validate_finite_tree(parameters, label, errors)
    if block_type not in ALLOWED_BLOCK_TYPES:
        return
    allowed = _PARAMETER_KEYS[block_type]
    seen: set[str] = set()
    normalised: dict[str, Any] = {}
    for key, value in parameters.items():
        if not isinstance(key, str):
            errors.append(f"{label} names must be strings")
            continue
        name = key.strip().upper()
        if name in seen:
            errors.append(f"{label} has duplicate parameter after case folding: {key}")
        seen.add(name)
        normalised[name] = value
        if name not in allowed:
            errors.append(f"{label} has unsupported parameter: {key}")
    if block_type == "DISTL" and "D_OVER_F" in normalised:
        if "D:F" in normalised:
            errors.append(f"{label} accepts only one of D:F or D_OVER_F")
        else:
            normalised["D:F"] = normalised.pop("D_OVER_F")
    for name in allowed & {"TEMP", "PRES", "DUTY", "VFRAC"}:
        if name not in normalised:
            continue
        value = normalised[name]
        if isinstance(value, dict):
            _validate_measurement(value, f"{label}.{name}", errors)
            number = value.get("value")
        else:
            number = value
            if not _finite_number(number):
                errors.append(f"{label}.{name} must be a finite number or measurement")
        if name == "VFRAC" and _finite_number(number) and not 0 <= number <= 1:
            errors.append(f"{label}.VFRAC must be between 0 and 1")
    if block_type == "RSTOIC":
        stoic = normalised.get("STOIC")
        conv = normalised.get("CONV")
        if ("STOIC" in normalised) != ("CONV" in normalised):
            errors.append(f"{label} requires both STOIC and CONV")
        if stoic is not None:
            if not isinstance(stoic, list) or not stoic:
                errors.append(f"{label}.STOIC must be a non-empty list")
            else:
                for index, reaction in enumerate(stoic):
                    reaction_label = f"{label}.STOIC[{index}]"
                    if not isinstance(reaction, dict) or not reaction:
                        errors.append(f"{reaction_label} must be a non-empty component/coefficient object")
                        continue
                    reaction_components: set[str] = set()
                    for component, coefficient in reaction.items():
                        if not isinstance(component, str) or not component.strip():
                            errors.append(f"{reaction_label} has an invalid component id")
                            continue
                        folded = _key(component)
                        if folded in reaction_components:
                            errors.append(f"{reaction_label} has duplicate component: {component}")
                        reaction_components.add(folded)
                        if folded not in components:
                            errors.append(f"{reaction_label} has unknown component: {component}")
                        if not _finite_number(coefficient):
                            errors.append(f"{reaction_label}.{component} must be a finite number")
        if conv is not None:
            if not isinstance(conv, list) or not conv:
                errors.append(f"{label}.CONV must be a non-empty list")
            else:
                for index, conversion in enumerate(conv):
                    conversion_label = f"{label}.CONV[{index}]"
                    if not isinstance(conversion, dict):
                        errors.append(f"{conversion_label} must be an object")
                        continue
                    _unknown_keys(conversion, {"component", "fraction"}, conversion_label, errors)
                    component = conversion.get("component")
                    if not isinstance(component, str) or not component.strip():
                        errors.append(f"{conversion_label}.component must be a non-empty string")
                    elif _key(component) not in components:
                        errors.append(f"{conversion_label} has unknown component: {component}")
                    fraction = conversion.get("fraction")
                    if not _finite_number(fraction):
                        errors.append(f"{conversion_label}.fraction must be a finite number")
                    elif not 0 <= fraction <= 1:
                        errors.append(f"{conversion_label}.fraction must be between 0 and 1")
        if isinstance(stoic, list) and isinstance(conv, list) and len(stoic) != len(conv):
            errors.append(f"{label} STOIC and CONV must describe the same number of reactions")
    if block_type == "FSPLIT":
        split_streams: set[str] = set()
        split_values: dict[str, list[float]] = {"MOLE-FRAC": [], "MOLE-FLOW": []}
        for name in ("MOLE-FRAC", "MOLE-FLOW"):
            if name not in normalised:
                continue
            values = normalised[name]
            if not isinstance(values, dict) or not values:
                errors.append(f"{label}.{name} must be a non-empty stream/value object")
                continue
            for stream_id, number in values.items():
                if not isinstance(stream_id, str) or _key(stream_id) not in stream_ids:
                    errors.append(f"{label}.{name} references unknown stream: {stream_id}")
                    continue
                folded = _key(stream_id)
                if folded in split_streams:
                    errors.append(f"{label} has duplicate split specification for stream: {stream_id}")
                split_streams.add(folded)
                if not _finite_number(number):
                    errors.append(f"{label}.{name}.{stream_id} must be a finite number")
                elif number < 0 or (name == "MOLE-FRAC" and number > 1):
                    errors.append(f"{label}.{name}.{stream_id} is outside its allowed range")
                else:
                    split_values[name].append(number)
        fractions = normalised.get("MOLE-FRAC")
        if isinstance(fractions, dict) and fractions and len(split_values["MOLE-FRAC"]) == len(fractions):
            if math.fsum(split_values["MOLE-FRAC"]) > 1.0 + 1e-12:
                errors.append(f"{label}.MOLE-FRAC must sum to at most 1")
        mole_flows = normalised.get("MOLE-FLOW")
        if (
            feed_total is not None and isinstance(mole_flows, dict) and mole_flows
            and len(split_values["MOLE-FLOW"]) == len(mole_flows)
            and math.fsum(split_values["MOLE-FLOW"]) > feed_total + 1e-9
        ):
            errors.append(f"{label}.MOLE-FLOW must sum to at most total feed flow {feed_total}")
    if block_type in {"DSTWU", "DISTL"}:
        _validate_shortcut_column(block_type, normalised, components, errors)
    if block_type == "HEATX":
        _validate_heatx(block, normalised, errors)
    if block_type == "RADFRAC":
        _validate_radfrac(
            block, normalised, components, set(stream_ids), errors,
            feed_total=feed_total, reaction_sets=reaction_sets or {},
        )
    if block_type in {"RPLUG", "RCSTR"}:
        _validate_kinetic_block(block, normalised, reaction_sets or {}, errors)
    if block_type == "REQUIL" and "TEMP-APPROACH" in normalised:
        approach = normalised["TEMP-APPROACH"]
        if isinstance(approach, Mapping):
            for reaction_number, value in approach.items():
                if isinstance(reaction_number, bool) or not isinstance(reaction_number, int) or reaction_number < 1:
                    errors.append(f"{label}.TEMP-APPROACH keys must be positive reaction numbers")
                _validate_datum(value, f"{label}.TEMP-APPROACH.{reaction_number}", errors)
        elif isinstance(approach, list):
            for index, value in enumerate(approach):
                _validate_datum(value, f"{label}.TEMP-APPROACH[{index}]", errors)
    if block_type in ALLOWED_BLOCK_TYPES:
        try:
            validate_registry_parameters(
                block_type, normalised, components=components, stream_ids=stream_ids,
                output_streams=sorted(output_streams or set()),
                input_streams=sorted(input_streams or set()) if input_streams is not None else None,
            )
        except ValueError as exc:
            errors.append(f"block {block_id} {exc}")
    property_method = block.get("property_method")
    if property_method is not None:
        if not isinstance(property_method, str) or property_method.strip().upper() not in LEGAL_PROPERTY_METHODS:
            errors.append(f"block {block_id}.property_method must be a legal Aspen property method")
    _validate_block_outputs(block, components, errors)


def _validate_datum(value: Any, label: str, errors: list[str]) -> Any:
    if isinstance(value, dict):
        _validate_measurement(value, label, errors)
        return value.get("value")
    if not _finite_number(value):
        errors.append(f"{label} must be a finite number or measurement")
        return None
    return value


def _validate_block_outputs(block: dict[str, Any], components: set[str], errors: list[str]) -> None:
    outputs = block.get("outputs")
    if outputs is None:
        return
    block_id = block.get("id", "<unknown>")
    if not isinstance(outputs, dict):
        errors.append(f"block {block_id} outputs must be an object")
        return
    for metric, declaration in outputs.items():
        if not isinstance(metric, str) or not metric.strip():
            errors.append(f"block {block_id} outputs has an invalid metric name")
            continue
        _validate_results([declaration], errors, components)
        if isinstance(declaration, dict) and isinstance(declaration.get("path"), str):
            path = declaration["path"].strip()
            if path.casefold().startswith("derived:"):
                continue
            if str(block_id).strip().casefold() not in path.casefold():
                errors.append(f"block {block_id} output {metric} path must reference the same block")


def _validate_heatx(block: dict[str, Any], parameters: dict[str, Any], errors: list[str]) -> None:
    block_id = block.get("id", "<unknown>")
    label = f"HEATX block {block_id} parameters"
    for key in ("CALC-TYPE", "SPEC", "VALUE", "PRES-HOT", "PRES-COLD"):
        if key not in parameters:
            errors.append(f"{label}.{key} is required")
    calc_type = parameters.get("CALC-TYPE")
    if calc_type not in {"DESIGN", "RATING"}:
        errors.append(f"{label}.CALC-TYPE must be DESIGN or RATING")
    if parameters.get("SPEC") not in {"T-HOT", "T-COLD", "DUTY", "VFRAC-HOT", "VFRAC-COLD"}:
        errors.append(f"{label}.SPEC is unsupported")
    if calc_type == "DESIGN" and parameters.get("SPEC") in {"T-HOT", "T-COLD"}:
        errors.append(f"{label}.DESIGN with {parameters.get('SPEC')} is not supported; use DUTY or RATING with AREA")
    for key in ("VALUE", "PRES-HOT", "PRES-COLD", "MIN-TAPP", "AREA"):
        if key in parameters:
            _validate_datum(parameters[key], f"{label}.{key}", errors)
    if calc_type == "RATING" and "AREA" not in parameters:
        errors.append(f"{label}.AREA is required for RATING")
    if parameters.get("U-OPTION") not in {None, "PHASE"}:
        errors.append(f"{label}.U-OPTION is unsupported")
    if parameters.get("F-OPTION") not in {None, "CONSTANT"}:
        errors.append(f"{label}.F-OPTION is unsupported")
    if parameters.get("CALC-METHOD") not in {None, "SHORTCUT"}:
        errors.append(f"{label}.CALC-METHOD is unsupported")
    outputs = block.get("outputs")
    if not isinstance(outputs, dict):
        errors.append(f"HEATX block {block_id} outputs are required")
        return
    output_keys = {str(key).strip().upper() for key in outputs}
    for metric in ("DUTY", "LMTD", "MIN_TAPP"):
        if metric not in output_keys:
            errors.append(f"HEATX block {block_id} outputs.{metric} is required")


def _stage_records(
    value: Any,
    label: str,
    stream_ids: set[str],
    nstage: Any,
    errors: list[str],
    *,
    products: bool,
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        errors.append(f"{label} must be a non-empty list")
        return []
    records = []
    for index, record in enumerate(value):
        record_label = f"{label}[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{record_label} must be an object")
            continue
        allowed = {"stream", "stage", "phase"} if products else {"stream", "stage", "on_stage"}
        _unknown_keys(record, allowed, record_label, errors)
        stream_id = record.get("stream")
        if not isinstance(stream_id, str) or _key(stream_id) not in stream_ids:
            errors.append(f"{record_label}.stream references unknown stream: {stream_id}")
        stage = record.get("stage")
        if isinstance(stage, bool) or not isinstance(stage, int) or not isinstance(nstage, int) or not 1 <= stage <= nstage:
            errors.append(f"{record_label}.stage must be between 1 and NSTAGE")
        if products and record.get("phase") not in {"V", "L", "W"}:
            errors.append(f"{record_label}.phase must be V, L, or W")
        if not products and "on_stage" in record and not isinstance(record["on_stage"], bool):
            errors.append(f"{record_label}.on_stage must be boolean")
        records.append(record)
    return records


def _validate_shortcut_column(
    block_type: str, parameters: dict[str, Any], components: set[str], errors: list[str],
) -> None:
    label = f"{block_type} parameters"
    if block_type == "DSTWU":
        required = {"LIGHTKEY", "RECOVL", "HEAVYKEY", "RECOVH", "PTOP", "PBOT"}
        for key in sorted(required - set(parameters)):
            errors.append(f"{label}.{key} is required")
        if len(set(parameters) & {"NSTAGE", "RR"}) != 1:
            errors.append(f"{label} requires exactly one of NSTAGE or RR")
        if "NSTAGE" in parameters and (
            isinstance(parameters["NSTAGE"], bool) or not isinstance(parameters["NSTAGE"], int)
            or parameters["NSTAGE"] < 2
        ):
            errors.append(f"{label}.NSTAGE must be an integer >= 2")
        if "RR" in parameters:
            reflux = parameters["RR"]
            if not _finite_number(reflux) or reflux == 0 or -1 <= reflux < 0:
                errors.append(f"{label}.RR must be > 0 or < -1")
        light = parameters.get("LIGHTKEY")
        heavy = parameters.get("HEAVYKEY")
        if not isinstance(light, str) or _key(light) not in components:
            errors.append(f"{label}.LIGHTKEY must reference a declared component")
        if not isinstance(heavy, str) or _key(heavy) not in components:
            errors.append(f"{label}.HEAVYKEY must reference a declared component")
        if isinstance(light, str) and isinstance(heavy, str) and _key(light) == _key(heavy):
            errors.append(f"{label}.LIGHTKEY and HEAVYKEY must differ")
        recover_l = parameters.get("RECOVL")
        recover_h = parameters.get("RECOVH")
        if not _finite_number(recover_l) or not 0 < recover_l < 1:
            errors.append(f"{label}.RECOVL must be between 0 and 1")
        if not _finite_number(recover_h) or not 0 <= recover_h < (recover_l if _finite_number(recover_l) else 0):
            errors.append(f"{label}.RECOVH must satisfy 0 <= RECOVH < RECOVL")
        if "OPT-NTRR" in parameters and str(parameters["OPT-NTRR"]).strip().upper() != "RR":
            errors.append(f"{label}.OPT-NTRR must be RR when specified")
    else:
        for key in ("NSTAGE", "FEED-LOC", "RR", "PTOP", "PBOT", "D:F"):
            if key not in parameters:
                errors.append(f"{label}.{key} is required")
        nstage = parameters.get("NSTAGE")
        feed_loc = parameters.get("FEED-LOC")
        if isinstance(nstage, bool) or not isinstance(nstage, int) or nstage < 3:
            errors.append(f"{label}.NSTAGE must be an integer >= 3")
        if isinstance(feed_loc, bool) or not isinstance(feed_loc, int) or not 1 < feed_loc < (nstage if isinstance(nstage, int) else 0):
            errors.append(f"{label}.FEED-LOC must satisfy 1 < FEED-LOC < NSTAGE")
        reflux = parameters.get("RR")
        if not _finite_number(reflux) or reflux <= 0:
            errors.append(f"{label}.RR must be > 0")
        ratio = parameters.get("D:F")
        if not _finite_number(ratio) or not 0 < ratio < 1:
            errors.append(f"{label}.D:F must be between 0 and 1")
    ptop = _converted_number(parameters.get("PTOP"), "pressure")
    pbot = _converted_number(parameters.get("PBOT"), "pressure")
    if ptop is None or pbot is None or not 0 < ptop <= pbot:
        errors.append(f"{label} requires 0 < PTOP <= PBOT")


def _validate_radfrac_reactions(
    block: dict[str, Any], parameters: dict[str, Any],
    reaction_sets: dict[str, dict[str, Any]], errors: list[str],
) -> None:
    label = f"RADFRAC block {block.get('id', '<unknown>')} parameters"
    nstage = parameters.get("NSTAGE")
    reactions = parameters.get("REAC-STAGES", [])
    holdups = parameters.get("HOLD-UP", [])
    if not isinstance(reactions, list):
        errors.append(f"{label}.REAC-STAGES must be a list")
        reactions = []
    if not isinstance(holdups, list):
        errors.append(f"{label}.HOLD-UP must be a list")
        holdups = []
    covered: set[int] = set()
    for index, record in enumerate(holdups):
        record_label = f"{label}.HOLD-UP[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{record_label} must be an object")
            continue
        _unknown_keys(record, {"stage1", "stage2", "basis", "value"}, record_label, errors)
        stage1, stage2 = record.get("stage1"), record.get("stage2")
        if (
            isinstance(stage1, bool) or not isinstance(stage1, int)
            or isinstance(stage2, bool) or not isinstance(stage2, int)
            or not isinstance(nstage, int) or not 1 <= stage1 <= stage2 <= nstage
        ):
            errors.append(f"{record_label} requires 1 <= stage1 <= stage2 <= NSTAGE")
        else:
            covered.update(range(stage1, stage2 + 1))
        if record.get("basis") not in {"VOL", "MASS"}:
            errors.append(f"{record_label}.basis must be VOL or MASS")
            continue
        kind = "volume" if record["basis"] == "VOL" else "mass"
        value = _converted_number(record.get("value"), kind)
        if value is None or value <= 0:
            errors.append(f"{record_label}.value must be a positive SI {kind} measurement")
    for index, record in enumerate(reactions):
        record_label = f"{label}.REAC-STAGES[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{record_label} must be an object")
            continue
        _unknown_keys(record, {"stage1", "stage2", "reaction_set"}, record_label, errors)
        stage1, stage2 = record.get("stage1"), record.get("stage2")
        if (
            isinstance(stage1, bool) or not isinstance(stage1, int)
            or isinstance(stage2, bool) or not isinstance(stage2, int)
            or not isinstance(nstage, int) or not 1 <= stage1 <= stage2 <= nstage
        ):
            errors.append(f"{record_label} requires 1 <= stage1 <= stage2 <= NSTAGE")
            continue
        reaction_id = record.get("reaction_set")
        reaction_set = reaction_sets.get(_key(reaction_id)) if isinstance(reaction_id, str) else None
        if reaction_set is None or reaction_set.get("type") != "REAC-DIST":
            errors.append(f"{record_label}.reaction_set references unknown REAC-DIST set: {reaction_id}")
            continue
        if any(reaction.get("reaction_type", "KINETIC") == "KINETIC" for reaction in reaction_set["reactions"]):
            missing = sorted(set(range(stage1, stage2 + 1)) - covered)
            if missing:
                errors.append(f"{record_label} kinetic reaction stages lack HOLD-UP coverage: {missing}")


def _validate_radfrac(
    block: dict[str, Any],
    parameters: dict[str, Any],
    components: set[str],
    stream_ids: set[str],
    errors: list[str],
    feed_total: float | None = None,
    reaction_sets: dict[str, dict[str, Any]] | None = None,
) -> None:
    block_id = block.get("id", "<unknown>")
    label = f"RADFRAC block {block_id} parameters"
    for key in ("NSTAGE", "ALGORITHM", "MAXOL", "CONDENSER", "REBOILER", "FEEDS", "PRODUCTS", "PRESSURE"):
        if key not in parameters:
            errors.append(f"{label}.{key} is required")
    nstage = parameters.get("NSTAGE")
    if isinstance(nstage, bool) or not isinstance(nstage, int) or nstage < 2:
        errors.append(f"{label}.NSTAGE must be an integer >= 2")
    if parameters.get("ALGORITHM") != "STANDARD":
        errors.append(f"{label}.ALGORITHM must be STANDARD")
    iterations = parameters.get("MAXOL")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations <= 0:
        errors.append(f"{label}.MAXOL must be a positive integer")
    if parameters.get("DAMPING", "NONE") != "NONE":
        errors.append(f"{label}.DAMPING must be NONE")
    condenser = parameters.get("CONDENSER")
    reboiler = parameters.get("REBOILER")
    if condenser not in {"NONE", "TOTAL", "PARTIAL-V", "PARTIAL-V-L"}:
        errors.append(f"{label}.CONDENSER is unsupported")
    if reboiler not in {"NONE", "KETTLE", "THERMOSYPHON"}:
        errors.append(f"{label}.REBOILER is unsupported")
    feeds = _stage_records(parameters.get("FEEDS"), f"{label}.FEEDS", stream_ids, nstage, errors, products=False)
    products = _stage_records(parameters.get("PRODUCTS"), f"{label}.PRODUCTS", stream_ids, nstage, errors, products=True)
    stage_one = [record for record in products if record.get("stage") == 1]
    if condenser == "PARTIAL-V" and (len(stage_one) != 1 or stage_one[0].get("phase") != "V"):
        errors.append(f"{label} PARTIAL-V requires exactly one stage-1 vapor product")
    if condenser == "TOTAL" and (len(stage_one) != 1 or stage_one[0].get("phase") != "L"):
        errors.append(f"{label} TOTAL requires exactly one stage-1 liquid product")
    if condenser == "NONE" and not any(record.get("stage") == 1 for record in feeds):
        errors.append(f"{label} CONDENSER=NONE requires a stage-1 feed")
    pressure = parameters.get("PRESSURE")
    if not isinstance(pressure, list) or not pressure:
        errors.append(f"{label}.PRESSURE must be a non-empty list")
    else:
        stages: set[int] = set()
        for index, record in enumerate(pressure):
            pressure_label = f"{label}.PRESSURE[{index}]"
            if not isinstance(record, dict):
                errors.append(f"{pressure_label} must be an object")
                continue
            _unknown_keys(record, {"stage", "value", "unit"}, pressure_label, errors)
            stage = record.get("stage")
            if isinstance(stage, bool) or not isinstance(stage, int) or not isinstance(nstage, int) or not 1 <= stage <= nstage:
                errors.append(f"{pressure_label}.stage is invalid")
            elif stage in stages:
                errors.append(f"{pressure_label}.stage is duplicated")
            else:
                stages.add(stage)
            _validate_measurement({"value": record.get("value"), "unit": record.get("unit")}, pressure_label, errors)
        if 1 not in stages:
            errors.append(f"{label}.PRESSURE requires stage 1")
    col_specs = parameters.get("COL-SPECS", {})
    if not isinstance(col_specs, dict):
        errors.append(f"{label}.COL-SPECS must be an object")
        col_specs = {}
    operating_keys = {
        "MOLE-B", "MOLE-D", "MASS-D", "MASS-B", "MOLE-RR", "MASS-RR",
        "MOLE-BR", "MASS-BR", "D:F", "B:F", "Q1", "QN",
    }
    allowed_col_specs = operating_keys | {"DP-STAGE", "DP-COL"}
    for key, value in col_specs.items():
        if key not in allowed_col_specs:
            errors.append(f"{label}.COL-SPECS has unsupported key: {key}")
            continue
        number = _validate_datum(value, f"{label}.COL-SPECS.{key}", errors)
        if _finite_number(number):
            if key in {"D:F", "B:F"} and not 0 <= number <= 1:
                errors.append(f"{label}.COL-SPECS.{key} must be between 0 and 1")
            elif key not in {"Q1", "QN", "D:F", "B:F"} and number < 0:
                errors.append(f"{label}.COL-SPECS.{key} must be non-negative")
    expected_dof = int(condenser != "NONE") + int(reboiler != "NONE")
    actual_dof = len(set(col_specs) & operating_keys)
    if actual_dof != expected_dof:
        count_word = {0: "zero", 1: "one", 2: "two"}[expected_dof]
        errors.append(f"{label}.COL-SPECS requires {count_word} operating specifications for the configured condenser/reboiler degrees of freedom")
    specs = parameters.get("SPECS", [])
    varies = parameters.get("VARIES", [])
    if not isinstance(specs, list):
        errors.append(f"{label}.SPECS must be a list")
        specs = []
    if not isinstance(varies, list):
        errors.append(f"{label}.VARIES must be a list")
        varies = []
    spec_ids: set[int] = set()
    for index, record in enumerate(specs):
        spec_label = f"{label}.SPECS[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{spec_label} must be an object")
            continue
        _unknown_keys(record, {"id", "type", "value", "components", "streams", "stage"}, spec_label, errors)
        record_id = record.get("id")
        if isinstance(record_id, bool) or not isinstance(record_id, int) or record_id <= 0:
            errors.append(f"{spec_label}.id must be a positive integer")
        else:
            spec_ids.add(record_id)
        spec_type = record.get("type")
        fraction_types = {"MOLE-FRAC", "MASS-FRAC", "MOLE-RECOV", "MASS-RECOV"}
        flow_types = {"MOLE-FLOW", "MASS-FLOW"}
        if spec_type not in fraction_types | flow_types | {"TEMP"}:
            errors.append(f"{spec_label}.type is unsupported")
        if spec_type == "TEMP":
            stage = record.get("stage")
            if isinstance(stage, bool) or not isinstance(stage, int) or not isinstance(nstage, int) or not 1 <= stage <= nstage:
                errors.append(f"{spec_label}.stage must be between 1 and NSTAGE")
            if "components" in record or "streams" in record:
                errors.append(f"{spec_label} TEMP does not accept components or streams")
            _validate_datum(record.get("value"), f"{spec_label}.value", errors)
        else:
            if "stage" in record:
                errors.append(f"{spec_label}.stage is only valid for TEMP")
            value = _validate_datum(record.get("value"), f"{spec_label}.value", errors)
            if spec_type in fraction_types and _finite_number(value) and not 0 <= value <= 1:
                errors.append(f"{spec_label}.value must be between 0 and 1")
            if spec_type in flow_types and _finite_number(value) and value < 0:
                errors.append(f"{spec_label}.value must be non-negative")
            for field, declared in (("components", components), ("streams", stream_ids)):
                values = record.get(field)
                if not isinstance(values, list) or not values:
                    errors.append(f"{spec_label}.{field} must be a non-empty list")
                    continue
                seen: set[str] = set()
                for item in values:
                    if not isinstance(item, str) or _key(item) not in declared:
                        errors.append(f"{spec_label}.{field} references unknown value: {item}")
                    elif _key(item) in seen:
                        errors.append(f"{spec_label}.{field} has duplicate value: {item}")
                    else:
                        seen.add(_key(item))
    vary_ids: set[int] = set()
    for index, record in enumerate(varies):
        vary_label = f"{label}.VARIES[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{vary_label} must be an object")
            continue
        _unknown_keys(record, {"id", "variable", "lower", "upper"}, vary_label, errors)
        record_id = record.get("id")
        if isinstance(record_id, bool) or not isinstance(record_id, int) or record_id <= 0:
            errors.append(f"{vary_label}.id must be a positive integer")
        else:
            vary_ids.add(record_id)
        variable = record.get("variable")
        if variable not in {
            "MOLE-B", "MOLE-D", "MASS-D", "MASS-B", "MOLE-RR", "MASS-RR",
            "MOLE-BR", "MASS-BR", "D:F", "B:F", "Q1", "QN",
        }:
            errors.append(f"{vary_label}.variable is unsupported")
        elif variable not in col_specs:
            errors.append(f"{vary_label}.variable must have an initial COL-SPECS value")
        lower, upper = record.get("lower"), record.get("upper")
        if not _finite_number(lower) or not _finite_number(upper) or lower >= upper:
            errors.append(f"{vary_label} limits must be finite and lower < upper")
    if spec_ids != vary_ids:
        errors.append(f"{label} SPECS and VARIES must have matching ids")
    if feed_total is not None:
        for key in ("MOLE-B", "MOLE-D"):
            value = col_specs.get(key)
            if _finite_number(value) and value > feed_total:
                errors.append(f"{label}.COL-SPECS.{key}={value} exceeds total feed flow {feed_total}")
        for record in varies:
            if record.get("variable") in {"MOLE-B", "MOLE-D"}:
                upper = record.get("upper")
                if _finite_number(upper) and upper > feed_total:
                    errors.append(f"{label}.VARIES.upper={upper} exceeds total feed flow {feed_total}")
    _validate_radfrac_reactions(block, parameters, reaction_sets or {}, errors)


def _validate_result_component(result: dict[str, Any], components: set[str], label: str, errors: list[str]) -> None:
    path = result.get("path")
    if not isinstance(path, str):
        return
    parts = path.strip().strip("\\").split("\\")
    if len(parts) != 7:
        return
    if parts[0].casefold() != "data" or parts[1].casefold() != "streams" or parts[3].casefold() != "output":
        return
    if parts[4].strip().upper() not in {"MOLEFLOW", "MASSFLOW", "MOLEFRAC", "MASSFRAC", "MOLECONC", "MASSCONC"}:
        return
    component = parts[-1]
    if _key(component) not in components:
        errors.append(f"{label}.path has unknown component: {component}")


def _validate_results(value: Any, errors: list[str], components: set[str] | None = None) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        errors.append("results must be a list")
        return
    for index, result in enumerate(value):
        label = f"results[{index}]"
        if not isinstance(result, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(result, _RESULT_KEYS, label, errors)
        for key in _RESULT_KEYS - {"streams"}:
            if key not in result:
                errors.append(f"{label}.{key} is required")
        if "path" in result and (not isinstance(result["path"], str) or not result["path"].strip()):
            errors.append(f"{label}.path must be a non-empty string")
        if "unit" in result and (not isinstance(result["unit"], str) or not result["unit"].strip()):
            errors.append(f"{label}.unit must be a non-empty string")
        comparator = result.get("comparator")
        if not isinstance(comparator, str) or comparator.strip().upper() not in RESULT_COMPARATORS:
            errors.append(f"{label}.comparator is unsupported")
        if "value" in result and not _finite_number(result["value"]):
            errors.append(f"{label}.value must be finite and numeric")
        if "tolerance" in result:
            tolerance = result["tolerance"]
            if not _finite_number(tolerance) or tolerance < 0:
                errors.append(f"{label}.tolerance must be a non-negative finite number")
        if "required" in result and not isinstance(result["required"], bool):
            errors.append(f"{label}.required must be boolean")
        if isinstance(result.get("path"), str) and result["path"].casefold().startswith("derived:heatx:"):
            streams = result.get("streams")
            if not isinstance(streams, dict):
                errors.append(f"{label}.streams is required for HeatX derived metrics")
            else:
                for stream_role in ("hot_in", "hot_out", "cold_in", "cold_out"):
                    stream_id = streams.get(stream_role)
                    if not isinstance(stream_id, str) or not stream_id.strip():
                        errors.append(f"{label}.streams.{stream_role} is required")
        if components is not None:
            _validate_result_component(result, components, label, errors)


def _component_powers(value: Any, components: set[str], label: str, errors: list[str]) -> set[str]:
    if not isinstance(value, dict) or not value:
        errors.append(f"{label} must be a non-empty component/exponent object")
        return set()
    result: set[str] = set()
    for component, exponent in value.items():
        if not isinstance(component, str) or _key(component) not in components:
            errors.append(f"{label} has unknown component: {component}")
            continue
        folded = _key(component)
        if folded in result:
            errors.append(f"{label} has duplicate component: {component}")
        result.add(folded)
        if not _finite_number(exponent):
            errors.append(f"{label}.{component} must be finite")
    return result


def _validate_equilibrium(value: Any, label: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{label} must be an object")
        return
    _unknown_keys(value, {"A", "B", "C", "D"}, label, errors)
    for coefficient in ("A", "B", "C", "D"):
        if coefficient not in value or not _finite_number(value[coefficient]):
            errors.append(f"{label}.{coefficient} must be present and finite")


def _validate_reacdist_reaction(
    reaction: dict[str, Any], components: set[str], label: str, errors: list[str],
) -> None:
    _unknown_keys(
        reaction,
        {"reaction_type", "phase", "concentration_basis", "stoichiometry", "exponents",
         "pre_exponential", "activation_energy", "equilibrium"},
        label, errors,
    )
    reaction_type = reaction.get("reaction_type", "KINETIC")
    if reaction_type not in {"KINETIC", "EQUIL"}:
        errors.append(f"{label}.reaction_type must be KINETIC or EQUIL")
    if reaction.get("phase", "L") not in {"L", "V"}:
        errors.append(f"{label}.phase must be L or V")
    if reaction.get("concentration_basis", "MOLARITY") not in {"MOLARITY", "MOLE-FRAC"}:
        errors.append(f"{label}.concentration_basis must be MOLARITY or MOLE-FRAC")
    stoichiometry = reaction.get("stoichiometry")
    coefficients: list[float] = []
    if not isinstance(stoichiometry, dict) or not stoichiometry:
        errors.append(f"{label}.stoichiometry must be a non-empty object")
    else:
        for component, coefficient in stoichiometry.items():
            if not isinstance(component, str) or _key(component) not in components:
                errors.append(f"{label}.stoichiometry has unknown component: {component}")
            if not _finite_number(coefficient) or coefficient == 0:
                errors.append(f"{label}.stoichiometry.{component} must be finite and non-zero")
            else:
                coefficients.append(float(coefficient))
        if coefficients and (not any(value < 0 for value in coefficients) or not any(value > 0 for value in coefficients)):
            errors.append(f"{label}.stoichiometry needs reactants and products")
    if "exponents" in reaction:
        exponents = _component_powers(reaction["exponents"], components, f"{label}.exponents", errors)
        if isinstance(stoichiometry, dict) and exponents != {_key(item) for item in stoichiometry}:
            errors.append(f"{label}.exponents must cover exactly the stoichiometry components")
    if reaction_type == "KINETIC":
        if not _finite_number(reaction.get("pre_exponential")) or reaction["pre_exponential"] <= 0:
            errors.append(f"{label}.pre_exponential must be positive for KINETIC reactions")
        _validate_measurement(reaction.get("activation_energy"), f"{label}.activation_energy", errors)
    else:
        if "equilibrium" not in reaction:
            errors.append(f"{label}.equilibrium is required for EQUIL reactions")
        else:
            _validate_equilibrium(reaction["equilibrium"], f"{label}.equilibrium", errors)


def _validate_reactions(value: Any, components: set[str], errors: list[str]) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    if not isinstance(value, list):
        errors.append("reactions must be a list")
        return {}
    reaction_sets: dict[str, dict[str, Any]] = {}
    for set_index, reaction_set in enumerate(value):
        set_label = f"reactions[{set_index}]"
        if not isinstance(reaction_set, dict):
            errors.append(f"{set_label} must be an object")
            continue
        _unknown_keys(reaction_set, {"id", "type", "reactions"}, set_label, errors)
        set_id = reaction_set.get("id")
        if not isinstance(set_id, str) or not set_id.strip():
            errors.append(f"{set_label}.id is required")
            continue
        folded_id = _key(set_id)
        if folded_id in reaction_sets:
            errors.append(f"duplicate reaction set id: {set_id}")
            continue
        reaction_type = reaction_set.get("type")
        if not isinstance(reaction_type, str) or reaction_type.strip().upper() not in {"POWERLAW", "LHHW", "REAC-DIST"}:
            errors.append(f"{set_label}.type must be POWERLAW, LHHW, or REAC-DIST")
            continue
        reaction_type = reaction_type.strip().upper()
        reactions = reaction_set.get("reactions")
        if not isinstance(reactions, list) or not reactions:
            errors.append(f"{set_label}.reactions is required and must be non-empty")
            continue
        reaction_sets[folded_id] = {"id": set_id, "type": reaction_type, "reactions": reactions}
        for reaction_index, reaction in enumerate(reactions):
            label = f"{set_label}.reactions[{reaction_index}]"
            if not isinstance(reaction, dict):
                errors.append(f"{label} must be an object")
                continue
            if reaction_type == "REAC-DIST":
                _validate_reacdist_reaction(reaction, components, label, errors)
                continue
            common = {
                "phase", "concentration_basis", "pressure_unit", "rate_unit",
                "pre_exponential", "activation_energy", "t_reference", "stoichiometry",
            }
            specific = {"exponents"} if reaction_type == "POWERLAW" else {
                "forward_exponents", "reverse_exponents", "forward_equilibrium", "reverse_equilibrium",
            }
            unsupported = {"adsorption", "adsorption_power", "adsorption_terms"}
            _unknown_keys(reaction, common | specific | unsupported, label, errors)
            for key in (common | specific) - {"pressure_unit"}:
                if key not in reaction:
                    errors.append(f"{label}.{key} is required")
            for key in unsupported & set(reaction):
                errors.append(f"{label}.{key} is unsupported adsorption input")
            if reaction.get("phase") not in {"V", "L"}:
                errors.append(f"{label}.phase must be V or L")
            basis = reaction.get("concentration_basis")
            if basis not in {"PARTIALPRES", "MOLECONC", "MOLARITY"}:
                errors.append(f"{label}.concentration_basis is unsupported")
            if basis == "PARTIALPRES" and reaction.get("pressure_unit") not in {"N/SQM"}:
                errors.append(f"{label}.pressure_unit must be N/SQM for the verified SI reaction contract")
            if basis == "MOLECONC" and "pressure_unit" in reaction:
                errors.append(f"{label}.pressure_unit is not valid for MOLECONC")
            if reaction.get("rate_unit") not in {"KMOL/CUM-S", "KMOL/KG-S"}:
                errors.append(f"{label}.rate_unit is unsupported")
            if not _finite_number(reaction.get("pre_exponential")) or reaction["pre_exponential"] < 0:
                errors.append(f"{label}.pre_exponential must be a non-negative finite number")
            for key in ("activation_energy", "t_reference"):
                if key in reaction:
                    _validate_measurement(reaction[key], f"{label}.{key}", errors)
            stoichiometry = reaction.get("stoichiometry")
            stoich_components: set[str] = set()
            if not isinstance(stoichiometry, dict) or not stoichiometry:
                errors.append(f"{label}.stoichiometry must be a non-empty object")
            else:
                coefficients = []
                for component, coefficient in stoichiometry.items():
                    if not isinstance(component, str) or _key(component) not in components:
                        errors.append(f"{label}.stoichiometry has unknown component: {component}")
                        continue
                    folded = _key(component)
                    if folded in stoich_components:
                        errors.append(f"{label}.stoichiometry has duplicate component: {component}")
                    stoich_components.add(folded)
                    if not _finite_number(coefficient) or coefficient == 0:
                        errors.append(f"{label}.stoichiometry.{component} must be finite and non-zero")
                    else:
                        coefficients.append(coefficient)
                if coefficients and (not any(value < 0 for value in coefficients) or not any(value > 0 for value in coefficients)):
                    errors.append(f"{label}.stoichiometry needs reactants and products")
            if reaction_type == "POWERLAW":
                exponent_components = _component_powers(reaction.get("exponents"), components, f"{label}.exponents", errors)
                if exponent_components != stoich_components:
                    errors.append(f"{label}.exponents must cover exactly the stoichiometry components")
            else:
                forward = _component_powers(reaction.get("forward_exponents"), components, f"{label}.forward_exponents", errors)
                reverse = _component_powers(reaction.get("reverse_exponents"), components, f"{label}.reverse_exponents", errors)
                if forward != stoich_components or reverse != stoich_components:
                    errors.append(f"{label} driving-force exponents must cover exactly the stoichiometry components")
                _validate_equilibrium(reaction.get("forward_equilibrium"), f"{label}.forward_equilibrium", errors)
                _validate_equilibrium(reaction.get("reverse_equilibrium"), f"{label}.reverse_equilibrium", errors)
    return reaction_sets


def _validate_kinetic_block(
    block: dict[str, Any],
    parameters: dict[str, Any],
    reaction_sets: dict[str, dict[str, Any]],
    errors: list[str],
) -> None:
    block_id = block.get("id", "<unknown>")
    block_type = block.get("type", "").strip().upper()
    label = f"{block_type} block {block_id} parameters"
    required = {"TYPE", "LENGTH", "DIAM", "NTUBE", "PHASE", "CAT-PRESENT", "REACTION_SET"} if block_type == "RPLUG" else {
        "VOL", "TEMP", "PRES", "NPHASE", "PHASE", "REACTION_SET",
    }
    for key in required:
        if key not in parameters:
            errors.append(f"{label}.{key} is required")
    if block_type == "RPLUG":
        if parameters.get("TYPE") not in {"ADIABATIC", "T-SPEC"}:
            errors.append(f"{label}.TYPE must be ADIABATIC or T-SPEC")
        for key in ("LENGTH", "DIAM", "PRES", "CAT-RHO"):
            if key in parameters:
                value = _validate_datum(parameters[key], f"{label}.{key}", errors)
                if _finite_number(value) and value <= 0:
                    errors.append(f"{label}.{key} must be positive")
        if "PDROP" in parameters:
            value = _validate_datum(parameters["PDROP"], f"{label}.PDROP", errors)
            if _finite_number(value) and value < 0:
                errors.append(f"{label}.PDROP must be non-negative")
        if parameters.get("TYPE") == "T-SPEC":
            if "TEMP" in parameters and "T-SPEC" in parameters:
                errors.append(f"{label} accepts either TEMP or a T-SPEC profile, not both")
            if "TEMP" in parameters:
                _validate_datum(parameters["TEMP"], f"{label}.TEMP", errors)
            elif "T-SPEC" not in parameters:
                errors.append(f"{label} TYPE=T-SPEC requires TEMP or T-SPEC")
            if "T-SPEC" in parameters:
                profile = parameters["T-SPEC"]
                if not isinstance(profile, list) or not profile:
                    errors.append(f"{label}.T-SPEC must be a non-empty list")
                else:
                    locations = []
                    for index, point in enumerate(profile):
                        point_label = f"{label}.T-SPEC[{index}]"
                        if not isinstance(point, dict):
                            errors.append(f"{point_label} must be an object")
                            continue
                        _unknown_keys(point, {"location", "temp"}, point_label, errors)
                        location = point.get("location")
                        if not _finite_number(location) or not 0 <= location <= 1:
                            errors.append(f"{point_label}.location must be between 0 and 1")
                        else:
                            locations.append(location)
                        _validate_datum(point.get("temp"), f"{point_label}.temp", errors)
                    if locations and (len(locations) != len(set(locations)) or locations != sorted(locations)):
                        errors.append(f"{label}.T-SPEC locations must be unique and increasing")
        iterations = parameters.get("NTUBE")
        if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 2:
            errors.append(f"{label}.NTUBE must be an integer >= 2 on the verified V15 input contract")
        if parameters.get("CAT-PRESENT") not in {"YES", "NO"}:
            errors.append(f"{label}.CAT-PRESENT must be YES or NO")
    else:
        for key in ("VOL", "TEMP", "PRES"):
            if key in parameters:
                _validate_datum(parameters[key], f"{label}.{key}", errors)
        if parameters.get("NPHASE") not in {1, 2}:
            errors.append(f"{label}.NPHASE must be 1 or 2")
        if parameters.get("NPHASE") == 2 and "PHASE-VOL-FR" not in parameters:
            errors.append(f"{label}.PHASE-VOL-FR is required for NPHASE=2")
        if "PHASE-VOL-FR" in parameters:
            fraction = parameters["PHASE-VOL-FR"]
            if not _finite_number(fraction) or not 0 < fraction <= 1:
                errors.append(f"{label}.PHASE-VOL-FR must be in (0, 1]")
    phase = parameters.get("PHASE")
    if phase not in {"V", "L"}:
        errors.append(f"{label}.PHASE must be V or L")
    set_id = parameters.get("REACTION_SET")
    reaction_set = reaction_sets.get(_key(set_id)) if isinstance(set_id, str) else None
    if reaction_set is None:
        errors.append(f"{label}.REACTION_SET references unknown reaction set: {set_id}")
        return
    if any(reaction.get("phase") != phase for reaction in reaction_set["reactions"]):
        errors.append(f"{label}.PHASE does not match reaction set {set_id} phase")
    mass_basis = any(reaction.get("rate_unit") == "KMOL/KG-S" for reaction in reaction_set["reactions"])
    if mass_basis and block_type == "RCSTR":
        errors.append(f"{label} catalyst-mass rate basis is unsupported for RCSTR")
    if mass_basis and parameters.get("CAT-PRESENT") != "YES":
        errors.append(f"{label}.CAT-PRESENT must be YES for KMOL/KG-S")
    if parameters.get("CAT-PRESENT") == "YES" or mass_basis:
        if "CAT-RHO" not in parameters:
            errors.append(f"{label}.CAT-RHO is required with catalyst")
        if "BED-VOIDAGE" not in parameters:
            errors.append(f"{label}.BED-VOIDAGE is required with catalyst")
    if "BED-VOIDAGE" in parameters and (not _finite_number(parameters["BED-VOIDAGE"]) or not 0 < parameters["BED-VOIDAGE"] < 1):
        errors.append(f"{label}.BED-VOIDAGE must be in (0, 1)")


def _validate_recycle(value: Any, stream_ids: set[str], errors: list[str]) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        errors.append("recycle must be an object")
        return None
    _unknown_keys(value, {"tears", "method", "max_iterations", "tolerance", "reconcile", "id"}, "recycle", errors)
    tear_keys: set[str] = set()
    tears = value.get("tears")
    if not isinstance(tears, list) or not tears:
        errors.append("recycle.tears must be a non-empty list")
    else:
        for index, stream_id in enumerate(tears):
            if not isinstance(stream_id, str) or _key(stream_id) not in stream_ids:
                errors.append(f"recycle.tears[{index}] references unknown stream: {stream_id}")
                continue
            folded = _key(stream_id)
            if folded in tear_keys:
                errors.append(f"recycle has duplicate tear stream: {stream_id}")
            tear_keys.add(folded)
    method = value.get("method")
    if not isinstance(method, str) or method.strip().upper() not in {"WEGSTEIN", "BROYDEN", "NEWTON", "SECANT"}:
        errors.append("recycle.method must be WEGSTEIN, BROYDEN, NEWTON, or SECANT")
    iterations = value.get("max_iterations")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations <= 0:
        errors.append("recycle.max_iterations must be a positive integer")
    tolerance = value.get("tolerance")
    if not _finite_number(tolerance) or tolerance <= 0:
        errors.append("recycle.tolerance must be a positive finite number")
    if "reconcile" in value and not isinstance(value["reconcile"], bool):
        errors.append("recycle.reconcile must be boolean")
    if "id" in value and (not isinstance(value["id"], str) or not value["id"].strip()):
        errors.append("recycle.id must be a non-empty string")
    return {**value, "tear_keys": tear_keys}


def _validate_recycles(value: Any, stream_ids: set[str], errors: list[str]) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list) or not value:
        errors.append("recycles must be a non-empty list")
        return []
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_tears: set[str] = set()
    for index, recycle in enumerate(value):
        label = f"recycles[{index}]"
        if not isinstance(recycle, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(recycle, {"id", "tears", "method", "max_iterations", "tolerance", "reconcile"}, label, errors)
        raw_id = recycle.get("id", f"CV-{index + 1}")
        if not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", raw_id.strip()):
            errors.append(f"{label}.id must be an Aspen identifier")
            continue
        convergence_id = raw_id.strip().upper()
        if convergence_id.casefold() in seen_ids:
            errors.append(f"duplicate convergence id: {convergence_id}")
        seen_ids.add(convergence_id.casefold())
        tears = recycle.get("tears")
        tear_keys: set[str] = set()
        if not isinstance(tears, list) or not tears:
            errors.append(f"{label}.tears must be a non-empty list")
        else:
            for tear_index, stream_id in enumerate(tears):
                if not isinstance(stream_id, str) or _key(stream_id) not in stream_ids:
                    errors.append(f"{label}.tears[{tear_index}] references unknown stream: {stream_id}")
                    continue
                folded = _key(stream_id)
                if folded in tear_keys:
                    errors.append(f"{label} has duplicate tear stream: {stream_id}")
                if folded in seen_tears:
                    errors.append(f"tear stream {stream_id} appears in more than one convergence loop")
                tear_keys.add(folded)
                seen_tears.add(folded)
        method = recycle.get("method")
        if not isinstance(method, str) or method.strip().upper() not in {"WEGSTEIN", "BROYDEN", "NEWTON", "SECANT"}:
            errors.append(f"{label}.method must be WEGSTEIN, BROYDEN, NEWTON, or SECANT")
        iterations = recycle.get("max_iterations")
        if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations <= 0:
            errors.append(f"{label}.max_iterations must be a positive integer")
        tolerance = recycle.get("tolerance")
        if not _finite_number(tolerance) or tolerance <= 0:
            errors.append(f"{label}.tolerance must be a positive finite number")
        if "reconcile" in recycle and not isinstance(recycle["reconcile"], bool):
            errors.append(f"{label}.reconcile must be boolean")
        validated.append({**recycle, "id": convergence_id, "tear_keys": tear_keys})
    return validated


def _validate_calculators(
    value: Any,
    stream_ids: set[str],
    block_ids: set[str],
    components: set[str],
    roles: dict[str, str],
    errors: list[str],
) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        errors.append("calculators must be a list")
        return
    seen_ids: set[str] = set()
    dangerous = re.compile(r"\b(?:SYSTEM|EXECUTE_COMMAND_LINE|STOP)\b|\b(?:OPEN|CLOSE)\s*\(", re.IGNORECASE)
    for index, calculator in enumerate(value):
        label = f"calculators[{index}]"
        if not isinstance(calculator, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(calculator, {"id", "defines", "fortran_lines", "execute"}, label, errors)
        calculator_id = _property_id(calculator.get("id"), f"{label}.id", errors)
        if calculator_id:
            if calculator_id.casefold() in seen_ids:
                errors.append(f"duplicate calculator id: {calculator_id}")
            seen_ids.add(calculator_id.casefold())
        defines = calculator.get("defines")
        modes: set[str] = set()
        if not isinstance(defines, list) or not defines:
            errors.append(f"{label}.defines must be a non-empty list")
        else:
            seen_names: set[str] = set()
            for define_index, define in enumerate(defines):
                define_label = f"{label}.defines[{define_index}]"
                if not isinstance(define, dict):
                    errors.append(f"{define_label} must be an object")
                    continue
                kind = define.get("kind")
                common = {"name", "mode", "kind"}
                kind_fields = {
                    "STREAM-VAR": {"stream", "substream", "variable"},
                    "MOLE-FLOW": {"stream", "substream", "component"},
                    "MASS-FLOW": {"stream", "substream", "component"},
                    "BLOCK-VAR": {"block", "sentence", "variable", "id1"},
                }
                if kind not in kind_fields:
                    errors.append(f"{define_label}.kind is unsupported")
                    continue
                _unknown_keys(define, common | kind_fields[kind], define_label, errors)
                name = define.get("name")
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name.strip()):
                    errors.append(f"{define_label}.name must be a legal Fortran variable name")
                elif name.strip().casefold() in seen_names:
                    errors.append(f"{define_label}.name is duplicated")
                else:
                    seen_names.add(name.strip().casefold())
                mode = define.get("mode")
                if mode not in {"READ", "WRITE"}:
                    errors.append(f"{define_label}.mode must be READ or WRITE")
                else:
                    modes.add(mode)
                if kind == "BLOCK-VAR":
                    block = define.get("block")
                    if not isinstance(block, str) or _key(block) not in block_ids:
                        errors.append(f"{define_label}.block references unknown block")
                    for field in ("sentence", "variable"):
                        if not isinstance(define.get(field), str) or not define[field].strip():
                            errors.append(f"{define_label}.{field} must be a non-empty string")
                    if "id1" in define and (not isinstance(define["id1"], str) or not define["id1"].strip()):
                        errors.append(f"{define_label}.id1 must be a non-empty string")
                    if mode == "WRITE":
                        errors.append(
                            f"{define_label} WRITE BLOCK-VAR is forbidden; Calculator WRITE is only allowed "
                            "for external FEED streams, use DESIGN-SPEC VARY for block operating parameters"
                        )
                    continue
                stream = define.get("stream")
                if not isinstance(stream, str) or _key(stream) not in stream_ids:
                    errors.append(f"{define_label}.stream references unknown stream: {stream}")
                if "substream" in define and define["substream"] != "MIXED":
                    errors.append(f"{define_label}.substream must be MIXED")
                if kind == "STREAM-VAR":
                    if define.get("variable") not in {"TEMP", "PRES", "MOLE-FLOW", "MASS-FLOW"}:
                        errors.append(f"{define_label}.variable is unsupported")
                elif not isinstance(define.get("component"), str) or _key(define["component"]) not in components:
                    errors.append(f"{define_label}.component must reference a declared component")
                if mode == "WRITE" and isinstance(stream, str):
                    effective_role = roles.get(stream.strip().upper(), "UNCONNECTED")
                    if effective_role != "FEED":
                        errors.append(f"{define_label} WRITE to stream {stream} is forbidden; only external FEED streams may be written")
        if modes != {"READ", "WRITE"}:
            errors.append(f"{label} requires at least one READ and one WRITE definition")
        fortran_lines = calculator.get("fortran_lines")
        if not isinstance(fortran_lines, list) or not fortran_lines:
            errors.append(f"{label}.fortran_lines must be a non-empty list")
        else:
            for line_index, line in enumerate(fortran_lines):
                if not isinstance(line, str) or not line.strip():
                    errors.append(f"{label}.fortran_lines[{line_index}] must be a non-empty single-line statement")
                    continue
                if "\n" in line or "\r" in line:
                    errors.append(f"{label}.fortran_lines[{line_index}] must not contain a newline")
                if dangerous.search(line):
                    errors.append(f"{label}.fortran_lines[{line_index}] contains a dangerous Fortran keyword")
        execute = calculator.get("execute")
        if execute is not None:
            if not isinstance(execute, dict):
                errors.append(f"{label}.execute must be an object")
            else:
                _unknown_keys(execute, {"when", "block"}, f"{label}.execute", errors)
                if execute.get("when") not in {"BEFORE", "AFTER"}:
                    errors.append(f"{label}.execute.when must be BEFORE or AFTER")
                if not isinstance(execute.get("block"), str) or _key(execute["block"]) not in block_ids:
                    errors.append(f"{label}.execute.block references unknown block")


def _validate_design_specs(
    value: Any,
    stream_ids: set[str],
    block_ids: set[str],
    components: set[str],
    errors: list[str],
) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        errors.append("design_specs must be a list")
        return
    seen_ids: set[str] = set()
    seen_defines: set[str] = set()
    for index, design in enumerate(value):
        label = f"design_specs[{index}]"
        if not isinstance(design, dict):
            errors.append(f"{label} must be an object")
            continue
        allowed = {"id", "defines", "expression", "target", "tolerance", "vary", "limits", "residual"}
        _unknown_keys(design, allowed, label, errors)
        for key in allowed:
            if key not in design:
                errors.append(f"{label}.{key} is required")
        design_id = design.get("id")
        if not isinstance(design_id, str) or not design_id.strip():
            errors.append(f"{label}.id must be a non-empty string")
        elif _key(design_id) in seen_ids:
            errors.append(f"duplicate design spec id: {design_id}")
        else:
            seen_ids.add(_key(design_id))
        define_names: list[str] = []
        defines = design.get("defines")
        if not isinstance(defines, list) or not defines:
            errors.append(f"{label}.defines must be a non-empty list")
        else:
            for define_index, define in enumerate(defines):
                define_label = f"{label}.defines[{define_index}]"
                if not isinstance(define, dict):
                    errors.append(f"{define_label} must be an object")
                    continue
                _unknown_keys(define, {"name", "type", "stream", "substream", "component"}, define_label, errors)
                name = define.get("name")
                if not isinstance(name, str) or not name.strip():
                    errors.append(f"{define_label}.name must be a non-empty string")
                elif _key(name) in seen_defines:
                    errors.append(f"duplicate DEFINE name: {name}")
                else:
                    seen_defines.add(_key(name))
                    define_names.append(name)
                variable_type = define.get("type")
                if not isinstance(variable_type, str) or variable_type.strip().upper() not in {
                    "MOLE-FLOW", "MOLE-FRAC", "MASS-FLOW", "MASS-FRAC", "TEMP", "PRES", "VFRAC",
                }:
                    errors.append(f"{define_label}.type is unsupported")
                stream_id = define.get("stream")
                if not isinstance(stream_id, str) or _key(stream_id) not in stream_ids:
                    errors.append(f"{define_label}.stream references unknown stream: {stream_id}")
                if define.get("substream") != "MIXED":
                    errors.append(f"{define_label}.substream must be MIXED")
                component = define.get("component")
                needs_component = isinstance(variable_type, str) and variable_type.strip().upper() in {
                    "MOLE-FLOW", "MOLE-FRAC", "MASS-FLOW", "MASS-FRAC",
                }
                if needs_component and (not isinstance(component, str) or _key(component) not in components):
                    errors.append(f"{define_label}.component is required and must be declared")
                if component is not None and not needs_component:
                    errors.append(f"{define_label}.component is not valid for {variable_type}")
        expression = design.get("expression")
        if not isinstance(expression, str) or not expression.strip() or any(char in expression for char in ('"', "\n", "\r")):
            errors.append(f"{label}.expression must be a non-empty single-line expression without quotes")
        elif define_names and not any(re.search(rf"\b{re.escape(name)}\b", expression, re.IGNORECASE) for name in define_names):
            errors.append(f"{label}.expression must reference at least one DEFINE name")
        if "target" in design and not _finite_number(design["target"]):
            errors.append(f"{label}.target must be finite and numeric")
        if "tolerance" in design and (not _finite_number(design["tolerance"]) or design["tolerance"] <= 0):
            errors.append(f"{label}.tolerance must be a positive finite number")
        vary = design.get("vary")
        if not isinstance(vary, dict):
            errors.append(f"{label}.vary must be an object")
        else:
            _unknown_keys(vary, {"kind", "block", "stream", "substream", "sentence", "variable", "id1"}, f"{label}.vary", errors)
            kind = vary.get("kind")
            if kind not in {"BLOCK-VAR", "STREAM-VAR"}:
                errors.append(f"{label}.vary.kind must be BLOCK-VAR or STREAM-VAR")
            if not isinstance(vary.get("variable"), str) or not vary["variable"].strip():
                errors.append(f"{label}.vary.variable must be a non-empty string")
            if kind == "BLOCK-VAR":
                if not isinstance(vary.get("block"), str) or _key(vary["block"]) not in block_ids:
                    errors.append(f"{label}.vary.block references unknown block")
                if not isinstance(vary.get("sentence"), str) or not vary["sentence"].strip():
                    errors.append(f"{label}.vary.sentence must be a non-empty string")
            if kind == "STREAM-VAR":
                if not isinstance(vary.get("stream"), str) or _key(vary["stream"]) not in stream_ids:
                    errors.append(f"{label}.vary.stream references unknown stream")
                if vary.get("substream") != "MIXED":
                    errors.append(f"{label}.vary.substream must be MIXED")
        limits = design.get("limits")
        if isinstance(limits, dict):
            lower, upper = limits.get("lower"), limits.get("upper")
            _unknown_keys(limits, {"lower", "upper"}, f"{label}.limits", errors)
        elif isinstance(limits, list) and len(limits) == 2:
            lower, upper = limits
        else:
            errors.append(f"{label}.limits must be [lower, upper] or an object with lower/upper")
            lower = upper = None
        if limits is not None and (not _finite_number(lower) or not _finite_number(upper) or lower >= upper):
            errors.append(f"{label}.limits must be finite and lower < upper")
        if "residual" in design:
            _validate_results([design["residual"]], errors, components)


def _cyclic_components(directed: dict[tuple[str, str], set[tuple[str, str]]]) -> list[set[tuple[str, str]]]:
    indices: dict[tuple[str, str], int] = {}
    lowlinks: dict[tuple[str, str], int] = {}
    stack: list[tuple[str, str]] = []
    on_stack: set[tuple[str, str]] = set()
    components: list[set[tuple[str, str]]] = []
    next_index = 0

    def visit(node: tuple[str, str]) -> None:
        nonlocal next_index
        indices[node] = next_index
        lowlinks[node] = next_index
        next_index += 1
        stack.append(node)
        on_stack.add(node)
        for target in directed[node]:
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])
        if lowlinks[node] == indices[node]:
            component: set[tuple[str, str]] = set()
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.add(member)
                if member == node:
                    break
            if len(component) > 1 or node in directed[node]:
                components.append(component)

    for node in directed:
        if node not in indices:
            visit(node)
    return components


def result_declarations(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    declarations = list(spec.get("results", []))
    declarations.extend(
        design["residual"]
        for design in spec.get("design_specs", [])
        if isinstance(design, dict) and isinstance(design.get("residual"), dict)
    )
    for block in spec.get("blocks", []):
        outputs = block.get("outputs") if isinstance(block, dict) else None
        if isinstance(outputs, dict):
            declarations.extend(outputs.values())
    return declarations


def _property_id(value: Any, label: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value.strip()):
        errors.append(f"{label} must be an Aspen identifier without whitespace")
        return ""
    identifier = value.strip().upper()
    if len(identifier) > 8:
        errors.append(f"{label} must be at most 8 characters")
    return identifier


def _declared_component(value: Any, components: set[str], label: str, errors: list[str]) -> None:
    if not isinstance(value, str) or _key(value) not in components:
        errors.append(f"{label} references unknown component: {value}")


def _validate_property_extensions(spec: Mapping[str, Any], components: set[str], errors: list[str]) -> None:
    if "henry_components" in spec:
        value = spec["henry_components"]
        if isinstance(value, list):
            set_id, declared = "HC-1", value
        elif isinstance(value, dict):
            _unknown_keys(value, {"id", "components"}, "henry_components", errors)
            set_id, declared = value.get("id"), value.get("components")
        else:
            errors.append("henry_components must be a component list or an object with id/components")
            set_id, declared = None, None
        if set_id is not None:
            _property_id(set_id, "henry_components.id", errors)
        if not isinstance(declared, list) or not declared:
            errors.append("henry_components.components must be a non-empty list")
        else:
            seen: set[str] = set()
            for index, component in enumerate(declared):
                _declared_component(component, components, f"henry_components.components[{index}]", errors)
                if isinstance(component, str):
                    if _key(component) in seen:
                        errors.append(f"henry_components has duplicate component: {component}")
                    seen.add(_key(component))
    if "chemistry" in spec:
        value = spec["chemistry"]
        if isinstance(value, str):
            _property_id(value, "chemistry.id", errors)
        elif isinstance(value, dict):
            _unknown_keys(value, {"id", "true_comps", "reactions"}, "chemistry", errors)
            _property_id(value.get("id"), "chemistry.id", errors)
            if "true_comps" in value and not isinstance(value["true_comps"], bool):
                errors.append("chemistry.true_comps must be boolean")
            reactions = value.get("reactions")
            if reactions is not None:
                if not isinstance(reactions, list):
                    errors.append("chemistry.reactions must be a list")
                else:
                    for index, reaction in enumerate(reactions):
                        label = f"chemistry.reactions[{index}]"
                        if not isinstance(reaction, dict):
                            errors.append(f"{label} must be an object")
                            continue
                        _unknown_keys(reaction, {"type", "stoichiometry"}, label, errors)
                        if not isinstance(reaction.get("type"), str) or reaction["type"] not in {"EQUIL", "DISSOC", "SALT"}:
                            errors.append(f"{label}.type must be EQUIL, DISSOC, or SALT")
                        stoich = reaction.get("stoichiometry")
                        if not isinstance(stoich, dict) or not stoich:
                            errors.append(f"{label}.stoichiometry must be a non-empty component/coefficient object")
                            continue
                        coefficients = []
                        for component, coefficient in stoich.items():
                            _declared_component(component, components, f"{label}.stoichiometry", errors)
                            if not _finite_number(coefficient):
                                errors.append(f"{label}.stoichiometry.{component} must be finite")
                            else:
                                coefficients.append(coefficient)
                        if coefficients and not (any(v < 0 for v in coefficients) and any(v > 0 for v in coefficients)):
                            errors.append(f"{label}.stoichiometry needs reactants and products")
        else:
            errors.append("chemistry must be an ID string or an object")
    if "property_options" in spec:
        options = spec["property_options"]
        if not isinstance(options, dict):
            errors.append("property_options must be an object")
            return
        _unknown_keys(options, {"free_water", "solu_water", "true_comps", "secondary_method"}, "property_options", errors)
        if "free_water" in options and (
            not isinstance(options["free_water"], str)
            or not options["free_water"].strip()
            or any(character.isspace() for character in options["free_water"].strip())
        ):
            errors.append("property_options.free_water must be a non-empty single-token string")
        if "solu_water" in options:
            value = options["solu_water"]
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                errors.append("property_options.solu_water must be an integer or string")
            elif isinstance(value, str) and (not value.strip() or any(character.isspace() for character in value.strip())):
                errors.append("property_options.solu_water string must be a non-empty single token")
        if "true_comps" in options and not isinstance(options["true_comps"], bool):
            errors.append("property_options.true_comps must be boolean")
        if "secondary_method" in options and (
            not isinstance(options["secondary_method"], str)
            or options["secondary_method"].strip().upper() not in LEGAL_PROPERTY_METHODS
        ):
            errors.append("property_options.secondary_method must be a legal Aspen property method")


def _validate(spec: Mapping[str, Any]) -> list[str]:
    if not isinstance(spec, dict):
        return ["spec root must be an object"]
    errors: list[str] = []
    _unknown_keys(spec, _ROOT_KEYS, "spec", errors)
    for key in ("tear", "tears"):
        if key in spec:
            errors.append(f"{key} is unsupported in builder v1")
    backend = spec.get("rplug_backend", "auto")
    if not isinstance(backend, str) or backend.strip().upper() not in {"AUTO", "GOLDEN_BKP", "INP"}:
        errors.append("rplug_backend must be auto, golden_bkp, or inp")
    for key in ("name", "property_method"):
        try:
            _require_text(spec.get(key), key)
        except SpecError as exc:
            errors.append(str(exc))

    raw_components = spec.get("components")
    components: set[str] = set()
    if not isinstance(raw_components, list) or not raw_components:
        errors.append("components must be a non-empty list")
    else:
        for index, component in enumerate(raw_components):
            declaration = _validate_component(component, index, errors)
            folded = _key(declaration["id"])
            if not folded:
                continue
            if folded in components:
                errors.append(f"duplicate components id after case folding: {declaration['id']}")
            components.add(folded)

    components = _validate_petroleum_extensions(spec, components, errors)
    _validate_property_extensions(spec, components, errors)
    streams = spec.get("streams")
    blocks = spec.get("blocks")
    if not isinstance(streams, list) or not streams:
        errors.append("streams must be a non-empty list")
        streams = []
    if not isinstance(blocks, list) or not blocks:
        errors.append("blocks must be a non-empty list")
        blocks = []
    stream_ids = _collect_ids(streams, "streams", errors)
    block_ids = _collect_ids(blocks, "blocks", errors)
    for folded in sorted(stream_ids.keys() & block_ids.keys()):
        errors.append(f"duplicate stream/block id after case folding: {stream_ids[folded]}")
    if "recycle" in spec and "recycles" in spec:
        errors.append("use only one of recycle or recycles")
    recycle = _validate_recycle(spec.get("recycle"), set(stream_ids), errors)
    recycles = _validate_recycles(spec.get("recycles"), set(stream_ids), errors)
    tear_keys = set(recycle["tear_keys"]) if recycle else set()
    for recycle_item in recycles:
        tear_keys.update(recycle_item["tear_keys"])
    _validate_calculators(
        spec.get("calculators"), set(stream_ids), set(block_ids),
        components, stream_roles(spec), errors,
    )
    reaction_sets = _validate_reactions(spec.get("reactions"), components, errors)

    roles_for_flow = _roles_by_key(spec)
    feed_total = 0.0
    feed_total_known = True
    for stream in streams:
        if roles_for_flow.get(_key(stream.get("id"))) != "FEED":
            continue
        flow = stream.get("flow")
        if isinstance(flow, dict):
            flow = flow.get("value")
        if _finite_number(flow):
            feed_total += flow
        else:
            feed_total_known = False

    block_types: dict[str, str] = {}
    block_input_streams: dict[str, set[str]] = {}
    block_output_streams: dict[str, set[str]] = {}
    raw_connections = spec.get("connections", [])
    for connection in raw_connections if isinstance(raw_connections, list) else []:
        if not isinstance(connection, dict):
            continue
        source, target = connection.get("from"), connection.get("to")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        source_id = source.partition(":")[0].strip().upper()
        target_id = target.partition(":")[0].strip().upper()
        if _key(source_id) in block_ids and _key(target_id) in stream_ids:
            block_output_streams.setdefault(source_id, set()).add(target_id)
        elif _key(target_id) in block_ids and _key(source_id) in stream_ids:
            block_input_streams.setdefault(target_id, set()).add(source_id)
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            errors.append(f"blocks[{index}] must be an object")
            continue
        _unknown_keys(block, _BLOCK_KEYS, f"blocks[{index}]", errors)
        block_type_value = block.get("type")
        block_type = block_type_value.strip().upper() if isinstance(block_type_value, str) else ""
        if isinstance(block.get("id"), str):
            block_types[_key(block["id"])] = block_type
        if block_type not in ALLOWED_BLOCK_TYPES:
            errors.append(f"block {block.get('id', '<unknown>')} has unsupported type: {block_type or '<empty>'}")
        _validate_parameters(
            block, block_type, components, set(stream_ids), errors, reaction_sets,
            feed_total=feed_total if feed_total_known else None,
            output_streams=block_output_streams.get(str(block.get("id", "")).strip().upper(), set()),
            input_streams=block_input_streams.get(str(block.get("id", "")).strip().upper(), set()),
        )

    roles = _roles_by_key(spec)
    for index, stream in enumerate(streams):
        if not isinstance(stream, dict):
            errors.append(f"streams[{index}] must be an object")
            continue
        _unknown_keys(stream, _STREAM_KEYS, f"streams[{index}]", errors)
        stream_id = stream.get("id", "<unknown>")
        label = f"stream {stream_id}"
        folded = _key(stream_id) if isinstance(stream_id, str) else ""
        inferred = roles.get(folded, "UNCONNECTED")
        explicit = stream.get("role")
        if explicit is not None:
            if not isinstance(explicit, str) or explicit.strip().upper() not in STREAM_ROLES:
                errors.append(f"{label} role must be FEED, INTERMEDIATE, PRODUCT, or TEAR")
                explicit = None
            else:
                explicit = explicit.strip().upper()
                if explicit == "TEAR":
                    if inferred != "INTERMEDIATE":
                        errors.append(f"{label} tear role requires both a producer and consumer")
                elif inferred != "UNCONNECTED" and explicit != inferred:
                    errors.append(f"{label} role {explicit} conflicts with graph-inferred {inferred}")
        if explicit == "TEAR" and folded not in tear_keys:
            errors.append(f"{label} role TEAR requires membership in recycle.tears")
        if folded in tear_keys and explicit != "TEAR":
            errors.append(f"{label} must have role TEAR because it is declared in recycle.tears")
        effective_role = explicit or inferred
        requires_input = effective_role in {"FEED", "TEAR"}
        if inferred == "UNCONNECTED":
            errors.append(f"{label} must be connected to the flowsheet graph")
        basis = stream.get("composition_basis", "MOLE-FRAC")
        if not isinstance(basis, str) or basis.strip().upper() not in _COMPOSITION_BASES:
            errors.append(f"{label}.composition_basis must be one of {', '.join(sorted(_COMPOSITION_BASES))}")
            basis = "MOLE-FRAC"
        else:
            basis = basis.strip().upper()
        if effective_role == "TEAR" and basis != "MOLE-FLOW":
            errors.append(f"{label} tear initial composition_basis must be MOLE-FLOW")
        composition = stream.get("composition")
        flow_value = stream.get("flow", {}).get("value") if isinstance(stream.get("flow"), dict) else None
        if requires_input and "composition" not in stream:
            errors.append(f"{label} needs composition")
        elif "composition" in stream:
            _validate_composition(composition, f"{label} composition", components, errors, basis, flow_value)
        for field in ("temperature", "pressure", "flow"):
            if requires_input and field not in stream:
                errors.append(f"{label} needs {field}.value and {field}.unit")
            elif field in stream:
                _validate_measurement(stream[field], f"{label} {field}", errors)
                if isinstance(stream[field], dict) and _finite_number(stream[field].get("value")):
                    number = stream[field]["value"]
                    if field == "flow" and number < 0:
                        errors.append(f"{label} flow must be non-negative")
                    if field == "pressure" and number <= 0:
                        errors.append(f"{label} pressure must be positive")

    producers = {key: 0 for key in stream_ids}
    consumers = {key: 0 for key in stream_ids}
    adjacency: dict[tuple[str, str], set[tuple[str, str]]] = {
        **{("stream", key): set() for key in stream_ids},
        **{("block", key): set() for key in block_ids},
    }
    directed: dict[tuple[str, str], set[tuple[str, str]]] = {key: set() for key in adjacency}
    used_ports: set[tuple[str, str]] = set()
    connections = spec.get("connections", [])
    if not isinstance(connections, list):
        errors.append("connections must be a list")
        connections = []
    for index, connection in enumerate(connections):
        label = f"connections[{index}]"
        if not isinstance(connection, dict):
            errors.append(f"{label} must be an object")
            continue
        _unknown_keys(connection, {"from", "to"}, label, errors)
        try:
            source_id, source_port, source_explicit = _endpoint(connection.get("from"), f"{label}.from")
            target_id, target_port, target_explicit = _endpoint(connection.get("to"), f"{label}.to")
        except SpecError as exc:
            errors.append(str(exc))
            continue
        source_key = _key(source_id)
        target_key = _key(target_id)
        source_kind = "stream" if source_key in stream_ids else "block" if source_key in block_ids else None
        target_kind = "stream" if target_key in stream_ids else "block" if target_key in block_ids else None
        if source_kind is None:
            errors.append(f"{label} references unknown endpoint: {source_id}")
        if target_kind is None:
            errors.append(f"{label} references unknown endpoint: {target_id}")
        if not source_kind or not target_kind:
            continue
        if source_kind == target_kind:
            errors.append(f"{label} must connect a stream and block")
            continue
        source_node = (source_kind, source_key)
        target_node = (target_kind, target_key)
        adjacency[source_node].add(target_node)
        adjacency[target_node].add(source_node)
        directed[source_node].add(target_node)
        if target_kind == "block":
            stream_key = source_key
            block_key = target_key
            stream_port = source_port
            stream_explicit = source_explicit
            block_port = target_port
            block_explicit = target_explicit
            expected_direction = "input"
            consumers[stream_key] += 1
        else:
            stream_key = target_key
            block_key = source_key
            stream_port = target_port
            stream_explicit = target_explicit
            block_port = source_port
            block_explicit = source_explicit
            expected_direction = "output"
            producers[stream_key] += 1
        if stream_explicit:
            errors.append(f"{label} stream endpoint must not include a port: {stream_port}")
        if not block_explicit or not block_port:
            errors.append(f"{label} block endpoint must include port")
            continue
        canonical = canonical_port(block_types.get(block_key, ""), block_port)
        if canonical is None:
            errors.append(f"{label} has unsupported {block_types.get(block_key) or 'block'} port: {block_port}")
            continue
        direction, canonical_name = canonical
        if direction != expected_direction:
            errors.append(f"{label} uses {direction} port for an {expected_direction} connection: {block_port}")
            continue
        port_key = (block_key, canonical_name)
        if port_key in used_ports:
            errors.append(f"{label} duplicate block port: {block_key}:{canonical_name}")
        used_ports.add(port_key)

    for stream_key in stream_ids:
        if producers[stream_key] > 1:
            errors.append(f"stream {stream_ids[stream_key]} has multiple producers")
        if consumers[stream_key] > 1:
            errors.append(f"stream {stream_ids[stream_key]} has multiple consumers")
    if adjacency:
        start = next(iter(adjacency))
        visited = {start}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            for neighbour in adjacency[node]:
                if neighbour not in visited:
                    visited.add(neighbour)
                    queue.append(neighbour)
        if visited != adjacency.keys():
            errors.append("flowsheet graph must be connected")
        for component in _cyclic_components(directed):
            if not any(node[0] == "stream" and node[1] in tear_keys for node in component):
                errors.append("cyclic graph requires a declared tear stream in every cycle")

    _validate_design_specs(spec.get("design_specs"), set(stream_ids), set(block_ids), components, errors)
    _validate_results(spec.get("results"), errors, components)
    authorization = spec.get("authorization")
    if authorization is not None:
        if not isinstance(authorization, dict):
            errors.append("authorization must be an object")
        else:
            for key, value in authorization.items():
                if not isinstance(value, bool):
                    errors.append(f"authorization.{key} must be boolean")
    return errors


def validate_semantics(spec: ProcessSpecDict) -> list[str]:
    """Validate process relationships and their structural prerequisites offline."""
    return _validate(spec)


def validate_spec(spec: ProcessSpecDict) -> list[str]:
    """Return human-readable errors; an empty list means the spec is valid."""
    return _validate(spec)


def build_plan(spec: ProcessSpecDict) -> list[dict[str, Any]]:
    errors = validate_spec(spec)
    if errors:
        raise SpecError("; ".join(errors))
    operations: list[dict[str, Any]] = [
        {"op": "set_property_method", "value": spec["property_method"]},
        {"op": "set_components", "value": spec["components"]},
    ]
    petroleum = {
        key: spec[key]
        for key in ("pseudocomponents", "assays", "assay_blends")
        if key in spec
    }
    if petroleum:
        operations.append({"op": "set_petroleum_extensions", **petroleum})
    extensions = {key: spec[key] for key in ("henry_components", "chemistry", "property_options") if key in spec}
    if extensions:
        operations.append({"op": "set_property_extensions", **extensions})
    operations.extend({"op": "create_stream", "id": stream["id"]} for stream in spec["streams"])
    operations.extend(
        {
            "op": "build_block", "id": block["id"], "type": block["type"].strip().upper(),
            **({"property_method": block["property_method"]} if "property_method" in block else {}),
        }
        for block in spec["blocks"]
    )
    operations.extend({"op": "connect", "from": connection["from"], "to": connection["to"]} for connection in spec.get("connections", []))
    roles = stream_roles(spec)
    operations.extend(
        {
            "op": "set_stream",
            "id": stream["id"],
            "temperature": stream["temperature"],
            "pressure": stream["pressure"],
            "flow": stream["flow"],
            "composition": stream["composition"],
            "composition_basis": stream.get("composition_basis", "MOLE-FRAC"),
        }
        for stream in spec["streams"]
        if roles[stream["id"].strip().upper()] in {"FEED", "TEAR"}
    )
    operations.extend(
        {"op": "set_block_parameters", "id": block["id"], "parameters": block.get("parameters", {})}
        for block in spec["blocks"]
        if block.get("parameters")
    )
    if spec.get("recycle"):
        operations.append({"op": "configure_recycle", "recycle": spec["recycle"]})
    if spec.get("recycles"):
        operations.append({"op": "configure_recycles", "recycles": spec["recycles"]})
    operations.extend(
        {"op": "define_calculator", "calculator": calculator}
        for calculator in spec.get("calculators", [])
    )
    operations.extend(
        {"op": "define_design_spec", "design_spec": design}
        for design in spec.get("design_specs", [])
    )
    operations.extend(
        {"op": "define_reaction", "reaction": reaction_set}
        for reaction_set in spec.get("reactions", [])
    )
    operations.append({"op": "validate_before_run"})
    operations.append({"op": "reinitialize_and_run"})
    operations.append({"op": "read_results", "requested": result_declarations(spec)})
    operations.append({"op": "save_and_verify"})
    return operations


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Validate, plan, or preflight a JSON Aspen process specification offline")
    parser.add_argument("command", choices=("validate", "plan", "advise"))
    parser.add_argument("spec", type=Path)
    parser.add_argument("--json", action="store_true", help="emit the full engineering advisory as JSON")
    args = parser.parse_args(argv)
    try:
        spec = load_spec(args.spec)
        if args.command == "advise":
            from chem_kb import advise_spec

            advisory = advise_spec(spec)
            if args.json:
                print(json.dumps(advisory, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                counts = {severity: sum(item["severity"] == severity for item in advisory["warnings"]) for severity in ("HIGH", "MEDIUM", "INFO")}
                print(f"ADVISORY name={spec.get('name', '')} warnings={len(advisory['warnings'])} HIGH={counts['HIGH']} MEDIUM={counts['MEDIUM']} INFO={counts['INFO']}")
                print(f"PROPERTY selected={advisory['property_check']['selected_method']} recommended={advisory['property_check']['recommended_method']} compatible={advisory['property_check']['compatible']}")
                for warning in advisory["warnings"]:
                    print(f"{warning['severity']} {warning['code']}: {warning['message']}")
            return 0
        plan = build_plan(spec)
    except SpecError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 2
    if args.command == "validate":
        print(f"VALID name={spec['name']} operations={len(plan)}")
        for operation in plan:
            print(json.dumps(operation, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps({"name": spec["name"], "operations": plan}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
