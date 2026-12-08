"""Dynamic, route-independent Aspen engineering snapshot extraction (stdlib only)."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping

from balance_engine import metric_si, parse_formula
from block_registry import canonical_port

SCHEMA = "aspen-engineering-snapshot-v1"
BLOCK_TYPES = (
    "COMPR", "MCOMPR", "PUMP", "VALVE", "HEATER", "HEATX", "MHEATX",
    "FLASH2", "FLASH3", "DECANTER", "SEP", "SEP2", "MIXER", "FSPLIT",
    "RSTOIC", "RGIBBS", "REQUIL", "RYIELD", "RPLUG", "RCSTR", "RADFRAC",
    "DSTWU", "DISTL", "PETROFRAC", "MULTIFRAC",
)
NUM = re.compile(r"[-+]?(?:\d[\d,]*\.?\d*|\.\d+)(?:[EeDd][-+]?\d+|[-+]\d+)?")
BLOCK_HDR = re.compile(r"^\s*BLOCK:\s+(\S+)\s+MODEL:\s+(\S+?)(?:\s+\(CONTINUED\))?\s*$")
STREAM_HDR = re.compile(r"^\s*STREAM ID\s+(.+?)\s*$")


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    match = NUM.search(str(value).replace("−", "-"))
    if not match:
        return None
    try:
        token = match.group().replace(",", "").replace("D", "E").replace("d", "e")
        token = re.sub(r"(?<=\d)([+-]\d+)$", r"E\1", token)
        result = float(token)
        return result if math.isfinite(result) else None
    except ValueError:
        return None


def read_text(path: str | Path) -> str:
    data = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "gb18030", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise UnicodeError(f"cannot decode {path}")


def _atoms(formula: str) -> dict[str, float]:
    """Small formula reader; the full public parser lives in balance_engine."""
    try:
        return parse_formula(formula or "")
    except ValueError:
        return {}


def _hydrocarbons() -> dict[str, tuple[str, float, float]]:
    rows: dict[str, tuple[str, float, float]] = {}
    for count in range(1, 17):
        for suffix, formula, lhv in (
            ("", f"C{count}H{2*count+2}", 802.3 * count + 241.8),
            ("E", f"C{count}H{2*count}", 775.0 * count + 230.0),
            ("Y", f"C{count}H{2*count-2}", 748.0 * count + 220.0),
        ):
            if count == 1 and suffix:
                continue
            mw = 12.011 * count + 1.008 * int(re.search(r"H(\d+)", formula).group(1))
            for alias in (f"C{count}{suffix}", f"NC{count}{suffix}"):
                rows[alias] = formula, mw, lhv
    return rows


# alias -> (formula, kg/kmol, liquid LHV J/mol). Values are engineering data,
# not process results; unknown identifiers deliberately remain absent.
COMPONENT_DATA: dict[str, tuple[str, float, float]] = {
    "H2": ("H2", 2.016, 241820), "N2": ("N2", 28.014, 0),
    "O2": ("O2", 31.998, 0), "AIR": ("N2O2", 28.964, 0),
    "AR": ("Ar", 39.948, 0), "CO": ("CO", 28.010, 283000),
    "CO2": ("CO2", 44.0095, 0), "H2O": ("H2O", 18.0153, 0),
    "NH3": ("NH3", 17.0305, 382600), "H2S": ("H2S", 34.081, 518200),
    "SO2": ("SO2", 64.064, 0), "SO3": ("SO3", 80.063, 0),
    "NO": ("NO", 30.006, 0), "NO2": ("NO2", 46.0055, 0),
    "N2O": ("N2O", 44.0128, 0), "HCL": ("HCl", 36.4609, 0),
    "CL2": ("Cl2", 70.906, 0), "HF": ("HF", 20.0063, 0),
    "MEOH": ("CH4O", 32.0419, 726100), "METHANOL": ("CH4O", 32.0419, 726100),
    "ETHANOL": ("C2H6O", 46.0684, 1366900), "ETOH": ("C2H6O", 46.0684, 1366900),
    "IPA": ("C3H8O", 60.095, 2009600), "NPROPANOL": ("C3H8O", 60.095, 2009600),
    "NBUTANOL": ("C4H10O", 74.1216, 2673000), "EG": ("C2H6O2", 62.0678, 0),
    "DME": ("C2H6O", 46.0684, 1460000), "MTBE": ("C5H12O", 88.148, 3430000),
    "TAME": ("C6H14O", 102.174, 3990000), "EE": ("C4H10O", 74.1216, 2720000),
    "ACETALDEHYDE": ("C2H4O", 44.0526, 1075000), "ACETONE": ("C3H6O", 58.0791, 1789000),
    "FORMALDEHYDE": ("CH2O", 30.026, 563000), "FORMICACID": ("CH2O2", 46.0249, 0),
    "ACETICACID": ("C2H4O2", 60.052, 875000), "METHYLACETATE": ("C3H6O2", 74.0785, 1590000),
    "ETHYLACETATE": ("C4H8O2", 88.1051, 2238000), "MEA": ("CH5NO", 61.083, 0),
    "DEA": ("C4H11NO2", 105.137, 0), "MDEA": ("C5H13NO2", 119.163, 0),
    "TEA": ("C6H15NO3", 149.188, 0), "EDC": ("C2H4Cl2", 98.959, 0),
    "VCM": ("C2H3Cl", 62.498, 0), "TCE": ("C2HCl3", 131.388, 0),
    "CHLOROFORM": ("CHCl3", 119.378, 0), "CCL4": ("CCl4", 153.823, 0),
    "BENZENE": ("C6H6", 78.1118, 3268000), "TOLUENE": ("C7H8", 92.1408, 3910000),
    "ETHYLBENZENE": ("C8H10", 106.167, 4560000), "STYRENE": ("C8H8", 104.149, 4210000),
    "PXYLENE": ("C8H10", 106.167, 4560000), "OXYLENE": ("C8H10", 106.167, 4560000),
    "MXYLENE": ("C8H10", 106.167, 4560000), "NAPHTHALENE": ("C10H8", 128.1705, 5158000),
    "CYCLOHEXANE": ("C6H12", 84.1595, 3253000), "CYCLOPENTANE": ("C5H10", 70.133, 2750000),
    "ETHYLENE": ("C2H4", 28.053, 1411100), "PROPYLENE": ("C3H6", 42.0798, 2043000),
    "ACETYLENE": ("C2H2", 26.0373, 1300000), "BUTADIENE": ("C4H6", 54.0904, 2400000),
    "GLYCEROL": ("C3H8O3", 92.0938, 1660000), "FURFURAL": ("C5H4O2", 96.0846, 0),
    "PHENOL": ("C6H6O", 94.1112, 3053000), "ANILINE": ("C6H7N", 93.1265, 0),
    "CARBON": ("C", 12.011, 393500), "C": ("C", 12.011, 393500),
    "UREA": ("CH4N2O", 60.055, 0), "NAOH": ("NaOH", 39.9971, 0),
    "KOH": ("KOH", 56.1056, 0), "NACL": ("NaCl", 58.4428, 0),
    "CACO3": ("CaCO3", 100.0869, 0), "NAHCO3": ("NaHCO3", 84.0066, 0),
    "OLEUM": ("H2SO4", 98.0788, 0), "H2SO4": ("H2SO4", 98.0788, 0),
    "HNO3": ("HNO3", 63.0128, 0), "METHANE": ("CH4", 16.0425, 802300), "CH4": ("CH4", 16.0425, 802300),
}
COMPONENT_DATA.update(_hydrocarbons())
ALIASES = {key.replace("-", "").upper(): key for key in COMPONENT_DATA}
ALIASES.update({"WATER": "H2O", "STEAM": "H2O", "METHANOL": "MEOH", "ETHANOL": "ETHANOL"})

STANDARD_NBP_K: dict[str, float] = {
    "H2": 20.28, "HE": 4.22, "NE": 27.07, "N2": 77.36, "CO": 81.65,
    "AR": 87.30, "O2": 90.19, "CH4": 111.66, "KR": 119.93, "NO": 121.38,
    "XE": 165.03, "C2H4": 169.47, "C2H6": 184.55, "N2O": 184.67,
    "C2H2": 189.35, "HCL": 188.15, "H2S": 212.84, "COS": 222.95,
    "C3H6": 225.46, "C3H8": 231.02, "NH3": 239.82, "DME": 248.35,
    "CH3CL": 248.93, "VCM": 259.78, "SO2": 263.13, "C4H8": 266.90,
    "C4H6": 268.74, "NC4": 272.65, "NO2": 294.30, "HF": 292.67,
    "ACETALDEHYDE": 293.35, "NC5": 309.22, "CH2CL2": 312.90, "CS2": 319.38,
    "MTBE": 328.35, "ACETONE": 329.20, "BR2": 331.90, "CHLOROFORM": 334.32,
    "MEOH": 337.85, "CH3OH": 337.85, "NC6": 341.88, "NHEXANE": 341.88,
    "CCL4": 349.85, "ETHYLACETATE": 350.26, "ETHANOL": 351.44,
    "C2H5OH": 351.44, "BENZENE": 353.24, "CYCLOHEXANE": 353.87,
    "IPA": 355.41, "EDC": 356.65, "TAME": 359.50, "TCE": 360.34,
    "C3H7OH": 370.35, "NC7": 371.57, "NHEPTANE": 371.57, "H2O": 373.15,
    "WATER": 373.15, "TOLUENE": 383.79, "ACETICACID": 391.05, "NC8": 398.82,
    "NOCTANE": 398.82, "ETHYLBENZENE": 409.36, "PXYLENE": 411.51,
    "STYRENE": 418.31, "FURFURAL": 434.85, "MEA": 443.55, "NDECANE": 447.30,
    "PHENOL": 454.99, "ANILINE": 457.15, "NAPHTHALENE": 491.14,
    "MDEA": 520.35, "DEA": 542.04, "GLYCEROL": 563.15, "TEA": 608.55,
}


def component_record(cid: str, *, formula: str | None = None, mw: float | None = None,
                     is_pseudo: bool = False, **metadata: Any) -> dict[str, Any]:
    alias = cid.upper()
    data = COMPONENT_DATA.get(alias) or COMPONENT_DATA.get(ALIASES.get(alias, ""), (None, None, None))
    candidate = formula or (re.sub(r"-\d+$", "", cid) if is_pseudo else data[0])
    atoms = _atoms(candidate or "")
    formula = candidate or None
    if mw is None and atoms:
        masses = {"C": 12.011, "H": 1.008, "N": 14.0067, "O": 15.9994, "S": 32.065,
                  "AR": 39.948, "CL": 35.453, "NA": 22.9898, "K": 39.0983, "CA": 40.078}
        mw = sum(masses.get(e, 0.0) * n for e, n in atoms.items())
    nbp_k = number(metadata.get("nbp_K", metadata.get("nbp")))
    if nbp_k is None and not is_pseudo:
        nbp_k = STANDARD_NBP_K.get(alias, STANDARD_NBP_K.get(ALIASES.get(alias, "")))
    return {"cid": cid, "dbname": metadata.get("dbname", cid), "formula": formula,
            "mw": mw if mw is not None else data[1], "is_pseudo": bool(is_pseudo),
            "nbp_K": nbp_k, "api": number(metadata.get("api")),
            "sg": number(metadata.get("sg")), "atoms": atoms,
            "lhv_J_mol": number(metadata.get("lhv_J_mol", data[2])),
            "formula_source": metadata.get("formula_source", "metadata" if formula else "unknown")}


STREAM_FIELDS = {
    "T_K": ("TEMP", "C", 1.0), "P_Pa": ("PRES", "BAR", 1e5),
    "vfrac": ("VFRAC", "", 1), "mole_flow_kmol_h": ("KMOL/HR", "", 1),
    "mass_flow_kg_h": ("KG/HR", "", 1), "vol_flow_m3_h": ("CUM/SEC", "", 3600),
    "H_flow_W": ("WATT", "", 1), "H_J_kmol": ("J/KMOL", "", 1),
    "H_J_kg": ("J/KG", "", 1), "S_J_kmol_K": ("J/KMOL-K", "", 1),
    "density_kg_m3": ("KG/CUM", "", 1),
}


def _empty_stream(sid: str) -> dict[str, Any]:
    return {"sid": sid, **{key: None for key in STREAM_FIELDS},
            "T_C": None, "P_bar": None, "S_flow_W_K": None, "LHV_W": None,
            "component_mole_flows_kmol_h": {}, "component_mass_flows_kg_h": {},
            "provenance": {}, "notes": []}


def _set_field(stream: dict, field: str, value: Any, raw_unit: str, si_unit: str,
               source: str, factor: float = 1.0, offset: float = 0.0) -> None:
    parsed = number(value)
    if parsed is None:
        return
    stream[field] = parsed * factor + offset
    stream["provenance"][field] = {"raw_value": parsed, "raw_unit": raw_unit,
                                   "si_value": stream[field], "si_unit": si_unit, "source": source}


def _report_streams(text: str, components: dict[str, dict], quality: dict) -> dict[str, dict]:
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"\s*STREAM SECTION\s*$", line)), None)
    if start is None:
        return {}
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*UTILITY SECTION\s*$", lines[i])), len(lines))
    streams: dict[str, dict] = {}
    names: list[str] = []
    columns: list[int] = []
    section = ""
    for line in lines[start:end]:
        header = STREAM_HDR.match(line)
        if header:
            names = header.group(1).split()
            columns = [header.start(1) + header.group(1).index(name) - 3 for name in names]
            for sid in names:
                streams.setdefault(sid, _empty_stream(sid))
            section = ""
            continue
        if not names or not columns:
            continue
        label = line[:columns[0]].strip()
        upper = label.upper()
        if upper in {"COMPONENTS: KMOL/HR", "TOTAL FLOW:", "STATE VARIABLES:", "ENTHALPY:", "ENTROPY:", "DENSITY:"}:
            section = upper
            continue
        tail = line[min(columns):]
        if section == "COMPONENTS: KMOL/HR" or upper.startswith(("FROM :", "TO :")):
            values = tail.split()
        else:
            values = re.findall(r"MISSING|" + NUM.pattern, tail)
        if len(values) != len(names):
            continue
        if section == "COMPONENTS: KMOL/HR" and upper and not upper.startswith(("SUBSTREAM", "PHASE")):
            cid = upper.split()[0]
            for sid, raw in zip(names, values):
                value = number(raw)
                if value is not None:
                    stream = streams[sid]
                    stream["component_mole_flows_kmol_h"][cid] = value
                    comp = components.setdefault(cid, component_record(cid))
                    mw = comp.get("mw")
                    if mw is not None:
                        stream["component_mass_flows_kg_h"][cid] = value * mw
                    if value == 0 and stream[field := "component_mole_flows_kmol_h"].get(cid) is None:
                        quality["missing_fields"].append(f"streams.{sid}.component_mole_flows_kmol_h.{cid}")
            continue
        if upper.startswith("FROM :") or upper.startswith("TO :"):
            key = "source" if upper.startswith("FROM") else "destination"
            for sid, raw in zip(names, values):
                streams[sid][key] = None if raw in {"----", "MISSING", ""} else raw
            continue
        tokens = upper.split()
        key = tokens[0] if tokens else ""
        reported_unit = tokens[1].upper() if len(tokens) > 1 else ""
        if key == "TEMP":
            unit = reported_unit or "C"
            for sid, raw in zip(names, values):
                value = number(raw)
                if value is None:
                    continue
                if unit in {"K", "KELVIN"}:
                    t_k, t_c = value, value - 273.15
                elif unit in {"C", "CELSIUS", "DEGC"}:
                    t_c, t_k = value, value + 273.15
                elif unit in {"F", "FAHRENHEIT", "DEGF"}:
                    t_c = (value - 32.0) * 5.0 / 9.0
                    t_k = t_c + 273.15
                elif unit in {"R", "RANKINE"}:
                    t_k = value * 5.0 / 9.0
                    t_c = t_k - 273.15
                else:
                    continue
                stream = streams[sid]
                stream["T_K"], stream["T_C"] = t_k, t_c
                stream["provenance"]["T_K"] = {"raw_value": value, "raw_unit": unit, "si_value": t_k, "si_unit": "K", "source": "report"}
                stream["provenance"]["T_C"] = {"raw_value": value, "raw_unit": unit, "si_value": t_c, "si_unit": "C", "source": "report"}
            continue
        if key == "PRES":
            unit = reported_unit or "BAR"
            for sid, raw in zip(names, values):
                value = number(raw)
                if value is None:
                    continue
                if unit == "BAR":
                    p_pa = value * 1e5
                elif unit == "BARG":
                    p_pa = value * 1e5 + 101325.0
                elif unit == "ATM":
                    p_pa = value * 101325.0
                elif unit == "KPA":
                    p_pa = value * 1e3
                elif unit == "MPA":
                    p_pa = value * 1e6
                elif unit in {"PA", "N/SQM"}:
                    p_pa = value
                elif unit in {"PSIA", "PSI"}:
                    p_pa = value * 6894.75729
                else:
                    continue
                stream = streams[sid]
                stream["P_Pa"], stream["P_bar"] = p_pa, p_pa / 1e5
                stream["provenance"]["P_Pa"] = {"raw_value": value, "raw_unit": unit, "si_value": p_pa, "si_unit": "Pa", "source": "report"}
            continue
        mapping = {"VFRAC": ("vfrac", "", 1),
                   "KMOL/HR": ("mole_flow_kmol_h", "", 1),
                   "KG/HR": ("mass_flow_kg_h", "", 1),
                   "CUM/SEC": ("vol_flow_m3_h", "m3/h", 3600),
                   "CUM/HR": ("vol_flow_m3_h", "m3/h", 1.0),
                   "L/MIN": ("vol_flow_m3_h", "m3/h", 0.06),
                   "WATT": ("H_flow_W", "WATT", 1),
                   "KW": ("H_flow_W", "WATT", 1e3),
                   "MW": ("H_flow_W", "WATT", 1e6),
                   "J/KMOL": ("H_J_kmol", "J/KMOL", 1),
                   "KJ/KMOL": ("H_J_kmol", "J/KMOL", 1e3),
                   "J/KG": ("H_J_kg", "J/KG", 1),
                   "KJ/KG": ("H_J_kg", "J/KG", 1e3),
                   "J/KMOL-K": ("S_J_kmol_K", "J/KMOL-K", 1),
                   "KJ/KMOL-K": ("S_J_kmol_K", "J/KMOL-K", 1e3),
                   "KG/CUM": ("density_kg_m3", "KG/CUM", 1)}
        if key not in mapping:
            continue
        field, si_unit, factor = mapping[key]
        for sid, raw in zip(names, values):
            stream = streams[sid]
            _set_field(stream, field, raw, key, si_unit, "report", factor)
            if field == "S_J_kmol_K" and stream[field] is not None and stream["mole_flow_kmol_h"] is not None:
                stream["S_flow_W_K"] = stream[field] * stream["mole_flow_kmol_h"] / 3600.0
    for sid, stream in streams.items():
        for field in STREAM_FIELDS:
            if stream[field] is None:
                quality["missing_fields"].append(f"streams.{sid}.{field}")
        unknown = [cid for cid, flow in stream["component_mole_flows_kmol_h"].items() if flow > 0 and components[cid].get("lhv_J_mol") is None]
        if unknown:
            stream["notes"].append("LHV_PARTIAL_UNKNOWN:" + ",".join(unknown))
            stream["LHV_W"] = sum(flow * (components[cid].get("lhv_J_mol") or 0.0)
                                  for cid, flow in stream["component_mole_flows_kmol_h"].items()) / 3600.0
            quality["notes"].append(f"streams.{sid}: LHV excludes {unknown}")
        else:
            stream["LHV_W"] = sum(flow * (components[cid].get("lhv_J_mol") or 0.0)
                                  for cid, flow in stream["component_mole_flows_kmol_h"].items()) / 3600.0
        if stream["mass_flow_kg_h"] is None and stream["component_mass_flows_kg_h"]:
            stream["mass_flow_kg_h"] = sum(stream["component_mass_flows_kg_h"].values())
        if stream["mole_flow_kmol_h"] is None and stream["component_mole_flows_kmol_h"]:
            stream["mole_flow_kmol_h"] = sum(stream["component_mole_flows_kmol_h"].values())
        if stream["H_flow_W"] is None and stream["H_J_kmol"] is not None and stream["mole_flow_kmol_h"] is not None:
            stream["H_flow_W"] = stream["H_J_kmol"] * stream["mole_flow_kmol_h"] / 3600.0
    return streams


def _report_blocks(text: str, quality: dict) -> dict[str, dict]:
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"\s*U-O-S BLOCK SECTION\s*$", line)), None)
    if start is None:
        return {}
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*STREAM SECTION\s*$", lines[i])), len(lines))
    blocks: dict[str, dict] = {}
    current: dict | None = None
    balances = ("MOLE(", "MASS(", "ENTHALPY(")
    for line in lines[start:end]:
        header = BLOCK_HDR.match(line)
        if header:
            bid, model = header.groups()
            current = blocks.setdefault(bid, {"bid": bid, "model": model, "inlets": [], "outlets": [],
                                              "metrics": {}, "total_balance": {}, "port_labels": {}})
            continue
        if current is None:
            continue
        upper = line.strip().upper()
        inlet = re.match(r"INLET STREAM:\s+(\S+)", upper)
        outlet = re.match(r"OUTLET (?:(VAPOR|LIQUID|DISTILLATE|BOTTOMS) )?STREAM:\s+(\S+)", upper)
        if inlet and inlet.group(1) not in current["inlets"]:
            current["inlets"].append(inlet.group(1))
        if outlet:
            sid = outlet.group(2)
            if sid not in current["outlets"]:
                current["outlets"].append(sid)
            if outlet.group(1):
                current["port_labels"][sid] = outlet.group(1)
        if upper.startswith(balances):
            key = next(name for prefix, name in (("MOLE(", "mole"), ("MASS(", "mass"), ("ENTHALPY(", "enthalpy")) if upper.startswith(prefix))
            values = [number(token) for token in NUM.findall(line)]
            if len(values) >= 2:
                suffix = {"mole": "kmol_h", "mass": "kg_h", "enthalpy": "W"}[key]
                for direction, value in zip(("in", "out"), values[:2]):
                    field = f"{key}_{direction}_{suffix}"
                    current["total_balance"][field] = value
                    if value is None:
                        quality["missing_fields"].append(f"blocks.{current['bid']}.total_balance.{field}")
            continue
        match = re.match(r"\s*(.+?)\s{2,}(.+?)\s*$", line)
        if match and current["model"] in BLOCK_TYPES:
            label, raw = match.groups()
            tokens = raw.split()
            numeric = [(index, number(token)) for index, token in enumerate(tokens)]
            numeric = [(index, value) for index, value in numeric if value is not None]
            if not numeric:
                continue
            value_index, value = numeric[0]
            before, after = tokens[:value_index], tokens[value_index + 1:]
            known_units = {"WATT", "KW", "MW", "GW", "HP", "HORSEPOWER", "CAL/SEC", "KCAL/SEC", "KCAL/HR",
                           "J/SEC", "KJ/HR", "MJ/HR", "GJ/HR", "BTU/HR", "BAR", "C", "K", "METER", "M", "FT",
                           "IN", "MM", "SQM", "M2", "SQFT", "FT2", "KMOL/HR", "KG/HR", "CUM/SEC", "CUM", "M3",
                           "CUFT", "FT3", "L", "LITER", "J/KG", "J/KMOL", "J/KMOL-K", "J/SEC-K", "SEC", "$/SEC"}
            if after and number(after[0]) is None:
                unit = after[0]
            elif before and before[-1].upper() in known_units:
                unit = before[-1]
                label = " ".join([label, *before[:-1]]).strip()
            else:
                unit = None
            key = re.sub(r"[^A-Z0-9]+", "_", label.upper()).strip("_")
            suffix = re.sub(r"[^A-Z0-9]+", "_", (unit or "").upper()).strip("_")
            if suffix and key.endswith("_" + suffix):
                key = key[:-(len(suffix) + 1)]
            else:
                key = re.sub(r"_(?:WATT|BAR|C|K|METER|SQM|KMOL_HR|KG_HR|CUM_SEC|J_KG|J_KMOL|J_SEC_K|SEC)$", "", key)
            if key == "DIAMETER" and suffix == "METER":
                key = "COLUMN_DIAMETER"
            record = {"value": value, "unit": unit}
            if key in {"COLUMN_DIAMETER", "FLOODING_FACTOR"}:
                previous = current["metrics"].get(key, {})
                if isinstance(previous.get("value"), (int, float)):
                    record["value"] = max(previous["value"], value)
                    record["section_values"] = sorted(set([*previous.get("section_values", [previous["value"]]), value]))
            current["metrics"][key] = record
    for block in blocks.values():
        if not block["total_balance"]:
            quality["missing_fields"].append(f"blocks.{block['bid']}.total_balance")
    return blocks


def _paragraph(text: str, keyword: str) -> str:
    match = re.search(rf"^\s*{re.escape(keyword)}\s*\n(.*?)(?=^\S)", text, re.M | re.S | re.I)
    return match.group(1) if match else ""


def _inp_metadata(text: str) -> tuple[dict[str, dict], dict, str | None]:
    components: dict[str, dict] = {}
    for line in _paragraph(text, "COMPONENTS").splitlines():
        tokens = line.split()
        if len(tokens) >= 2 and not tokens[0].startswith(";"):
            cid, alias = tokens[:2]
            components[cid.upper()] = component_record(cid.upper(), formula=None if components.get(cid.upper(), {}).get("formula") else None,
                                                       dbname=alias)
    for match in re.finditer(r"(?im)^\s*(\S+)\s+\S+\s+PSEUDO\b.*$", text):
        cid = match.group(1).upper()
        components[cid] = component_record(cid, is_pseudo=True, dbname=cid)
    blocks: dict[str, dict] = {}
    for match in re.finditer(r"(?im)^\s*BLOCK\s+(\S+)\s+(\S+)\s*$", text):
        bid, model = match.groups()
        if model.upper() not in BLOCK_TYPES:
            continue
        blocks[bid] = {"bid": bid, "model": model.upper(), "inlets": [], "outlets": [], "metrics": {}, "total_balance": {}, "port_labels": {}}
    flowsheet = _paragraph(text, "FLOWSHEET")
    heatx: dict[str, dict[str, str]] = {}
    for match in re.finditer(r"(?im)^\s*BLOCK\s+(\S+)\s+IN=(.*?)\s+OUT=(.*?)\s*$", flowsheet):
        bid, ins, outs = match.groups()
        block = blocks.setdefault(bid, {"bid": bid, "model": "", "inlets": [], "outlets": [], "metrics": {}, "total_balance": {}, "port_labels": {}})
        block["inlets"] = ins.split()
        block["outlets"] = outs.split()
    for bid, block in list(blocks.items()):
        body_match = re.search(rf"(?ims)^\s*BLOCK\s+{re.escape(bid)}\s+{re.escape(block['model'])}\s*\n(.*?)(?=^\S)", text)
        body = body_match.group(1) if body_match else ""
        if block["model"] == "HEATX":
            feeds = re.search(r"FEEDS\s+HOT=(\S+)\s+COLD=(\S+)", body, re.I)
            hot = re.search(r"OUTLETS-HOT\s+(\S+)", body, re.I)
            cold = re.search(r"OUTLETS-COLD\s+(\S+)", body, re.I)
            if feeds and hot and cold:
                heatx[bid] = {"hot_in": feeds.group(1), "hot_out": hot.group(1),
                              "cold_in": feeds.group(2), "cold_out": cold.group(1)}
        elif block["model"] == "MHEATX":
            for side, si, so in re.findall(r"(HOT|COLD)-SIDE\s+IN=(\S+)\s+OUT=(\S+)", body, re.I):
                heatx.setdefault(bid, {})[f"{side.lower()}_in"] = si
                heatx.setdefault(bid, {})[f"{side.lower()}_out"] = so
        elif block["model"] == "DISTL":
            for sid in block["outlets"]:
                if re.search(r"DIST", sid, re.I):
                    block["port_labels"][sid] = "DISTILLATE"
                elif re.search(r"BOT", sid, re.I):
                    block["port_labels"][sid] = "BOTTOMS"
    prop = re.search(r"(?im)^\s*PROPERTIES\s+(\S+)", text)
    return components, {"blocks": blocks, "heatx": heatx}, prop.group(1) if prop else None


def _spec_metadata(spec: Mapping[str, Any] | None) -> tuple[dict[str, dict], dict, str | None]:
    if not spec:
        return {}, {}, None
    components: dict[str, dict] = {}
    entries = spec.get("components", [])
    if isinstance(entries, dict):
        entries = [{"id": key, **(value if isinstance(value, dict) else {"formula": value})} for key, value in entries.items()]
    for item in entries:
        if isinstance(item, str):
            components[item.upper()] = component_record(item.upper())
        elif isinstance(item, Mapping):
            cid = str(item.get("id") or item.get("name") or "").upper()
            if cid:
                components[cid] = component_record(cid, formula=item.get("formula"), mw=number(item.get("mw")),
                                                   is_pseudo=bool(item.get("is_pseudo")), dbname=item.get("dbname", cid), **item)
    for item in spec.get("pseudocomponents", []) or []:
        if isinstance(item, Mapping):
            cid = str(item.get("id") or item.get("name") or "").upper()
            if cid:
                components[cid] = component_record(cid, formula=item.get("formula"), mw=number(item.get("mw")),
                                                   is_pseudo=True, **item)
    blocks: dict[str, dict] = {}
    connections = spec.get("connections", []) or []
    for item in spec.get("blocks", []) or []:
        if isinstance(item, str):
            blocks[item] = {"bid": item, "model": "", "inlets": [], "outlets": [], "metrics": {}, "total_balance": {}, "port_labels": {}}
        elif isinstance(item, Mapping):
            bid = str(item.get("id") or item.get("name") or "")
            blocks[bid] = {"bid": bid, "model": str(item.get("type") or item.get("model") or "").upper(),
                           "inlets": list(item.get("inlets", [])), "outlets": list(item.get("outlets", [])),
                           "metrics": item.get("metrics", {}), "total_balance": item.get("total_balance", {}), "port_labels": {}}
    for connection in connections:
        if not isinstance(connection, Mapping):
            continue
        source, dest = str(connection.get("from", "")), str(connection.get("to", ""))
        if source and source != "FEED" and source in blocks and dest not in blocks:
            if dest and dest not in blocks[source]["outlets"]:
                blocks[source]["outlets"].append(dest)
        if dest and dest in blocks and source not in blocks:
            if source and source not in blocks[dest]["inlets"]:
                blocks[dest]["inlets"].append(source)
    return components, {"blocks": blocks, "heatx": {}}, spec.get("property_method")


def _topology(blocks: Mapping[str, Mapping], streams: Mapping[str, Mapping], heatx: Mapping[str, Mapping]) -> dict:
    edges = []
    feeds: set[str] = set()
    outlets: set[str] = set()
    for bid, block in blocks.items():
        for sid in block.get("inlets", []):
            edges.append({"stream": sid, "from": streams.get(sid, {}).get("source"), "to": bid, "direction": "in"})
        for sid in block.get("outlets", []):
            edges.append({"stream": sid, "from": bid, "to": streams.get(sid, {}).get("destination"), "direction": "out"})
    producers = {edge["from"] for edge in edges if edge["from"]}
    consumers = {edge["to"] for edge in edges if edge["to"]}
    all_streams = set(streams) | {edge["stream"] for edge in edges}
    for sid in all_streams:
        stream = streams.get(sid, {})
        source, dest = stream.get("source"), stream.get("destination")
        if (source in (None, "", "----") or source not in producers) and dest in blocks:
            feeds.add(sid)
        if (dest in (None, "", "----") or dest not in consumers) and source in blocks:
            outlets.add(sid)
    return {"boundary_feeds": sorted(feeds), "boundary_outlets": sorted(outlets),
            "internal_streams": sorted(all_streams - feeds - outlets), "connections": edges,
            "heat_exchanger_sides": dict(heatx)}


def _report_components(text: str, quality: dict) -> dict[str, dict]:
    section = _paragraph(text, "COMPONENTS")
    components: dict[str, dict] = {}
    for line in section.splitlines():
        tokens = line.split()
        if len(tokens) >= 4 and re.fullmatch(r"[A-Z][A-Z0-9-]*", tokens[0]):
            cid = tokens[0]
            components[cid] = component_record(cid, formula=None if tokens[2] == cid else tokens[2], is_pseudo=tokens[1] == "P")
    for cid in list(components):
        comp = components[cid]
        if comp["formula"] == cid and comp["mw"] is None:
            quality["missing_fields"].append(f"components.{cid}.mw")
    return components


def _com_get(conn: Any, path: str) -> Any:
    result = conn.get(path)
    return result[0] if isinstance(result, tuple) and len(result) == 2 else result


def _com_candidates(conn: Any, *paths: str) -> tuple[Any, str, str]:
    for path in paths:
        try:
            result = conn.get(path)
            value = result[0] if isinstance(result, tuple) and len(result) == 2 else result
            unit = str(result[1]) if isinstance(result, tuple) and len(result) == 2 else ""
            if value is not None:
                return value, unit, path
        except Exception:
            continue
    return None, "", paths[0]


def _com_children(conn: Any, path: str) -> list[str]:
    lister = getattr(conn, "list_children", None)
    if callable(lister):
        return list(lister(path))
    node = conn.find_node(path) if callable(getattr(conn, "find_node", None)) else None
    elements = getattr(node, "Elements", node) if node is not None else []
    return [str(getattr(child, "Name", child)) for child in elements]


def _extract_com(conn: Any, components: dict[str, dict], blocks: dict[str, dict], quality: dict) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    streams: dict[str, dict] = {}
    stream_fields = {
        "T_K": ("RES_TEMP", "TEMP"), "P_Pa": ("RES_PRES", "PRES"),
        "vfrac": ("RES_VFRAC", "VFRAC"), "mole_flow_kmol_h": ("RES_MOLEFLOW", "TOT-MOLE"),
        "mass_flow_kg_h": ("RES_MASSFLOW", "TOT-MASS"), "vol_flow_m3_h": ("RES_VOLFLOW", "VOL-FLOW/CUM"),
        "H_flow_W": ("ENTHALPY-FLO", "HMX_FLOW"), "H_J_kmol": ("ENTHALPY/MOLE", "HMX"),
        "H_J_kg": ("ENTHALPY/MASS", "HMX/MASS"), "S_J_kmol_K": ("ENTROPY/MOLE", "SMX"),
        "density_kg_m3": ("MASS-DENSITY", "RHOMX"),
    }
    for sid in _com_children(conn, r"\Data\Streams"):
        stream = _empty_stream(sid)
        base = rf"\Data\Streams\{sid}\Output"
        for field, leaves in stream_fields.items():
            raw, unit, path = _com_candidates(conn, *(base + "\\" + leaf for leaf in leaves))
            unit = unit.upper().replace(" ", "")
            factor, offset = 1.0, 0.0
            if field == "T_K" and unit in {"C", "DEGC", "CELSIUS", "°C"}:
                offset = 273.15
            elif field == "P_Pa":
                factor = {"BAR": 1e5, "KPA": 1e3, "MPA": 1e6, "N/SQM": 1.0, "PA": 1.0}.get(unit, 1.0)
            elif field == "mole_flow_kmol_h":
                factor = {"KMOL/HR": 1.0, "KMOL/SEC": 3600.0, "MOL/HR": 0.001, "KMOL/H": 1.0}.get(unit, 1.0)
            elif field == "mass_flow_kg_h":
                factor = {"KG/HR": 1.0, "KG/SEC": 3600.0, "KG/H": 1.0}.get(unit, 1.0)
            elif field == "vol_flow_m3_h":
                factor = {"CUM/SEC": 3600.0, "CUM/HR": 1.0, "L/MIN": 0.06, "M3/S": 3600.0, "M3/H": 1.0}.get(unit, 1.0)
            _set_field(stream, field, raw, unit, {"T_K": "K", "P_Pa": "Pa", "vol_flow_m3_h": "m3/h"}.get(field, ""), "com:" + path, factor, offset)
        stream["T_C"] = None if stream["T_K"] is None else stream["T_K"] - 273.15
        stream["P_bar"] = None if stream["P_Pa"] is None else stream["P_Pa"] / 1e5
        for cid in _com_children(conn, rf"\Data\Components"):
            try:
                flow = number(_com_get(conn, rf"\Data\Streams\{sid}\Output\MOLEFLOW\MIXED\{cid}"))
            except Exception:
                try:
                    flow = number(_com_get(conn, rf"\Data\Streams\{sid}\Output\MOLEFLOW\{cid}"))
                except Exception:
                    flow = None
            if flow is not None:
                stream["component_mole_flows_kmol_h"][cid] = flow
        streams[sid] = stream
    for bid in _com_children(conn, r"\Data\Blocks"):
        model = ""
        try:
            model = str(_com_get(conn, rf"\Data\Blocks\{bid}\Input\MODEL")).upper()
        except Exception:
            pass
        block = blocks.setdefault(bid, {"bid": bid, "model": model, "inlets": [], "outlets": [], "metrics": {}, "total_balance": {}, "port_labels": {}})
        for port in _com_children(conn, rf"\Data\Blocks\{bid}\Ports"):
            canonical = canonical_port(model, port)
            if canonical is None:
                continue
            direction, _ = canonical
            for sid in _com_children(conn, rf"\Data\Blocks\{bid}\Ports\{port}"):
                target = block["inlets"] if direction == "input" else block["outlets"]
                if sid not in target:
                    target.append(sid)
        for leaf in _com_children(conn, rf"\Data\Blocks\{bid}\Output"):
            try:
                result = conn.get(rf"\Data\Blocks\{bid}\Output\{leaf}")
            except Exception:
                continue
            value = result[0] if isinstance(result, tuple) and len(result) == 2 else result
            unit = str(result[1]) if isinstance(result, tuple) and len(result) == 2 else ""
            if number(value) is not None or value in (None, "MISSING"):
                blocks[bid]["metrics"][leaf] = {"value": number(value), "unit": unit or None}
    utilities: dict[str, dict] = {}
    for uid in _com_children(conn, r"\Data\Utilities"):
        record = {"uid": uid, "type": None, "usage_value": None, "usage_unit": None,
                  "usage_W": None, "duty_W": None, "co2_kg_h": None, "price_value": None,
                  "price_unit": None, "price_currency": None, "price_per_J": None,
                  "emission_factor_kg_J": None, "users": []}
        for leaf in _com_children(conn, rf"\Data\Utilities\{uid}\Output"):
            try:
                value, unit = conn.get(rf"\Data\Utilities\{uid}\Output\{leaf}")
            except Exception:
                continue
            if leaf.startswith("UTL_USAGE"):
                record["users"].append({"block": leaf[len("UTL_USAGE"):], "usage_value": number(value),
                                        "usage_unit": unit, "usage_W": number(value)})
            elif leaf == "UTL_TCOST":
                record["price_value"] = number(value)
                record["price_unit"] = unit
                record["price_per_J"] = number(value)
        users = record["users"]
        if users and all(row["usage_value"] is not None for row in users):
            record["usage_value"] = sum(row["usage_value"] for row in users)
            record["usage_unit"] = users[0]["usage_unit"]
            record["usage_W"] = record["usage_value"]
        utilities[uid] = record
    for sid, stream in streams.items():
        for field in STREAM_FIELDS:
            if stream[field] is None:
                quality["missing_fields"].append(f"streams.{sid}.{field}")
    return streams, blocks, utilities


def _report_utilities(text: str) -> dict[str, dict]:
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"\s*UTILITY SECTION\s*$", line)), None)
    if start is None:
        return {}
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*PROBLEM STATUS SECTION\s*$", lines[i])), len(lines))
    utilities: dict[str, dict] = {}
    current = None
    usage_units: list[str] = []
    for line in lines[start:end]:
        match = re.match(r"\s*UTILITY USAGE:\s+(\S+)\s+\(([^)]+)\)", line)
        if match:
            uid, kind = match.groups()
            current = utilities.setdefault(uid, {"uid": uid, "type": kind, "usage_value": None,
                "usage_unit": None, "usage_W": None, "duty_W": None, "co2_kg_h": None,
                "price_value": None, "price_unit": None, "price_currency": None,
                "price_per_J": None, "cost_per_s": None, "energy_per_kg_J": None,
                "emission_factor_kg_J": None, "users": []})
            usage_units = []
            continue
        if current is None:
            continue
        upper = line.strip().upper()
        if upper.startswith("BLOCK ID"):
            usage_units = []
            continue
        if upper.startswith("CO2 EMISSION FACTOR") or upper.startswith("PRICE") or upper.startswith("INDEXED PRICE"):
            tokens = line.split()
            if len(tokens) >= 2:
                value = number(tokens[-2])
                unit = tokens[-1]
                if upper.startswith("CO2"):
                    current["emission_factor_kg_J"] = value
                elif not upper.startswith("INDEXED"):
                    current["price_value"] = value
                    current["price_unit"] = unit
                    current["price_currency"] = "USD" if "$" in unit else None
                    current["price_per_J"] = value if unit.upper() == "$/J" else None
            continue
        if upper.startswith("COOLING VALUE") or upper.startswith("HEATING VALUE"):
            tokens = line.split()
            if len(tokens) >= 2:
                value = number(tokens[-2])
                current["cooling_value_J_kg" if upper.startswith("COOLING") else "heating_value_J_kg"] = value
                current["energy_per_kg_J"] = value
            continue
        tokens = line.split()
        if tokens and all(number(token) is None for token in tokens) and any(unit in upper for unit in ("WATT", "KG/HR", "KMOL/HR", "GJ/HR", "$/SEC")):
            usage_units = tokens
            continue
        values = [number(token) for token in NUM.findall(" ".join(tokens[1:] if upper.startswith("TOTAL:") else tokens[2:]))]
        if upper.startswith("TOTAL:") and len(values) >= 2:
            current["duty_W"] = values[0]
            current["usage_value"] = values[1]
            current["usage_unit"] = usage_units[1] if len(usage_units) > 1 else None
            current["usage_W"] = metric_si({"value": values[1], "unit": current["usage_unit"]}, "power") if (current["usage_unit"] or "").upper() in {"WATT", "KW", "MW", "GW"} else None
            if len(values) >= 3:
                current["cost_per_s"] = values[2]
            if len(values) >= 4:
                current["co2_kg_h"] = values[3]
        elif len(values) >= 2 and len(tokens) >= 2 and tokens[1] in BLOCK_TYPES:
            user = {"block": tokens[0], "duty_W": values[0], "usage_value": values[1],
                    "usage_unit": usage_units[1] if len(usage_units) > 1 else None,
                    "usage_W": metric_si({"value": values[1], "unit": usage_units[1]}, "power") if len(usage_units) > 1 and usage_units[1].upper() in {"WATT", "KW", "MW", "GW"} else None}
            if len(values) >= 3:
                user["cost_per_s"] = values[2]
            if len(values) >= 4:
                user["co2_kg_h"] = values[3]
            current["users"].append(user)
    return utilities


def _fill_stream_topology(streams: dict, blocks: dict) -> None:
    for bid, block in blocks.items():
        for sid in block.get("inlets", []):
            if sid in streams:
                streams[sid]["destination"] = streams[sid].get("destination") or bid
        for sid in block.get("outlets", []):
            if sid in streams:
                streams[sid]["source"] = streams[sid].get("source") or bid
    for sid, stream in streams.items():
        stream.setdefault("source", None)
        stream.setdefault("destination", None)


def _complete(streams: dict, components: dict, blocks: dict, utilities: dict,
              quality: dict | None = None) -> None:
    for stream in streams.values():
        flows = stream.get("component_mole_flows_kmol_h", {})
        masses = stream.get("component_mass_flows_kg_h", {})
        if stream.get("mass_flow_kg_h") is None and masses:
            stream["mass_flow_kg_h"] = sum(masses.values())
        if stream.get("mole_flow_kmol_h") is None and flows:
            stream["mole_flow_kmol_h"] = sum(flows.values())
        entropy = stream.get("S_J_kmol_K")
        if stream.get("S_flow_W_K") is None and entropy is not None and stream.get("mole_flow_kmol_h") is not None:
            stream["S_flow_W_K"] = entropy * stream["mole_flow_kmol_h"] / 3600.0
        if stream.get("H_flow_W") is None and stream.get("H_J_kmol") is not None and stream.get("mole_flow_kmol_h") is not None:
            stream["H_flow_W"] = stream["H_J_kmol"] * stream["mole_flow_kmol_h"] / 3600.0
        unknown = [cid for cid, flow in flows.items() if flow > 0 and components.get(cid, {}).get("lhv_J_mol") is None]
        stream["LHV_W"] = sum(flow * (components.get(cid, {}).get("lhv_J_mol") or 0.0) for cid, flow in flows.items()) / 3600.0
        if unknown and "LHV_PARTIAL_UNKNOWN" not in stream.get("notes", []):
            stream.setdefault("notes", []).append("LHV_PARTIAL_UNKNOWN:" + ",".join(unknown))
    if quality is not None:
        missing = set(quality.get("missing_fields", []))
        for sid, stream in streams.items():
            for field in (*STREAM_FIELDS, "S_flow_W_K", "H_flow_W"):
                if stream.get(field) is not None:
                    missing.discard(f"streams.{sid}.{field}")
        for bid, block in blocks.items():
            for field, value in block.get("total_balance", {}).items():
                if value is not None:
                    missing.discard(f"blocks.{bid}.total_balance.{field}")
        quality["missing_fields"] = sorted(missing)
    for block in blocks.values():
        ins, outs = block.get("inlets", []), block.get("outlets", [])
        balance = block.setdefault("total_balance", {})
        for key, field in (("mole", "mole_flow_kmol_h"), ("mass", "mass_flow_kg_h"), ("enthalpy", "H_flow_W")):
            for direction, ids in (("in", ins), ("out", outs)):
                target = f"{key}_{direction}_{'W' if key == 'enthalpy' else 'kg_h' if key == 'mass' else 'kmol_h'}"
                values = [streams[sid].get(field) for sid in ids if sid in streams]
                if values and all(value is not None for value in values):
                    balance[target] = sum(values)
        model = block.get("model", "")
        if model in {"DISTL", "DSTWU"} and len(block.get("outlets", [])) == 2:
            labels = block["port_labels"]
            def port_order(sid: str) -> tuple[int, float]:
                label = labels.get(sid, "").upper()
                if "DIST" in label:
                    return 0, 0.0
                if "BOT" in label:
                    return 1, 0.0
                return 1, -(streams.get(sid, {}).get("T_K") or 0.0)
            block["outlets"] = sorted(block["outlets"], key=port_order)


def _base(components: dict, blocks: dict, property_method: str | None, channels: list[str]) -> dict:
    return {"schema_version": SCHEMA, "property_method": property_method, "components": components,
            "blocks": blocks, "streams": {}, "utilities": {}, "topology": {},
            "source_channels": channels, "quality": {"missing_fields": [], "notes": []}}


def extract_from_report(report_path: str | Path, *, inp_path: str | Path | None = None,
                        spec: Mapping[str, Any] | None = None) -> dict:
    """Parse a V14/V15 report without modifying the source or launching Aspen."""
    text = read_text(report_path)
    quality: dict = {"missing_fields": [], "notes": []}
    components = _report_components(text, quality)
    blocks = _report_blocks(text, quality)
    streams = _report_streams(text, components, quality)
    heatx: dict[str, dict] = {}
    method = None
    if inp_path and Path(inp_path).suffix.lower() == ".inp" and Path(inp_path).is_file():
        inp = read_text(inp_path)
        inp_components, metadata, method = _inp_metadata(inp)
        components = {**inp_components, **components}
        for bid, ports in metadata["blocks"].items():
            if bid in blocks:
                for key in ("inlets", "outlets", "port_labels"):
                    blocks[bid][key] = ports.get(key) or blocks[bid].get(key) or ({} if key == "port_labels" else [])
            else:
                blocks[bid] = ports
        heatx = metadata["heatx"]
    if spec:
        spec_components, metadata, spec_method = _spec_metadata(spec)
        components = {**spec_components, **components}
        for bid, block in metadata["blocks"].items():
            blocks.setdefault(bid, block)
        heatx = {**heatx, **metadata["heatx"]}
        method = method or spec_method
    utilities = _report_utilities(text)
    _fill_stream_topology(streams, blocks)
    _complete(streams, components, blocks, utilities, quality)
    snapshot = _base(components, blocks, method, ["report"])
    snapshot.update(streams=streams, utilities=utilities, topology=_topology(blocks, streams, heatx), quality=quality)
    snapshot["quality"]["missing_fields"] = sorted(set(quality["missing_fields"]))
    return snapshot


def extract_from_connection(conn: Any, *, inp_path: str | Path | None = None,
                            spec: Mapping[str, Any] | None = None,
                            report_path: str | Path | None = None) -> dict:
    """Read a live connection through its get/find_node duck-type interface."""
    snapshot = extract_from_report(report_path, inp_path=inp_path, spec=spec) if report_path else _base({}, {}, None, ["com"])
    streams, blocks, utilities = _extract_com(conn, snapshot["components"], snapshot["blocks"], snapshot["quality"])
    report_streams = snapshot["streams"]
    for sid, stream in streams.items():
        for field, value in stream.items():
            if value in (None, {}, []) and sid in report_streams:
                stream[field] = report_streams[sid].get(field)
    snapshot["utilities"] = {**snapshot["utilities"], **utilities}
    if not snapshot["components"]:
        for cid in _com_children(conn, r"\Data\Components"):
            try:
                snapshot["components"][cid] = component_record(cid, formula=_com_get(conn, rf"\Data\Components\{cid}\Input\FORMULA"))
            except Exception:
                snapshot["components"][cid] = component_record(cid)
    _fill_stream_topology(streams, blocks)
    _complete(streams, snapshot["components"], blocks, snapshot["utilities"], snapshot["quality"])
    snapshot.update(streams=streams, blocks=blocks, source_channels=["com", "report"] if report_path else ["com"])
    snapshot["topology"] = _topology(blocks, streams, snapshot["topology"].get("heat_exchanger_sides", {}))
    snapshot["quality"]["missing_fields"] = sorted(set(snapshot["quality"]["missing_fields"]))
    return snapshot


def extract_snapshot(*, workspace: str | Path | None = None, report_path: str | Path | None = None,
                     inp_path: str | Path | None = None, spec_path: str | Path | None = None,
                     conn: Any = None) -> dict:
    if workspace:
        root = Path(workspace)
        report_path = report_path or _first_existing(root / "run.rep", root / "verification/run.rep")
        inp_path = inp_path or _first_existing(root / "case.inp", root / "build.inp")
        spec_path = spec_path or root / "process_spec.json"
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8")) if spec_path and Path(spec_path).is_file() else None
    if conn is not None:
        return extract_from_connection(conn, inp_path=inp_path, spec=spec, report_path=report_path)
    if not report_path:
        raise ValueError("report_path or a workspace containing run.rep is required")
    return extract_from_report(report_path, inp_path=inp_path, spec=spec)


def _first_existing(*paths: Path) -> Path | None:
    return next((path for path in paths if path.is_file()), None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--inp", type=Path)
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    snapshot = extract_snapshot(workspace=args.workspace, report_path=args.report, inp_path=args.inp, spec_path=args.spec)
    text = json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
