"""Configuration-driven equipment sizing, utilities, DCF, sensitivity, and Monte Carlo."""
from __future__ import annotations

import math
import random
import statistics
from typing import Any, Mapping

from balance_engine import external_work_or_heat, metric_si, shaft_work_or_heat
from engineering_extractor import BLOCK_TYPES
from tea_lca_schema import ConfigError, dual_currency, fx_rate, normalize_config

R_J_MOL_K = 8.314462618
COLUMN_TYPES = {"RADFRAC", "PETROFRAC", "MULTIFRAC", "DSTWU", "DISTL"}
MOVING_TYPES = {"COMPR", "MCOMPR", "PUMP"}
WASTE_TOKENS = ("STACK", "VENT", "WASTE", "PURGE", "BLOWDOWN", "FLUE")


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _metric(block: Mapping[str, Any], *names: str, kind: str = "power") -> float | None:
    metrics = block.get("metrics", {})
    for name in names:
        if name in metrics:
            value = metric_si(metrics[name], kind)
            if value is not None:
                return value
    return None


def _mw(stream: Mapping[str, Any], components: Mapping[str, Any]) -> float:
    flows = stream.get("component_mole_flows_kmol_h", {})
    total = sum(max(0.0, _num(v) or 0.0) for v in flows.values())
    if total <= 0:
        return 50.0
    return sum(max(0.0, _num(v) or 0.0) * (_num(components.get(cid, {}).get("mw")) or 50.0)
               for cid, v in flows.items()) / total


def _phase_densities(stream: Mapping[str, Any], components: Mapping[str, Any]) -> tuple[float, float]:
    temperature = max(1.0, _num(stream.get("T_K")) or 350.0)
    pressure = max(1e-6, (_num(stream.get("P_bar")) or 1.0) * 1e5)
    molecular_weight = _mw(stream, components) / 1000.0
    rho_v = pressure * molecular_weight / (R_J_MOL_K * temperature)
    liquid = 1000.0 if any(cid.upper() in {"H2O", "WATER"} for cid in stream.get("component_mole_flows_kmol_h", {})) else 750.0
    measured = _num(stream.get("density_kg_m3"))
    if measured and measured > 0:
        liquid = measured if (stream.get("vfrac") or 0.0) < 0.5 else liquid
    return max(0.01, rho_v), max(1.0, liquid)


def _round_up(value: float, step: float = 0.1) -> float:
    return math.ceil((value - 1e-12) / step) * step


LATENT_HEAT_J_KMOL = {"H2O": 40.7e6, "WATER": 40.7e6, "MEOH": 35.2e6,
                      "METHANOL": 35.2e6, "NH3": 23.3e6}


def _latent_heat_j_kmol(stream: Mapping[str, Any], components: Mapping[str, Any]) -> tuple[float, str]:
    flows = {cid: flow for cid, flow in stream.get("component_mole_flows_kmol_h", {}).items()
             if isinstance(flow, (int, float)) and flow > 0}
    total = sum(flows.values())
    if total <= 0:
        return 30.0e6, "fallback_30MJ_kmol"
    weighted, known_weight, table_only = 0.0, 0.0, True
    for cid, flow in flows.items():
        alias = cid.upper()
        if alias in LATENT_HEAT_J_KMOL:
            value = LATENT_HEAT_J_KMOL[alias]
        else:
            table_only = False
            nbp = components.get(cid, {}).get("nbp_K") or components.get(cid, {}).get("nbp")
            value = 88000.0 * nbp if isinstance(nbp, (int, float)) and nbp > 0 else None
        if value is not None:
            weighted += value * flow
            known_weight += flow
    if known_weight <= 0:
        return 30.0e6, "fallback_30MJ_kmol"
    latent = weighted / known_weight
    return latent, "latent_heat_table" if table_only else "trouton_vetere_nbp"


def souders_brown_diameter(snapshot: Mapping[str, Any], block: Mapping[str, Any]) -> tuple[float, dict]:
    streams, components = snapshot.get("streams", {}), snapshot.get("components", {})
    outlets = [streams[sid] for sid in block.get("outlets", []) if sid in streams]
    gas_outlets = [s for s in outlets if (s.get("vfrac") or 0.0) >= 0.5]
    reference = gas_outlets[0] if gas_outlets else (outlets[0] if outlets else {})
    vapor_kmol_h = max([(_num(s.get("mole_flow_kmol_h")) or 0.0) * (s.get("vfrac") or 0.0) for s in gas_outlets] or [0.0])
    rr = _metric(block, "REFLUX_RATIO", "REFLUX_RATIO_MOLE", "RR") or 0.0
    distillate = min([(_num(s.get("mole_flow_kmol_h")) or 0.0) * (s.get("vfrac") or 0.0) for s in outlets] or [0.0])
    vap_dist = (rr + 1.0) * distillate
    reb = abs(_metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY") or 0.0)
    latent_stream = next((s for s in outlets if (s.get("vfrac") or 0.0) < 0.5), reference)
    latent_heat, latent_source = _latent_heat_j_kmol(latent_stream, components)
    vap_reb = reb / latent_heat * 3600.0
    vapor_kmol_h = max(vapor_kmol_h, vap_dist, vap_reb, 1e-9)
    rho_v, rho_l = _phase_densities(reference, components)
    if rho_l <= rho_v:
        rho_l = rho_v * 10.0
    c_sb, flooding_margin, downcomer_factor = 0.09, 0.80, 0.88
    u_f = c_sb * math.sqrt((rho_l - rho_v) / rho_v)
    u_design = max(1e-6, u_f * flooding_margin * downcomer_factor)
    molecular_weight = _mw(reference, components) / 1000.0
    temperature = max(1.0, _num(reference.get("T_K")) or 350.0)
    pressure = max(1e-6, (_num(reference.get("P_bar")) or 1.0) * 1e5)
    molar_volume = R_J_MOL_K * temperature / pressure
    volume_flow = vapor_kmol_h * molar_volume / 3600.0
    raw_diameter = math.sqrt(4.0 * volume_flow / (math.pi * u_design))
    diameter = max(0.30, _round_up(raw_diameter, 0.1))
    return diameter, {"vapor_kmol_h": vapor_kmol_h, "rho_v_kg_m3": rho_v, "rho_l_kg_m3": rho_l,
                      "flooding_velocity_m_s": u_f, "design_velocity_m_s": u_design,
                      "raw_diameter_m": raw_diameter, "tray_spacing_m": 0.6096,
                      "c_sb_m_s": c_sb, "flooding_margin": flooding_margin,
                      "downcomer_area_factor": downcomer_factor,
                      "latent_heat_MJ_kmol": latent_heat / 1e6,
                      "latent_heat_source": latent_source}


# Turton 2001 purchased-cost correlations: K1, K2, K3, Smin, Smax, unit.
CORRELATIONS = {
    "vessel": (3.4974, 0.4485, 0.1074, 0.3, 520.0, "m3"),
    "heatx": (4.3247, -0.3030, 0.1634, 10.0, 1000.0, "m2"),
    "plate_heatx": (4.6656, -0.1557, 0.1547, 10.0, 1000.0, "m2"),
    "compressor": (2.2891, 1.3604, -0.1027, 450.0, 3000.0, "kW"),
    "compressor_motor": (2.4604, 1.4191, -0.1798, 75.0, 2600.0, "kW"),
    "expander": (2.2476, 1.4965, -0.1618, 100.0, 1500.0, "kW"),
    "fan": (3.3471, -0.0734, 0.3090, 1.0, 100.0, "m3/s"),
    "pump": (3.3892, 0.0536, 0.1538, 1.0, 300.0, "kW"),
    "furnace": (3.0680, 0.6597, 0.0194, 3000.0, 100000.0, "kW"),
    "tray": (2.9949, 0.4465, 0.3961, 0.07, 13.0, "m2"),
}


def turton(k1: float, k2: float, k3: float, size: float) -> float:
    """Turton 2001 quadratic logarithmic purchased-cost equation (2001 USD)."""
    x = math.log10(max(float(size), 1e-12))
    return 10.0 ** (k1 + k2 * x + k3 * x * x)


def ranged_turton(kind: str, size: float) -> tuple[float, str]:
    if kind not in CORRELATIONS:
        raise ConfigError(f"unknown Turton correlation: {kind}")
    k1, k2, k3, lo, hi, _ = CORRELATIONS[kind]
    if size < lo:
        return turton(k1, k2, k3, lo) * (size / lo) ** 0.6, f"below Turton range {lo:g}: six-tenths from {lo:g}"
    if size > hi:
        return turton(k1, k2, k3, hi) * (size / hi) ** 0.6, f"above Turton range {hi:g}: six-tenths from {hi:g}"
    return turton(k1, k2, k3, size), ""


def fp_log(coefficients: tuple[float, float, float], p_barg: float, threshold: float) -> float:
    if p_barg <= threshold:
        return 1.0
    x = math.log10(p_barg)
    return max(1.0, turton(*coefficients, p_barg))


def fp_vessel(p_barg: float, d_m: float) -> float:
    value = ((p_barg + 1.0) * d_m / (2.0 * (850.0 - 0.6 * (p_barg + 1.0))) + 0.00315) / 0.0063
    return max(1.0, value)


def _correlation(kind: str, size: float, *, material: float = 1.0,
                 pressure_factor: float = 1.0) -> tuple[float, str]:
    if kind == "compressor":
        compressor, note1 = ranged_turton("compressor", size)
        motor, note2 = ranged_turton("compressor_motor", size / 0.95)
        return (compressor + motor) * material * pressure_factor, "; ".join(filter(None, (note1, note2)))
    cost, note = ranged_turton(kind, size)
    return max(0.0, cost) * material * pressure_factor, note


def asme_pressure_factor(pressure_bar: float, diameter_m: float | None = None) -> float:
    """ASME vessel pressure factor; diameter uses the Turton vertical-vessel form."""
    p_barg = max(0.0, pressure_bar - 1.01325)
    if diameter_m is None:
        return fp_vessel(p_barg, 1.0)
    return fp_vessel(p_barg, diameter_m)


def material_factor(temperature_c: float | None) -> tuple[float, str]:
    return (3.1, "stainless_steel_low_temperature") if temperature_c is not None and temperature_c < -40.0 else (1.0, "carbon_steel")


def _equipment_row(bid: str, block: Mapping[str, Any], snapshot: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict:
    model = str(block.get("model", "")).upper()
    if model not in BLOCK_TYPES:
        raise ConfigError(f"unsupported registered block model: {model}")
    streams = snapshot.get("streams", {})
    ins = [streams[sid] for sid in block.get("inlets", []) if sid in streams]
    outs = [streams[sid] for sid in block.get("outlets", []) if sid in streams]
    temperatures = [_num(s.get("T_C")) for s in ins + outs if _num(s.get("T_C")) is not None]
    temperature = max(temperatures) if temperatures else None
    design_temperature = min(temperatures) if temperatures else None
    pressure = max([_num(s.get("P_bar")) or 1.01325 for s in ins + outs] or [1.01325])
    p_barg = max(0.0, pressure - 1.01325)
    fm, material_note = material_factor(design_temperature)
    fp = asme_pressure_factor(pressure)
    equipment_material = fm
    equipment_pressure_factor = fp
    override = cfg["equipment_overrides"].get(bid, {})
    basis, size, unit = "registered_screening_correlation", 1.0, "m3"
    notes: list[str] = []
    components: list[dict] = []
    bare = 0.0
    installed_total = 0.0
    indexed_base_total = 0.0
    cepci_ratio = cfg["cepci_target"] / cfg["cepci_base"]
    usd_to_primary = fx_rate(cfg, "USD", cfg["currency"])

    def add_cost(label: str, kind: str, component_size: float, component_unit: str, *, material: float = 1.0,
                 pressure: float = 1.0, fk_category: str | None = None) -> float:
        nonlocal bare, installed_total, indexed_base_total
        base_usd2001, range_note = _correlation(kind, component_size, material=material, pressure_factor=pressure)
        cost = base_usd2001 * cepci_ratio * usd_to_primary
        category = fk_category or kind
        fk = float(cfg["installation_factors"].get(category, cfg["installation_factors"]["vessel"]))
        installed_component = cost * fk * float(cfg["site_factor_fe"])
        components.append({"component": label, "size": component_size, "unit": component_unit,
                           "base_cost_usd2001": base_usd2001, "bare_cost": cost,
                           "installation_factor": fk, "installed_cost": installed_component,
                           "range_note": range_note})
        if range_note:
            notes.append(range_note)
        bare += cost
        installed_total += installed_component
        indexed_base_total += base_usd2001
        return cost

    if model in COLUMN_TYPES:
        reported = _metric(block, "COLUMN_DIAMETER", "DIAMETER", kind="length")
        override_diameter = _num(override.get("diameter_m"))
        if override_diameter is not None:
            diameter, basis = max(0.30, override_diameter), "user_override"
        elif reported is not None and reported > 0:
            diameter, basis = reported, "aspen_tray_sizing"
        else:
            diameter, sb = souders_brown_diameter(snapshot, block)
            basis = "souders_brown_estimate"
            notes.append(f"Souders-Brown: vapor={sb['vapor_kmol_h']:.6g} kmol/h, uf={sb['flooding_velocity_m_s']:.6g} m/s, "
                         f"latent_heat={sb['latent_heat_MJ_kmol']:.6g} MJ/kmol ({sb['latent_heat_source']})")
        size, unit = diameter, "m"
        height = _num(override.get("height_m")) or (_metric(block, "COLUMN_HEIGHT", "HEIGHT", kind="length") or 15.0)
        trays = int(_num(override.get("trays")) or _metric(block, "NUMBER_OF_TRAYS", "THEORETICAL_STAGES") or 30)
        shell_volume = math.pi * (diameter / 2) ** 2 * height
        equipment_pressure_factor = fp_vessel(p_barg, diameter)
        shell = add_cost("column_shell", "vessel", shell_volume, "m3", material=fm,
                         pressure=equipment_pressure_factor, fk_category="column")
        tray_area = math.pi * (diameter / 2) ** 2
        tray_unit_cost, tray_note = ranged_turton("tray", max(tray_area, 0.07))
        log_n = math.log10(max(1, trays))
        fq = 10.0 ** (0.4771 + 0.08516 * log_n - 0.3473 * log_n * log_n) if trays < 20 else 1.0
        cryo_factor = 1.8 if design_temperature is not None and design_temperature < -40.0 else 1.0
        tray_base_usd2001 = tray_unit_cost * trays * fq * cryo_factor
        tray_cost = tray_base_usd2001 * cepci_ratio * usd_to_primary
        tray_installed = tray_cost * float(cfg["installation_factors"]["column"]) * float(cfg["site_factor_fe"])
        components.append({"component": "sieve_trays", "size": trays, "unit": "trays",
                           "base_cost_usd2001": tray_base_usd2001, "bare_cost": tray_cost,
                           "installation_factor": cfg["installation_factors"]["column"],
                           "installed_cost": tray_installed, "quantity_factor_Fq": fq,
                           "cryo_factor": cryo_factor, "range_note": tray_note})
        if tray_note:
            notes.append(tray_note)
        bare += tray_cost
        installed_total += tray_installed
        indexed_base_total += tray_base_usd2001
        condenser = abs(_metric(block, "CONDENSER_DUTY", "CONDENSER_DUTY_W_O_SUBCOOL") or 0.0)
        reboiler = abs(_metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY") or 0.0)
        if condenser:
            add_cost("overhead_condenser", "heatx", condenser / (500.0 * 30.0), "m2",
                     pressure=fp_log((-0.00164, -0.00627, 0.0123), p_barg, 5.0), fk_category="shell_tube")
        if reboiler:
            add_cost("reboiler", "heatx", reboiler / (500.0 * 30.0), "m2",
                     pressure=fp_log((-0.00164, -0.00627, 0.0123), p_barg, 5.0), fk_category="shell_tube")
        furnace = abs(_metric(block, "FURNACE_DUTY", "HEATER_DUTY") or 0.0)
        if model == "PETROFRAC" and furnace:
            add_cost("fired_heater", "furnace", furnace / 1000.0, "kW",
                     pressure=fp_log((0.1405, -0.2698, 0.1293), p_barg, 10.0))
    elif model in {"HEATER", "HEATX", "MHEATX"}:
        area = _metric(block, "EXCHANGER_AREA", "AREA", "HEAT_TRANSFER_AREA", "ACTUAL_EXCHANGER_AREA", kind="area")
        ua = _metric(block, "UA", "HEAT_TRANSFER_UA", kind="ua")
        duty = abs(_metric(block, "HEAT_DUTY", "SPECIFIED_HEAT_DUTY", "DUTY", "CONDENSER_DUTY", "REBOILER_DUTY") or 0.0)
        u_value = 500.0 if model != "MHEATX" else 100.0
        if area is not None and area > 0:
            basis, size, unit = "aspen_exchanger_area", area, "m2"
        elif ua is not None and ua > 0:
            size, unit, basis = ua / u_value, "m2", "ua_over_assumed_u"
        else:
            lmtd = _metric(block, "LMTD", "CORRECTED_LMTD", kind="delta_temp") or 30.0
            size, unit, basis = max(1.0, duty / (u_value * max(1.0, lmtd))), "m2", "duty_over_u_lmtd_estimate"
        kind = "plate_heatx" if model == "MHEATX" else "heatx"
        equipment_material = 1.0
        equipment_pressure_factor = 1.0 if model == "MHEATX" else fp_log((-0.00164, -0.00627, 0.0123), p_barg, 5.0)
        add_cost("heat_exchanger", kind, size, unit, pressure=equipment_pressure_factor,
                 fk_category="plate" if model == "MHEATX" else "shell_tube")
    elif model in MOVING_TYPES:
        signed_work = shaft_work_or_heat(block) or 0.0
        work = abs(signed_work)
        outlet_pressure = max([_num(s.get("P_bar")) or 0.0 for s in outs] or [0.0])
        inlet_pressure = max([_num(s.get("P_bar")) or 0.0 for s in ins] or [1.0])
        ratio = outlet_pressure / max(inlet_pressure, 1e-9)
        equipment_material = 1.0
        equipment_pressure_factor = 1.0
        if signed_work < 0 and model in {"COMPR", "MCOMPR"}:
            basis, kind, unit = "centrifugal_expander", "expander", "kW"
            notes.append("negative shaft work treated as generation credit")
        elif outlet_pressure <= 2.0 and ratio <= 2.0 and model in {"COMPR", "MCOMPR"}:
            basis, kind, unit = "low_pressure_fan", "fan", "m3/s"
            size = max(1e-6, (_num(ins[0].get("vol_flow_m3_h")) or 0.0) / 3600.0) if ins else 1.0
        elif model == "PUMP":
            basis, kind, unit = "centrifugal_pump", "pump", "kW"
            size = max(1e-6, work / 1000.0)
            equipment_material = 1.6
            equipment_pressure_factor = fp_log((-0.3935, 0.3957, -0.00226), p_barg, 10.0)
        else:
            basis, kind, unit = "centrifugal_compressor_motor", "compressor", "kW"
            size = max(1e-6, work / 1000.0)
        if kind != "fan":
            size = max(1e-6, size)
        add_cost(kind, kind, size, unit, material=equipment_material, pressure=equipment_pressure_factor)
        if model == "MCOMPR":
            notes.append("interstage cooling duties are billed in the utility ledger when reported")
    elif model in {"MIXER", "FSPLIT", "VALVE"}:
        basis, size, unit = "inline_piping_included_in_factors", 0.0, "inline"
    else:
        volume = _num(override.get("volume_m3"))
        if volume is None:
            volume = _metric(block, "VOLUME", "REACTOR_VOLUME", "HOLD_UP_VOLUME", kind="volume")
        if volume is None:
            residence = _num(override.get("residence_time_s")) or (600.0 if model == "RCSTR" else 120.0)
            feed_volume = sum((_num(s.get("vol_flow_m3_h")) or 0.0) for s in ins) / 3600.0
            volume = max(0.01, feed_volume * residence)
        size, unit = max(0.01, volume), "m3"
        duty = _metric(block, "REACTOR_DUTY", "HEAT_DUTY", "DUTY") or 0.0
        if temperature is not None and temperature > 650.0 and duty > 0:
            basis = "high_temperature_reformer_furnace"
            equipment_material = 1.0
            equipment_pressure_factor = fp_log((0.1405, -0.2698, 0.1293), p_barg, 10.0)
            add_cost("reformer_furnace", "furnace", duty / 1000.0, "kW", pressure=equipment_pressure_factor, fk_category="furnace")
        elif model in {"RPLUG", "RCSTR"}:
            basis = "reactor_volume_vertical_vessel"
            vessel_diameter = (4.0 * size / (3.0 * math.pi)) ** (1.0 / 3.0)
            equipment_pressure_factor = fp_vessel(p_barg, vessel_diameter)
            add_cost("reactor_vessel", "vessel", size, unit, material=fm, pressure=equipment_pressure_factor)
        else:
            basis = "flash_separator_vertical_vessel"
            vessel_diameter = (4.0 * size / (3.0 * math.pi)) ** (1.0 / 3.0)
            equipment_pressure_factor = fp_vessel(p_barg, vessel_diameter)
            add_cost("separator_vessel", "vessel", size, unit, material=fm, pressure=equipment_pressure_factor)

    direct_cost_primary = 0.0
    if bid in cfg["packaged_units"]:
        package = cfg["packaged_units"][bid]
        capacity = _num(package.get("capacity")) or size
        base_capacity = _num(package.get("base_capacity")) or 1.0
        base_cost = _num(package.get("base_cost")) or 50000.0
        exponent = _num(package.get("exponent")) or 0.6
        currency = str(package.get("currency", cfg["currency"]))
        indexed = bool(package.get("cepci_indexed", False))
        raw_cost = max(0.0, base_cost * (capacity / max(base_capacity, 1e-9)) ** exponent)
        if indexed:
            base_usd = raw_cost if currency == "USD" else raw_cost / fx_rate(cfg, currency, "USD")
            bare = base_usd * cepci_ratio * usd_to_primary
            indexed_base_total = base_usd
        else:
            bare = raw_cost * fx_rate(cfg, currency, cfg["currency"])
            direct_cost_primary = bare
            indexed_base_total = 0.0
        installed_total = bare * float(cfg["installation_factors"]["package"]) * float(cfg["site_factor_fe"])
        basis, size, unit = "packaged_unit_power_law", capacity, str(package.get("capacity_unit", "unit"))
        components = [{"component": "packaged_unit", "size": size, "unit": unit,
                       "base_cost_usd2001": indexed_base_total if indexed else None,
                       "bare_cost": bare, "installation_factor": cfg["installation_factors"]["package"],
                       "installed_cost": installed_total, "range_note": f"C=C0*(S/S0)^{exponent}"}]
    if override.get("bare_cost") is not None:
        raw_cost = max(0.0, _num(override["bare_cost"]) or 0.0)
        currency = str(override.get("currency", cfg["currency"]))
        indexed = bool(override.get("cepci_indexed", False))
        if indexed:
            base_usd = raw_cost if currency == "USD" else raw_cost / fx_rate(cfg, currency, "USD")
            bare = base_usd * cepci_ratio * usd_to_primary
            indexed_base_total = base_usd
            direct_cost_primary = 0.0
        else:
            bare = raw_cost * fx_rate(cfg, currency, cfg["currency"])
            direct_cost_primary = bare
            indexed_base_total = 0.0
        fk = float(cfg["installation_factors"].get(str(override.get("installation_category", "vessel")),
                                                   cfg["installation_factors"]["vessel"]))
        installed_total = bare * fk * float(cfg["site_factor_fe"])
        basis = "user_override"
        components = [{"component": "user_override", "size": size, "unit": unit, "bare_cost": bare,
                       "base_cost_usd2001": indexed_base_total if indexed else None,
                       "installation_factor": fk, "installed_cost": installed_total, "range_note": ""}]
    installed = installed_total
    installation_factor = installed / bare if bare else 0.0
    return {"block": bid, "model": model, "sizing_basis": basis, "size": size, "size_unit": unit,
            "temperature_C": temperature, "design_temperature_C": design_temperature,
            "pressure_bar": pressure, "material_factor": equipment_material,
            "material_note": material_note, "asme_pressure_factor": equipment_pressure_factor,
            "base_cost_usd2001": indexed_base_total,
            "direct_cost_primary": direct_cost_primary,
            "bare_purchase_cost": bare, "installation_factor": installation_factor,
            "installed_cost": installed, "range_note": "; ".join(notes), "components": components}


def _stream_roles(snapshot: Mapping[str, Any], cfg: Mapping[str, Any]) -> tuple[dict[str, dict], list[str]]:
    topology = snapshot.get("topology", {})
    feeds, outlets = list(topology.get("boundary_feeds", [])), list(topology.get("boundary_outlets", []))
    configured = cfg.get("streams", {})
    roles = {sid: dict(value) for sid, value in configured.items()}
    unpriced = []
    for sid in feeds:
        roles.setdefault(sid, {"role": "feed", "price": 0.0, "price_basis": "t", "price_currency": "primary"})
    wastes = [sid for sid in outlets if any(token in sid.upper() for token in WASTE_TOKENS)]
    for sid in wastes:
        roles.setdefault(sid, {"role": "waste", "price": 0.0, "price_basis": "t", "price_currency": "primary"})
    candidates = [sid for sid in outlets if sid not in wastes and sid not in roles]
    main = max(candidates, key=lambda sid: _num(snapshot.get("streams", {}).get(sid, {}).get("mass_flow_kg_h")) or 0.0) if candidates else None
    for sid in candidates:
        roles[sid] = {"role": "main_product" if sid == main else "byproduct", "price": 0.0,
                      "price_basis": "t", "price_currency": "primary"}
    for sid, row in roles.items():
        if row["price"] == 0.0:
            unpriced.append(sid)
    return roles, sorted(unpriced)


def _price_amount(stream: Mapping[str, Any], row: Mapping[str, Any], hours: float,
                  cfg: Mapping[str, Any]) -> tuple[float, str, float]:
    basis = row["price_basis"]
    if basis == "t":
        quantity = (_num(stream.get("mass_flow_kg_h")) or 0.0) * hours / 1000.0
    elif basis == "kg":
        quantity = (_num(stream.get("mass_flow_kg_h")) or 0.0) * hours
    elif basis == "kmol":
        quantity = (_num(stream.get("mole_flow_kmol_h")) or 0.0) * hours
    elif basis == "GJ_LHV":
        quantity = (_num(stream.get("LHV_W")) or 0.0) * 3600.0 * hours / 1e9
    else:
        quantity = (_num(stream.get("vol_flow_m3_h")) or 0.0) * hours
    currency = row.get("price_currency", "primary")
    source_currency = cfg["currency"] if currency == "primary" else currency
    price_primary = float(row["price"]) * fx_rate(cfg, source_currency, cfg["currency"])
    return quantity, basis, quantity * price_primary


def _utility_price(cfg: Mapping[str, Any], utility: str, unit: str) -> float:
    prices = cfg["utility_prices"].get(utility, {})
    key = f"{cfg['currency']}_per_{unit}"
    if key in prices:
        return float(prices[key])
    alternate = f"{cfg['secondary_currency']}_per_{unit}"
    if alternate in prices:
        return float(prices[alternate]) * fx_rate(cfg, cfg["secondary_currency"], cfg["currency"])
    return 0.0


def _inferred_utilities(snapshot: Mapping[str, Any], cfg: Mapping[str, Any]) -> list[dict]:
    rows = []
    streams = snapshot.get("streams", {})
    cooling_water_dt_k = float(cfg.get("cooling_water_dt_k", 10.0))

    def outlet_temperature(sid: str) -> float | None:
        return _num(streams.get(sid, {}).get("T_C"))

    def add_heat(bid: str, duty: float, temperature: float, model: str) -> None:
        if abs(duty) < 1.0:
            return
        if duty < 0:
            utility = "refrigerant_deep" if temperature < -35.0 else "chilled_water" if temperature < 15.0 else "cooling_water"
            quantity = abs(duty) * 3600.0 / 1e9
            unit = "GJ"
            if utility == "cooling_water":
                quantity = abs(duty) * 3600.0 / (4186.8 * cooling_water_dt_k * 1000.0)
                unit = "t"
        else:
            if model == "PETROFRAC" or temperature > 400.0:
                utility = "fuel_gas"
            elif temperature >= 240.0:
                utility = "thermal_oil"
            elif temperature >= 190.0:
                utility = "hp_steam"
            elif temperature >= 145.0:
                utility = "mp_steam"
            else:
                utility = "lp_steam"
            quantity = duty * 3600.0 / 1e9
            unit = "GJ"
            if utility.endswith("steam"):
                quantity = duty * 3600.0 / 2.2e9
                unit = "t"
        rows.append({"block": bid, "utility": utility, "quantity": quantity, "unit": unit,
                     "quantity_per_h": quantity, "source": "inferred_temperature_tier", "temperature_C": temperature})

    for bid, block in snapshot.get("blocks", {}).items():
        model = str(block.get("model", "")).upper()
        temperatures = [outlet_temperature(sid) for sid in block.get("outlets", [])]
        temperatures = [value for value in temperatures if value is not None]
        if model in MOVING_TYPES:
            energy = shaft_work_or_heat(block)
            if energy is None:
                continue
            quantity_kw = energy / 1000.0
            temperature = max(temperatures) if temperatures else 25.0
            utility = "electricity" if quantity_kw >= 0 else "electricity_credit"
            quantity_kw = abs(quantity_kw)
            rows.append({"block": bid, "utility": utility, "quantity": quantity_kw, "unit": "kWh",
                         "quantity_per_h": quantity_kw, "source": "inferred_temperature_tier", "temperature_C": temperature})
            continue
        if model in COLUMN_TYPES:
            labels = block.get("port_labels", {})
            overhead = [outlet_temperature(sid) for sid in block.get("outlets", [])
                        if any(token in str(labels.get(sid, "")).upper() for token in ("DISTILLATE", "VAPOR"))
                        and outlet_temperature(sid) is not None]
            bottoms = [outlet_temperature(sid) for sid in block.get("outlets", [])
                       if "BOTTOMS" in str(labels.get(sid, "")).upper() and outlet_temperature(sid) is not None]
            cold_temperature = min(overhead) if overhead else min(temperatures) if temperatures else 25.0
            hot_temperature = max(bottoms) if bottoms else max(temperatures) if temperatures else 25.0
            condenser = _metric(block, "CONDENSER_DUTY", "CONDENSER_DUTY_W_O_SUBCOOL")
            if condenser is not None:
                add_heat(bid, -abs(condenser), cold_temperature, model)
            reboiler = _metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY")
            if reboiler is not None:
                add_heat(bid, abs(reboiler), hot_temperature, model)
            furnace = _metric(block, "FURNACE_DUTY", "HEATER_DUTY")
            if furnace is not None:
                add_heat(bid, abs(furnace), hot_temperature, model)
            continue
        energy = shaft_work_or_heat(block)
        if energy is None:
            continue
        add_heat(bid, energy, max(temperatures) if temperatures else 25.0, model)
    return rows


def _utility_ledger(snapshot: Mapping[str, Any], cfg: Mapping[str, Any]) -> list[dict]:
    rows = []
    native = snapshot.get("utilities", {})
    covered = set()
    hours = cfg["operating_hours_per_year"]
    for uid, utility in native.items():
        usage_value = _num(utility.get("usage_value"))
        usage_unit = str(utility.get("usage_unit") or utility.get("usage_W") or "WATT").upper()
        if usage_value is None:
            usage_value = _num(utility.get("usage_W"))
        if usage_value is None:
            continue
        kind = str(utility.get("type", "")).upper()
        if usage_unit in {"WATT", "KW", "MW", "GW"}:
            power_w = metric_si({"value": usage_value, "unit": usage_unit}, "power") or 0.0
            if "ELECT" in kind or "ELEC" in uid.upper():
                hourly, unit = power_w / 1000.0, "kWh"
            else:
                hourly, unit = power_w * 3600.0 / 1e9, "GJ"
        elif usage_unit in {"KG/HR", "T/HR", "TONNE/HR"}:
            hourly = usage_value / 1000.0 if usage_unit == "KG/HR" else usage_value
            unit = "t"
        elif usage_unit in {"KMOL/HR", "MOL/HR"}:
            hourly = usage_value if usage_unit == "KMOL/HR" else usage_value / 1000.0
            unit = "kmol"
        elif usage_unit in {"GJ/HR", "MJ/HR", "KJ/HR"}:
            hourly = usage_value * {"GJ/HR": 1.0, "MJ/HR": 1e-3, "KJ/HR": 1e-6}[usage_unit]
            unit = "GJ"
        else:
            hourly, unit = usage_value, usage_unit
        price_value = _num(utility.get("price_value"))
        price_unit = str(utility.get("price_unit") or "").upper()
        price_currency = utility.get("price_currency") or ("USD" if "$" in price_unit else cfg["currency"])
        native_price = None
        missing_native_conversion = False
        if price_value is not None:
            if price_unit in {"$/J", "USD/J"}:
                if unit == "t":
                    duty = _num(utility.get("duty_W"))
                    if duty is not None and abs(duty) > 0 and hourly > 0:
                        j_per_tonne = abs(duty) * 3600.0 / hourly
                    else:
                        energy_value = _num(utility.get("energy_per_kg_J")) or _num(utility.get("heating_value_J_kg")) or _num(utility.get("cooling_value_J_kg"))
                        j_per_tonne = energy_value * 1000.0 if energy_value is not None and energy_value > 0 else None
                    if j_per_tonne is not None:
                        native_price = price_value * j_per_tonne
                    elif price_value > 0:
                        missing_native_conversion = True
                elif unit in {"kWh", "GJ", "kmol"}:
                    native_price = price_value * {"kWh": 3.6e6, "GJ": 1e9, "kmol": 1.0}[unit]
            elif price_unit in {"$/KWH", "USD/KWH"} and unit == "kWh":
                native_price = price_value
            elif price_unit in {"$/GJ", "USD/GJ"} and unit == "GJ":
                native_price = price_value
            elif price_unit in {"$/KG", "USD/KG"} and unit == "t":
                native_price = price_value * 1000.0
            elif price_unit in {"$/TONNE", "$/T", "USD/T"} and unit == "t":
                native_price = price_value
        elif _num(utility.get("cost_per_s")) is not None and hourly > 0:
            native_price = _num(utility.get("cost_per_s")) * 3600.0 / hourly
        preset_utility = "electricity" if unit == "kWh" else "cooling_water" if uid.upper() == "CW" else "chilled_water" if uid.upper() == "REF" else "hp_steam" if uid.upper() == "STM" else uid.lower()
        price = _utility_price(cfg, preset_utility, unit)
        if price == 0.0 and unit == "t":
            energy_value = _num(utility.get("energy_per_kg_J")) or _num(utility.get("heating_value_J_kg")) or _num(utility.get("cooling_value_J_kg"))
            if energy_value is not None and energy_value > 0:
                price = _utility_price(cfg, preset_utility, "GJ") * energy_value
        source = "aspen_native_utility"
        if native_price is not None and native_price > 0:
            price = native_price * fx_rate(cfg, price_currency, cfg["currency"])
        else:
            source = "native_usage_preset_price_missing_heating_value" if missing_native_conversion else "native_usage_preset_price"
        annual = hourly * hours * price
        rows.append({"block": None, "utility": uid, "quantity": hourly * hours, "unit": unit,
                     "quantity_per_h": hourly, "unit_price": price, "annual_cost": annual,
                     "source": source, "native_usage_value": usage_value, "native_usage_unit": usage_unit,
                     "native_price_value": price_value, "native_price_unit": price_unit,
                     "native_price_currency": price_currency})
        covered.update(str(user.get("block")) for user in utility.get("users", []))
    explicit = cfg.get("block_utilities", {})
    for bid, block in snapshot.get("blocks", {}).items():
        if bid in covered:
            continue
        if bid in explicit:
            items = explicit[bid] if isinstance(explicit[bid], list) else [explicit[bid]]
            for item in items:
                if not isinstance(item, Mapping):
                    raise ConfigError(f"block_utilities.{bid} entries must be objects")
                utility = str(item.get("utility", "electricity"))
                quantity = _num(item.get("quantity"))
                if quantity is None:
                    raise ConfigError(f"block_utilities.{bid}.quantity is required")
                unit = str(item.get("unit", "kWh"))
                price = _num(item.get("unit_price"))
                if price is None:
                    price = _utility_price(cfg, utility, unit)
                else:
                    currency = str(item.get("price_currency", cfg["currency"]))
                    price *= fx_rate(cfg, currency, cfg["currency"])
                per_hour = item.get("quantity_basis", "per_hour") == "per_hour"
                hourly = quantity if per_hour else quantity / cfg["operating_hours_per_year"]
                annual = hourly * cfg["operating_hours_per_year"] * price
                rows.append({"block": bid, "utility": utility, "quantity": hourly * cfg["operating_hours_per_year"],
                             "unit": unit, "quantity_per_h": hourly, "unit_price": price, "annual_cost": annual,
                             "source": "user_block_utility"})
            covered.add(bid)
    for row in _inferred_utilities(snapshot, cfg):
        if row["block"] in covered:
            continue
        price = _utility_price(cfg, row["utility"], row["unit"])
        row.update(quantity=row["quantity_per_h"] * cfg["operating_hours_per_year"], unit_price=price,
                   annual_cost=row["quantity_per_h"] * cfg["operating_hours_per_year"] * price * (-1.0 if row["utility"].endswith("_credit") else 1.0))
        rows.append(row)
    return rows


def _npv(rate: float, cashflows: list[float]) -> float:
    return sum(value / (1.0 + rate) ** year for year, value in enumerate(cashflows))


def _irr(cashflows: list[float]) -> float | None:
    if not any(value < 0 for value in cashflows) or not any(value > 0 for value in cashflows):
        return None
    low, high = -0.9999, 10.0
    f_low, f_high = _npv(low, cashflows), _npv(high, cashflows)
    if f_low * f_high > 0:
        return None
    for _ in range(200):
        middle = (low + high) / 2.0
        f_middle = _npv(middle, cashflows)
        if abs(f_middle) < 1e-7:
            return middle
        if f_low * f_middle <= 0:
            high, f_high = middle, f_middle
        else:
            low, f_low = middle, f_middle
    return (low + high) / 2.0


def _payback(cashflows: list[float], *, discounted: float = 0.0) -> float | None:
    cumulative = 0.0
    for year, value in enumerate(cashflows):
        current = value / (1.0 + discounted) ** year
        previous = cumulative
        cumulative += current
        if previous < 0 <= cumulative and current > 0:
            return year - 1 + (-previous / current)
    return None


def _finance(cfg: Mapping[str, Any], capex: float, annual_revenue: float, annual_cash_opex: float,
             annual_carbon_cost: float, main_product_quantity: float,
             lcop_unit: str | None = None) -> dict:
    years = cfg["project_life_years"]
    build = cfg["build_years"]
    wc_rule = cfg["working_capital_rule"]
    working_capital = capex * wc_rule["value"] if wc_rule["method"] == "capex_fraction" else (annual_cash_opex + annual_carbon_cost) * wc_rule["months"] / 12.0
    salvage = capex * cfg["salvage_fraction"]
    depreciation = max(0.0, capex - salvage) / years
    cashflows = [0.0]
    rows = []
    for year in range(1, build + 1):
        investment = -capex / build
        if year == build:
            investment -= working_capital
        cashflows.append(investment)
        rows.append({"year": year, "phase": "construction", "capex": capex / build, "working_capital_change": working_capital if year == build else 0.0,
                     "depreciation": 0.0, "revenue": 0.0, "cash_opex": 0.0, "tax": 0.0,
                     "salvage_recovery": 0.0, "working_capital_recovery": 0.0, "free_cash_flow": investment,
                     "discount_factor": 1.0 / (1.0 + cfg["discount_rate"]) ** year,
                     "discounted_cash_flow": investment / (1.0 + cfg["discount_rate"]) ** year})
    ebitda = annual_revenue - annual_cash_opex - annual_carbon_cost
    for operating_year in range(1, years + 1):
        year = build + operating_year
        taxable = max(0.0, ebitda - depreciation)
        tax = taxable * cfg["tax_rate"]
        recovery = (salvage + working_capital) if operating_year == years else 0.0
        fcf = ebitda - tax + recovery
        factor = 1.0 / (1.0 + cfg["discount_rate"]) ** year
        cashflows.append(fcf)
        rows.append({"year": year, "phase": "operation", "capex": 0.0, "working_capital_change": 0.0,
                     "depreciation": depreciation, "revenue": annual_revenue, "cash_opex": annual_cash_opex,
                     "carbon_cost": annual_carbon_cost, "taxable_income": taxable, "tax": tax,
                     "salvage_recovery": salvage if operating_year == years else 0.0,
                     "working_capital_recovery": working_capital if operating_year == years else 0.0,
                     "free_cash_flow": fcf, "discount_factor": factor, "discounted_cash_flow": fcf * factor})
    npv = _npv(cfg["discount_rate"], cashflows)
    irr = _irr(cashflows)
    rate = cfg["discount_rate"]
    crf = rate / (1.0 - (1.0 + rate) ** (-years)) if rate else 1.0 / years
    lcop = None
    if main_product_quantity > 0:
        lcop = (capex * crf + annual_cash_opex + annual_carbon_cost) / main_product_quantity
    return {"working_capital": working_capital, "working_capital_rule": dict(wc_rule), "salvage": salvage,
            "annual_depreciation": depreciation, "ebitda": ebitda, "cashflows": rows,
            "npv": npv, "npv_dual": dual_currency(npv, cfg), "irr": irr,
            "static_payback_years": _payback(cashflows), "dynamic_payback_years": _payback(cashflows, discounted=rate),
            "crf": crf, "lcop": lcop, "lcop_unit": lcop_unit,
            "lcop_dual": None if lcop is None else dual_currency(lcop, cfg)}


def _spearman(xs: list[float], ys: list[float]) -> float:
    if len(xs) != len(ys) or len(xs) < 2:
        return 0.0
    def ranks(values: list[float]) -> list[float]:
        order = sorted(range(len(values)), key=values.__getitem__)
        result = [0.0] * len(values)
        index = 0
        while index < len(order):
            end = index + 1
            while end < len(order) and values[order[end]] == values[order[index]]:
                end += 1
            rank = (index + 1 + end) / 2.0
            for position in range(index, end):
                result[order[position]] = rank
            index = end
        return result
    rx, ry = ranks(xs), ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    numerator = sum((x - mx) * (y - my) for x, y in zip(rx, ry))
    denominator = math.sqrt(sum((x - mx) ** 2 for x in rx) * sum((y - my) ** 2 for y in ry))
    return numerator / denominator if denominator else 0.0


def _sensitivity(cfg: Mapping[str, Any], base: Mapping[str, float]) -> list[dict]:
    factors = (("CAPEX", "capex", 0.20), ("main_product_price", "product_price", 0.20),
               ("feed_price", "feed_price", 0.20), ("electricity_price", "electricity_price", 0.20),
               ("thermal_utility_price", "heat_price", 0.20), ("carbon_price", "carbon_price", 0.20),
               ("operating_hours", "hours", 0.20), ("discount_rate", "discount_rate", 0.20))
    rows = []
    for label, key, delta in factors:
        values = []
        for sign in (-1.0, 1.0):
            multiplier = 1.0 + sign * delta
            changed_cfg = dict(cfg)
            capex = base["capex"] * (multiplier if key == "capex" else 1.0)
            maintenance = capex * cfg["maintenance_fraction_capex"]
            hours_multiplier = multiplier if key == "hours" else 1.0
            revenue = base["revenue"] * (multiplier if key == "product_price" else 1.0) * hours_multiplier
            variable = base["variable_opex_ex_carbon"] * hours_multiplier
            if key == "feed_price":
                variable += base["feed_price"] * (multiplier - 1.0) * hours_multiplier
            elif key == "electricity_price":
                variable += base["electricity_price"] * (multiplier - 1.0) * hours_multiplier
            elif key == "heat_price":
                variable += base["heat_price"] * (multiplier - 1.0) * hours_multiplier
            carbon = base["carbon_cost"] * (multiplier if key == "carbon_price" else 1.0) * hours_multiplier
            if key == "discount_rate":
                changed_cfg["discount_rate"] = max(0.0, base["discount_rate"] * multiplier)
            cash_opex = variable + maintenance
            values.append(_finance(changed_cfg, capex, revenue, cash_opex, carbon,
                                   base["product_quantity"] * hours_multiplier, base.get("lcop_unit"))["npv"])
        rows.append({"factor": label, "low_npv": values[0], "high_npv": values[1],
                     "npv_swing": abs(values[1] - values[0]), "low_multiplier": 1.0 - delta, "high_multiplier": 1.0 + delta})
    return sorted(rows, key=lambda row: row["npv_swing"], reverse=True)


def _monte_carlo(cfg: Mapping[str, Any], base: Mapping[str, float]) -> dict:
    rng = random.Random(cfg["monte_carlo"]["seed"])
    trials = cfg["monte_carlo"]["trials"]
    npvs, driver_values = [], {key: [] for key in ("capex", "product_price", "feed_price", "electricity_price",
                                                     "heat_price", "carbon_price", "hours", "discount_rate")}
    def triangular(center: float, low: float = 0.2, high: float = 0.2) -> float:
        return rng.triangular(center * (1.0 - low), center, center * (1.0 + high))
    for _ in range(trials):
        changed = dict(base)
        for key in driver_values:
            changed[key] = triangular(base[key], 0.15 if key == "discount_rate" else 0.20)
            driver_values[key].append(changed[key])
        changed_cfg = dict(cfg)
        changed_cfg["discount_rate"] = changed["discount_rate"]
        hours_multiplier = changed["hours"] / base["hours"]
        revenue = base["revenue"] * changed["product_price"] / max(base["product_price"], 1e-12) * hours_multiplier
        variable = base["variable_opex_ex_carbon"] * hours_multiplier
        variable += base["feed_price"] * (changed["feed_price"] / max(base["feed_price"], 1e-12) - 1.0) * hours_multiplier
        variable += base["electricity_price"] * (changed["electricity_price"] / max(base["electricity_price"], 1e-12) - 1.0) * hours_multiplier
        variable += base["heat_price"] * (changed["heat_price"] / max(base["heat_price"], 1e-12) - 1.0) * hours_multiplier
        maintenance = changed["capex"] * cfg["maintenance_fraction_capex"]
        carbon = base["carbon_cost"] * changed["carbon_price"] / max(base["carbon_price"], 1e-12) * hours_multiplier
        npvs.append(_finance(changed_cfg, changed["capex"], revenue, variable + maintenance, carbon,
                             base["product_quantity"] * hours_multiplier, base.get("lcop_unit"))["npv"])
    ordered = sorted(npvs)
    def percentile(fraction: float) -> float:
        return ordered[min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))]
    correlations = sorted(({"factor": key, "spearman_rho": _spearman(values, npvs)} for key, values in driver_values.items()),
                          key=lambda row: abs(row["spearman_rho"]), reverse=True)
    return {"trials": trials, "seed": cfg["monte_carlo"]["seed"], "distribution": "triangular",
            "p5": percentile(0.05), "p50": percentile(0.50), "p95": percentile(0.95),
            "probability_npv_positive": sum(value > 0 for value in npvs) / trials,
            "driver_rank_correlation": correlations}


def analyze_tea(snapshot: Mapping[str, Any], config: Mapping[str, Any] | None = None, *,
                preset: str | None = None, lca: Mapping[str, Any] | None = None) -> dict:
    """Run the complete screening TEA with explicit assumptions and dual currencies."""
    cfg = normalize_config(config, preset=preset)
    equipment = [_equipment_row(bid, block, snapshot, cfg) for bid, block in snapshot.get("blocks", {}).items()]
    bare = sum(row["bare_purchase_cost"] for row in equipment)
    installed = sum(row["installed_cost"] for row in equipment)
    contingency = installed * cfg["contingency_fraction"]
    capex = installed + contingency
    roles, unpriced = _stream_roles(snapshot, cfg)
    main_bases = {row["price_basis"] for row in roles.values() if row["role"] == "main_product"}
    if len(main_bases) > 1:
        raise ConfigError("all main_product streams must use one consistent price_basis")
    main_basis = next(iter(main_bases), "t")
    stream_rows, feed_cost, product_revenue, byproduct_credit = [], 0.0, 0.0, 0.0
    main_product_quantity = 0.0
    for sid, stream in snapshot.get("streams", {}).items():
        if sid not in roles:
            continue
        role = roles[sid]
        quantity, basis, amount = _price_amount(stream, role, cfg["operating_hours_per_year"], cfg)
        if role["role"] == "feed":
            feed_cost += amount
        elif role["role"] == "main_product":
            product_revenue += amount
            main_product_quantity += quantity
        elif role["role"] == "byproduct":
            byproduct_credit += amount
        source_currency = cfg["currency"] if role.get("price_currency", "primary") == "primary" else role["price_currency"]
        price_primary = float(role["price"]) * fx_rate(cfg, source_currency, cfg["currency"])
        stream_rows.append({"stream": sid, **role, "price_primary": price_primary,
                            "annual_quantity": quantity, "quantity_unit": basis,
                            "annual_cost_or_credit": amount})
    utilities = _utility_ledger(snapshot, cfg)
    utility_cost = sum(row["annual_cost"] for row in utilities)
    maintenance = capex * cfg["maintenance_fraction_capex"]
    carbon_cost = (_num((lca or {}).get("net_t_co2e_year")) or 0.0) * cfg["carbon_price_per_t_co2e"]
    cash_opex = feed_cost + utility_cost + maintenance + carbon_cost - byproduct_credit
    revenue = product_revenue
    cash_opex_ex_carbon = cash_opex - carbon_cost
    lcop_unit = f"{cfg['currency']}/{main_basis}"
    finance = _finance(cfg, capex, revenue, cash_opex_ex_carbon, carbon_cost, main_product_quantity, lcop_unit)
    variable_opex_ex_carbon = feed_cost + utility_cost - byproduct_credit
    finance_base = {"capex": capex, "revenue": revenue, "cash_opex": cash_opex_ex_carbon,
                    "variable_opex_ex_carbon": variable_opex_ex_carbon,
                    "fixed_maintenance": maintenance, "carbon_cost": carbon_cost,
                    "product_quantity": main_product_quantity, "product_price": product_revenue,
                    "feed_price": feed_cost, "electricity_price": sum(row["annual_cost"] for row in utilities if row["utility"] == "electricity"),
                    "heat_price": sum(row["annual_cost"] for row in utilities if row["utility"] not in {"electricity", "electricity_credit"}),
                    "carbon_price": carbon_cost, "hours": cfg["operating_hours_per_year"],
                    "discount_rate": cfg["discount_rate"], "lcop_unit": lcop_unit}
    sensitivity = _sensitivity(cfg, finance_base)
    monte_carlo = _monte_carlo(cfg, finance_base)
    notes = list(cfg["quality_notes"])
    if unpriced:
        notes.append("unpriced_streams: " + ",".join(unpriced))
    return {"schema_version": "aspen-tea-ledger-v1", "preset": cfg["preset"], "config": cfg,
            "currency": cfg["currency"], "secondary_currency": cfg["secondary_currency"],
            "equipment": equipment, "streams": stream_rows, "utilities": utilities,
            "capex": {"bare_purchase": dual_currency(bare, cfg), "installed": dual_currency(installed, cfg),
                      "contingency": dual_currency(contingency, cfg), "total": dual_currency(capex, cfg)},
            "opex": {"feed": dual_currency(feed_cost, cfg), "utilities": dual_currency(utility_cost, cfg),
                     "maintenance": dual_currency(maintenance, cfg), "carbon": dual_currency(carbon_cost, cfg),
                     "byproduct_credit": dual_currency(byproduct_credit, cfg),
                     "annual_cash": dual_currency(cash_opex, cfg), "revenue": dual_currency(revenue, cfg)},
            "finance": finance, "sensitivity": sensitivity, "monte_carlo": monte_carlo,
            "quality_notes": notes, "unpriced_streams": unpriced,
            "status": "SCREENING_ESTIMATE"}
