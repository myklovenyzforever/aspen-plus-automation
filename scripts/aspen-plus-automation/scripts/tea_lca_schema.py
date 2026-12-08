"""Validated, currency-consistent configuration for TEA/LCA delivery (stdlib only)."""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any, Mapping

PRESETS_PATH = Path(__file__).resolve().parents[1] / "assets/economics/presets.json"
PRICE_BASES = {"t", "kmol", "kg", "GJ_LHV", "Nm3"}
ROLES = {"feed", "main_product", "byproduct", "waste"}
DEFAULT_INSTALLATION_FACTORS = {
    "compressor": 2.50, "expander": 2.50, "fan": 2.50, "pump": 2.97,
    "shell_tube": 3.22, "plate": 1.70, "furnace": 2.41, "column": 4.05,
    "vessel": 4.05, "package": 2.00, "inline": 1.00,
}


class ConfigError(ValueError):
    """Invalid economic configuration."""


def _finite(value: Any, label: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"{label} must be a finite number")
    result = float(value)
    if minimum is not None and result < minimum:
        raise ConfigError(f"{label} must be >= {minimum}")
    return result


def load_presets(path: str | Path | None = None) -> dict[str, Any]:
    source = Path(path) if path else PRESETS_PATH
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read economic presets: {source}") from exc
    if payload.get("schema_version") != "aspen-tea-presets-v1" or not isinstance(payload.get("presets"), dict):
        raise ConfigError("unsupported economic preset schema")
    return payload


def _merge(base: dict, override: Mapping[str, Any]) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _normalize_streams(raw: Any) -> dict[str, dict]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        entries = [{"id": sid, **(item if isinstance(item, Mapping) else {"price": item})} for sid, item in raw.items()]
    elif isinstance(raw, list):
        entries = raw
    else:
        raise ConfigError("streams must be an object or list")
    normalized = {}
    for index, item in enumerate(entries):
        if not isinstance(item, Mapping):
            raise ConfigError(f"streams[{index}] must be an object")
        sid = str(item.get("id") or item.get("stream") or item.get("sid") or "").strip()
        if not sid:
            raise ConfigError(f"streams[{index}].id is required")
        role = str(item.get("role", "byproduct"))
        if role not in ROLES:
            raise ConfigError(f"streams.{sid}.role is unsupported: {role}")
        basis = str(item.get("price_basis", "t"))
        if basis not in PRICE_BASES:
            raise ConfigError(f"streams.{sid}.price_basis is unsupported: {basis}")
        normalized[sid] = {"role": role, "price": _finite(item.get("price", 0.0), f"streams.{sid}.price"),
                           "price_basis": basis, "price_currency": str(item.get("price_currency", "primary"))}
    return normalized


def normalize_config(config: Mapping[str, Any] | None = None, *, preset: str | None = None) -> dict[str, Any]:
    """Merge one preset with explicit overrides and enforce the economic contract."""
    if config is not None and not isinstance(config, Mapping):
        raise ConfigError("config must be an object")
    raw = dict(config or {})
    preset_name = str(preset or raw.pop("preset", "cepci-usd-turton"))
    presets = load_presets(raw.pop("presets_path", None))["presets"]
    if preset_name not in presets:
        raise ConfigError(f"unknown preset: {preset_name}")
    working_capital_override = raw.pop("working_capital_rule", None)
    cfg = _merge(presets[preset_name], raw)
    if working_capital_override is not None:
        cfg["working_capital_rule"] = working_capital_override
    cfg["preset"] = preset_name
    for key in ("currency", "secondary_currency"):
        if cfg.get(key) not in {"USD", "CNY", "EUR"}:
            raise ConfigError(f"{key} must be USD, CNY, or EUR")
    if cfg["currency"] == cfg["secondary_currency"]:
        raise ConfigError("primary and secondary currencies must differ")
    fx = cfg.get("fx_rates")
    if not isinstance(fx, Mapping):
        raise ConfigError("fx_rates must be an object")
    cfg["fx_rates"] = {str(key): _finite(value, f"fx_rates.{key}", minimum=1e-12) for key, value in fx.items()}
    for key in ("cepci_base", "cepci_target", "operating_hours_per_year", "site_factor_fe"):
        cfg[key] = _finite(cfg.get(key), key, minimum=1e-9)
    cfg["cooling_water_dt_k"] = _finite(cfg.get("cooling_water_dt_k", 10.0), "cooling_water_dt_k", minimum=1e-9)
    pinch = cfg.get("pinch", {})
    if not isinstance(pinch, Mapping):
        raise ConfigError("pinch must be an object")
    pinch = dict(pinch)
    if "include_column_duties" in pinch and not isinstance(pinch["include_column_duties"], bool):
        raise ConfigError("pinch.include_column_duties must be boolean")
    cfg["pinch"] = pinch
    for key in ("maintenance_fraction_capex", "carbon_price_per_t_co2e", "contingency_fraction", "salvage_fraction"):
        cfg[key] = _finite(cfg.get(key, 0.0), key, minimum=0.0)
    for key in ("discount_rate", "tax_rate"):
        cfg[key] = _finite(cfg.get(key), key, minimum=0.0)
        if cfg[key] >= 1.0:
            raise ConfigError(f"{key} must be < 1")
    for key in ("project_life_years", "build_years"):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(f"{key} must be a positive integer")
    if cfg["build_years"] >= cfg["project_life_years"]:
        raise ConfigError("build_years must be smaller than project_life_years")
    wc = cfg.get("working_capital_rule")
    if not isinstance(wc, Mapping):
        raise ConfigError("working_capital_rule must be explicit")
    if wc.get("method") == "capex_fraction" and set(wc) == {"method", "value"}:
        cfg["working_capital_rule"] = {"method": "capex_fraction", "value": _finite(wc["value"], "working_capital_rule.value", minimum=0.0)}
    elif wc.get("method") == "opex_months" and set(wc) == {"method", "months"}:
        cfg["working_capital_rule"] = {"method": "opex_months", "months": _finite(wc["months"], "working_capital_rule.months", minimum=0.0)}
    else:
        raise ConfigError("working_capital_rule must be capex_fraction/value or opex_months/months")
    cfg["streams"] = _normalize_streams(cfg.get("streams"))
    for row in cfg["streams"].values():
        if row["price_currency"] not in {"USD", "CNY", "EUR", "primary"}:
            raise ConfigError(f"unsupported stream price_currency: {row['price_currency']}")
    installation = dict(DEFAULT_INSTALLATION_FACTORS)
    installation.update(cfg.get("installation_factors", {}))
    cfg["installation_factors"] = {key: _finite(value, f"installation_factors.{key}", minimum=0.0)
                                   for key, value in installation.items()}
    for key in ("equipment_overrides", "block_utilities", "packaged_units"):
        value = cfg.get(key, {})
        if not isinstance(value, Mapping):
            raise ConfigError(f"{key} must be an object")
        cfg[key] = copy.deepcopy(dict(value))
    prices = cfg.get("utility_prices", {})
    if not isinstance(prices, Mapping):
        raise ConfigError("utility_prices must be an object")
    for utility, values in prices.items():
        if not isinstance(values, Mapping):
            raise ConfigError(f"utility_prices.{utility} must be an object")
        for unit_key, value in values.items():
            prices[utility][unit_key] = _finite(value, f"utility_prices.{utility}.{unit_key}", minimum=0.0)
    cfg["monte_carlo"] = {"trials": int(cfg.get("monte_carlo", {}).get("trials", 2000)),
                          "seed": int(cfg.get("monte_carlo", {}).get("seed", 42))}
    if cfg["monte_carlo"]["trials"] <= 0:
        raise ConfigError("monte_carlo.trials must be positive")
    cfg["quality_notes"] = list(cfg.get("quality_notes", []))
    return cfg


def fx_rate(cfg: Mapping[str, Any], source: str, target: str) -> float:
    if source == target:
        return 1.0
    direct = cfg["fx_rates"].get(f"{source}_{target}")
    if direct is not None:
        return float(direct)
    inverse = cfg["fx_rates"].get(f"{target}_{source}")
    if inverse:
        return 1.0 / float(inverse)
    if "USD" in {source, target}:
        other = target if source == "USD" else source
        usd_cny = cfg["fx_rates"].get("USD_CNY")
        if usd_cny:
            return float(usd_cny) if source == "USD" else 1.0 / float(usd_cny)
    raise ConfigError(f"missing FX conversion {source}->{target}")


def dual_currency(value: float, cfg: Mapping[str, Any]) -> dict[str, float]:
    primary = cfg["currency"]
    return {primary: float(value), cfg["secondary_currency"]: float(value) * fx_rate(cfg, primary, cfg["secondary_currency"])}
