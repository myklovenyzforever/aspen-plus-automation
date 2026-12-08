from __future__ import annotations

import hashlib
import importlib.util
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts/aspen-plus-automation/scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "scripts"))
from repo_lint import load_contract  # noqa: E402

CONTRACT = load_contract(ROOT)


def real_fixture(key: str) -> Path | None:
    relative = CONTRACT.get("phase6_real_fixtures", {}).get(key)
    if not relative:
        return None
    task = ROOT / str(CONTRACT["task_root"])
    submission = task / str(CONTRACT["submission_task_glob"])
    if not submission.exists():
        matches = sorted(task.glob(str(CONTRACT["submission_task_glob"])))
        submission = matches[0] if matches else submission
    return submission / str(CONTRACT["submission_flowsheets_subdir"]) / str(relative)

import balance_engine as balance
import engineering_extractor as extractor
import lca_engine as lca
import tea_engine as tea
import tea_lca_schema as schema
import thermo_analysis as thermo


def stream_table(names, components=("CH4",), values=None):
    values = values or {}
    def fmt(value):
        return "MISSING" if value is None else f"{value:>11.4f} "
    lines = ["  STREAM SECTION", "  " + " ".join(names), "  " + "-" * (12 * len(names)),
             "  STREAM ID               " + "".join(f"{name:<12}" for name in names),
             "  FROM :                  " + "".join(f"{'----':<12}" for _ in names),
             "  TO   :                  " + "".join(f"{'----':<12}" for _ in names),
             "  SUBSTREAM: MIXED", "  PHASE:                  " + "".join(f"{'VAPOR':<12}" for _ in names),
             "  COMPONENTS: KMOL/HR"]
    for cid in components:
        lines.append(f"  {cid:<22}" + "".join(f"{values.get((name, cid), 0.0):>11.4f} " for name in names))
    for label, field in (("KMOL/HR", "mole_flow_kmol_h"), ("KG/HR", "mass_flow_kg_h")):
        lines.append(f"  {label:<22}" + "".join(f"{values.get((name, field), 0.0):>11.4f} " for name in names))
    lines += ["  TOTAL FLOW:", "  STATE VARIABLES:",
              "  TEMP   C               " + "".join(fmt(values.get((name, "T_C"), 25.0)) for name in names),
              "  PRES   BAR              " + "".join(f"{values.get((name, 'P_bar'), 1.0):>11.4f} " for name in names),
              "  VFRAC                  " + "".join(f"{1.0:>11.4f} " for _ in names),
              "  ENTHALPY:", "  J/KMOL                " + "".join(f"{values.get((name, 'H_J_kmol'), 0.0):>11.4f} " for name in names),
              "  WATT                   " + "".join(f"{values.get((name, 'H_flow_W'), 0.0):>11.4f} " for name in names),
              "  ENTROPY:", "  J/KMOL-K               " + "".join(f"{values.get((name, 'S_J_kmol_K'), 0.0):>11.4f} " for name in names)]
    return "\n".join(lines)


def block_section(models):
    lines = ["  U-O-S BLOCK SECTION"]
    for index, model in enumerate(models, 1):
        bid = f"B{index:02d}"
        lines += [f" BLOCK:  {bid}     MODEL: {model}", "  INLET STREAM:          FEED",
                  "  OUTLET STREAM:         PROD", "     TOTAL BALANCE",
                  "     MOLE(KMOL/HR )            1.0000         1.0000",
                  "     MASS(KG/HR   )            1.0000         1.0000",
                  "     ENTHALPY(WATT    )        0.0            0.0",
                  "     HEAT DUTY  WATT                                0.0"]
    return "\n".join(lines)


class FormulaTests(unittest.TestCase):
    def test_complex_formulas(self):
        expected = {"(NH4)2SO4": {"N": 2, "H": 8, "S": 1, "O": 4},
                    "Ca(OH)2": {"Ca": 1, "O": 2, "H": 2},
                    "CH3(CH2)4CH3": {"C": 6, "H": 14},
                    "CuSO4·5H2O": {"Cu": 1, "S": 1, "O": 9, "H": 10},
                    "CuSO4.5H2O": {"Cu": 1, "S": 1, "O": 9, "H": 10}}
        for formula, atoms in expected.items():
            with self.subTest(formula=formula):
                self.assertEqual(balance.parse_formula(formula), atoms)

    def test_ionic_and_isomer_suffixes(self):
        self.assertEqual(balance.parse_formula("SO4-2"), {"S": 1, "O": 4})
        self.assertEqual(balance.parse_formula("HCO3-"), {"H": 1, "C": 1, "O": 3})
        self.assertEqual(balance.parse_formula("NH4+"), {"N": 1, "H": 4})
        self.assertEqual(balance.parse_formula("C8H10-3"), {"C": 8, "H": 10})


class ExtractorTests(unittest.TestCase):
    def test_all_25_models_and_missing_fields(self):
        text = "\n".join([
            "  PHYSICAL PROPERTIES SECTION", "  COMPONENTS", "   ID TYPE ALIAS NAME",
            "   CH4 C CH4 METHANE", "  U-O-S BLOCK SECTION",
            block_section(extractor.BLOCK_TYPES).split("\n", 1)[1],
            stream_table(["FEED", "PROD", "MISS"], values={("FEED", "CH4"): 1.0, ("MISS", "T_C"): None}),
            "  UTILITY SECTION",
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "run.rep"
            path.write_text(text, encoding="utf-8")
            snapshot = extractor.extract_from_report(path)
        self.assertEqual(set(block["model"] for block in snapshot["blocks"].values()), set(extractor.BLOCK_TYPES))
        self.assertEqual(len(snapshot["blocks"]), 25)
        self.assertIsNone(snapshot["streams"]["MISS"]["T_K"])
        self.assertIn("streams.MISS.T_K", snapshot["quality"]["missing_fields"])

    def test_multisection_column_metrics_keep_maximum(self):
        text = "\n".join([
            "  U-O-S BLOCK SECTION", " BLOCK: C1 MODEL: RADFRAC",
            "     TRAY-SIZE RESULTS", "     COLUMN DIAMETER   METER   0.60",
            "     COLUMN DIAMETER   0.85   METER", "     FLOODING FACTOR   METER   72.0",
            "     FLOODING FACTOR   81.0   METER", "  STREAM SECTION", "  UTILITY SECTION"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "run.rep"
            path.write_text(text, encoding="utf-8")
            snapshot = extractor.extract_from_report(path)
        metrics = snapshot["blocks"]["C1"]["metrics"]
        self.assertEqual(metrics["COLUMN_DIAMETER"]["value"], 0.85)
        self.assertEqual(metrics["FLOODING_FACTOR"]["value"], 81.0)
        self.assertEqual(metrics["COLUMN_DIAMETER"]["section_values"], [0.6, 0.85])

    def test_number_formats(self):
        for raw, expected in (("1.23-05", 1.23e-5), ("1.23D+04", 12300.0),
                              ("3,850,000.", 3850000.0), ("MISSING", None)):
            self.assertEqual(extractor.number(raw), expected)

    def test_distl_reverse_port_order(self):
        text = "\n".join(["  U-O-S BLOCK SECTION", " BLOCK:  D1 MODEL: DISTL",
                          "  OUTLET BOTTOMS STREAM: BOT", "  OUTLET DISTILLATE STREAM: DIST",
                          stream_table(["DIST", "BOT"], values={("DIST", "T_C"): 80.0, ("BOT", "T_C"): 120.0}),
                          "  UTILITY SECTION"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "run.rep"
            path.write_text(text, encoding="utf-8")
            snapshot = extractor.extract_from_report(path)
        self.assertEqual(snapshot["blocks"]["D1"]["outlets"], ["DIST", "BOT"])

    def test_com_duck_type_and_report_fusion(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        report = Path(temporary.name).resolve() / "run.rep"
        try:
            report.write_text(stream_table(["FEED", "PROD"], values={
                ("FEED", "CH4"): 1.0, ("FEED", "mole_flow_kmol_h"): 1.0,
                ("PROD", "mole_flow_kmol_h"): 1.0, ("PROD", "H_flow_W"): 12.0}), encoding="utf-8")
            expected = extractor.extract_from_report(report)

            class FakeConnection:
                def list_children(self, path):
                    return {"\\Data\\Components": ["CH4"], "\\Data\\Streams": ["FEED", "PROD"],
                            "\\Data\\Blocks": ["H1"], "\\Data\\Utilities": [],
                            "\\Data\\Blocks\\H1\\Ports": ["IN", "OUT"],
                            "\\Data\\Blocks\\H1\\Ports\\IN": ["FEED"],
                            "\\Data\\Blocks\\H1\\Ports\\OUT": ["PROD"]}.get(path, [])

                def find_node(self, path):
                    return None

                def get(self, path):
                    if path.endswith("\\FORMULA"):
                        return "CH4", ""
                    if path.endswith("\\Input\\MODEL"):
                        return "HEATER", ""
                    if path.endswith("\\RES_TEMP"):
                        return (25.0, "C")
                    if path.endswith("\\RES_PRES"):
                        return (1.0, "BAR")
                    if path.endswith("\\RES_VFRAC"):
                        return (1.0, "")
                    if "RES_MOLEFLOW" in path:
                        return (1.0, "KMOL/HR")
                    if "ENTHALPY-FLO" in path and "PROD" in path:
                        return (12.0, "WATT")
                    if "MOLEFLOW" in path:
                        return (1.0 if "FEED" in path else 0.0, "KMOL/HR")
                    return (0.0, "")

            snapshot = extractor.extract_from_connection(FakeConnection(), report_path=report)
            self.assertEqual(snapshot["source_channels"], ["com", "report"])
            self.assertEqual(snapshot["streams"]["PROD"]["H_flow_W"], 12.0)
            self.assertEqual(snapshot["streams"]["FEED"]["T_K"], 298.15)
            self.assertIn("H1", snapshot["blocks"])
            self.assertEqual(snapshot["blocks"]["H1"]["inlets"], ["FEED"])
            self.assertEqual(snapshot["blocks"]["H1"]["outlets"], ["PROD"])
        finally:
            pass


class EngineTests(unittest.TestCase):
    def test_pseudo_boundary_is_explicit(self):
        snapshot = {"components": {"C8H10-3": {"formula": "C8H10", "is_pseudo": True}, "CH4": {"formula": "CH4"}},
                    "streams": {"F": {"mass_flow_kg_h": 100.0, "component_mole_flows_kmol_h": {"C8H10-3": 1.0}},
                                "P": {"mass_flow_kg_h": 100.0, "component_mole_flows_kmol_h": {"C8H10-3": 1.0}}},
                    "topology": {"boundary_feeds": ["F"], "boundary_outlets": ["P"]}, "blocks": {}}
        result = balance.audit_balances(snapshot)
        self.assertEqual(result["P1"]["mass_status"], "PASS")
        self.assertEqual(result["P1"]["element_status"], "PARTIAL_PSEUDO_SKIPPED")
        self.assertEqual(result["P1"]["skipped_components"], ["C8H10-3"])

    def test_lca_analytic_scopes_and_green_power(self):
        snapshot = {
            "components": {"CH4": {"formula": "CH4"}, "CO2": {"formula": "CO2"}},
            "streams": {"F": {"mole_flow_kmol_h": 1.0, "component_mole_flows_kmol_h": {"CH4": 1.0}},
                        "P": {"mole_flow_kmol_h": 1.0, "component_mole_flows_kmol_h": {"CO2": 1.0}},
                        "B": {"mole_flow_kmol_h": 1.0, "component_mole_flows_kmol_h": {"CO2": 1.0}}},
            "topology": {"boundary_feeds": ["F"], "boundary_outlets": ["P", "B"]},
            "blocks": {"PMP": {"model": "PUMP", "metrics": {"NET_WORK_REQUIRED": {"value": 100000.0, "unit": "WATT"}}}}}
        config = {"product_streams": ["P"], "waste_streams": [], "feed_ef_kg_co2e_per_kmol": {"CH4": 10.0},
                  "byproduct_credits_kg_co2e_per_kmol": {"CO2": 20.0}, "operating_h_per_year": 1000.0}
        grid = lca.analyze_lca(snapshot, config)
        self.assertAlmostEqual(grid["scope_1"]["total_kg_co2e_h"], 0.0)
        self.assertAlmostEqual(grid["scope_2"]["electricity_kg_co2e_h"], 55.43)
        self.assertAlmostEqual(grid["scope_3"]["avoided_credits_kg_co2e_h"], 40.0)
        self.assertAlmostEqual(grid["net_kg_co2e_h"], 25.43)
        green = lca.analyze_lca(snapshot, {**config, "electricity_ef_kg_co2e_per_kwh": 0.0295})
        self.assertAlmostEqual(green["net_kg_co2e_h"], -27.05)

    def test_pinch_analytic_problem_table(self):
        snapshot = {"streams": {
            "H1": {"T_C": 200.0, "H_flow_W": 0.0}, "H2": {"T_C": 100.0, "H_flow_W": -1000000.0},
            "C1": {"T_C": 0.0, "H_flow_W": 0.0}, "C2": {"T_C": 180.0, "H_flow_W": 1800000.0}},
            "blocks": {"E": {"model": "HEATX", "inlets": ["H1", "C1"], "outlets": ["H2", "C2"]}},
            "topology": {"heat_exchanger_sides": {"E": {"hot_in": "H1", "hot_out": "H2", "cold_in": "C1", "cold_out": "C2"}}}}
        result = thermo.analyze_pinch(snapshot, dtmin_above_c=0.0, dtmin_below_c=0.0)
        self.assertAlmostEqual(result["QH_min_kW"], 800.0, places=8)
        self.assertAlmostEqual(result["QC_min_kW"], 0.0, places=8)
        self.assertAlmostEqual(result["QH_min_kW"], 800.0, places=8)

    def test_exergy_table_pseudo_and_unknown(self):
        self.assertGreaterEqual(len(thermo.EX0_GAS_KJ_MOL), 85)
        base = {"components": {"CH4": {"formula": "CH4"}}, "streams": {"S": {
            "vfrac": 1.0, "mole_flow_kmol_h": 1.0, "H_flow_W": 1000.0, "S_flow_W_K": 0.0,
            "T_K": 298.15, "P_bar": 1.01325, "component_mole_flows_kmol_h": {"CH4": 1.0}}}, "blocks": {}}
        result = thermo.analyze_exergy(base)
        self.assertAlmostEqual(result["streams"]["S"]["chemical_W"], 831.65 * 1000.0 / 3.6)
        self.assertAlmostEqual(result["streams"]["S"]["physical_W"], 0.0)

    def test_exergy_mixing_is_linear_in_flow(self):
        def run(scale):
            return thermo.analyze_exergy({"components": {"CH4": {}, "N2": {}}, "streams": {"S": {
                "vfrac": 1.0, "mole_flow_kmol_h": 2.0 * scale, "T_K": 298.15, "P_bar": 1.01325,
                "component_mole_flows_kmol_h": {"CH4": scale, "N2": scale}}}, "blocks": {}})
        one, ten = run(1.0), run(10.0)
        self.assertAlmostEqual(ten["streams"]["S"]["chemical_W"], 10.0 * one["streams"]["S"]["chemical_W"])
        expected_mix_w = thermo.R_KJ_MOL_K * 298.15 * 2.0 * math.log(0.5) * (1000.0 / 3.6)
        expected_standard_w = (831.65 + 0.72) * (1000.0 / 3.6)
        self.assertAlmostEqual(one["streams"]["S"]["chemical_W"], expected_standard_w + expected_mix_w)

    def test_water_at_dead_state_has_zero_physical_exergy(self):
        snapshot = {"components": {"H2O": {"formula": "H2O", "mw": 18.0153}}, "streams": {"W": {
            "vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 298.15, "P_bar": 1.01325,
            "vol_flow_m3_h": 0.0180153, "H_flow_W": -237130000.0, "S_flow_W_K": -653.0,
            "component_mole_flows_kmol_h": {"H2O": 1.0}}}, "blocks": {}}
        result = thermo.analyze_exergy(snapshot)
        self.assertEqual(result["streams"]["W"]["physical_W"], 0.0)
        self.assertEqual(result["physical_datum_mode"], "sensible_pressure_ideal_approx")
        pseudo = {"components": {"C20-1": {"is_pseudo": True, "nbp_K": 600.0, "sg": 0.85, "mw": 280.0}},
                  "streams": {"S": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "H_flow_W": 0.0, "S_flow_W_K": 0.0,
                                    "component_mole_flows_kmol_h": {"C20-1": 1.0}}}, "blocks": {}}
        mapped = thermo.analyze_exergy(pseudo)
        self.assertEqual(mapped["status"], "COMPLETE")
        self.assertEqual(mapped["streams"]["S"]["component_basis"]["C20-1"]["basis"], "szargut_lhv_correlation")
        unknown = {"components": {"X": {"is_pseudo": True}}, "streams": {"S": {
            "vfrac": 0.0, "mole_flow_kmol_h": 1.0, "H_flow_W": 0.0, "S_flow_W_K": 0.0,
            "component_mole_flows_kmol_h": {"X": 1.0}}}, "blocks": {}}
        missing = thermo.analyze_exergy(unknown)
        self.assertEqual(missing["status"], "PARTIAL_UNMAPPED")
        self.assertIn("X", missing["unmapped_components"])


class Phase6ContractTests(unittest.TestCase):
    def test_report_temperature_units_are_dynamic(self):
        for unit, raw, expected_k, expected_c in (
            ("K", 358.15, 358.15, 85.0),
            ("CELSIUS", 85.0, 358.15, 85.0),
            ("F", 185.0, 358.15, 85.0),
            ("RANKINE", 644.67, 358.15, 85.0),
        ):
            with self.subTest(unit=unit):
                text = "\n".join(["  STREAM SECTION", "  STREAM ID               S1",
                                  f"  TEMP   {unit:<16} {raw:.4f}", "  UTILITY SECTION"])
                quality = {"missing_fields": [], "notes": []}
                stream = extractor._report_streams(text, {}, quality)["S1"]
                self.assertAlmostEqual(stream["T_K"], expected_k, places=4)
                self.assertAlmostEqual(stream["T_C"], expected_c, places=4)
                self.assertEqual(stream["provenance"]["T_K"]["raw_unit"], unit)
                self.assertEqual(stream["provenance"]["T_C"]["raw_unit"], unit)

    def test_report_pressure_and_energy_units_are_dynamic(self):
        text = "\n".join(["  STREAM SECTION", "  STREAM ID               S1",
                          "  PRES   KPA              1550.0000",
                          "  CUM/HR                 1.0000",
                          "  KW                     2.0000",
                          "  KJ/KMOL                1000.0000",
                          "  KJ/KG                  2000.0000",
                          "  KJ/KMOL-K              3.0000",
                          "  UTILITY SECTION"])
        quality = {"missing_fields": [], "notes": []}
        stream = extractor._report_streams(text, {}, quality)["S1"]
        self.assertAlmostEqual(stream["P_Pa"], 1.55e6)
        self.assertAlmostEqual(stream["P_bar"], 15.5)
        self.assertEqual(stream["provenance"]["P_Pa"]["raw_unit"], "KPA")
        self.assertAlmostEqual(stream["vol_flow_m3_h"], 1.0)
        self.assertAlmostEqual(stream["H_flow_W"], 2000.0)
        self.assertAlmostEqual(stream["H_J_kmol"], 1.0e6)
        self.assertAlmostEqual(stream["H_J_kg"], 2.0e6)
        self.assertAlmostEqual(stream["S_J_kmol_K"], 3000.0)

    def test_column_condenser_fallback_and_positive_scope2_heat(self):
        block = {"model": "RADFRAC", "metrics": {
            "CONDENSER_DUTY": {"value": -100.0, "unit": "KW"},
            "CONDENSER_DUTY_W_O_SUBCOOL": {"value": -80.0, "unit": "KW"},
            "REBOILER_DUTY": {"value": 200.0, "unit": "KW"},
        }}
        self.assertAlmostEqual(balance.external_work_or_heat(block), 100000.0)
        snapshot = {"components": {"H2O": {"formula": "H2O"}},
                    "streams": {"F": {"component_mole_flows_kmol_h": {"H2O": 1.0}},
                                "P": {"component_mole_flows_kmol_h": {"H2O": 1.0}}},
                    "topology": {"boundary_feeds": ["F"], "boundary_outlets": ["P"]},
                    "blocks": {"C1": block}}
        result = lca.analyze_lca(snapshot, {"product_streams": ["P"], "operating_h_per_year": 8000.0})
        self.assertAlmostEqual(result["scope_2"]["purchased_heat_gj_h"], 200000.0 * 3600.0 / 1e9)

    def test_column_utilities_use_outlet_tiers_and_cooling_water_dt(self):
        snapshot = {"streams": {"TOP": {"T_C": 44.5}, "BOT": {"T_C": 150.0}},
                    "blocks": {"C1": {"model": "RADFRAC", "outlets": ["TOP", "BOT"],
                                      "port_labels": {"TOP": "DISTILLATE", "BOT": "BOTTOMS"},
                                      "metrics": {"CONDENSER_DUTY_W_O_SUBCOOL": {"value": -1e6, "unit": "WATT"},
                                                  "REBOILER_DUTY": {"value": 2e6, "unit": "WATT"}}}}}
        cfg = schema.normalize_config({"cooling_water_dt_k": 10.0, "monte_carlo": {"trials": 5}})
        rows = tea._inferred_utilities(snapshot, cfg)
        cooling = next(row for row in rows if row["utility"] == "cooling_water")
        heating = next(row for row in rows if row["utility"] == "mp_steam")
        self.assertAlmostEqual(cooling["temperature_C"], 44.5)
        self.assertAlmostEqual(cooling["quantity_per_h"], 1e6 * 3600.0 / (4186.8 * 10.0 * 1000.0))
        self.assertAlmostEqual(heating["temperature_C"], 150.0)
        self.assertAlmostEqual(heating["quantity_per_h"], 2e6 * 3600.0 / 2.2e9)

    def test_lhv_watt_to_gj_per_hour_factor(self):
        snapshot = {"components": {"CH4": {"formula": "CH4"}, "CO2": {"formula": "CO2"}},
                    "streams": {"F": {"component_mole_flows_kmol_h": {"CH4": 1.0}},
                                "P": {"mole_flow_kmol_h": 1.0, "mass_flow_kg_h": 44.0,
                                      "component_mole_flows_kmol_h": {"CO2": 1.0}, "LHV_W": 1e6}},
                    "topology": {"boundary_feeds": ["F"], "boundary_outlets": ["P"]}, "blocks": {}}
        result = lca.analyze_lca(snapshot, {"product_streams": ["P"], "feed_ef_kg_co2e_per_kmol": {"CH4": 10.0}})
        self.assertAlmostEqual(result["carbon_intensity"]["kg_co2e_per_gj_product_lhv"], 10.0 / 3.6)

    def test_pinch_includes_real_column_outlet_temperatures(self):
        snapshot = {"streams": {"TOP": {"T_C": 44.5}, "BOT": {"T_C": 150.0}},
                    "blocks": {"C1": {"model": "RADFRAC", "outlets": ["TOP", "BOT"],
                                      "metrics": {"CONDENSER_DUTY": {"value": -1e6, "unit": "WATT"},
                                                  "REBOILER_DUTY": {"value": 2e6, "unit": "WATT"}}}}}
        result = thermo.analyze_pinch(snapshot, include_column_duties=True)
        self.assertAlmostEqual(result["as_modelled_heating_kW"], 2000.0)
        self.assertAlmostEqual(result["as_modelled_cooling_kW"], 1000.0)
        reboiler = next(row for row in result["streams"] if row["id"].endswith("REBOILER_DUTY"))
        condenser = next(row for row in result["streams"] if row["id"].endswith("CONDENSER_DUTY"))
        self.assertAlmostEqual(reboiler["T_in_C"], 150.0)
        self.assertAlmostEqual(condenser["T_out_C"], 44.5)

    def test_all_blocks_satisfy_exergy_identity_without_valve_override(self):
        snapshot = {"components": {"H2O": {"formula": "H2O"}},
                    "streams": {
                        "IN": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 400.0, "P_bar": 10.0,
                               "vol_flow_m3_h": 0.018, "H_flow_W": 0.0, "S_flow_W_K": 100.0,
                               "component_mole_flows_kmol_h": {"H2O": 1.0}},
                        "OUT": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 390.0, "P_bar": 2.0,
                                "vol_flow_m3_h": 0.018, "H_flow_W": 0.0, "S_flow_W_K": 102.0,
                                "component_mole_flows_kmol_h": {"H2O": 1.0}}},
                    "blocks": {"V": {"model": "VALVE", "inlets": ["IN"], "outlets": ["OUT"], "metrics": {}}}}
        result = thermo.analyze_exergy(snapshot)
        self.assertEqual(result["physical_datum_mode"], "sensible_pressure_ideal_approx")
        for row in result["block_exergy_destruction"]:
            self.assertAlmostEqual(row["exergy_destruction_W"],
                                   row["exergy_in_W"] - row["exergy_out_W"] + row["external_exergy_W"])

    def test_aspen_element_gibbs_exact_mode_and_valve_positive_loss(self):
        snapshot = {"components": {"H2O": {"formula": "H2O"}},
                    "streams": {
                        "IN": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 400.0, "P_bar": 10.0,
                               "vol_flow_m3_h": 0.018, "H_flow_W": 0.0, "S_flow_W_K": 100.0,
                               "provenance": {"H_flow_W": {"source": "report"},
                                              "S_flow_W_K": {"source": "report"}},
                               "component_mole_flows_kmol_h": {"H2O": 1.0}},
                        "OUT": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 390.0, "P_bar": 2.0,
                                "vol_flow_m3_h": 0.018, "H_flow_W": 0.0, "S_flow_W_K": 102.0,
                                "provenance": {"H_flow_W": {"source": "report"},
                                               "S_flow_W_K": {"source": "report"}},
                                "component_mole_flows_kmol_h": {"H2O": 1.0}}},
                    "blocks": {"V": {"model": "VALVE", "inlets": ["IN"], "outlets": ["OUT"], "metrics": {}}}}
        result = thermo.analyze_exergy(snapshot)
        self.assertEqual(result["physical_datum_mode"], "aspen_element_gibbs_exact")
        valve = next(row for row in result["block_exergy_destruction"] if row["block"] == "V")
        self.assertAlmostEqual(valve["exergy_destruction_W"], 298.15 * 2.0)
        self.assertGreater(valve["exergy_destruction_W"], 0.0)
        for stream in result["streams"].values():
            self.assertAlmostEqual(stream["total_W"], stream["physical_W"] + stream["chemical_W"])
        snapshot["streams"]["OUT"].pop("provenance")
        fallback = thermo.analyze_exergy(snapshot)
        self.assertEqual(fallback["physical_datum_mode"], "sensible_pressure_ideal_approx")

    def test_zero_flow_missing_enthalpy_has_zero_exact_exergy(self):
        snapshot = {"components": {"H2O": {"formula": "H2O"}},
                    "streams": {"Z": {"vfrac": 0.0, "mole_flow_kmol_h": 0.0,
                                      "H_flow_W": None, "S_flow_W_K": None,
                                      "provenance": {"mole_flow_kmol_h": {"source": "report"}},
                                      "component_mole_flows_kmol_h": {"H2O": 0.0}}},
                    "blocks": {}}
        result = thermo.analyze_exergy(snapshot)
        self.assertEqual(result["physical_datum_mode"], "aspen_element_gibbs_exact")
        self.assertEqual(result["streams"]["Z"]["total_W"], 0.0)
        self.assertIsNone(snapshot["streams"]["Z"]["H_flow_W"])

    def test_exact_mode_requires_field_specific_provenance(self):
        def snapshot(provenance, mole_flow=1.0, component_flow=1.0):
            return {"components": {"H2O": {"formula": "H2O"}},
                    "streams": {"S": {"vfrac": 0.0, "mole_flow_kmol_h": mole_flow,
                                      "H_flow_W": 0.0, "S_flow_W_K": 0.0,
                                      "provenance": provenance,
                                      "component_mole_flows_kmol_h": {"H2O": component_flow}}},
                    "blocks": {}}
        for provenance in ({"T_K": {"source": "report"}},
                           {"H_flow_W": {"source": "report"}},
                           {"S_flow_W_K": {"source": "report"}}):
            with self.subTest(provenance=provenance):
                self.assertEqual(thermo.analyze_exergy(snapshot(provenance))["physical_datum_mode"],
                                 "sensible_pressure_ideal_approx")
        self.assertEqual(thermo.analyze_exergy(snapshot({"H_flow_W": {}, "S_flow_W_K": {}}))["physical_datum_mode"],
                         "aspen_element_gibbs_exact")
        self.assertEqual(thermo.analyze_exergy(snapshot({"T_K": {}}, mole_flow=0.0, component_flow=0.0))["physical_datum_mode"],
                         "sensible_pressure_ideal_approx")
        self.assertEqual(thermo.analyze_exergy(snapshot({"mole_flow_kmol_h": {}}, mole_flow=0.0, component_flow=0.0))["physical_datum_mode"],
                         "aspen_element_gibbs_exact")
        self.assertEqual(thermo.analyze_exergy(snapshot({"H_flow_W": {}, "S_flow_W_K": {}}, component_flow=0.0))["physical_datum_mode"],
                         "sensible_pressure_ideal_approx")

    def test_standard_nbp_orders_two_phase_dme_before_meoh_and_water(self):
        components = {
            "H2O": {"formula": "H2O"},
            "MEOH": {"formula": "CH4O"},
            "DME": {"formula": "C2H6O"},
        }
        expected = None
        for ordered_components, flows in (
            (components, {"H2O": 1.0, "MEOH": 1.0, "DME": 1.0}),
            (dict(reversed(list(components.items()))), {"DME": 1.0, "MEOH": 1.0, "H2O": 1.0}),
        ):
            snapshot = {
                "components": ordered_components,
                "streams": {"S": {
                    "vfrac": 1.0 / 3.0, "mole_flow_kmol_h": 3.0, "T_K": 320.0, "P_bar": 5.0,
                    "component_mole_flows_kmol_h": flows,
                }},
                "blocks": {},
            }
            row = thermo.analyze_exergy(snapshot)["streams"]["S"]
            allocation = {cid: row["component_basis"][cid]["vapor_kmol_h"] for cid in flows}
            if expected is None:
                expected = allocation
            self.assertEqual(allocation, expected)
        self.assertAlmostEqual(expected["DME"], 1.0)
        self.assertAlmostEqual(expected["MEOH"], 0.0)
        self.assertAlmostEqual(expected["H2O"], 0.0)
        self.assertEqual(extractor.STANDARD_NBP_K["DME"], 248.35)
        self.assertEqual(extractor.STANDARD_NBP_K["MEOH"], 337.85)
        self.assertEqual(extractor.STANDARD_NBP_K["H2O"], 373.15)

    def test_standard_nbp_tie_break_is_component_id(self):
        components = {"N2": {"formula": "N2", "nbp_K": 300.0},
                      "CH4": {"formula": "CH4", "nbp_K": 300.0}}
        for ordered_components, flows in ((components, {"N2": 1.0, "CH4": 1.0}),
                                          (dict(reversed(list(components.items()))), {"CH4": 1.0, "N2": 1.0})):
            snapshot = {
                "components": ordered_components,
                "streams": {"S": {
                    "vfrac": 0.5, "mole_flow_kmol_h": 2.0, "T_K": 298.15, "P_bar": 1.01325,
                    "component_mole_flows_kmol_h": flows,
                }},
                "blocks": {},
            }
            row = thermo.analyze_exergy(snapshot)["streams"]["S"]
            self.assertAlmostEqual(row["component_basis"]["CH4"]["vapor_kmol_h"], 1.0)
            self.assertAlmostEqual(row["component_basis"]["N2"]["vapor_kmol_h"], 0.0)

    def test_volume_flow_provenance_units_report_and_com(self):
        cases = (("CUM/SEC", 0.001, 3.6), ("CUM/HR", 2.0, 2.0), ("L/MIN", 100.0, 6.0))
        for unit, raw, expected in cases:
            with self.subTest(unit=unit, channel="report"):
                text = "\n".join(["  STREAM SECTION", "  STREAM ID               S1",
                                  f"  {unit:<22}{raw:.4f}", "  UTILITY SECTION"])
                quality = {"missing_fields": [], "notes": []}
                stream = extractor._report_streams(text, {}, quality)["S1"]
                self.assertAlmostEqual(stream["vol_flow_m3_h"], expected)
                self.assertEqual(stream["provenance"]["vol_flow_m3_h"]["si_unit"], "m3/h")
            with self.subTest(unit=unit, channel="com"):
                class FakeConnection:
                    def list_children(self, path):
                        return ["S1"] if path == r"\Data\Streams" else []
                    def get(self, path):
                        if path == r"\Data\Streams\S1\Output\RES_VOLFLOW":
                            return raw, unit
                        return None, ""
                quality = {"missing_fields": [], "notes": []}
                streams, _, _ = extractor._extract_com(FakeConnection(), {}, {}, quality)
                stream = streams["S1"]
                self.assertAlmostEqual(stream["vol_flow_m3_h"], expected)
                self.assertEqual(stream["provenance"]["vol_flow_m3_h"]["si_unit"], "m3/h")

    def test_exergy_fuel_includes_utilities_without_clamping(self):
        snapshot = {"components": {"MEOH": {"formula": "CH4O"}, "DME": {"formula": "C2H6O"}, "H2O": {"formula": "H2O"}},
                    "streams": {
                        "F": {"vfrac": 0.0, "mole_flow_kmol_h": 2.0, "T_K": 298.15, "P_bar": 1.01325,
                              "vol_flow_m3_h": 0.0, "component_mole_flows_kmol_h": {"MEOH": 2.0}},
                        "P": {"vfrac": 0.0, "mole_flow_kmol_h": 2.0, "T_K": 400.0, "P_bar": 1.01325,
                              "vol_flow_m3_h": 0.0, "component_mole_flows_kmol_h": {"DME": 1.0, "H2O": 1.0}}},
                    "blocks": {"H1": {"model": "HEATER", "inlets": ["F"], "outlets": ["P"],
                                      "metrics": {"HEAT_DUTY": {"value": 100000.0, "unit": "WATT"}}}}}
        result = thermo.analyze_exergy(snapshot, stream_roles={"F": "feed", "P": "product"})
        self.assertEqual(thermo.EX0_GAS_KJ_MOL["DME"], 1418.2)
        self.assertGreater(result["material_feed_exergy_W"], 0.0)
        self.assertGreater(result["external_utility_exergy_W"], 0.0)
        self.assertAlmostEqual(result["fuel_exergy_W"],
                               result["material_feed_exergy_W"] + result["external_utility_exergy_W"])
        self.assertGreaterEqual(result["exergy_efficiency"], 0.0)
        self.assertLessEqual(result["exergy_efficiency"], 1.0)
        self.assertAlmostEqual(result["exergy_efficiency"], result["product_exergy_W"] / result["fuel_exergy_W"])


@unittest.skipUnless(real_fixture("extractor") is not None and (real_fixture("extractor") / "verification/run.rep").is_file(),
                     "real route evidence is not available")
class RealRouteTests(unittest.TestCase):
    def test_readonly_full_chain(self):
        base = real_fixture("extractor")
        report, inp = base / "verification/run.rep", base / "case.inp"
        before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (report, inp)]
        snapshot = extractor.extract_snapshot(report_path=report, inp_path=inp)
        self.assertEqual(snapshot["schema_version"], extractor.SCHEMA)
        self.assertEqual(len(snapshot["streams"]), 17)
        self.assertEqual(len(snapshot["blocks"]), 10)
        self.assertIsNone(snapshot["streams"]["FGLIQ"]["H_flow_W"])
        audit = balance.audit_balances(snapshot)
        self.assertLess(audit["P1"]["mass_rel_error"], 1e-4)
        self.assertEqual(audit["P1"]["element_status"], "PASS")
        for bid, row in audit["P2"].items():
            with self.subTest(block=bid):
                self.assertEqual(row["mass_status"], "PASS")
                self.assertEqual(row["enthalpy_status"], "PASS")
        pinch = thermo.analyze_pinch(snapshot)
        self.assertGreaterEqual(pinch["QH_min_kW"], 0.0)
        self.assertGreaterEqual(pinch["QC_min_kW"], 0.0)
        self.assertGreater(len(pinch["gcc"]), 2)
        carbon = lca.analyze_lca(snapshot)
        self.assertGreater(carbon["scope_1"]["process_carbon_balance_kg_co2e_h"], 2000.0)
        self.assertGreater(carbon["scope_2"]["electricity_kw"], 100.0)
        self.assertGreater(carbon["net_kg_co2e_h"], 0.0)
        exergy = thermo.analyze_exergy(snapshot, stream_roles={"FEED": "feed", "AIR": "feed", "BFW": "feed", "STEAM": "product"})
        self.assertEqual(exergy["status"], "COMPLETE")
        self.assertNotEqual(exergy["fuel_exergy_W"], 0.0)
        self.assertEqual(exergy["physical_datum_mode"], "aspen_element_gibbs_exact")
        self.assertIsNotNone(exergy["exergy_efficiency"])
        self.assertGreater(exergy["exergy_efficiency"], 0.0)
        self.assertTrue(any("sensible/pressure" in note.lower() for note in exergy["notes"]))
        self.assertEqual(before, [hashlib.sha256(path.read_bytes()).hexdigest() for path in (report, inp)])

    def test_cli_writes_only_requested_output(self):
        base = real_fixture("extractor")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory).resolve() / "engineering_snapshot.json"
            result = extractor.main(["--report", str(base / "verification/run.rep"),
                                     "--inp", str(base / "case.inp"), "--output", str(output)])
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["schema_version"], extractor.SCHEMA)
