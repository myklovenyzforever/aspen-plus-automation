from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from xml.etree import ElementTree as ET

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

import balance_engine as balance  # noqa: E402
import build_from_input as builder_cli  # noqa: E402
import deliver_tea_lca as delivery  # noqa: E402
import engineering_extractor as extractor  # noqa: E402
import lca_engine as lca  # noqa: E402
import thermo_analysis as thermo  # noqa: E402
import tea_engine as tea  # noqa: E402
import tea_lca_schema as schema  # noqa: E402
import xlsx_writer as xlsx  # noqa: E402

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
FORMULA_TOKEN = re.compile(
    r'''\s*(?:(?P<string>"(?:[^"]|"")*")|(?P<sheetref>'(?:[^']|'')+'!\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)|(?P<ref>\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)|(?P<number>(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)|(?P<name>[A-Za-z_][A-Za-z0-9_.]*)|(?P<op><=|>=|<>|[+\-*/^(),=<>]))'''
)
CELL_REF = re.compile(r"^\$?([A-Z]{1,3})\$?(\d+)$")


def _column_number(label: str) -> int:
    result = 0
    for char in label:
        result = result * 26 + ord(char) - 64
    return result


def _flatten_numbers(values):
    for value in values:
        if isinstance(value, list):
            yield from _flatten_numbers(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield float(value)


class WorkbookFormulaEvaluator:
    def __init__(self, cells):
        self.cells = cells
        self.cache = {}
        self.active = set()

    def cell_value(self, sheet: str, coordinate: str):
        coordinate = coordinate.replace("$", "").upper()
        key = (sheet, coordinate)
        if key in self.cache:
            return self.cache[key]
        if key in self.active:
            raise AssertionError(f"circular formula reference: {sheet}!{coordinate}")
        record = self.cells.get(key)
        if record is None:
            return 0.0
        formula, cached = record
        if formula is None:
            return cached
        self.active.add(key)
        try:
            value = FormulaParser(formula, self, sheet).parse()
        finally:
            self.active.remove(key)
        self.cache[key] = value
        return value

    def reference(self, token: str, current_sheet: str):
        if "!" in token:
            sheet, coordinate = token.split("!", 1)
            sheet = sheet.strip("'").replace("''", "'")
        else:
            sheet, coordinate = current_sheet, token
        coordinate = coordinate.replace("$", "").upper()
        if ":" not in coordinate:
            return self.cell_value(sheet, coordinate)
        start, end = coordinate.split(":", 1)
        start_match, end_match = CELL_REF.match(start), CELL_REF.match(end)
        if not start_match or not end_match:
            raise AssertionError(f"invalid range: {token}")
        c1, r1 = _column_number(start_match.group(1)), int(start_match.group(2))
        c2, r2 = _column_number(end_match.group(1)), int(end_match.group(2))
        values = []
        for row in range(min(r1, r2), max(r1, r2) + 1):
            for column in range(min(c1, c2), max(c1, c2) + 1):
                label = ""
                number = column
                while number:
                    number, remainder = divmod(number - 1, 26)
                    label = chr(65 + remainder) + label
                values.append(self.cell_value(sheet, f"{label}{row}"))
        return values


class FormulaParser:
    def __init__(self, formula: str, evaluator: WorkbookFormulaEvaluator, sheet: str):
        self.tokens = []
        position = 0
        while position < len(formula):
            match = FORMULA_TOKEN.match(formula, position)
            if not match:
                raise AssertionError(f"cannot tokenize formula: {formula[position:]}")
            self.tokens.append((match.lastgroup, match.group(match.lastgroup)))
            position = match.end()
        self.index = 0
        self.evaluator = evaluator
        self.sheet = sheet

    def peek(self):
        return self.tokens[self.index][1] if self.index < len(self.tokens) else None

    def take(self, expected=None):
        if self.index >= len(self.tokens):
            raise AssertionError("unexpected end of formula")
        kind, value = self.tokens[self.index]
        if expected is not None and value != expected:
            raise AssertionError(f"expected {expected}, got {value}")
        self.index += 1
        return kind, value

    def _skip_to_top_level(self, stops):
        depth = 0
        while self.index < len(self.tokens):
            value = self.peek()
            if depth == 0 and value in stops:
                return
            if value == "(":
                depth += 1
            elif value == ")":
                if depth == 0:
                    return
                depth -= 1
            self.index += 1
        raise AssertionError("unterminated IF branch")

    def parse(self):
        value = self.comparison()
        if self.index != len(self.tokens):
            raise AssertionError(f"unexpected token: {self.peek()}")
        return value

    def comparison(self):
        left = self.additive()
        if self.peek() in {"=", "<>", "<", ">", "<=", ">="}:
            operator = self.take()[1]
            right = self.additive()
            return {"=": lambda: left == right, "<>": lambda: left != right, "<": lambda: left < right,
                    ">": lambda: left > right, "<=": lambda: left <= right, ">=": lambda: left >= right}[operator]()
        return left

    def additive(self):
        value = self.multiplicative()
        while self.peek() in {"+", "-"}:
            operator = self.take()[1]
            right = self.multiplicative()
            value = value + right if operator == "+" else value - right
        return value

    def multiplicative(self):
        value = self.power()
        while self.peek() in {"*", "/"}:
            operator = self.take()[1]
            right = self.power()
            value = value * right if operator == "*" else value / right
        return value

    def power(self):
        value = self.unary()
        if self.peek() == "^":
            self.take("^")
            value = value ** self.power()
        return value

    def unary(self):
        if self.peek() in {"+", "-"}:
            operator = self.take()[1]
            value = self.unary()
            return value if operator == "+" else -value
        return self.primary()

    def primary(self):
        kind, value = self.take()
        if kind == "number":
            return float(value)
        if kind == "string":
            return value[1:-1].replace('""', '"')
        if kind in {"ref", "sheetref"}:
            return self.evaluator.reference(value, self.sheet)
        if value == "(":
            result = self.comparison()
            self.take(")")
            return result
        if kind == "name":
            name = value.upper()
            self.take("(")
            if name == "IF":
                condition = self.comparison()
                self.take(",")
                if condition:
                    result = self.comparison()
                    self._skip_to_top_level({",", ")"})
                    if self.peek() == ",":
                        self.take(",")
                        self._skip_to_top_level({")"})
                    self.take(")")
                    return result
                self._skip_to_top_level({","})
                self.take(",")
                result = self.comparison()
                self.take(")")
                return result
            args = []
            if self.peek() != ")":
                args.append(self.comparison())
                while self.peek() == ",":
                    self.take(",")
                    args.append(self.comparison())
            self.take(")")
            if name == "SUM":
                return sum(_flatten_numbers(args))
            if name == "MAX":
                return max(_flatten_numbers(args))
            if name == "ABS":
                return [abs(item) for item in args[0]] if isinstance(args[0], list) else abs(args[0])
            if name == "SUMPRODUCT":
                arrays = [arg if isinstance(arg, list) else [arg] for arg in args]
                return sum(math.prod(items) for items in zip(*arrays))
            if name == "SUMIF":
                criteria_range, criteria, sum_range = args
                pairs = zip(criteria_range, sum_range) if isinstance(criteria_range, list) else [(criteria_range, sum_range)]
                return sum(value for key, value in pairs if key == criteria and isinstance(value, (int, float)))
            raise AssertionError(f"unsupported function: {name}")
        raise AssertionError(f"unexpected token: {value}")


def load_workbook_cells(path: Path):
    cells = {}
    with zipfile.ZipFile(path) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        names = [node.attrib["name"] for node in workbook.findall("m:sheets/m:sheet", NS)]
        for index, name in enumerate(names, 1):
            root = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
            for node in root.findall(".//m:c", NS):
                coordinate = node.attrib["r"]
                formula_node = node.find("m:f", NS)
                value_node = node.find("m:v", NS)
                if node.attrib.get("t") == "inlineStr":
                    text = "".join(item.text or "" for item in node.findall(".//m:t", NS))
                    cached = text
                elif value_node is not None:
                    cached = float(value_node.text)
                else:
                    cached = ""
                cells[(name, coordinate)] = (formula_node.text if formula_node is not None else None, cached)
    return cells


def assert_all_formulas_recalculate(test_case: unittest.TestCase, path: Path) -> int:
    cells = load_workbook_cells(path)
    evaluator = WorkbookFormulaEvaluator(cells)
    count = 0
    for (sheet, coordinate), (formula, cached) in cells.items():
        if formula is None:
            continue
        count += 1
        actual = evaluator.cell_value(sheet, coordinate)
        test_case.assertIsInstance(actual, (int, float), f"{sheet}!{coordinate}: {formula}")
        test_case.assertTrue(math.isclose(float(actual), float(cached), rel_tol=1e-6, abs_tol=1e-6),
                            f"{sheet}!{coordinate}: {formula}: recalculated={actual}, cached={cached}")
    return count


def sample_snapshot():
    return {
        "components": {"H2O": {"formula": "H2O", "mw": 18.0153}},
        "streams": {
            "FEED": {"mass_flow_kg_h": 1000.0, "mole_flow_kmol_h": 55.5, "T_K": 298.15, "P_bar": 1.01325,
                     "vfrac": 0.0, "vol_flow_m3_h": 1.0, "H_flow_W": 0.0, "S_flow_W_K": 0.0,
                     "component_mole_flows_kmol_h": {"H2O": 55.5}},
            "PRODUCT": {"mass_flow_kg_h": 1000.0, "mole_flow_kmol_h": 55.5, "T_K": 350.0, "P_bar": 2.0,
                        "vfrac": 0.0, "vol_flow_m3_h": 1.1, "H_flow_W": 3500000.0, "S_flow_W_K": 1000.0,
                        "component_mole_flows_kmol_h": {"H2O": 55.5}},
        },
        "blocks": {"C1": {"model": "RADFRAC", "inlets": ["FEED"], "outlets": ["PRODUCT"], "metrics": {}}},
        "topology": {"boundary_feeds": ["FEED"], "boundary_outlets": ["PRODUCT"]},
        "utilities": {},
    }


def priced_config(**overrides):
    config = {"streams": {"FEED": {"role": "feed", "price": 10.0, "price_basis": "t"},
                          "PRODUCT": {"role": "main_product", "price": 100.0, "price_basis": "t"}},
              "monte_carlo": {"trials": 40, "seed": 42}}
    config.update(overrides)
    return config


class SchemaTests(unittest.TestCase):
    def test_dual_currency_presets(self):
        usd = schema.normalize_config(preset="cepci-usd-turton")
        cny = schema.normalize_config(preset="cny-china-industrial")
        self.assertEqual((usd["currency"], usd["secondary_currency"]), ("USD", "CNY"))
        self.assertEqual((cny["currency"], cny["secondary_currency"]), ("CNY", "USD"))
        self.assertEqual(usd["discount_rate"], 0.10)
        self.assertEqual(cny["discount_rate"], 0.08)
        self.assertEqual(cny["utility_prices"]["electricity"]["CNY_per_kWh"], 0.58)

    def test_cooling_water_dt_and_pinch_options(self):
        cfg = schema.normalize_config({"cooling_water_dt_k": 12.0, "pinch": {"include_column_duties": False},
                                        "monte_carlo": {"trials": 5}})
        self.assertEqual(cfg["cooling_water_dt_k"], 12.0)
        self.assertFalse(cfg["pinch"]["include_column_duties"])
        with self.assertRaises(schema.ConfigError):
            schema.normalize_config({"cooling_water_dt_k": 0.0})
        with self.assertRaises(schema.ConfigError):
            schema.normalize_config({"pinch": {"include_column_duties": "yes"}})

    def test_working_capital_rules(self):
        for rule in ({"method": "capex_fraction", "value": 0.10}, {"method": "opex_months", "months": 1.0}):
            with self.subTest(rule=rule):
                self.assertEqual(schema.normalize_config({"working_capital_rule": rule})["working_capital_rule"], rule)

    def test_invalid_configuration_rejected(self):
        invalid = [
            {"working_capital_rule": {"method": "capex_fraction"}},
            {"working_capital_rule": {"method": "opex_months", "months": 1.0, "value": 0.1}},
            {"discount_rate": float("nan")}, {"project_life_years": 0},
            {"streams": {"S": {"role": "unknown"}}}, {"fx_rates": {"USD_CNY": 0.0}},
        ]
        for config in invalid:
            with self.subTest(config=config), self.assertRaises(schema.ConfigError):
                schema.normalize_config(config)

    def test_discount_rate_is_unique_and_currency_conversion(self):
        cfg = schema.normalize_config({"discount_rate": 0.08, "nested": {"discount_rate": 0.10}})
        self.assertEqual(cfg["discount_rate"], 0.08)
        self.assertAlmostEqual(schema.dual_currency(100.0, cfg)["CNY"], 720.0)


class EquipmentTests(unittest.TestCase):
    def test_all_25_registered_models_size_without_exception(self):
        snapshot = sample_snapshot()
        snapshot["blocks"] = {f"B{index}": {"model": model, "inlets": ["FEED"], "outlets": ["PRODUCT"], "metrics": {}}
                              for index, model in enumerate(extractor.BLOCK_TYPES)}
        result = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}))
        self.assertEqual(len(result["equipment"]), 25)
        self.assertEqual({row["model"] for row in result["equipment"]}, set(extractor.BLOCK_TYPES))
        inline = [row for row in result["equipment"] if row["model"] in {"MIXER", "FSPLIT", "VALVE"}]
        self.assertTrue(all(row["bare_purchase_cost"] == 0.0 and row["sizing_basis"] == "inline_piping_included_in_factors" for row in inline))

    def test_aspen_tray_diameter_precedes_souders_brown(self):
        snapshot = sample_snapshot()
        snapshot["blocks"]["C1"]["metrics"]["COLUMN_DIAMETER"] = {"value": 1.7, "unit": "METER"}
        row = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}))["equipment"][0]
        self.assertEqual(row["sizing_basis"], "aspen_tray_sizing")
        self.assertEqual(row["size"], 1.7)

    def test_souders_brown_large_and_small_loads(self):
        large = sample_snapshot()
        large["streams"]["PRODUCT"]["mole_flow_kmol_h"] = 1000000.0
        large["streams"]["PRODUCT"]["mass_flow_kg_h"] = 18000000.0
        large["streams"]["PRODUCT"]["vfrac"] = 1.0
        diameter, details = tea.souders_brown_diameter(large, large["blocks"]["C1"])
        self.assertGreater(diameter, 0.30)
        self.assertNotEqual(diameter, 0.4)
        self.assertGreater(details["flooding_velocity_m_s"], 0.0)
        small = sample_snapshot()
        small["streams"]["PRODUCT"]["mole_flow_kmol_h"] = 1e-6
        small_diameter, _ = tea.souders_brown_diameter(small, small["blocks"]["C1"])
        self.assertEqual(small_diameter, 0.30)

    def test_utility_temperature_tiers_and_stream_roles(self):
        snapshot = sample_snapshot()
        snapshot["blocks"] = {
            "H1": {"model": "HEATER", "inlets": ["FEED"], "outlets": ["PRODUCT"], "metrics": {"HEAT_DUTY": {"value": 1000000.0}}},
            "C1": {"model": "COMPR", "inlets": ["FEED"], "outlets": ["PRODUCT"], "metrics": {"NET_WORK_REQUIRED": {"value": 100000.0}}},
        }
        snapshot["streams"]["PRODUCT"]["T_C"] = 150.0
        result = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}))
        utility_names = {row["utility"] for row in result["utilities"]}
        self.assertIn("mp_steam", utility_names)
        self.assertIn("electricity", utility_names)
        self.assertTrue(all(row["source"] == "inferred_temperature_tier" for row in result["utilities"]))
        self.assertEqual({row["stream"]: row["role"] for row in result["streams"]},
                         {"FEED": "feed", "PRODUCT": "main_product"})

    def test_turton_2001_quadratic_logarithmic_exact_values(self):
        self.assertAlmostEqual(tea.turton(4.3247, -0.3030, 0.1634, 100.0), 23566.766563181303, places=8)
        self.assertAlmostEqual(tea.turton(3.4974, 0.4485, 0.1074, 10.0), 11305.766196570781, places=8)
        self.assertAlmostEqual(tea.turton(3.3892, 0.0536, 0.1538, 10.0), 3950.026415978837, places=8)
        compressor, note = tea._correlation("compressor", 1000.0)
        self.assertEqual(note, "")
        self.assertAlmostEqual(compressor, 279254.3841237342 + 127935.6068696718, places=8)
        heatx, note = tea._correlation("heatx", 100.0)
        self.assertEqual(note, "")
        self.assertAlmostEqual(heatx, 23566.766563181303, places=8)

    def test_asme_material_and_extrapolation(self):
        self.assertAlmostEqual(tea.fp_vessel(9.0, 2.0), ((9.0 + 1.0) * 2.0 / (2.0 * (850.0 - 0.6 * 10.0)) + 0.00315) / 0.0063)
        self.assertEqual(tea.material_factor(-50.0), (3.1, "stainless_steel_low_temperature"))
        cost, note = tea._correlation("heatx", 50000.0)
        self.assertAlmostEqual(cost, 76966.19203180875 * (50000.0 / 1000.0) ** 0.6, places=8)
        self.assertIn("six-tenths from 1000", note)
        snapshot = sample_snapshot()
        snapshot["blocks"] = {"FL": {"model": "FLASH2", "inlets": ["FEED"], "outlets": ["PRODUCT"], "metrics": {}}}
        snapshot["streams"]["PRODUCT"]["T_C"] = -60.0
        snapshot["streams"]["PRODUCT"]["P_bar"] = 20.0
        row = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}))["equipment"][0]
        self.assertEqual(row["material_factor"], 3.1)
        vessel_diameter = (4.0 * row["size"] / (3.0 * math.pi)) ** (1.0 / 3.0)
        self.assertAlmostEqual(row["asme_pressure_factor"], tea.fp_vessel(20.0 - 1.01325, vessel_diameter))


class ReviewRegressionTests(unittest.TestCase):
    def test_b1_heatx_cepci_and_fx_exact(self):
        snapshot = sample_snapshot()
        snapshot["blocks"] = {"H1": {"model": "HEATX", "inlets": ["FEED"], "outlets": ["PRODUCT"],
                                    "metrics": {"EXCHANGER_AREA": {"value": 100.0, "unit": "SQM"}}}}
        snapshot["streams"]["PRODUCT"]["P_bar"] = 1.01325
        usd = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}), preset="cepci-usd-turton")["equipment"][0]
        cny = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}), preset="cny-china-industrial")["equipment"][0]
        self.assertAlmostEqual(usd["base_cost_usd2001"], 23566.766563181303, places=8)
        self.assertAlmostEqual(usd["bare_purchase_cost"], 47365.04544272635, places=8)
        self.assertAlmostEqual(cny["bare_purchase_cost"], 341028.3271876297, places=8)

    def test_b2_metric_units_and_com_unit_preservation(self):
        self.assertAlmostEqual(balance.metric_si({"value": 19.3518, "unit": "KW"}, "power"), 19351.8)
        self.assertAlmostEqual(balance.metric_si({"value": 2.0, "unit": "HP"}, "power"), 1491.399744)
        self.assertAlmostEqual(balance.metric_si({"value": 100.0, "unit": "SQFT"}, "area"), 9.290304)
        self.assertAlmostEqual(balance.metric_si({"value": 12.0, "unit": "IN"}, "length"), 0.3048)
        self.assertAlmostEqual(balance.metric_si({"value": 2.0, "unit": "FT3"}, "volume"), 0.0566336932)
        self.assertAlmostEqual(balance.metric_si({"value": 1.0, "unit": "BHP"}, "power"), 745.699872)
        self.assertAlmostEqual(balance.metric_si({"value": 1.0, "unit": "MMBTU/HR"}, "power"), 1055.05585e6 / 3600.0)
        self.assertAlmostEqual(balance.metric_si({"value": 1.0, "unit": "KCAL/MIN"}, "power"), 4184.0 / 60.0)
        self.assertAlmostEqual(balance.metric_si({"value": 1.0, "unit": "ATM"}, "pressure_pa"), 101325.0)
        self.assertAlmostEqual(balance.metric_si({"value": 1.0, "unit": "N/SQM"}, "pressure_pa"), 1.0)
        self.assertIsNone(balance.metric_si({"value": 1.0, "unit": "UNKNOWN_UNIT"}, "power"))
        fixture = real_fixture("metric_c")
        report = fixture / "run.rep" if fixture else None
        if report is not None and report.is_file():
            snap = extractor.extract_snapshot(report_path=report, inp_path=report.with_name("case.inp"))
            metric = next(row["metrics"]["NET_WORK_REQUIRED"] for row in snap["blocks"].values()
                          if "NET_WORK_REQUIRED" in row["metrics"])
            self.assertEqual(metric["unit"], "KW")
            self.assertAlmostEqual(balance.metric_si(metric, "power"), metric["value"] * 1000.0)

    def test_b3_native_cooling_water_and_electricity_units(self):
        fixture = real_fixture("metric_b")
        report = fixture / "run.rep" if fixture else None
        if report is None or not report.is_file():
            self.skipTest("B-route report unavailable")
        snap = extractor.extract_snapshot(report_path=report, inp_path=report.with_name("case.inp"))
        self.assertEqual(snap["utilities"]["CW"]["usage_value"], 195280.0)
        self.assertEqual(snap["utilities"]["CW"]["usage_unit"], "KG/HR")
        rows = tea._utility_ledger(snap, schema.normalize_config({"monte_carlo": {"trials": 5}}))
        cw = next(row for row in rows if row["utility"] == "CW")
        elec = next(row for row in rows if row["utility"] == "ELEC")
        self.assertAlmostEqual(cw["quantity"], 1562240.0)
        self.assertAlmostEqual(cw["quantity_per_h"] * 8000.0, cw["quantity"])
        self.assertAlmostEqual(cw["quantity_per_h"] * 8000.0 * cw["unit_price"], cw["annual_cost"])
        self.assertAlmostEqual(elec["unit_price"], 0.500004)
        self.assertAlmostEqual(elec["quantity_per_h"] * 8000.0 * elec["unit_price"], elec["annual_cost"])

    def test_r2_native_per_joule_price_to_per_tonne(self):
        snapshot = {"utilities": {"CW": {"uid": "CW", "type": "WATER", "usage_value": 1000.0,
            "usage_unit": "KG/HR", "duty_W": 4186800.0, "price_value": 1e-9,
            "price_unit": "$/J", "price_currency": "USD", "energy_per_kg_J": 4186800.0}}}
        row = tea._utility_ledger(snapshot, schema.normalize_config({"monte_carlo": {"trials": 5}}))[0]
        self.assertAlmostEqual(row["quantity_per_h"], 1.0)
        self.assertAlmostEqual(row["unit_price"], 15.07248)
        self.assertAlmostEqual(row["quantity_per_h"] * 8000.0 * row["unit_price"], row["annual_cost"])
        snapshot["utilities"]["CW"]["price_value"] = 2e-9
        snapshot["utilities"]["CW"]["duty_W"] = 1000000.0
        snapshot["utilities"]["CW"]["usage_value"] = 2000.0
        row = tea._utility_ledger(snapshot, schema.normalize_config({"monte_carlo": {"trials": 5}}))[0]
        self.assertAlmostEqual(row["unit_price"], 3.6)
        snapshot["utilities"]["CW"].pop("duty_W")
        snapshot["utilities"]["CW"].pop("energy_per_kg_J")
        row = tea._utility_ledger(snapshot, schema.normalize_config({"monte_carlo": {"trials": 5}}))[0]
        self.assertEqual(row["source"], "native_usage_preset_price_missing_heating_value")

    def test_r1_pump_fluid_control_volume_priority(self):
        fluid_only = {"model": "PUMP", "metrics": {"FLUID_POWER": {"value": 10.0, "unit": "KW"},
                                                   "ELECTRICITY": {"value": 14.0, "unit": "KW"}}}
        self.assertAlmostEqual(balance.external_work_or_heat(fluid_only), 10000.0)
        self.assertAlmostEqual(balance.shaft_work_or_heat(fluid_only), 14000.0)
        fluid_with_driver = {"model": "PUMP", "metrics": {
            "FLUID_POWER": {"value": 10.0, "unit": "KW"},
            "ELECTRICITY": {"value": 14.0, "unit": "KW"},
            "DRIVER_EFFICIENCY_USED": {"value": 0.9, "unit": ""}}}
        self.assertAlmostEqual(balance.external_work_or_heat(fluid_with_driver), 10000.0)
        self.assertAlmostEqual(balance.shaft_work_or_heat(fluid_with_driver), 14000.0)
        work_with_driver = {"model": "PUMP", "metrics": {
            "FLUID_POWER": {"value": 10.0, "unit": "KW"},
            "NET_WORK_REQUIRED": {"value": 14.0, "unit": "KW"},
            "DRIVER_EFFICIENCY_USED": {"value": 0.9, "unit": ""}}}
        self.assertAlmostEqual(balance.external_work_or_heat(work_with_driver), 12600.0)
        brake = {"model": "PUMP", "metrics": {"FLUID_POWER": {"value": 10.0, "unit": "KW"},
                 "BRAKE_POWER": {"value": 12.5, "unit": "KW"}, "ELECTRICITY": {"value": 14.0, "unit": "KW"}}}
        self.assertAlmostEqual(balance.external_work_or_heat(brake), 12500.0)
        self.assertAlmostEqual(balance.shaft_work_or_heat(brake), 14000.0)
        efficient = {"model": "PUMP", "metrics": {"FLUID_POWER": {"value": 10.0, "unit": "KW"},
                     "PUMP_EFFICIENCY_USED": {"value": 0.8, "unit": ""}}}
        self.assertAlmostEqual(balance.external_work_or_heat(efficient), 12500.0)
        compr = {"model": "COMPR", "metrics": {"INDICATED_POWER": {"value": 100.0, "unit": "KW"},
                 "POWER_LOSSES": {"value": 5.0, "unit": "KW"}, "NET_WORK_REQUIRED": {"value": 106.0, "unit": "KW"}}}
        self.assertAlmostEqual(balance.external_work_or_heat(compr), 100000.0)
        self.assertAlmostEqual(balance.shaft_work_or_heat(compr), 106000.0)

    def test_m2_component_installation_factors(self):
        snapshot = sample_snapshot()
        snapshot["blocks"] = {"C1": {"model": "RADFRAC", "inlets": ["FEED"], "outlets": ["PRODUCT"],
            "metrics": {"COLUMN_DIAMETER": {"value": 1.0, "unit": "METER"},
                        "CONDENSER_DUTY": {"value": 1000000.0, "unit": "WATT"},
                        "REBOILER_DUTY": {"value": 2000000.0, "unit": "WATT"}}}}
        row = tea.analyze_tea(snapshot, priced_config(monte_carlo={"trials": 5}))["equipment"][0]
        expected = sum(part["bare_cost"] * part["installation_factor"] * 1.8 for part in row["components"])
        self.assertAlmostEqual(row["installed_cost"], expected)
        self.assertAlmostEqual(row["installation_factor"], row["installed_cost"] / row["bare_purchase_cost"])
        self.assertEqual({part["installation_factor"] for part in row["components"]}, {4.05, 3.22})

    def test_m5_m6_lca_native_electric_and_feed_fuel_no_double_count(self):
        snapshot = {"components": {"CH4": {"formula": "CH4"}, "CO2": {"formula": "CO2"}},
            "streams": {"F": {"component_mole_flows_kmol_h": {"CH4": 1.0}},
                        "P": {"component_mole_flows_kmol_h": {"CO2": 1.0}}},
            "blocks": {"E": {"model": "HEATER", "inlets": ["F"], "outlets": ["P"],
                              "metrics": {"HEAT_DUTY": {"value": 1000.0, "unit": "KW"}}}},
            "topology": {"boundary_feeds": ["F"], "boundary_outlets": ["P"]},
            "utilities": {"ELEC": {"uid": "ELEC", "type": "ELECTRICITY", "usage_W": 1000.0,
                                    "duty_W": 1000.0, "users": [{"block": "E"}]}}}
        result = lca.analyze_lca(snapshot, {"fuel_streams": ["F"], "product_streams": ["P"]})
        self.assertEqual(result["scope_1"]["external_fuel_kg_co2e_h"], 0.0)
        self.assertAlmostEqual(result["scope_2"]["electricity_kw"], 1.0)
        self.assertAlmostEqual(result["scope_2"]["purchased_heat_gj_h"], 0.0)


class FinanceTests(unittest.TestCase):
    def test_dcf_irr_npv_working_capital_and_salvage(self):
        result = tea.analyze_tea(sample_snapshot(), priced_config())
        finance = result["finance"]
        cashflows = [0.0] + [row["free_cash_flow"] for row in finance["cashflows"]]
        self.assertIsNotNone(finance["irr"])
        self.assertAlmostEqual(tea._npv(finance["irr"], cashflows), 0.0, delta=0.01)
        final = finance["cashflows"][-1]
        self.assertAlmostEqual(final["working_capital_recovery"], finance["working_capital"])
        self.assertAlmostEqual(final["salvage_recovery"], finance["salvage"])
        self.assertAlmostEqual(final["working_capital_recovery"] + final["salvage_recovery"],
                               finance["working_capital"] + finance["salvage"])

    def test_lcop_sensitivity_and_monte_carlo(self):
        result = tea.analyze_tea(sample_snapshot(), priced_config())
        self.assertGreater(result["finance"]["lcop"], 0.0)
        swings = [row["npv_swing"] for row in result["sensitivity"]]
        self.assertEqual(swings, sorted(swings, reverse=True))
        mc = result["monte_carlo"]
        self.assertLess(mc["p5"], mc["p50"])
        self.assertLess(mc["p50"], mc["p95"])
        self.assertEqual(mc["seed"], 42)
        self.assertEqual(result["monte_carlo"], tea.analyze_tea(sample_snapshot(), priced_config())["monte_carlo"])


class ThermoAndEdgeRegressionTests(unittest.TestCase):
    def test_m3_m4_sensitivity_and_monte_carlo_cost_coupling(self):
        snapshot = sample_snapshot()
        snapshot["blocks"]["C1"]["metrics"] = {"NET_WORK_REQUIRED": {"value": 100.0, "unit": "KW"}}
        result = tea.analyze_tea(snapshot, priced_config(carbon_price_per_t_co2e=85.0, monte_carlo={"trials": 80}),
                                 lca={"net_t_co2e_year": 1000.0})
        carbon = next(row for row in result["sensitivity"] if row["factor"] == "carbon_price")
        self.assertGreater(carbon["npv_swing"], 0.0)
        self.assertEqual(len(result["monte_carlo"]["driver_rank_correlation"]), 8)
        self.assertEqual({row["factor"] for row in result["monte_carlo"]["driver_rank_correlation"]},
                         {"capex", "product_price", "feed_price", "electricity_price", "heat_price",
                          "carbon_price", "hours", "discount_rate"})
        base = result["finance"]
        self.assertAlmostEqual(base["lcop"], (result["capex"]["total"]["USD"] * base["crf"] +
                                              result["opex"]["annual_cash"]["USD"]) /
                                              next(row["annual_quantity"] for row in result["streams"] if row["role"] == "main_product"))

    def test_m7_cooling_heater_and_threshold_split(self):
        snapshot = {"streams": {"H1": {"T_C": 40.0, "H_flow_W": 0.0},
                                "H2": {"T_C": -30.0, "H_flow_W": -700000.0}},
                    "blocks": {"H": {"model": "HEATER", "inlets": ["H1"], "outlets": ["H2"], "metrics": {}}}}
        result = thermo.analyze_pinch(snapshot, dtmin_above_c=10.0, dtmin_below_c=3.0)
        self.assertAlmostEqual(result["as_modelled_cooling_kW"], 700.0)
        self.assertEqual({row["threshold_segment"] for row in result["streams"]}, {"high", "low"})
        self.assertAlmostEqual(sum(row["Q_kW"] for row in result["streams"]), -700.0)

    def test_m9_lcop_basis_validation_and_zero_discount(self):
        snapshot = sample_snapshot()
        snapshot["streams"]["P2"] = dict(snapshot["streams"]["PRODUCT"])
        snapshot["topology"]["boundary_outlets"].append("P2")
        with self.assertRaises(schema.ConfigError):
            tea.analyze_tea(snapshot, {"streams": {"PRODUCT": {"role": "main_product", "price": 1, "price_basis": "t"},
                                                    "P2": {"role": "main_product", "price": 1, "price_basis": "kmol"}},
                                       "monte_carlo": {"trials": 5}})
        result = tea.analyze_tea(sample_snapshot(), priced_config(discount_rate=0.0, monte_carlo={"trials": 5}))
        self.assertEqual(result["finance"]["lcop_unit"], "USD/t")
        self.assertAlmostEqual(result["finance"]["crf"], 1.0 / result["config"]["project_life_years"])

    def test_m13_stream_price_currency_conversion(self):
        result = tea.analyze_tea(sample_snapshot(), {"streams": {
            "FEED": {"role": "feed", "price": 1.0, "price_basis": "t", "price_currency": "CNY"},
            "PRODUCT": {"role": "main_product", "price": 1.0, "price_basis": "t", "price_currency": "USD"}},
            "monte_carlo": {"trials": 5}})
        feed = next(row for row in result["streams"] if row["stream"] == "FEED")
        product = next(row for row in result["streams"] if row["stream"] == "PRODUCT")
        self.assertAlmostEqual(feed["price_primary"], 1.0 / 7.2)
        self.assertAlmostEqual(product["price_primary"], 1.0)

    def test_m14_binary_inp_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory).resolve() / "run.rep"
            binary = Path(directory).resolve() / "case.bkp"
            report.write_text("  STREAM SECTION\n  UTILITY SECTION", encoding="utf-8")
            binary.write_bytes(b"PK\x03\x04not-an-inp")
            snapshot = extractor.extract_from_report(report, inp_path=binary)
            self.assertEqual(snapshot["streams"], {})

    def test_m15_snapshot_cli_and_api_output_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            snapshot_path = root / "snapshot.json"
            snapshot_path.write_text(json.dumps(sample_snapshot()), encoding="utf-8")
            process = subprocess.run([sys.executable, "-B", str(SCRIPTS / "deliver_tea_lca.py"),
                                      "--snapshot", str(snapshot_path), "--preset", "cny-china-industrial"],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(process.returncode, 0, process.stderr.decode("utf-8", "replace"))
            self.assertTrue((root / "tea_lca" / "tea_lca_report.xlsx").is_file())
            with self.assertRaisesRegex(ValueError, "output_dir"):
                delivery.deliver_tea_lca(snapshot=sample_snapshot())
            conflict = subprocess.run([sys.executable, "-B", str(SCRIPTS / "deliver_tea_lca.py"),
                                       "--snapshot", str(snapshot_path), "--report", str(root / "run.rep")],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertNotEqual(conflict.returncode, 0)

    def test_m16_stream_unmapped_liquid_mixing_and_quality_cleanup(self):
        snapshot = {"components": {"CH4": {}, "N2": {}, "X": {"is_pseudo": True}},
                    "streams": {"PURE": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 298.15,
                                           "P_bar": 1.01325, "component_mole_flows_kmol_h": {"CH4": 1.0}},
                                "MIX": {"vfrac": 0.0, "mole_flow_kmol_h": 2.0, "T_K": 298.15,
                                        "P_bar": 1.01325, "component_mole_flows_kmol_h": {"CH4": 1.0, "N2": 1.0}},
                                "UNKNOWN": {"vfrac": 0.0, "mole_flow_kmol_h": 1.0, "T_K": 298.15,
                                            "P_bar": 1.01325, "component_mole_flows_kmol_h": {"X": 1.0}}},
                    "blocks": {}}
        result = thermo.analyze_exergy(snapshot)
        self.assertEqual(result["streams"]["PURE"]["status"], "COMPLETE")
        self.assertEqual(result["streams"]["MIX"]["status"], "COMPLETE")
        self.assertEqual(result["streams"]["UNKNOWN"]["status"], "PARTIAL_UNMAPPED")
        expected_mix = thermo.R_KJ_MOL_K * 298.15 * 2.0 * math.log(0.5) * (1000.0 / 3.6)
        self.assertAlmostEqual(result["streams"]["MIX"]["chemical_W"],
                               (831.65 + 0.72) * (1000.0 / 3.6) + expected_mix)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "run.rep"
            path.write_text("  U-O-S BLOCK SECTION\n  STREAM SECTION\n  UTILITY SECTION", encoding="utf-8")
            snap = extractor.extract_from_report(path)
            self.assertNotIn("streams.MISS.H_flow_W", snap["quality"]["missing_fields"])

    def test_r6_two_phase_volatility_split_and_separate_mixing(self):
        snapshot = {"components": {"CH4": {"formula": "CH4"}, "H2O": {"formula": "H2O", "nbp_K": 373.15}},
                    "streams": {"S": {"vfrac": 0.5, "mole_flow_kmol_h": 2.0, "T_K": 298.15,
                                       "P_bar": 1.01325, "component_mole_flows_kmol_h": {"CH4": 1.0, "H2O": 1.0}}},
                    "blocks": {}}
        row = thermo.analyze_exergy(snapshot)["streams"]["S"]
        self.assertAlmostEqual(row["chemical_W"], (831.65 + 0.90) * (1000.0 / 3.6))
        self.assertEqual(row["component_basis"]["CH4"]["vapor_kmol_h"], 1.0)
        self.assertEqual(row["component_basis"]["CH4"]["liquid_kmol_h"], 0.0)
        self.assertEqual(row["component_basis"]["H2O"]["vapor_kmol_h"], 0.0)
        self.assertEqual(row["component_basis"]["H2O"]["liquid_kmol_h"], 1.0)
        self.assertEqual(row["component_basis"]["H2O"]["basis"], "szargut_volatility_phase_split")

    def test_r7_latent_heat_estimation_and_disclosure(self):
        nitrogen = {"component_mole_flows_kmol_h": {"N2": 1.0}}
        components = {"N2": {"nbp_K": 77.4}}
        latent, source = tea._latent_heat_j_kmol(nitrogen, components)
        self.assertAlmostEqual(latent, 88000.0 * 77.4)
        self.assertEqual(source, "trouton_vetere_nbp")
        water = {"component_mole_flows_kmol_h": {"H2O": 1.0}}
        latent, source = tea._latent_heat_j_kmol(water, {})
        self.assertAlmostEqual(latent, 40.7e6)
        self.assertEqual(source, "latent_heat_table")
        snapshot = sample_snapshot()
        snapshot["components"]["H2O"]["nbp_K"] = 373.15
        snapshot["blocks"]["C1"]["metrics"]["REBOILER_DUTY"] = {"value": 40.7e6, "unit": "WATT"}
        _, details = tea.souders_brown_diameter(snapshot, snapshot["blocks"]["C1"])
        self.assertAlmostEqual(details["latent_heat_MJ_kmol"], 40.7)
        self.assertEqual(details["latent_heat_source"], "latent_heat_table")

    def test_r8_positive_divisor_parameters(self):
        for config in ({"cepci_base": 0.0}, {"cepci_target": 0.0},
                       {"operating_hours_per_year": 0.0}, {"site_factor_fe": 0.0}):
            with self.subTest(config=config), self.assertRaises(schema.ConfigError):
                schema.normalize_config(config)

    def test_m3_souders_brown_uses_vapor_fraction(self):
        snapshot = sample_snapshot()
        snapshot["streams"]["PRODUCT"]["mole_flow_kmol_h"] = 1000000.0
        snapshot["streams"]["PRODUCT"]["vfrac"] = 0.0
        _, liquid = tea.souders_brown_diameter(snapshot, snapshot["blocks"]["C1"])
        snapshot["streams"]["PRODUCT"]["vfrac"] = 1.0
        _, gas = tea.souders_brown_diameter(snapshot, snapshot["blocks"]["C1"])
        self.assertGreater(gas["vapor_kmol_h"], liquid["vapor_kmol_h"])


class WorkbookAndDeliveryTests(unittest.TestCase):
    def test_markdown_renders_exergy_efficiency_and_destruction(self):
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=sample_snapshot(), config=priced_config(), output_dir=directory)
            markdown = Path(result["md"]).read_text(encoding="utf-8")
            self.assertRegex(markdown, r"㶲效率：\*\*\d+\.\d{4}%\*\*（`\d+\.\d{10}`）")
            self.assertRegex(markdown, r"总㶲损：\*\*-?\d+\.\d{6} kW\*\*")
            ledger = json.loads(Path(result["json"]).read_text(encoding="utf-8"))
            ledger["exergy"]["exergy_efficiency"] = None
            ledger["exergy"]["efficiency_status"] = "UNDEFINED_TEST"
            unavailable = delivery._markdown(ledger)
            self.assertIn("㶲效率：`N/A`（`UNDEFINED_TEST`）", unavailable)
            self.assertRegex(unavailable, r"总㶲损：\*\*-?\d+\.\d{6} kW\*\*")

    def test_workbook_zip_xml_formulas_and_cached_values(self):
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=sample_snapshot(), config=priced_config(), output_dir=directory)
            with zipfile.ZipFile(result["xlsx"]) as archive:
                workbook = ET.fromstring(archive.read("xl/workbook.xml"))
                names = [node.attrib["name"] for node in workbook.findall("m:sheets/m:sheet", NS)]
                self.assertEqual(names, list(xlsx.SHEET_NAMES))
                calc = workbook.find("m:calcPr", NS)
                self.assertEqual(calc.attrib["fullCalcOnLoad"], "1")
                all_formulas = []
                for index in range(1, 8):
                    root = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
                    formulas = root.findall(".//m:f", NS)
                    self.assertTrue(formulas, index)
                    self.assertTrue(all(not (node.text or "").startswith("=") for node in formulas))
                    all_formulas.extend(node.text or "" for node in formulas)
                    self.assertNotIn("NaN", archive.read(f"xl/worksheets/sheet{index}.xml").decode("utf-8"))
                self.assertTrue(any("'" in formula and "!" in formula for formula in all_formulas))
                overview = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                ledger = json.loads(Path(result["json"]).read_text(encoding="utf-8"))
                cells = {node.attrib["r"]: node for node in overview.findall(".//m:c", NS)}
                self.assertAlmostEqual(float(cells["B17"].find("m:v", NS).text), ledger["tea"]["capex"]["total"]["USD"])
                self.assertAlmostEqual(float(cells["B18"].find("m:v", NS).text), ledger["tea"]["finance"]["npv"])
            self.assertGreater(assert_all_formulas_recalculate(self, Path(result["xlsx"])), 100)

    def test_cli_end_to_end_readonly_real_report(self):
        fixture = real_fixture("delivery")
        report = fixture / "verification/run.rep" if fixture else None
        if report is None or not report.is_file():
            self.skipTest("real A-route report unavailable")
        inp = report.parents[1] / "case.inp"
        before = report.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory).resolve() / "config.json"
            config.write_text(json.dumps({"monte_carlo": {"trials": 10}}), encoding="utf-8")
            output = Path(directory).resolve() / "out"
            process = subprocess.run([sys.executable, "-B", str(SCRIPTS / "deliver_tea_lca.py"), "--report", str(report),
                                      "--inp", str(inp), "--config", str(config), "--output-dir", str(output)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(process.returncode, 0, process.stderr.decode("utf-8", "replace"))
            self.assertTrue((output / "tea_lca_report.xlsx").is_file())
            self.assertTrue((output / "tea_lca_report.md").is_file())
            ledger = json.loads((output / "tea_lca_ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(ledger["tea"]["currency"], "USD")
            self.assertIn("CNY", ledger["tea"]["capex"]["total"])
        self.assertEqual(report.read_bytes(), before)

    def test_full_formula_recalculation_real_reports_and_presets(self):
        cases = []
        for label, key in (("primary", "formula_primary"), ("secondary", "formula_secondary")):
            fixture = real_fixture(key)
            if fixture is not None:
                cases.append((label, fixture / "verification/run.rep", fixture / "case.inp"))
        for label, report, inp in cases:
            if not report.is_file():
                continue
            before = report.read_bytes()
            for preset in ("cepci-usd-turton", "cny-china-industrial"):
                with self.subTest(route=label, preset=preset), tempfile.TemporaryDirectory() as directory:
                    result = delivery.deliver_tea_lca(report=report, inp=inp, preset=preset,
                                                      config={"monte_carlo": {"trials": 5}}, output_dir=directory)
                    self.assertGreater(assert_all_formulas_recalculate(self, Path(result["xlsx"])), 100)
            self.assertEqual(report.read_bytes(), before)

    def test_r3_stream_hourly_quantity_drives_workbook(self):
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=sample_snapshot(), config=priced_config(monte_carlo={"trials": 5}), output_dir=directory)
            cells = load_workbook_cells(Path(result["xlsx"]))
            sheet4 = "04_公用工程与OPEX"
            sheet5 = "05_动态现金流与LCOP"
            feed_row = next(row for row in range(1, 100) if cells.get((sheet4, f"A{row}"), (None, None))[1] == "FEED")
            product_row = next(row for row in range(1, 100) if cells.get((sheet4, f"A{row}"), (None, None))[1] == "PRODUCT")
            summary_feed = next(row for row in range(1, 100) if cells.get((sheet4, f"A{row}"), (None, None))[1] == "原料成本")
            summary_quantity = next(row for row in range(1, 100) if cells.get((sheet4, f"A{row}"), (None, None))[1] == "主产品年产量")
            operation_row = next(row for row in range(1, 100) if cells.get((sheet5, f"B{row}"), (None, None))[1] == "operation")
            npv_row = next(row for row in range(1, 100) if cells.get((sheet5, f"A{row}"), (None, None))[1] == "NPV")
            original = WorkbookFormulaEvaluator(cells)
            original_values = [original.cell_value(sheet4, f"D{feed_row}"), original.cell_value(sheet4, f"G{feed_row}"),
                               original.cell_value(sheet4, f"B{summary_feed}"), original.cell_value(sheet4, f"B{summary_quantity}"),
                               original.cell_value(sheet5, f"F{operation_row}"), original.cell_value(sheet5, f"M{operation_row}"),
                               original.cell_value(sheet5, f"B{npv_row}")]
            cells[("01_总览与财务参数", "B4")] = (None, 4000.0)
            changed = WorkbookFormulaEvaluator(cells)
            changed_values = [changed.cell_value(sheet4, f"D{feed_row}"), changed.cell_value(sheet4, f"G{feed_row}"),
                              changed.cell_value(sheet4, f"B{summary_feed}"), changed.cell_value(sheet4, f"B{summary_quantity}"),
                              changed.cell_value(sheet5, f"F{operation_row}"), changed.cell_value(sheet5, f"M{operation_row}"),
                              changed.cell_value(sheet5, f"B{npv_row}")]
            self.assertAlmostEqual(changed_values[0], original_values[0] / 2.0)
            self.assertAlmostEqual(changed_values[1], original_values[1] / 2.0)
            self.assertAlmostEqual(changed_values[2], original_values[2] / 2.0)
            self.assertAlmostEqual(changed_values[3], original_values[3] / 2.0)
            self.assertAlmostEqual(changed_values[4], original_values[4] / 2.0)
            self.assertNotAlmostEqual(changed_values[5], original_values[5])
            self.assertNotAlmostEqual(changed_values[6], original_values[6])

    def test_r4_formula_evaluator_lazy_if_and_elementwise_sumproduct(self):
        evaluator = WorkbookFormulaEvaluator({("S", "A1"): ("IF(1=1,1,1/0)", 1.0)})
        self.assertEqual(evaluator.cell_value("S", "A1"), 1.0)
        evaluator = WorkbookFormulaEvaluator({("S", "A1"): ("SUMPRODUCT(ABS(B1:B2),B1:B2)", 3.0),
                                              ("S", "B1"): (None, -1.0), ("S", "B2"): (None, 2.0)})
        self.assertEqual(evaluator.cell_value("S", "A1"), 3.0)

    def test_r9_capex_base_cost_header_is_usd(self):
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=sample_snapshot(), config=priced_config(monte_carlo={"trials": 5}), output_dir=directory)
            cells = load_workbook_cells(Path(result["xlsx"]))
            self.assertEqual(cells[("03_设备定径与CAPEX", "F3")][1], "2001基准费/USD")

    def test_empty_equipment_zero_discount_and_missing_physical(self):
        empty = {"components": {}, "streams": {}, "blocks": {}, "utilities": {},
                 "topology": {"boundary_feeds": [], "boundary_outlets": []}}
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=empty, config={"discount_rate": 0.0, "monte_carlo": {"trials": 5}},
                                              output_dir=directory)
            self.assertGreater(assert_all_formulas_recalculate(self, Path(result["xlsx"])), 10)
            with zipfile.ZipFile(result["xlsx"]) as archive:
                all_xml = "".join(archive.read(f"xl/worksheets/sheet{i}.xml").decode("utf-8") for i in range(1, 8))
                self.assertNotIn("SUM(F4:F3)", all_xml)
                self.assertNotIn("SUM(H4:H3)", all_xml)
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=sample_snapshot(), config=priced_config(discount_rate=0.0, monte_carlo={"trials": 5}),
                                              output_dir=directory)
            ledger = json.loads(Path(result["json"]).read_text(encoding="utf-8"))
            self.assertIsNotNone(ledger["tea"]["finance"]["lcop"])
            self.assertGreater(assert_all_formulas_recalculate(self, Path(result["xlsx"])), 100)
        missing = sample_snapshot()
        missing["streams"]["PRODUCT"]["T_K"] = None
        missing["streams"]["PRODUCT"]["P_bar"] = None
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=missing, config=priced_config(monte_carlo={"trials": 5}), output_dir=directory)
            self.assertGreater(assert_all_formulas_recalculate(self, Path(result["xlsx"])), 100)
            cells = load_workbook_cells(Path(result["xlsx"]))
            product_row = next(row for row in range(1, 80) if cells.get(("07_夹点GCC与㶲损分布", f"A{row}"), (None, None))[1] == "PRODUCT")
            self.assertEqual(cells[("07_夹点GCC与㶲损分布", f"B{product_row}")][1], "")
            self.assertEqual(cells[("07_夹点GCC与㶲损分布", f"D{product_row}")][1], "")
            self.assertEqual(cells[("07_夹点GCC与㶲损分布", f"F{product_row}")][1], "MISSING_PHYSICAL_EXERGY")
            markdown = Path(result["md"]).read_text(encoding="utf-8")
            self.assertIn("关键工程与经济假设披露", markdown)
            self.assertIn("分类安装系数 FK", markdown)
            self.assertIn("物理㶲基准模式", markdown)
            with zipfile.ZipFile(result["xlsx"]) as archive:
                overview = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                styled = {node.attrib["r"]: node.attrib.get("s") for node in overview.findall(".//m:c", NS)}
                self.assertEqual([styled[key] for key in ("B7", "B8", "B11")], ["7", "7", "7"])

    def test_build_from_input_optional_hook_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "run.rep").write_text("  STREAM SECTION\n  UTILITY SECTION", encoding="utf-8")
            summary = {"status": "PASS", "input_path": str(workspace / "build.inp")}
            with patch.object(builder_cli, "load_spec", return_value={}), \
                 patch.object(builder_cli, "build_from_spec", return_value=summary), \
                 patch.object(delivery, "deliver_tea_lca", return_value={"xlsx": "mock.xlsx"}) as deliver:
                spec = workspace / "spec.json"
                spec.write_text("{}", encoding="utf-8")
                self.assertEqual(builder_cli.main(["--spec", str(spec), "--workspace", str(workspace), "--tea-lca"]), 0)
                deliver.assert_called_once()
            self.assertEqual(json.loads((workspace / "run_summary.json").read_text(encoding="utf-8"))["tea_lca"]["xlsx"], "mock.xlsx")

    def test_build_from_input_tea_config_and_preset_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "run.rep").write_text("  STREAM SECTION\n  UTILITY SECTION", encoding="utf-8")
            summary = {"status": "PASS", "input_path": str(workspace / "build.inp")}
            config = workspace / "tea.json"
            config.write_text("{}", encoding="utf-8")
            with patch.object(builder_cli, "load_spec", return_value={}), \
                 patch.object(builder_cli, "build_from_spec", return_value=summary), \
                 patch.object(delivery, "deliver_tea_lca", return_value={"xlsx": "mock.xlsx"}) as deliver:
                spec = workspace / "spec.json"
                spec.write_text("{}", encoding="utf-8")
                argv = ["--spec", str(spec), "--workspace", str(workspace), "--tea-lca",
                        "--tea-config", str(config), "--tea-preset", "cepci-usd-turton"]
                self.assertEqual(builder_cli.main(argv), 0)
                self.assertEqual(deliver.call_args.kwargs["config"], str(config))
                self.assertEqual(deliver.call_args.kwargs["preset"], "cepci-usd-turton")

    def test_delivery_enables_column_pinch_duties_by_default(self):
        snapshot = sample_snapshot()
        snapshot["blocks"]["C1"]["metrics"] = {
            "REBOILER_DUTY": {"value": 2e6, "unit": "WATT"},
            "CONDENSER_DUTY": {"value": -1e6, "unit": "WATT"},
        }
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.deliver_tea_lca(snapshot=snapshot, config=priced_config(monte_carlo={"trials": 5}),
                                              output_dir=directory)
            ledger = json.loads(Path(result["json"]).read_text(encoding="utf-8"))
            self.assertAlmostEqual(ledger["pinch"]["as_modelled_heating_kW"], 2000.0)
            self.assertAlmostEqual(ledger["pinch"]["as_modelled_cooling_kW"], 1000.0)
            self.assertGreater(assert_all_formulas_recalculate(self, Path(result["xlsx"])), 100)


if __name__ == "__main__":
    unittest.main()
