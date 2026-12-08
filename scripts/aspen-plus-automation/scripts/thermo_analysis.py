"""Problem-table pinch analysis and physical/Szargut chemical exergy accounting."""
from __future__ import annotations

import math
from typing import Any, Mapping

from balance_engine import _metric, external_work_or_heat, metric_si, parse_formula, shaft_work_or_heat
from engineering_extractor import STANDARD_NBP_K

R_KJ_MOL_K = 0.008314462618
ELEMENT_EX0_J_MOL = {
    "C": 410260.0, "H": 118045.0, "O": 1985.0, "N": 360.0,
    "S": 609600.0, "AR": 11690.0, "HE": 30370.0, "NE": 27190.0,
    "KR": 34360.0, "XE": 40330.0, "CL": 61800.0, "F": 233150.0,
    "BR": 50600.0, "I": 87350.0,
}
EX0_GAS_KJ_MOL: dict[str, float] = {
    "H2": 236.09, "N2": 0.72, "O2": 3.97, "AR": 11.69, "CO": 275.10,
    "CO2": 19.87, "H2O": 9.50, "NH3": 337.90, "H2S": 812.0, "SO2": 303.0,
    "NO": 73.72, "NO2": 86.55, "N2O": 106.0, "CH4": 831.65, "C2H6": 1495.84,
    "C3H8": 2154.0, "NC4": 2805.8, "NC5": 3461.0, "NC6": 4114.0, "NC7": 4768.0,
    "NC8": 5422.0, "C2H4": 1361.0, "C3H6": 1980.0, "C4H8": 2586.0,
    "C2H2": 1266.0, "C4H6": 2510.0, "BENZENE": 3290.0, "TOLUENE": 3930.0,
    "ETHYLBENZENE": 4620.0, "STYRENE": 4320.0, "PXYLENE": 4600.0, "NAPHTHALENE": 5300.0,
    "CYCLOHEXANE": 3290.0, "MEOH": 722.30, "ETHANOL": 1360.0, "IPA": 2010.0,
    "DME": 1418.2, "MTBE": 3440.0, "TAME": 4010.0, "ACETONE": 1790.0,
    "FORMALDEHYDE": 563.0, "ACETALDEHYDE": 1080.0, "ACETICACID": 900.0,
    "ETHYLACETATE": 2250.0, "MEA": 3450.0, "DEA": 4100.0, "MDEA": 3450.0,
    "TEA": 4900.0, "EDC": 1100.0, "VCM": 620.0, "TCE": 1500.0,
    "CHLOROFORM": 1300.0, "CCL4": 1750.0, "PHENOL": 3100.0, "ANILINE": 3400.0,
    "CL2": 120.0, "HCL": 53.0, "HF": 88.0, "BR2": 110.0, "HI": 120.0,
    "CS2": 438.0, "COS": 582.0, "CH3CL": 290.0, "CH2CL2": 720.0,
    "C2H5CL": 850.0, "CH3OH": 722.30, "C2H5OH": 1360.0, "C3H7OH": 2010.0,
    "NHEXANE": 4114.0, "NHEPTANE": 4768.0, "NOCTANE": 5422.0, "NDECANE": 6730.0,
    "GLYCEROL": 1680.0, "FURFURAL": 2200.0, "C": 393.5,
}
EX0_LIQ_KJ_MOL: dict[str, float] = {"H2O": 0.90, "MEOH": 718.00, "ETHANOL": 1350.0,
                                    "BENZENE": 3200.0, "TOLUENE": 3830.0, "NH3": 326.0}
# Extend the table through C16 using transparent group-contribution estimates.
for _n in range(1, 9):
    EX0_GAS_KJ_MOL[f"C{_n}H{2*_n+2}"] = EX0_GAS_KJ_MOL["CH4"] + (_n - 1) * 664.19
for _n in range(9, 17):
    EX0_GAS_KJ_MOL[f"NC{_n}"] = EX0_GAS_KJ_MOL["NC8"] + (_n - 8) * 654.0
    EX0_GAS_KJ_MOL[f"C{_n}H{2*_n}"] = EX0_GAS_KJ_MOL["NC8"] + (_n - 8) * 654.0


def _stream_rows(snapshot: Mapping, include_columns: bool) -> tuple[list[dict], dict]:
    streams = snapshot.get("streams", {})
    blocks = snapshot.get("blocks", {})
    topology = snapshot.get("topology", {})
    rows, baseline = [], {"heating_kW": 0.0, "cooling_kW": 0.0}
    sides = topology.get("heat_exchanger_sides", {})
    pairs: list[tuple[str, str, str, str, bool]] = []
    for bid, block in blocks.items():
        model = str(block.get("model", "")).upper()
        if model == "HEATER" and len(block.get("inlets", [])) == len(block.get("outlets", [])) == 1:
            pairs.append((bid, block["inlets"][0], block["outlets"][0], "", True))
        elif model in {"HEATX", "MHEATX"}:
            side = sides.get(bid, {})
            for kind in ("hot", "cold"):
                si, so = side.get(f"{kind}_in"), side.get(f"{kind}_out")
                if si and so:
                    pairs.append((f"{bid}@{kind}", si, so, kind, False))
            if not side and len(block.get("inlets", [])) == len(block.get("outlets", [])) == 2:
                for kind, si, so in zip(("hot", "cold"), block["inlets"], block["outlets"]):
                    pairs.append((f"{bid}@{kind}", si, so, kind, False))
        if include_columns and model in {"RADFRAC", "DSTWU", "DISTL", "PETROFRAC", "MULTIFRAC"}:
            out_t_c = [streams[sid].get("T_C") for sid in block.get("outlets", [])
                       if sid in streams and isinstance(streams[sid].get("T_C"), (int, float))]
            t_bot = max(out_t_c) if out_t_c else 0.0
            t_top = min(out_t_c) if out_t_c else 0.0
            reboiler = _metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY")
            condenser = _metric(block, "CONDENSER_DUTY", "CONDENSER_DUTY_W_O_SUBCOOL")
            furnace = _metric(block, "FURNACE_DUTY") if model == "PETROFRAC" else None
            for label, value in (("REBOILER_DUTY", reboiler), ("FURNACE_DUTY", furnace)):
                if value is not None and abs(value) >= 1.0:
                    duty_kw = abs(value) / 1000.0
                    rows.append({"id": f"{bid}@{label}", "block": bid, "kind": "cold",
                                 "T_in_C": t_bot, "T_out_C": t_bot + 1.0,
                                 "Q_kW": duty_kw, "CP_kW_K": duty_kw})
                    baseline["heating_kW"] += duty_kw
            if condenser is not None and abs(condenser) >= 1.0:
                duty_kw = abs(condenser) / 1000.0
                rows.append({"id": f"{bid}@CONDENSER_DUTY", "block": bid, "kind": "hot",
                             "T_in_C": t_top + 1.0, "T_out_C": t_top,
                             "Q_kW": -duty_kw, "CP_kW_K": duty_kw})
                baseline["cooling_kW"] += duty_kw
    for name, si, so, hinted, modelled in pairs:
        a, b = streams.get(si), streams.get(so)
        if not a or not b or any(a.get(k) is None or b.get(k) is None for k in ("T_C", "H_flow_W")):
            continue
        q = (b["H_flow_W"] - a["H_flow_W"]) / 1000.0
        dt = b["T_C"] - a["T_C"]
        if abs(q) < 1.0 or abs(dt) < 0.1:
            continue
        kind = "cold" if q > 0 else "hot"
        if hinted and kind != hinted:
            continue
        cp = abs(q / dt)
        rows.append({"id": name, "block": name.split("@")[0], "in": si, "out": so, "kind": kind,
                     "T_in_C": a["T_C"], "T_out_C": b["T_C"], "Q_kW": q, "CP_kW_K": cp})
        if modelled:
            baseline["heating_kW" if kind == "cold" else "cooling_kW"] += abs(q)
    return rows, baseline


def analyze_pinch(snapshot: Mapping[str, Any], *, dtmin_above_c: float = 10.0,
                  dtmin_below_c: float = 3.0, threshold_c: float = 0.0,
                  min_duty_w: float = 1000.0, include_column_duties: bool = False) -> dict:
    rows, baseline = _stream_rows(snapshot, include_column_duties)
    pieces: list[dict] = []
    for row in rows:
        if abs(row["Q_kW"] * 1000.0) < min_duty_w:
            continue
        t1, t2 = row["T_in_C"], row["T_out_C"]
        if min(t1, t2) < threshold_c < max(t1, t2):
            high, low = (t1, threshold_c) if t1 > t2 else (t2, threshold_c)
            total_span = abs(t2 - t1)
            high_fraction = abs(high - threshold_c) / total_span
            for suffix, a, b, fraction in (("high", high, threshold_c, high_fraction),
                                            ("low", threshold_c, low, 1.0 - high_fraction)):
                pieces.append({**row, "id": f"{row['id']}@{suffix}", "T_in_C": a, "T_out_C": b,
                               "Q_kW": row["Q_kW"] * fraction, "CP_kW_K": row["CP_kW_K"],
                               "threshold_segment": suffix})
        else:
            pieces.append(row)
    segments = []
    for row in pieces:
        midpoint = (row["T_in_C"] + row["T_out_C"]) / 2.0
        dtmin = dtmin_below_c if midpoint < threshold_c else dtmin_above_c
        shift = -dtmin / 2.0 if row["kind"] == "hot" else dtmin / 2.0
        segments.append({**row, "dtmin_K": dtmin, "T_in_shifted_C": row["T_in_C"] + shift,
                         "T_out_shifted_C": row["T_out_C"] + shift})
    bounds = sorted({t for row in segments for t in (row["T_in_shifted_C"], row["T_out_shifted_C"])}, reverse=True)
    cascade, heat, gcc = [], 0.0, []
    for hi, lo in zip(bounds[:-1], bounds[1:]):
        net = 0.0
        for row in segments:
            top, bottom = max(row["T_in_shifted_C"], row["T_out_shifted_C"]), min(row["T_in_shifted_C"], row["T_out_shifted_C"])
            overlap = max(0.0, min(hi, top) - max(lo, bottom))
            net += row["CP_kW_K"] * overlap * (1 if row["kind"] == "hot" else -1)
        heat += net
        cascade.append({"T_shifted_C": lo, "net_kW": net, "cascade_kW": heat})
    qh = max(0.0, -min([0.0] + [row["cascade_kW"] for row in cascade]))
    gcc = ([{"T_shift_C": bounds[0], "Q_kW": qh}] if bounds else []) + [
        {"T_shift_C": row["T_shifted_C"], "Q_kW": qh + row["cascade_kW"]} for row in cascade]
    qc = gcc[-1]["Q_kW"] if gcc else 0.0
    pinch = min(gcc, key=lambda point: point["Q_kW"])["T_shift_C"] if gcc else None
    saving_h = baseline["heating_kW"] - qh
    saving_c = baseline["cooling_kW"] - qc
    return {"method": "problem_table_constant_CP", "dtmin_K": {"above": dtmin_above_c, "below": dtmin_below_c, "threshold_C": threshold_c},
            "as_modelled_heating_kW": baseline["heating_kW"], "as_modelled_cooling_kW": baseline["cooling_kW"],
            "QH_min_kW": qh, "QC_min_kW": qc, "pinch_shifted_C": pinch,
            "pinch_hot_actual_C": None if pinch is None else pinch + (dtmin_below_c if pinch < threshold_c else dtmin_above_c) / 2.0,
            "pinch_cold_actual_C": None if pinch is None else pinch - (dtmin_below_c if pinch < threshold_c else dtmin_above_c) / 2.0,
            "heating_saving_kW": saving_h, "cooling_saving_kW": saving_c,
            "heating_saving_percent": 100.0 * saving_h / baseline["heating_kW"] if baseline["heating_kW"] else 0.0,
            "cooling_saving_percent": 100.0 * saving_c / baseline["cooling_kW"] if baseline["cooling_kW"] else 0.0,
            "gcc": gcc, "cascade": cascade, "streams": segments,
            "notes": ["Constant heat-capacity flow approximation; latent heat is represented by the stream enthalpy change.",
                      "Column duties use one-kelvin representative segments, not invented tray profiles."]}


def _pseudo_lhv(component: Mapping) -> float | None:
    if component.get("lhv_J_mol") is not None:
        return float(component["lhv_J_mol"])
    nbp, sg = component.get("nbp_K"), component.get("sg")
    if not isinstance(nbp, (int, float)) or not isinstance(sg, (int, float)) or nbp <= 0 or sg <= 0:
        return None
    # Watson-Cragoe / Riazi-Daubert engineering correlation, liquid fuel LHV.
    mw = component.get("mw") or component.get("molecular_weight")
    if not isinstance(mw, (int, float)) or mw <= 0:
        meABP = nbp / (1.0 + 0.0008 * (nbp - 298.15))
        mw = 1.8e3 * math.exp(0.0035 * meABP) * sg ** 0.8
    api = 141.5 / sg - 131.5
    lhv_mj_kg = 43.365 - 0.00001201 * api ** 2 - 0.000000000021 * nbp ** 2
    return lhv_mj_kg * mw * 1000.0


def _physical_exergy_approx(stream: Mapping[str, Any], components: Mapping[str, Mapping],
                            t0_k: float, p0_bar: float) -> float | None:
    """Sensible/pressure physical exergy without a common Aspen H/S datum."""
    n = stream.get("mole_flow_kmol_h")
    temperature, pressure = stream.get("T_K"), stream.get("P_bar")
    if isinstance(n, (int, float)) and math.isfinite(n) and n == 0:
        return 0.0
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (n, temperature, pressure)):
        return None
    if n <= 0 or temperature <= 0 or pressure <= 0:
        return 0.0
    flows = stream.get("component_mole_flows_kmol_h", {})
    total = sum(value for value in flows.values() if isinstance(value, (int, float)) and value > 0)
    cp = 0.0
    if total > 0:
        for cid, flow in flows.items():
            if not isinstance(flow, (int, float)) or flow <= 0:
                continue
            mw = components.get(cid, {}).get("mw")
            cp_i = 75.3 if cid.upper() in {"H2O", "WATER"} and (stream.get("vfrac") or 0.0) < 0.5 else (
                2.0 * mw if isinstance(mw, (int, float)) and mw > 0 else 33.0)
            cp += flow / total * cp_i
    else:
        cp = 33.0
    mol_s = n * 1000.0 / 3600.0
    thermal = mol_s * cp * ((temperature - t0_k) - t0_k * math.log(temperature / t0_k))
    gas_pressure = (stream.get("vfrac") or 0.0) * mol_s * 8.314462618 * t0_k * math.log(pressure / p0_bar)
    volume = stream.get("vol_flow_m3_h")
    liquid_pressure = 0.0
    if isinstance(volume, (int, float)) and math.isfinite(volume):
        liquid_pressure = (1.0 - (stream.get("vfrac") or 0.0)) * volume / 3600.0 * (pressure - p0_bar) * 1e5
    return max(0.0, thermal) + gas_pressure + liquid_pressure


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _aspen_element_gibbs_total_w(stream: Mapping[str, Any], components: Mapping[str, Mapping],
                                 t0_k: float) -> float | None:
    mole_flow = stream.get("mole_flow_kmol_h")
    component_flows = stream.get("component_mole_flows_kmol_h", {})
    provenance = stream.get("provenance")
    if not isinstance(provenance, Mapping):
        return None
    if (
        _finite_number(mole_flow)
        and mole_flow == 0.0
        and component_flows
        and "mole_flow_kmol_h" in provenance
        and all(not _finite_number(flow) or flow == 0.0 for flow in component_flows.values())
    ):
        return 0.0
    h_flow = stream.get("H_flow_W")
    s_flow = stream.get("S_flow_W_K")
    has_enthalpy_provenance = any(key in provenance for key in ("H_flow_W", "H_J_kmol", "H_J_kg"))
    has_entropy_provenance = any(key in provenance for key in ("S_J_kmol_K", "S_flow_W_K"))
    has_positive_component_flow = any(
        _finite_number(flow) and flow > 0.0 for flow in component_flows.values()
    )
    if (
        not _finite_number(h_flow)
        or not _finite_number(s_flow)
        or not has_enthalpy_provenance
        or not has_entropy_provenance
        or not has_positive_component_flow
    ):
        return None
    element_exergy = 0.0
    for cid, flow in component_flows.items():
        if not _finite_number(flow) or flow <= 0:
            continue
        component = components.get(cid, {})
        formula = component.get("formula")
        if component.get("is_pseudo") or not isinstance(formula, str) or not formula.strip():
            return None
        try:
            atoms = parse_formula(formula)
        except ValueError:
            return None
        if not atoms:
            return None
        for element, count in atoms.items():
            factor = ELEMENT_EX0_J_MOL.get(element.upper())
            if factor is None:
                return None
            element_exergy += flow * 1000.0 / 3600.0 * count * factor
    return h_flow - t0_k * s_flow + element_exergy


def analyze_exergy(snapshot: Mapping[str, Any], *, dead_state_snapshot: Mapping[str, Any] | None = None,
                   t0_k: float = 298.15, p0_bar: float = 1.01325, allow_lhv_correlation: bool = True,
                   stream_roles: Mapping[str, str] | None = None) -> dict:
    streams, components = snapshot.get("streams", {}), snapshot.get("components", {})
    dead_streams = (dead_state_snapshot or {}).get("streams", {})
    exact_mode = (
        dead_state_snapshot is None
        and bool(streams)
        and all(_aspen_element_gibbs_total_w(stream, components, t0_k) is not None for stream in streams.values())
    )
    details, unmapped = {}, {}
    datum_modes = []
    for sid, stream in streams.items():
        stream_unmapped: dict[str, dict] = {}
        physical = None
        exact_total = _aspen_element_gibbs_total_w(stream, components, t0_k) if exact_mode else None
        if exact_mode:
            physical = _physical_exergy_approx(stream, components, t0_k, p0_bar) or 0.0
            datum_modes.append("aspen_element_gibbs_exact")
        elif sid in dead_streams and dead_streams[sid].get("H_flow_W") is not None and dead_streams[sid].get("S_flow_W_K") is not None:
            dh = stream.get("H_flow_W")
            ds = stream.get("S_flow_W_K")
            if dh is not None and ds is not None:
                physical = (dh - dead_streams[sid]["H_flow_W"]) - t0_k * (ds - dead_streams[sid]["S_flow_W_K"])
                datum_modes.append("dead_state_snapshot")
        else:
            physical = _physical_exergy_approx(stream, components, t0_k, p0_bar)
            datum_modes.append("sensible_pressure_ideal_approx")
        flows = {cid: float(flow) for cid, flow in stream.get("component_mole_flows_kmol_h", {}).items()
                 if isinstance(flow, (int, float)) and flow > 0}
        total_mole = sum(flows.values())
        chemical, basis_rows = 0.0, {}
        vfrac = min(1.0, max(0.0, stream.get("vfrac") or 0.0))
        two_phase = 0.0 < vfrac < 1.0 and total_mole > 0
        phase_amounts: dict[str, tuple[float, float]] = {}
        if two_phase:
            vapor_total, liquid_total = vfrac * total_mole, (1.0 - vfrac) * total_mole
            def volatility(cid: str) -> tuple[float, str]:
                nbp = components.get(cid, {}).get("nbp_K") or components.get(cid, {}).get("nbp")
                if not isinstance(nbp, (int, float)) or nbp <= 0:
                    nbp = STANDARD_NBP_K.get(cid.upper(), 1000.0)
                return float(nbp), cid.upper()
            remaining = vapor_total
            for cid in sorted(flows, key=volatility):
                vapor = min(flows[cid], max(0.0, remaining))
                phase_amounts[cid] = (vapor, flows[cid] - vapor)
                remaining -= vapor
        else:
            for cid, flow in flows.items():
                phase_amounts[cid] = (flow if vfrac >= 1.0 else 0.0, flow if vfrac <= 0.0 else 0.0)
        for cid, flow in flows.items():
            comp = components.get(cid, {})
            alias = cid.upper()
            vapor_flow, liquid_flow = phase_amounts[cid]
            gas_value = EX0_GAS_KJ_MOL.get(alias)
            liquid_value = EX0_LIQ_KJ_MOL.get(alias, gas_value)
            basis = "szargut_volatility_phase_split" if two_phase else "szargut_standard_table"
            value = None
            if two_phase:
                if (vapor_flow == 0 or gas_value is not None) and (liquid_flow == 0 or liquid_value is not None):
                    value = (vapor_flow * (gas_value or 0.0) + liquid_flow * (liquid_value or 0.0)) / flow
            else:
                value = liquid_value if vfrac <= 0.0 else gas_value
            if value is None and allow_lhv_correlation and not comp.get("is_pseudo"):
                lhv = _pseudo_lhv(comp)
                if lhv is not None:
                    atoms = parse_formula(comp.get("formula", ""))
                    hc = atoms.get("H", 0.0) / max(atoms.get("C", 0.0), 1e-9)
                    oc = atoms.get("O", 0.0) / max(atoms.get("C", 0.0), 1e-9)
                    beta = 1.0605 + 0.2047 * hc - 0.2027 * oc if atoms.get("C") else 1.07
                    value = beta * lhv / 1000.0
                    basis = "szargut_lhv_correlation"
            if value is None and allow_lhv_correlation and comp.get("is_pseudo"):
                lhv = _pseudo_lhv(comp)
                if lhv is not None:
                    value = 1.07 * lhv / 1000.0
                    basis = "szargut_lhv_correlation"
            if value is None:
                reason = {"reason": "no standard exergy or usable LHV/structure", "is_pseudo": bool(comp.get("is_pseudo"))}
                unmapped[cid] = reason
                stream_unmapped[cid] = reason
                continue
            chemical += flow * value * (1000.0 / 3.6)
            basis_rows[cid] = {"ex_kJ_mol": value, "basis": basis,
                               "vapor_kmol_h": vapor_flow, "liquid_kmol_h": liquid_flow}
        if two_phase:
            vapor_total, liquid_total = vfrac * total_mole, (1.0 - vfrac) * total_mole
            gas_mix = sum(vapor * math.log(vapor / vapor_total) for vapor, _ in phase_amounts.values() if vapor > 0) if vapor_total > 0 else 0.0
            liquid_mix = sum(liquid * math.log(liquid / liquid_total) for _, liquid in phase_amounts.values() if liquid > 0) if liquid_total > 0 else 0.0
            chemical += R_KJ_MOL_K * t0_k * (gas_mix + liquid_mix) * (1000.0 / 3.6)
        elif total_mole > 0:
            chemical += R_KJ_MOL_K * t0_k * sum(flow * math.log(flow / total_mole) for flow in flows.values()) * (1000.0 / 3.6)
        if exact_mode:
            table_chemical = chemical
            chemical = exact_total - physical
            total_w = exact_total
        else:
            table_chemical = None
            total_w = None if physical is None else physical + chemical
        details[sid] = {"physical_W": physical, "chemical_W": chemical,
                        "total_W": total_w,
                        "physical_datum_mode": datum_modes[-1],
                        "component_basis": basis_rows, "role": (stream_roles or {}).get(sid),
                        "table_chemical_W": table_chemical,
                        "chemical_calibration": "aspen_element_gibbs_total_minus_physical_approx" if exact_mode else None,
                        "stream_unmapped": stream_unmapped,
                        "status": "PARTIAL_UNMAPPED" if stream_unmapped else "COMPLETE"}
    losses = []
    external_utility_exergy = 0.0
    column_types = {"RADFRAC", "DSTWU", "DISTL", "PETROFRAC", "MULTIFRAC"}
    moving_types = {"COMPR", "MCOMPR", "PUMP"}
    for bid, block in snapshot.get("blocks", {}).items():
        ins, outs = block.get("inlets", []), block.get("outlets", [])
        if any(details.get(sid, {}).get("total_W") is None for sid in ins + outs):
            continue
        ein = sum(details[sid]["total_W"] for sid in ins)
        eout = sum(details[sid]["total_W"] for sid in outs)
        model = str(block.get("model", "")).upper()
        out_t_k = [streams[sid].get("T_K") for sid in outs
                   if isinstance(streams[sid].get("T_K"), (int, float)) and streams[sid].get("T_K") > 0]
        if model in moving_types:
            work = shaft_work_or_heat(block) or 0.0
            work_exergy = work
            positive_input = max(0.0, work)
        elif model in column_types:
            q_hot = sum(value for value in (
                _metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY"),
                _metric(block, "FURNACE_DUTY"),
                _metric(block, "HEATER_DUTY"),
                _metric(block, "PUMPAROUND_DUTY"),
            ) if value is not None and value > 0)
            condenser = _metric(block, "CONDENSER_DUTY", "CONDENSER_DUTY_W_O_SUBCOOL")
            pumparound = _metric(block, "PUMPAROUND_DUTY")
            q_cold_mag = abs(condenser) if condenser is not None else 0.0
            if pumparound is not None and pumparound < 0:
                q_cold_mag += abs(pumparound)
            t_hot = max([t0_k] + out_t_k)
            t_cold = min(out_t_k) if out_t_k else t0_k
            ex_hot = q_hot * (1.0 - t0_k / t_hot)
            if t_cold >= t0_k:
                ex_cold = -q_cold_mag * (1.0 - t0_k / t_cold)
                positive_input = ex_hot
            else:
                ex_cold = q_cold_mag * (t0_k / t_cold - 1.0)
                positive_input = ex_hot + ex_cold
            work = q_hot - q_cold_mag
            work_exergy = ex_hot + ex_cold
        else:
            work = shaft_work_or_heat(block) or 0.0
            if work >= 0:
                t_hot = max([t0_k] + out_t_k)
                work_exergy = work * (1.0 - t0_k / t_hot)
                positive_input = work_exergy
            else:
                t_cold = min(out_t_k) if out_t_k else t0_k
                if t_cold >= t0_k:
                    work_exergy = work * (1.0 - t0_k / t_cold)
                    positive_input = 0.0
                else:
                    work_exergy = abs(work) * (t0_k / t_cold - 1.0)
                    positive_input = work_exergy
        external_utility_exergy += positive_input
        destruction = ein - eout + work_exergy
        losses.append({"block": bid, "model": block.get("model"), "exergy_destruction_W": destruction,
                       "exergy_in_W": ein, "exergy_out_W": eout, "external_energy_W": work,
                       "external_exergy_W": work_exergy, "positive_input_exergy_W": positive_input,
                       "loss_status": "NONNEGATIVE" if destruction >= -1e-6 else "REVIEW_DATUM_OR_HEAT_SOURCE"})
    losses.sort(key=lambda row: row["exergy_destruction_W"], reverse=True)
    material_feed_exergy = sum(details[sid]["total_W"] for sid, role in (stream_roles or {}).items()
                               if role == "feed" and details.get(sid, {}).get("total_W") is not None)
    product = sum(details[sid]["total_W"] for sid, role in (stream_roles or {}).items()
                  if role == "product" and details.get(sid, {}).get("total_W") is not None)
    fuel = material_feed_exergy + external_utility_exergy if (material_feed_exergy > 0 or stream_roles) else material_feed_exergy
    all_dead = bool(datum_modes) and all(mode == "dead_state_snapshot" for mode in datum_modes)
    physical_mode = "aspen_element_gibbs_exact" if exact_mode else "dead_state_snapshot" if all_dead else "sensible_pressure_ideal_approx"
    notes = [
        "Dead-state snapshots use exact (H-H0)-T0(S-S0); otherwise physical exergy uses a sensible/pressure ideal-gas approximation.",
        "Unknown chemical exergy is excluded from partial sums and explicitly reported.",
    ]
    if exact_mode:
        notes.append("aspen_element_gibbs_exact: total exergy is (H_flow-T0*S_flow)+sum(element molar flow*Szargut element exergy); chemical exergy is calibrated as total minus approximate physical exergy so total=physical+chemical exactly.")
    return {"t0_K": t0_k, "p0_bar": p0_bar,
            "physical_datum_mode": physical_mode,
            "physical_datum_modes": sorted(set(datum_modes)),
            "streams": details, "unmapped_components": unmapped,
            "status": "PARTIAL_UNMAPPED" if unmapped else "COMPLETE",
            "block_exergy_destruction": losses, "total_block_exergy_destruction_W": sum(row["exergy_destruction_W"] for row in losses),
            "fuel_exergy_W": fuel, "product_exergy_W": product,
            "material_feed_exergy_W": material_feed_exergy,
            "external_utility_exergy_W": external_utility_exergy,
            "exergy_efficiency": product / fuel if fuel > 0 else None,
            "efficiency_status": "COMPLETE" if fuel > 0 else "UNDEFINED_NONPOSITIVE_FUEL_EXERGY",
            "table_sizes": {"gas": len(EX0_GAS_KJ_MOL), "liquid": len(EX0_LIQ_KJ_MOL)},
            "notes": notes}
