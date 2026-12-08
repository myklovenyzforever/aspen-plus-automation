"""One-shot offline TEA/LCA delivery: snapshot -> audits -> analyses -> XLSX/MD/JSON."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from balance_engine import audit_balances  # noqa: E402
from engineering_extractor import extract_snapshot  # noqa: E402
from lca_engine import analyze_lca  # noqa: E402
from tea_engine import analyze_tea  # noqa: E402
from tea_lca_schema import normalize_config  # noqa: E402
from thermo_analysis import analyze_exergy, analyze_pinch  # noqa: E402
from xlsx_writer import write_tea_workbook  # noqa: E402


def _load_json(path: str | Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"JSON input does not exist: {source}")
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"JSON root must be an object: {source}")
    return payload


def _roles(snapshot: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, str]:
    roles = {sid: str(row.get("role")) for sid, row in config.get("streams", {}).items() if isinstance(row, Mapping)}
    topology = snapshot.get("topology", {})
    for sid in topology.get("boundary_feeds", []):
        roles.setdefault(sid, "feed")
    outlets = [sid for sid in topology.get("boundary_outlets", []) if sid not in roles]
    candidates = [sid for sid in outlets if not any(token in sid.upper() for token in ("STACK", "VENT", "WASTE", "PURGE", "BLOWDOWN", "FLUE"))]
    main = max(candidates, key=lambda sid: snapshot.get("streams", {}).get(sid, {}).get("mass_flow_kg_h") or 0.0) if candidates else None
    for sid in outlets:
        roles.setdefault(sid, "waste" if any(token in sid.upper() for token in ("STACK", "VENT", "WASTE", "PURGE", "BLOWDOWN", "FLUE")) else "main_product" if sid == main else "byproduct")
    return {sid: "product" if role == "main_product" else role for sid, role in roles.items()}


def _markdown(ledger: Mapping[str, Any]) -> str:
    tea, finance, lca, pinch = ledger["tea"], ledger["tea"]["finance"], ledger["lca"], ledger["pinch"]
    exergy = ledger["exergy"]
    currency = tea["currency"]
    lines = ["# Aspen Plus TEA / LCA 工程交付报告", "",
             f"- 状态：`{tea['status']}`；经济口径：`{tea['preset']}`；主币种：`{currency}`，对照币种：`{tea['secondary_currency']}`",
             f"- 贴现率唯一事实源：**{tea['config']['discount_rate']:.2%}**",
             f"- 物料/能量审计：`{ledger['balances']['status']}`；LCA：`{lca['framework']}`；㶲状态：`{ledger['exergy']['status']}`", "",
             "## 核心技术经济指标", "", "| 指标 | 主币种数值 | 对照币种数值 |", "|---|---:|---:|"]
    for label, values in (("总 CAPEX", tea["capex"]["total"]), ("年付现 OPEX", tea["opex"]["annual_cash"]),
                          ("NPV", finance["npv_dual"]), ("LCOP", finance["lcop_dual"] or {"-": None, "-": None})):
        lines.append(f"| {label} | {values.get(currency)} | {values.get(tea['secondary_currency'])} |")
    lines += ["", f"- IRR：`{finance['irr']}`；静态回收期：`{finance['static_payback_years']}` 年；动态回收期：`{finance['dynamic_payback_years']}` 年",
              f"- 流动资金：`{finance['working_capital']}`；运营末年回收残值 `{finance['salvage']}` 与全部流动资金。", "",
              "## 关键工程与经济假设披露", "",
              f"- 经济预设：`{tea['preset']}`；主/副币种：`{tea['currency']}` / `{tea['secondary_currency']}`；汇率：`{json.dumps(tea['config']['fx_rates'], ensure_ascii=False)}`。",
              f"- CEPCI：基准 `{tea['config']['cepci_base']}` → 目标 `{tea['config']['cepci_target']}`；Turton 2001 基准价按 CEPCI 与 USD→主币种汇率修正。",
              f"- 场地系数 FE：`{tea['config']['site_factor_fe']}`；分类安装系数 FK：`{json.dumps(tea['config']['installation_factors'], ensure_ascii=False, sort_keys=True)}`。",
              f"- 贴现率：`{tea['config']['discount_rate']:.2%}`；所得税率：`{tea['config']['tax_rate']:.2%}`；运营年限：`{tea['config']['project_life_years']}` 年；建设年限：`{tea['config']['build_years']}` 年。",
              f"- 流动资金规则：`{json.dumps(tea['config']['working_capital_rule'], ensure_ascii=False)}`；残值率：`{tea['config']['salvage_fraction']:.2%}`。",
              f"- 夹点 ΔTmin：高温侧 `{pinch['dtmin_K']['above']} K`、低温侧 `{pinch['dtmin_K']['below']} K`、阈值 `{pinch['dtmin_K']['threshold_C']} °C`。",
              f"- 物理㶲基准模式：`{ledger['exergy']['physical_datum_mode']}`；未定价流股：`{','.join(tea['unpriced_streams']) or '无'}`。", "",
              "## 公用工程与碳足迹", "",
              f"- 年净排放：**{lca['net_t_co2e_year']:.6f} tCO2e/年**；Scope 1/2/3 分别为 {lca['scope_1']['total_t_co2e_year']:.6f} / {lca['scope_2']['total_t_co2e_year']:.6f} / {lca['scope_3']['total_t_co2e_year']:.6f} t/年。",
              f"- 烟囱直排 CO2 单独披露：{lca['scope_1']['direct_stack_co2_kg_co2e_h']:.6f} kg/h，不重复计入碳平衡。",
              f"- 夹点最小加热/冷却公用工程：{pinch['QH_min_kW']:.6f} / {pinch['QC_min_kW']:.6f} kW；加热节能潜力 {pinch['heating_saving_percent']:.4f}%。"]
    efficiency = exergy.get("exergy_efficiency")
    destruction_kw = (exergy.get("total_block_exergy_destruction_W") or 0.0) / 1000.0
    if efficiency is not None:
        fuel_kw = (exergy.get("fuel_exergy_W") or 0.0) / 1000.0
        product_kw = (exergy.get("product_exergy_W") or 0.0) / 1000.0
        lines.append(f"- 㶲效率：**{efficiency:.4%}**（`{efficiency:.10f}`）；总㶲损：**{destruction_kw:.6f} kW**；燃料㶲 / 产品㶲：{fuel_kw:.6f} / {product_kw:.6f} kW。")
    else:
        lines.append(f"- 㶲效率：`N/A`（`{exergy.get('efficiency_status', 'UNKNOWN')}`）；总㶲损：**{destruction_kw:.6f} kW**。")
    lines += ["", "## 设备定径依据", "", "| 设备 | 模块 | 依据 | 定径 | 裸购费 | 安装费 |", "|---|---|---|---:|---:|---:|"]
    for row in tea["equipment"]:
        lines.append(f"| {row['block']} | {row['model']} | {row['sizing_basis']} | {row['size']:.6g} {row['size_unit']} | {row['bare_purchase_cost']:.2f} | {row['installed_cost']:.2f} |")
    lines += ["", "## 敏感性排序", ""]
    for row in tea["sensitivity"]:
        lines.append(f"- {row['factor']}：NPV 摆幅 {row['npv_swing']:.2f} {currency}")
    lines += ["", "## 数据质量与限制", ""]
    lines.extend(f"- {note}" for note in tea["quality_notes"])
    lines += ["- 经济结果为筛选级关联式估算，不替代详细设备选型、ASME 强度计算或项目投资决策。",
              "- XLSX 保留原生跨表公式与 Python 缓存值；打开时按 `fullCalcOnLoad=1` 全量重算。", ""]
    return "\n".join(lines)


def deliver_tea_lca(*, workspace: str | Path | None = None, report: str | Path | None = None,
                    inp: str | Path | None = None, spec: str | Path | None = None,
                    snapshot: str | Path | Mapping[str, Any] | None = None,
                    dead_state_report: str | Path | None = None,
                    config: str | Path | Mapping[str, Any] | None = None,
                    preset: str | None = None, output_dir: str | Path | None = None,
                    xlsx: str | Path | None = None, md: str | Path | None = None,
                    json_output: str | Path | None = None) -> dict[str, Any]:
    """Execute the complete offline delivery chain without COM or third-party packages."""
    raw_config = dict(config) if isinstance(config, Mapping) else (_load_json(config) or {})
    cfg = normalize_config(raw_config, preset=preset)
    if isinstance(snapshot, Mapping):
        snap = dict(snapshot)
    elif snapshot is not None:
        snap = _load_json(snapshot) or {}
    else:
        snap = extract_snapshot(workspace=workspace, report_path=report, inp_path=inp, spec_path=spec)
    dead = extract_snapshot(report_path=dead_state_report) if dead_state_report else None
    balances = audit_balances(snap)
    lca_cfg = dict(cfg.get("lca", {}))
    lca_cfg["operating_h_per_year"] = cfg["operating_hours_per_year"]
    lca_cfg["carbon_price_per_t_co2e"] = cfg["carbon_price_per_t_co2e"]
    roles = _roles(snap, cfg)
    lca_cfg.setdefault("product_streams", [sid for sid, role in roles.items() if role == "product"])
    lca = analyze_lca(snap, lca_cfg)
    pinch = analyze_pinch(
        snap,
        include_column_duties=bool((cfg.get("pinch") or {}).get("include_column_duties", True)),
    )
    exergy = analyze_exergy(snap, dead_state_snapshot=dead, stream_roles=roles)
    tea = analyze_tea(snap, cfg, lca=lca)
    ledger = {"schema_version": "aspen-tea-lca-delivery-v1", "snapshot": snap, "balances": balances,
              "lca": lca, "pinch": pinch, "exergy": exergy, "tea": tea}
    snapshot_path = Path(snapshot) if isinstance(snapshot, (str, Path)) else None
    if output_dir:
        root = Path(output_dir)
    elif workspace:
        root = Path(workspace) / "tea_lca"
    elif report:
        root = Path(report).resolve().parent / "tea_lca"
    elif snapshot_path is not None:
        root = snapshot_path.resolve().parent / "tea_lca"
    elif xlsx and md and json_output:
        root = Path(xlsx).resolve().parent
    else:
        raise ValueError("output_dir (or explicit xlsx/md/json paths) is required when passing an in-memory snapshot dict")
    root.mkdir(parents=True, exist_ok=True)
    xlsx_path = Path(xlsx) if xlsx else root / "tea_lca_report.xlsx"
    md_path = Path(md) if md else root / "tea_lca_report.md"
    json_path = Path(json_output) if json_output else root / "tea_lca_ledger.json"
    write_tea_workbook(xlsx_path, snap, balances, lca, pinch, exergy, tea)
    md_path.write_text(_markdown(ledger), encoding="utf-8")
    json_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return {"status": "PASS", "output_dir": str(root), "xlsx": str(xlsx_path), "md": str(md_path),
            "json": str(json_path), "preset": tea["preset"], "currency": tea["currency"],
            "npv": tea["finance"]["npv"], "lcop": tea["finance"]["lcop"],
            "net_t_co2e_year": lca["net_t_co2e_year"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--workspace", type=Path)
    source.add_argument("--report", type=Path)
    source.add_argument("--snapshot", type=Path)
    parser.add_argument("--inp", type=Path)
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--dead-state-report", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--preset")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--xlsx", nargs="?", const="tea_lca_report.xlsx")
    parser.add_argument("--md", nargs="?", const="tea_lca_report.md")
    parser.add_argument("--json", nargs="?", const="tea_lca_ledger.json")
    args = parser.parse_args(argv)
    result = deliver_tea_lca(workspace=args.workspace, report=args.report, inp=args.inp, spec=args.spec,
                             snapshot=args.snapshot, dead_state_report=args.dead_state_report, config=args.config,
                             preset=args.preset, output_dir=args.output_dir, xlsx=args.xlsx, md=args.md,
                             json_output=args.json)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
