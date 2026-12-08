"""Configuration-driven cradle-to-gate greenhouse-gas accounting (ISO 14040/44)."""
from __future__ import annotations

import math
from typing import Any, Mapping

from balance_engine import _metric, external_work_or_heat, parse_formula, shaft_work_or_heat

CO2_KG_KMOL = 44.0095
DEFAULTS = {
    "operating_h_per_year": 8000.0,
    "electricity_ef_kg_co2e_per_kwh": 0.5543,
    "heat_ef_kg_co2e_per_gj": 68.0,
    "carbon_price_per_t_co2e": 0.0,
    "feed_ef_kg_co2e_per_kmol": {},
    "product_streams": [],
    "byproduct_credits_kg_co2e_per_kmol": {},
    "fuel_streams": [],
    "waste_streams": [],
    "electric_blocks": [],
    "purchased_heat_duty_gj_h": 0.0,
}


def _carbon(streams: Mapping, components: Mapping, ids: list[str]) -> tuple[float, list[str]]:
    total, skipped = 0.0, []
    for sid in ids:
        for cid, flow in streams.get(sid, {}).get("component_mole_flows_kmol_h", {}).items():
            if not isinstance(flow, (int, float)) or flow <= 0:
                continue
            comp = components.get(cid, {})
            if comp.get("is_pseudo") or not comp.get("formula"):
                skipped.append(cid)
                continue
            try:
                total += flow * parse_formula(comp["formula"]).get("C", 0.0)
            except ValueError:
                skipped.append(cid)
    return total, sorted(set(skipped))


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else 0.0


def analyze_lca(snapshot: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict:
    cfg = {**DEFAULTS, **(config or {})}
    streams, components = snapshot.get("streams", {}), snapshot.get("components", {})
    topology = snapshot.get("topology", {})
    feeds, outlets = topology.get("boundary_feeds", []), topology.get("boundary_outlets", [])
    def is_waste(sid: str) -> bool:
        return any(token in sid.upper() for token in ("STACK", "VENT", "WASTE", "PURGE", "BLOWDOWN", "FLUE"))
    products = cfg["product_streams"] or [sid for sid in outlets if not is_waste(sid)]
    wastes = cfg["waste_streams"] or [sid for sid in outlets if sid not in products]
    c_in, skipped_in = _carbon(streams, components, feeds)
    c_fixed, skipped_fixed = _carbon(streams, components, list(products))
    process_co2 = (c_in - c_fixed) * CO2_KG_KMOL
    direct_co2, unburned_c = 0.0, 0.0
    for sid in wastes:
        for cid, flow in streams.get(sid, {}).get("component_mole_flows_kmol_h", {}).items():
            if cid.upper() == "CO2":
                direct_co2 += _number(flow) * CO2_KG_KMOL
            elif cid.upper() in {"CO", "CH4", "C", "C2H2", "C2H4", "C2H6"}:
                atoms = parse_formula(components.get(cid, {}).get("formula", cid))
                unburned_c += _number(flow) * atoms.get("C", 0.0) * CO2_KG_KMOL
    fuel_co2 = 0.0
    feed_set = set(feeds)
    for sid in cfg["fuel_streams"]:
        if sid in feed_set:
            continue
        carbon, skipped = _carbon(streams, components, [sid])
        fuel_co2 += carbon * CO2_KG_KMOL
        skipped_in.extend(skipped)
    scope1 = process_co2 + fuel_co2
    electricity_kw, heat_gj = 0.0, 0.0
    work_details = {}
    native_by_block: dict[str, list[Mapping[str, Any]]] = {}
    for utility in snapshot.get("utilities", {}).values():
        for user in utility.get("users", []):
            native_by_block.setdefault(str(user.get("block")), []).append(utility)
    for bid, block in snapshot.get("blocks", {}).items():
        model = str(block.get("model", "")).upper()
        attached = native_by_block.get(bid, [])
        electric_native = any("ELEC" in str(item.get("type", "")).upper() or "ELECT" in str(item.get("uid", "")).upper() for item in attached)
        if bid in cfg["electric_blocks"] or model in {"COMPR", "MCOMPR", "PUMP"} or electric_native:
            if electric_native and model not in {"COMPR", "MCOMPR", "PUMP"}:
                power = sum((_number(item.get("usage_W")) or 0.0) for item in attached)
            else:
                power = shaft_work_or_heat(block)
            if power is None and attached:
                power = sum((_number(item.get("usage_W")) or 0.0) for item in attached)
            if power is not None:
                electricity_kw += max(0.0, power) / 1000.0
                work_details[bid] = power / 1000.0
        elif attached:
            for item in attached:
                duty = _number(item.get("duty_W"))
                if duty and duty > 0:
                    heat_gj += duty * 3600.0 / 1e9
        elif model in {"RADFRAC", "DSTWU", "DISTL", "PETROFRAC", "MULTIFRAC"}:
            duties = (
                _metric(block, "REBOILER_DUTY", "REBOILER_HEAT_DUTY"),
                _metric(block, "HEATER_DUTY"),
                _metric(block, "FURNACE_DUTY"),
                _metric(block, "PUMPAROUND_DUTY"),
            )
            for duty in duties:
                if duty is not None and duty > 0:
                    heat_gj += duty * 3600.0 / 1e9
        elif model in {"HEATER", "RSTOIC", "RGIBBS", "REQUIL", "RYIELD", "RPLUG", "RCSTR"}:
            duty = external_work_or_heat(block)
            if duty is not None and duty > 0:
                heat_gj += duty * 3600.0 / 1e9
    heat_gj += _number(cfg["purchased_heat_duty_gj_h"])
    scope2_electricity = electricity_kw * _number(cfg["electricity_ef_kg_co2e_per_kwh"])
    scope2_heat = heat_gj * _number(cfg["heat_ef_kg_co2e_per_gj"])
    scope3, credits, scope3_details = 0.0, 0.0, {}
    for sid in feeds:
        for cid, flow in streams.get(sid, {}).get("component_mole_flows_kmol_h", {}).items():
            factor = cfg["feed_ef_kg_co2e_per_kmol"].get(cid)
            if factor is not None:
                value = _number(flow) * _number(factor)
                scope3 += value
                scope3_details[f"{sid}:{cid}"] = value
    for sid in outlets:
        for cid, flow in streams.get(sid, {}).get("component_mole_flows_kmol_h", {}).items():
            factor = cfg["byproduct_credits_kg_co2e_per_kmol"].get(cid, cfg["byproduct_credits_kg_co2e_per_kmol"].get(sid))
            if factor is not None:
                value = _number(flow) * _number(factor)
                credits += value
                scope3_details[f"{sid}:{cid}"] = -value
    scope3 -= credits
    total = scope1 + scope2_electricity + scope2_heat + scope3
    hours = _number(cfg["operating_h_per_year"])
    annual_t = total * hours / 1000.0
    main = cfg["product_streams"][0] if cfg["product_streams"] else (products[0] if products else None)
    main_stream = streams.get(main, {})
    main_mole = _number(main_stream.get("mole_flow_kmol_h"))
    main_mass = _number(main_stream.get("mass_flow_kg_h"))
    main_lhv = _number(main_stream.get("LHV_W")) * 3.6 / 1e6
    feed_mole = sum(_number(streams[s].get("mole_flow_kmol_h")) for s in feeds)
    intensity = {
        "kg_co2e_per_t_product": total * 1000.0 / main_mass if main_mass > 0 else None,
        "kg_co2e_per_kmol_product": total / main_mole if main_mole > 0 else None,
        "kg_co2e_per_kmol_feed": total / feed_mole if feed_mole > 0 else None,
        "kg_co2e_per_gj_product_lhv": total / main_lhv if main_lhv > 0 else None,
    }
    ranges = {}
    for key, low, high in (("electricity_ef_kg_co2e_per_kwh", 0.0295, 0.5543),):
        ranges[key] = {label: {"ef": ef, "net_kg_co2e_h": total - scope2_electricity + electricity_kw * ef,
                               "t_co2e_per_year": (total - scope2_electricity + electricity_kw * ef) * hours / 1000.0}
                       for label, ef in (("low", low), ("high", high))}
    return {"framework": "ISO 14040/14044 cradle-to-gate", "scope_1": {
                "process_carbon_balance_kg_co2e_h": process_co2, "external_fuel_kg_co2e_h": fuel_co2,
                "direct_stack_co2_kg_co2e_h": direct_co2, "unburned_carbon_oxidation_kg_co2e_h": unburned_c,
                "total_kg_co2e_h": scope1, "total_t_co2e_year": scope1 * hours / 1000.0,
                "skipped_components": sorted(set(skipped_in + skipped_fixed)),
                "accounting_note": "Direct stack CO2 is disclosed separately and is not added again to the full carbon balance; boundary feed fuels are excluded from external fuel CO2 to avoid double counting."},
            "scope_2": {"electricity_kw": electricity_kw, "purchased_heat_gj_h": heat_gj,
                        "electricity_kg_co2e_h": scope2_electricity, "heat_kg_co2e_h": scope2_heat,
                        "total_kg_co2e_h": scope2_electricity + scope2_heat,
                        "total_t_co2e_year": (scope2_electricity + scope2_heat) * hours / 1000.0,
                        "work_details_kw": work_details},
            "scope_3": {"upstream_kg_co2e_h": scope3 + credits, "avoided_credits_kg_co2e_h": credits,
                        "total_kg_co2e_h": scope3, "total_t_co2e_year": scope3 * hours / 1000.0,
                        "details_kg_co2e_h": scope3_details},
            "net_kg_co2e_h": total, "net_t_co2e_year": annual_t,
            "functional_unit_stream": main, "carbon_intensity": intensity,
            "annual_carbon_cost": annual_t * _number(cfg["carbon_price_per_t_co2e"]),
            "one_at_a_time_ranges": ranges, "config": {k: v for k, v in cfg.items()}}
