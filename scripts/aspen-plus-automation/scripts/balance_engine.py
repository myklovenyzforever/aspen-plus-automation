"""Dynamic molecular-formula and P1/P2 material/energy balance audits."""
from __future__ import annotations

import math
import re
from typing import Any, Mapping

_TOKEN = re.compile(r"([A-Z][a-z]?|\(|\)|\d+(?:\.\d+)?)")


def _strip_suffix(formula: str) -> str:
    formula = formula.strip().replace(" ", "")
    match = re.search(r"([+-])(\d*)$", formula)
    if not match:
        return formula
    root, magnitude = match.group(1), match.group(2)
    # C8H10-3 is an Aspen isomer suffix; SO4-2 and NH4+ are ionic charges.
    if re.fullmatch(r"(?:C\d*H\d+)+", root) and magnitude:
        return formula[:match.start()]
    return formula[:match.start()]


def parse_formula(formula: str) -> dict[str, float]:
    """Parse formulas with nested groups, hydrates, ionic and isomer suffixes."""
    if not isinstance(formula, str) or not formula.strip():
        return {}
    total: dict[str, float] = {}
    for hydrate in re.split(r"[·•∙]|(?<=\d)\.(?=\d*[A-Z])", _strip_suffix(formula)):
        hydrate = hydrate.lstrip(".")
        leading = re.match(r"^(\d+(?:\.\d+)?)(.*)$", hydrate)
        hydrate_multiplier = float(leading.group(1)) if leading else 1.0
        if leading:
            hydrate = leading.group(2)
        tokens = _TOKEN.findall(hydrate)
        if "".join(tokens) != hydrate:
            raise ValueError(f"unsupported formula: {formula}")
        stack: list[dict[str, float]] = [{}]
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token == "(":
                stack.append({})
            elif token == ")":
                if len(stack) == 1:
                    raise ValueError(f"unbalanced formula: {formula}")
                group = stack.pop()
                multiplier = 1.0
                if index + 1 < len(tokens) and tokens[index + 1][0].isdigit():
                    index += 1
                    multiplier = float(tokens[index])
                for element, count in group.items():
                    stack[-1][element] = stack[-1].get(element, 0.0) + count * multiplier
            elif token[0].isupper():
                count = 1.0
                if index + 1 < len(tokens) and tokens[index + 1][0].isdigit():
                    index += 1
                    count = float(tokens[index])
                stack[-1][token] = stack[-1].get(token, 0.0) + count
            else:
                raise ValueError(f"unexpected token {token!r} in {formula}")
            index += 1
        if len(stack) != 1:
            raise ValueError(f"unbalanced formula: {formula}")
        for element, count in stack[0].items():
            total[element] = total.get(element, 0.0) + count * hydrate_multiplier
    return total


POWER_TO_W = {
    "": 1.0, "W": 1.0, "WATT": 1.0, "J/SEC": 1.0, "J/S": 1.0,
    "KW": 1e3, "KJ/SEC": 1e3, "KJ/S": 1e3, "MW": 1e6, "MJ/SEC": 1e6, "GW": 1e9,
    "HP": 745.699872, "HORSEPOWER": 745.699872, "BHP": 745.699872,
    "CAL/SEC": 4.184, "CAL/S": 4.184, "KCAL/SEC": 4184.0, "KCAL/S": 4184.0,
    "KCAL/HR": 4184.0 / 3600.0, "KCAL/MIN": 4184.0 / 60.0, "KJ/HR": 1000.0 / 3600.0,
    "MJ/HR": 1e6 / 3600.0, "GJ/HR": 1e9 / 3600.0, "BTU/HR": 1055.05585 / 3600.0,
    "MMBTU/HR": 1055.05585e6 / 3600.0,
}
AREA_TO_M2 = {"": 1.0, "SQM": 1.0, "M2": 1.0, "SQFT": 0.09290304, "FT2": 0.09290304, "FT^2": 0.09290304}
LENGTH_TO_M = {"": 1.0, "METER": 1.0, "M": 1.0, "FT": 0.3048, "FEET": 0.3048,
               "IN": 0.0254, "INCH": 0.0254, "MM": 1e-3, "CM": 1e-2}
VOLUME_TO_M3 = {"": 1.0, "CUM": 1.0, "M3": 1.0, "CUFT": 0.0283168466, "FT3": 0.0283168466,
                "L": 1e-3, "LITER": 1e-3, "CM3": 1e-6}
PRESSURE_TO_BAR = {"": 1.0, "BAR": 1.0, "BARG": 1.0, "KPA": 0.01, "MPA": 10.0, "PA": 1e-5,
                   "N/SQM": 1e-5, "ATM": 1.01325, "PSI": 0.0689475729, "PSIA": 0.0689475729}
PRESSURE_TO_PA = {"": 1.0, "PA": 1.0, "N/SQM": 1.0, "KPA": 1e3, "MPA": 1e6,
                  "BAR": 1e5, "BARG": 1e5, "ATM": 101325.0, "PSI": 6894.75729, "PSIA": 6894.75729}
UA_TO_W_K = {"": 1.0, "WATT/K": 1.0, "W/K": 1.0, "J/SEC-K": 1.0, "KW/K": 1000.0}
DELTA_TEMP_TO_K = {"": 1.0, "K": 1.0, "C": 1.0, "CELSIUS": 1.0, "DEGC": 1.0}


def metric_si(metric_record: Any, kind: str = "power") -> float | None:
    """Convert a report/COM metric record to W, m2, m, m3, or bar."""
    if isinstance(metric_record, Mapping):
        value, unit = metric_record.get("value"), str(metric_record.get("unit") or "").upper().replace(" ", "")
    else:
        value, unit = metric_record, ""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    factors = {"power": POWER_TO_W, "area": AREA_TO_M2, "length": LENGTH_TO_M,
               "volume": VOLUME_TO_M3, "pressure": PRESSURE_TO_BAR,
               "pressure_pa": PRESSURE_TO_PA, "ua": UA_TO_W_K,
               "delta_temp": DELTA_TEMP_TO_K}.get(kind)
    if factors is None:
        raise ValueError(f"unsupported metric kind: {kind}")
    if unit and unit not in factors:
        return None
    return float(value) * factors.get(unit, 1.0)


def _metric(block: Mapping[str, Any], *labels: str, kind: str = "power") -> float | None:
    metrics = block.get("metrics", {})
    for label in labels:
        if label in metrics:
            value = metric_si(metrics[label], kind)
            if value is not None:
                return value
    return None


def external_work_or_heat(block: Mapping[str, Any]) -> float | None:
    """Return signed fluid-control-volume energy in W.

    P2 uses the first-law control-volume boundary: compressor gas dissipation is
    inside ``INDICATED`` while bearing losses are external; pump motor losses are
    outside the liquid, so pump enthalpy rise uses brake/impeller power, never
    unreduced electricity.
    """
    model = str(block.get("model", "")).upper()
    if model in {"HEATX", "MHEATX", "MIXER", "FSPLIT", "VALVE", "SEP", "SEP2", "DECANTER"}:
        return 0.0
    if model == "PUMP":
        brake = _metric(block, "BRAKE_POWER", "BRAKE_HORSEPOWER_REQUIREMENT")
        if brake is not None:
            return brake
        fluid = _metric(block, "FLUID_POWER")
        pump_efficiency = _metric(block, "PUMP_EFFICIENCY_USED", "PUMP_EFFICIENCY")
        if fluid is not None and pump_efficiency is not None and pump_efficiency > 0:
            return fluid / pump_efficiency
        work = _metric(block, "NET_WORK_REQUIRED")
        driver_efficiency = _metric(block, "DRIVER_EFFICIENCY_USED", "DRIVER_EFFICIENCY")
        if work is not None and driver_efficiency is not None and driver_efficiency > 0:
            return work * driver_efficiency
        if fluid is not None:
            return fluid
        return _metric(block, "NET_WORK_REQUIRED")
    if model in {"COMPR", "MCOMPR"}:
        fluid = _metric(block, "INDICATED_HORSEPOWER_REQUIREMENT", "INDICATED_POWER", "INDICATED")
        return fluid if fluid is not None else shaft_work_or_heat(block)
    if model in {"RADFRAC", "DSTWU", "DISTL", "PETROFRAC", "MULTIFRAC"}:
        condenser = _metric(block, "CONDENSER_DUTY", "CONDENSER_DUTY_W_O_SUBCOOL")
        reboiler = _metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY")
        duties = [condenser, reboiler, _metric(block, "HEATER_DUTY"),
                  _metric(block, "FURNACE_DUTY"), _metric(block, "PUMPAROUND_DUTY")]
        duties = [value for value in duties if value is not None]
        return sum(duties) if duties else None
    return _metric(block, "HEAT_DUTY", "SPECIFIED_HEAT_DUTY", "SPECIFIED_DUTY", "REACTOR_DUTY", "DUTY")


def shaft_work_or_heat(block: Mapping[str, Any]) -> float | None:
    """Return signed shaft/electric work for equipment sizing, utilities, and exergy."""
    model = str(block.get("model", "")).upper()
    if model in {"COMPR", "MCOMPR", "PUMP"}:
        shaft = _metric(block, "ELECTRICITY", "NET_WORK_REQUIRED", "BRAKE_HORSEPOWER_REQUIREMENT", "BRAKE_POWER")
        return shaft if shaft is not None else _metric(block, "INDICATED_HORSEPOWER_REQUIREMENT", "INDICATED_POWER", "FLUID_POWER", "INDICATED")
    return external_work_or_heat(block)


def _sum_streams(streams: Mapping[str, Mapping], ids: list[str], field: str) -> float | None:
    if field == "mass_flow_kg_h":
        values = []
        for sid in ids:
            stream = streams.get(sid, {})
            component_mass = stream.get("component_mass_flows_kg_h", {})
            values.append(sum(component_mass.values()) if component_mass and all(
                isinstance(v, (int, float)) for v in component_mass.values()) else stream.get(field))
    else:
        values = [streams[sid].get(field) for sid in ids if sid in streams]
    if not values or any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in values):
        return None
    return float(sum(values))


def audit_balances(snapshot: Mapping[str, Any], *, mass_tol: float = 1e-4,
                   element_tol: float = 1e-4, enthalpy_tol: float = 1e-4) -> dict:
    streams = snapshot.get("streams", {})
    components = snapshot.get("components", {})
    topology = snapshot.get("topology", {})
    feeds, outlets = topology.get("boundary_feeds", []), topology.get("boundary_outlets", [])
    mass_in = _sum_streams(streams, feeds, "mass_flow_kg_h")
    mass_out = _sum_streams(streams, outlets, "mass_flow_kg_h")
    mass_error = None if mass_in is None or mass_out is None else abs(mass_out - mass_in) / max(mass_in, 1e-9)
    element_in: dict[str, float] = {}
    element_out: dict[str, float] = {}
    skipped: set[str] = set()
    incomplete = False
    for direction, ids, target in (("in", feeds, element_in), ("out", outlets, element_out)):
        for sid in ids:
            stream = streams.get(sid, {})
            flows = stream.get("component_mole_flows_kmol_h", {})
            if not flows or any(value is None for value in flows.values()):
                incomplete = True
            for cid, flow in flows.items():
                if not isinstance(flow, (int, float)):
                    incomplete = True
                    continue
                comp = components.get(cid, {})
                if comp.get("is_pseudo") or not comp.get("formula"):
                    if flow > 0:
                        skipped.add(cid)
                    continue
                try:
                    atoms = parse_formula(comp["formula"])
                except ValueError:
                    if flow > 0:
                        skipped.add(cid)
                    continue
                for element, count in atoms.items():
                    target[element] = target.get(element, 0.0) + flow * count
    elements = {}
    for element in sorted(set(element_in) | set(element_out)):
        before, after = element_in.get(element, 0.0), element_out.get(element, 0.0)
        error = abs(after - before) / max(abs(before), abs(after), 1e-9)
        elements[element] = {"in_kmol_h": before, "out_kmol_h": after, "rel_error": error,
                             "status": "PASS" if error <= element_tol else "FAIL"}
    if skipped or incomplete:
        element_status = "PARTIAL_PSEUDO_SKIPPED" if skipped else "PARTIAL_MISSING"
    else:
        element_status = "PASS" if all(row["status"] == "PASS" for row in elements.values()) else "FAIL"
    p2 = {}
    for bid, block in snapshot.get("blocks", {}).items():
        balance = block.get("total_balance", {})
        ins, outs = list(block.get("inlets", [])), list(block.get("outlets", []))
        mi = balance.get("mass_in_kg_h", _sum_streams(streams, ins, "mass_flow_kg_h"))
        mo = balance.get("mass_out_kg_h", _sum_streams(streams, outs, "mass_flow_kg_h"))
        hi = balance.get("enthalpy_in_W", _sum_streams(streams, ins, "H_flow_W"))
        ho = balance.get("enthalpy_out_W", _sum_streams(streams, outs, "H_flow_W"))
        mass_rel = None if mi is None or mo is None else abs(mo - mi) / max(abs(mi), abs(mo), 1e-9)
        ext = external_work_or_heat(block)
        enthalpy_rel = None
        if all(isinstance(v, (int, float)) for v in (hi, ho, ext)):
            enthalpy_rel = abs(ho - hi - ext) / max(abs(hi), abs(ho), abs(ext), 1.0)
        p2[bid] = {"model": block.get("model"), "mass_in_kg_h": mi, "mass_out_kg_h": mo,
                   "mass_rel_error": mass_rel, "enthalpy_in_W": hi, "enthalpy_out_W": ho,
                   "external_energy_W": ext, "enthalpy_rel_error": enthalpy_rel,
                   "mass_status": "MISSING" if mass_rel is None else "PASS" if mass_rel <= mass_tol else "FAIL",
                   "enthalpy_status": "MISSING" if enthalpy_rel is None else "PASS" if enthalpy_rel <= enthalpy_tol else "FAIL"}
    return {"P1": {"mass_in_kg_h": mass_in, "mass_out_kg_h": mass_out, "mass_rel_error": mass_error,
                   "mass_status": "MISSING" if mass_error is None else "PASS" if mass_error <= mass_tol else "FAIL",
                   "element_status": element_status, "elements": elements, "skipped_components": sorted(skipped)},
            "P2": p2, "tolerances": {"mass": mass_tol, "element": element_tol, "enthalpy": enthalpy_tol},
            "status": "PASS" if mass_error is not None and mass_error <= mass_tol and element_status == "PASS"
                      and all(row["mass_status"] == row["enthalpy_status"] == "PASS" for row in p2.values()) else "REVIEW"}
