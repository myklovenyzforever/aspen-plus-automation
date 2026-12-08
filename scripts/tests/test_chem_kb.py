from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib import request


ROOT = Path(__file__).resolve().parents[2]
SKILL_ROOT = ROOT / "scripts" / "aspen-plus-automation"
SCRIPT_DIR = SKILL_ROOT / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import chem_kb  # noqa: E402


def load_compiler():
    path = ROOT / "scripts" / "build_chem_kb_bundle.py"
    spec = importlib.util.spec_from_file_location("build_chem_kb_bundle", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def process_spec(components: list[str], method: str, *, temperature: float = 298.15, pressure: float = 1.0) -> dict:
    composition = {component: 1 / len(components) for component in components}
    return {
        "name": "chemkb-advisory-fixture",
        "property_method": method,
        "components": components,
        "streams": [
            {
                "id": "FEED",
                "role": "feed",
                "temperature": {"value": temperature, "unit": "K"},
                "pressure": {"value": pressure, "unit": "bar"},
                "flow": {"value": 10, "unit": "kmol/hr"},
                "composition": composition,
            },
            {"id": "PRODUCT", "role": "product"},
        ],
        "blocks": [{"id": "H1", "type": "HEATER", "parameters": {"TEMP": temperature, "PRES": pressure}}],
        "connections": [{"from": "FEED", "to": "H1:IN"}, {"from": "H1:OUT", "to": "PRODUCT"}],
    }


def recycle_spec() -> dict:
    spec = process_spec(["N2", "H2O", "CH4", "CO2"], "NRTL")
    spec["streams"].extend([
        {"id": "MIXED", "role": "intermediate"},
        {
            "id": "RECYCLE",
            "role": "tear",
            "temperature": {"value": 300, "unit": "K"},
            "pressure": {"value": 1, "unit": "bar"},
            "flow": {"value": 5, "unit": "kmol/hr"},
            "composition_basis": "MOLE-FLOW",
            "composition": {"N2": 0.5, "H2O": 4.0, "CH4": 0.25, "CO2": 0.25},
        },
    ])
    spec["blocks"] = [
        {"id": "M1", "type": "MIXER"},
        {"id": "S1", "type": "FSPLIT", "parameters": {"MOLE-FRAC": {"PRODUCT": 0.2}}},
    ]
    spec["connections"] = [
        {"from": "FEED", "to": "M1:IN1"},
        {"from": "M1:OUT", "to": "MIXED"},
        {"from": "MIXED", "to": "S1:IN"},
        {"from": "S1:OUT1", "to": "PRODUCT"},
        {"from": "S1:OUT2", "to": "RECYCLE"},
        {"from": "RECYCLE", "to": "M1:IN2"},
    ]
    spec["recycle"] = {"tears": ["RECYCLE"], "method": "WEGSTEIN", "max_iterations": 50, "tolerance": 0.001}
    return spec


def liquid_only_recycle_spec() -> dict:
    spec = process_spec(["N2", "H2O"], "NRTL")
    spec["streams"].extend([
        {"id": "MIXED", "role": "intermediate"},
        {
            "id": "RECYCLE", "role": "tear",
            "temperature": {"value": 300, "unit": "K"},
            "pressure": {"value": 1, "unit": "bar"},
            "flow": {"value": 5, "unit": "kmol/hr"},
            "composition_basis": "MOLE-FLOW",
            "composition": {"N2": 0.5, "H2O": 4.5},
        },
    ])
    spec["blocks"] = [
        {"id": "M1", "type": "MIXER"},
        {"id": "F1", "type": "FLASH2", "parameters": {"TEMP": 300, "PRES": 1}},
    ]
    spec["connections"] = [
        {"from": "FEED", "to": "M1:IN1"},
        {"from": "M1:OUT", "to": "MIXED"},
        {"from": "MIXED", "to": "F1:IN"},
        {"from": "F1:LIQ", "to": "PRODUCT"},
        {"from": "F1:VAP", "to": "RECYCLE"},
        {"from": "RECYCLE", "to": "M1:IN2"},
    ]
    spec["recycle"] = {"tears": ["RECYCLE"], "method": "WEGSTEIN", "max_iterations": 50, "tolerance": 0.001}
    return spec


class ChemKBPropertyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = chem_kb.get_engine()

    def test_six_typical_property_families(self):
        cases = [
            (["H2O", "MEA", "CO2"], {}, "ELECNRTL", "HENRY-COMPS"),
            (["ACETIC-ACID", "H2O"], {}, "NRTL-HOC", "HOC"),
            (["H2O", "BENZENE"], {}, "NRTL", "LLE-ASPEN"),
            (["H2O", "CO2"], {}, "NRTL-RK", "HENRY-COMPS"),
            (["CH4", "C2H6"], {"pres_bar_range": (30, 40)}, "PENG-ROB", "PR"),
            (["H2O", "ETHANOL"], {"temp_c_range": (25, 100), "pres_bar_range": (1, 2)}, "NRTL", "VLE"),
        ]
        for components, options, method, required in cases:
            with self.subTest(components=components):
                result = self.engine.recommend_property_method(components, **options)
                self.assertEqual(result["recommended_method"], method)
                self.assertTrue(any(required in setting for setting in result["required_settings"]))
                self.assertTrue(result["evidence"])

    def test_aliases_are_case_insensitive_and_family_specific(self):
        result = self.engine.recommend_property_method(["h2o", "ch3oh", "co2"])
        self.assertEqual(result["components"], ["CO2", "METHANOL", "WATER"])
        self.assertEqual(result["family"], "polar-light-gas")
        self.assertIn("HENRY-COMPS", result["required_settings"])

    def test_common_polar_organic_solvent_aliases(self):
        expected = {
            "1-PROPANOL": "1-PROPANOL", "ISOPROPANOL": "2-PROPANOL",
            "2-PROPANOL": "2-PROPANOL", "ISOPROPYL-ALCOHOL": "2-PROPANOL",
            "PHENOL": "PHENOL", "TRICHLOROMETHANE": "CHLOROFORM",
            "ETHYLENE-GLYCOL": "ETHYLENE-GLYCOL", "METHYL-LACTATE": "METHYL-LACTATE",
            "FURFURAL": "FURFURAL", "DMSO": "DMSO", "DMF": "DMF", "NMP": "NMP",
        }
        for alias, canonical in expected.items():
            with self.subTest(alias=alias):
                self.assertEqual(chem_kb.canonical_component(alias), canonical)
                self.assertIn(canonical, chem_kb._POLAR_SOLVENTS)

    def test_liquid_liquid_warning_names_inp014(self):
        result = self.engine.recommend_property_method(["H2O", "TOLUENE"], phases=["VLL"])
        self.assertTrue(any("INP014" in warning for warning in result["warnings"]))

    def test_invalid_ranges_are_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.recommend_property_method(["H2O"], temp_c_range=(100, 20))
        with self.assertRaises(ValueError):
            self.engine.recommend_property_method(["H2O"], pres_bar_range=(1, float("nan")))

    def test_all_recommended_methods_are_legal(self):
        component_sets = [
            ["H2O", "MEA", "CO2"], ["HF", "H2O"], ["HF"], ["H2O", "BENZENE"],
            ["H2O", "CO2"], ["CO", "H2", "CH3OH"], ["CH4", "C2H6"], ["H2O", "ETHANOL"],
        ]
        for components in component_sets:
            with self.subTest(components=components):
                result = self.engine.recommend_property_method(components, pres_bar_range=(50, 100))
                self.assertIn(result["recommended_method"], chem_kb.LEGAL_PROPERTY_METHODS)
                self.assertTrue(all(item["method"] in chem_kb.LEGAL_PROPERTY_METHODS for item in result["candidates"]))
                self.assertNotIn("PSRKS", {item["method"] for item in result["candidates"]})
                self.assertNotIn("UNIQUAC-HOC", {item["method"] for item in result["candidates"]})

    def test_high_pressure_syngas_matrix(self):
        expected = {"SRK", "PSRK", "PENG-ROB", "PR-BM"}
        for pressure in (10, 50, 100):
            with self.subTest(pressure=pressure):
                result = self.engine.recommend_property_method(
                    ["CO", "H2", "CH3OH"], temp_c_range=(200, 300), pres_bar_range=(pressure, pressure),
                )
                self.assertEqual(result["family"], "high-pressure-syngas")
                self.assertTrue(expected <= {item["method"] for item in result["candidates"]})

    def test_acid_water_and_hf_rules(self):
        acid_water = self.engine.recommend_property_method(["NH3", "H2S", "H2O"])
        self.assertEqual(acid_water["family"], "electrolyte")
        self.assertEqual(acid_water["recommended_method"], "ELECNRTL")
        aqueous_hf = self.engine.recommend_property_method(["HF", "H2O"])
        self.assertEqual(aqueous_hf["recommended_method"], "ENRTL-HF")
        dry_hf = self.engine.recommend_property_method(["HF"])
        self.assertEqual(dry_hf["recommended_method"], "NRTL-HOC")
        self.assertIn("UNIQ-HOC", {item["method"] for item in dry_hf["candidates"]})

    def test_ion_detection_requires_explicit_charge(self):
        positives = [
            "H3O+", "OH-", "NH4+", "HCO3-", "CO3-2", "MEA+", "MEACOO-", "NA+", "CL-",
            "SO4-2", "CA2+", "H2PO4-", "HPO4--", "SO4--", "PO4---", "SO42-", "CO32-",
            "CA++", "FE+3",
        ]
        negatives = [
            "H", "K", "NA", "CL", "WATER", "+", "-", "2+", "H2O",
            "ACETO-01", "CHLOR-01", "ETHYL-01", "1-PRO-01", "C8H10-4", "C3H6O-1",
            "COMP-1", "CUT-2", "BUTEN-2",
        ]
        for value in positives:
            with self.subTest(positive=value):
                self.assertTrue(chem_kb._has_ion(value))
        for value in negatives:
            with self.subTest(negative=value):
                self.assertFalse(chem_kb._has_ion(value))

    def test_aspen_autogenerated_cids_do_not_trigger_electrolyte(self):
        result = self.engine.recommend_property_method([
            "ACETO-01", "CHLOR-01", "BENZE-01", "ACETONE", "CHLOROFORM", "BENZENE",
        ])
        self.assertNotEqual(result["family"], "electrolyte")
        self.assertNotEqual(result["recommended_method"], "ELECNRTL")


class ChemKBRetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = chem_kb.get_engine()

    def test_chinese_english_and_reference_retrieval(self):
        mixed = self.engine.search_rules(query="吸收塔 压降", block_type="RADFRAC", top_k=8)
        self.assertTrue(mixed)
        self.assertTrue(any(item["kind"] == "reference" and item["source_path"].startswith("references/") for item in mixed))
        english = self.engine.search_rules(query="HENRY-COMPS", top_k=8)
        self.assertTrue(any("HENRY" in item["text"].upper() for item in english))

    def test_all_418_cases_are_searchable(self):
        cases = self.engine.search_cases(top_k=500)
        self.assertEqual(len(cases), 418)
        self.assertEqual(len({case["id"] for case in cases}), 418)
        self.assertEqual(sum(case["kind"] == "reusable_case" for case in cases), 12)
        self.assertEqual(sum(case["kind"] == "example" for case in cases), 406)

    def test_reviewed_case_priority_and_copy_boundary(self):
        cases = self.engine.search_cases(components=["H2O", "MEA", "CO2"], blocks=["RADFRAC", "PUMP"], top_k=5)
        self.assertEqual(cases[0]["id"], "mea-industrial-loop")
        self.assertTrue(cases[0]["reusable_parts"])
        self.assertTrue(cases[0]["do_not_copy"])
        self.assertIn("RADFRAC", cases[0]["models"])

    def test_warm_query_latency_is_below_100_ms(self):
        self.engine.search_rules(query="吸收塔 压降", top_k=8)
        timings = []
        for _ in range(3):
            started = time.perf_counter()
            self.engine.search_rules(query="HENRY-COMPS", top_k=8)
            timings.append(time.perf_counter() - started)
        self.assertLess(sorted(timings)[1], 0.1)

    def test_irrelevant_reviewed_cases_do_not_pollute_results(self):
        matches = self.engine.search_cases(query="3phase", top_k=3)
        self.assertTrue(matches)
        self.assertEqual(matches[0]["kind"], "example")
        self.assertFalse(any(item["kind"] == "reusable_case" for item in matches))

    def test_reference_snippet_fallback_without_markdown(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = chem_kb.ChemKB(references_root=Path(directory).resolve())
            matches = engine.search_rules(query="HENRY-COMPS", top_k=8)
        self.assertTrue(any(item["kind"] == "reference" and item["text"] for item in matches))

    def test_reference_snippet_fallback_with_only_one_markdown(self):
        source = chem_kb.REFERENCES_ROOT
        retained = next(source.rglob("*.md"))
        with tempfile.TemporaryDirectory() as directory:
            references = Path(directory).resolve() / "references"
            target = references / retained.relative_to(source)
            target.parent.mkdir(parents=True)
            target.write_bytes(retained.read_bytes())
            engine = chem_kb.ChemKB(references_root=references)
            cached = engine.bundle["reference_index"]
            self.assertEqual(len(engine.reference_documents), len(cached))
            retained_path = f"references/{retained.relative_to(source).as_posix()}"
            self.assertTrue(any(item["source_path"] == retained_path for item in engine.reference_documents))
            fallback_paths = set()
            for cached in engine.bundle["reference_index"]:
                source_path = cached["source_path"]
                if source_path == retained_path:
                    continue
                topic = Path(source_path).stem
                matches = engine.search_rules(topic=topic, top_k=500)
                self.assertTrue(any(item["kind"] == "reference" and item["source_path"] == source_path for item in matches), source_path)
                fallback_paths.add(source_path)
            self.assertEqual(len(fallback_paths), 34)

    def test_cold_start_and_first_query_are_subsecond(self):
        started = time.perf_counter()
        engine = chem_kb.ChemKB()
        engine.search_rules(query="吸收塔 压降", top_k=8)
        self.assertLess(time.perf_counter() - started, 1.0)


class ChemKBAdvisoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = chem_kb.get_engine()

    def test_thermodynamic_mismatches_are_flagged(self):
        cases = [
            (process_spec(["H2O", "ETHANOL"], "PENG-ROB"), "PROPERTY_POLAR_EOS"),
            (process_spec(["ACETIC-ACID", "H2O"], "NRTL"), "PROPERTY_HOC"),
            (process_spec(["H2O", "BENZENE"], "PENG-ROB"), "INP014"),
            (process_spec(["H2O", "MEA", "CO2"], "NRTL"), "PROPERTY_ELECTROLYTE"),
        ]
        for spec, code in cases:
            with self.subTest(code=code):
                advisory = self.engine.advise_spec(spec)
                self.assertTrue(any(item["code"] == code and item["severity"] == "HIGH" for item in advisory["warnings"]))
                self.assertFalse(advisory["property_check"]["compatible"])

    def test_cycle_inert_accumulation_warning_for_liquid_only_outlet(self):
        advisory = self.engine.advise_spec(liquid_only_recycle_spec())
        self.assertTrue(any(item["code"] == "INERT_ACCUMULATION" and item["severity"] == "HIGH" for item in advisory["warnings"]))
        self.assertTrue(any(item["code"] == "INERT_ACCUMULATION" for item in advisory["topology_checks"]))

    def test_fsplit_branch_and_gas_port_are_potential_vents(self):
        split_advisory = self.engine.advise_spec(recycle_spec())
        self.assertFalse(any(item["code"] == "INERT_ACCUMULATION" for item in split_advisory["warnings"]))
        gas_spec = liquid_only_recycle_spec()
        gas_spec["connections"] = [
            {"from": "FEED", "to": "M1:IN1"},
            {"from": "M1:OUT", "to": "MIXED"},
            {"from": "MIXED", "to": "F1:IN"},
            {"from": "F1:VAP", "to": "PRODUCT"},
            {"from": "F1:LIQ", "to": "RECYCLE"},
            {"from": "RECYCLE", "to": "M1:IN2"},
        ]
        gas_advisory = self.engine.advise_spec(gas_spec)
        self.assertFalse(any(item["code"] == "INERT_ACCUMULATION" for item in gas_advisory["warnings"]))

    def test_golden_rplug_methanol_syngas_has_no_high_warning(self):
        from scripts.tests import test_flowsheet_builder as fixtures

        advisory = self.engine.advise_spec(fixtures.powerlaw_rplug_case())
        self.assertTrue(advisory["property_check"]["compatible"])
        self.assertEqual(advisory["property_check"]["family"], "high-pressure-syngas")
        self.assertFalse(any(item["severity"] == "HIGH" for item in advisory["warnings"]))

    def test_units_and_unknown_pressure(self):
        self.assertAlmostEqual(chem_kb._measurement({"value": 671.67, "unit": "R"}, "temperature"), 100.0)
        self.assertAlmostEqual(chem_kb._measurement({"value": 100, "unit": "PSIA"}, "pressure"), 6.89475729)
        self.assertAlmostEqual(chem_kb._measurement(373.15, "temperature"), 100.0)
        self.assertAlmostEqual(chem_kb._measurement(2.0, "pressure"), 2.0)
        spec = process_spec(["H2O", "ETHANOL"], "PENG-ROB")
        spec["streams"][0]["pressure"] = {"value": 1, "unit": "BARG"}
        spec["blocks"][0]["parameters"]["PRES"] = {"value": 1, "unit": "BARG"}
        barg = self.engine.advise_spec(spec)
        self.assertTrue(any(item["code"] == "UNIT_BARG_APPROX" for item in barg["warnings"]))
        unknown = process_spec(["H2O", "ETHANOL"], "PENG-ROB")
        unknown["streams"][0].pop("pressure")
        unknown["blocks"][0]["parameters"].pop("PRES")
        unknown_advisory = self.engine.advise_spec(unknown)
        self.assertIsNone(unknown_advisory["property_check"]["conditions"]["pres_bar_range"])
        self.assertFalse(any(item["code"] == "PROPERTY_POLAR_EOS" and item["severity"] == "HIGH" for item in unknown_advisory["warnings"]))

    def test_high_temperature_vapor_water_hydrocarbon_is_info_only(self):
        low = process_spec(["H2O", "BENZENE"], "PENG-ROB", temperature=298.15)
        low_advisory = self.engine.advise_spec(low)
        self.assertTrue(any(item["code"] == "INP014" and item["severity"] == "HIGH" for item in low_advisory["warnings"]))
        high = process_spec(["H2O", "BENZENE"], "PENG-ROB", temperature=473.15)
        high_advisory = self.engine.advise_spec(high)
        self.assertTrue(any(item["code"] == "INP014" and item["severity"] == "INFO" for item in high_advisory["warnings"]))
        self.assertFalse(any(item["code"] == "INP014" and item["severity"] == "HIGH" for item in high_advisory["warnings"]))
        vapor = process_spec(["H2O", "BENZENE"], "PENG-ROB", temperature=298.15)
        vapor["phases"] = ["V"]
        vapor_advisory = self.engine.advise_spec(vapor)
        self.assertFalse(any(item["code"] == "INP014" and item["severity"] == "HIGH" for item in vapor_advisory["warnings"]))

    def test_structured_settings_cannot_be_faked_by_assumptions(self):
        spec = process_spec(["H2O", "MEA", "CO2"], "ENRTL-RK")
        spec["assumptions"] = ["HENRY-COMPS and CHEMISTRY are mentioned only in prose"]
        advisory = self.engine.advise_spec(spec)
        self.assertTrue(any(item["code"] == "PROPERTY_ELECTROLYTE_REQUIRED" for item in advisory["warnings"]))
        spec["henry_components"] = ["CO2", "H2S"]
        spec["chemistry"] = "MEA-CHEM"
        configured = self.engine.advise_spec(spec)
        self.assertFalse(any(item["code"] == "PROPERTY_ELECTROLYTE_REQUIRED" for item in configured["warnings"]))

    def test_reaction_consumption_requires_binding_and_positive_conversion(self):
        unbound = liquid_only_recycle_spec()
        unbound["reactions"] = [{
            "id": "R-UNBOUND", "type": "POWERLAW",
            "reactions": [{"stoichiometry": {"N2": -1, "H2O": 1}}],
        }]
        self.assertTrue(any(item["code"] == "INERT_ACCUMULATION" for item in self.engine.advise_spec(unbound)["warnings"]))
        bound = copy.deepcopy(unbound)
        bound["blocks"].append({"id": "R1", "type": "RPLUG", "parameters": {"REACTION_SET": "R-UNBOUND"}})
        self.assertFalse(any(item["code"] == "INERT_ACCUMULATION" for item in self.engine.advise_spec(bound)["warnings"]))
        zero = liquid_only_recycle_spec()
        zero["blocks"].append({
            "id": "R1", "type": "RSTOIC",
            "parameters": {"STOIC": [{"N2": -1, "H2O": 1}], "CONV": [{"component": "N2", "fraction": 0}]},
        })
        self.assertTrue(any(item["code"] == "INERT_ACCUMULATION" for item in self.engine.advise_spec(zero)["warnings"]))
        positive = copy.deepcopy(zero)
        positive["blocks"][-1]["parameters"]["CONV"][0]["fraction"] = 0.5
        self.assertFalse(any(item["code"] == "INERT_ACCUMULATION" for item in self.engine.advise_spec(positive)["warnings"]))

    def test_partial_spec_fuzz_returns_structured_warning(self):
        fixtures = [
            {}, {"components": None, "blocks": None, "streams": None, "property_method": "NRTL"},
            {"components": ["H2O"], "blocks": None, "streams": None, "property_method": "NRTL"},
            {"components": ["H2O"], "blocks": [], "streams": [], "property_method": None},
        ]
        for spec in fixtures:
            with self.subTest(spec=spec):
                advisory = self.engine.advise_spec(spec)
                self.assertTrue(any(item["code"] == "SPEC_INCOMPLETE" for item in advisory["warnings"]))
                self.assertIn("property_check", advisory)

    def test_advisory_is_non_destructive_and_links_blocks(self):
        spec = process_spec(["H2O", "ETHANOL"], "PENG-ROB")
        spec["blocks"] = [
            {"id": "C1", "type": "RADFRAC"},
            {"id": "HX1", "type": "HEATX"},
            {"id": "R1", "type": "RPLUG"},
            {"id": "C2", "type": "RCSTR"},
        ]
        before = copy.deepcopy(spec)
        advisory = self.engine.advise_spec(spec)
        self.assertEqual(spec, before)
        self.assertEqual({item["block_type"] for item in advisory["block_pitfalls"]}, {"RADFRAC", "HEATX", "RPLUG", "RCSTR"})
        self.assertTrue(advisory["matched_rules"])
        self.assertTrue(advisory["reference_cases"])


class ChemKBBundleAndOfflineTests(unittest.TestCase):
    def test_bundle_is_deterministic_and_check_mode_is_clean(self):
        if not (ROOT / "scripts" / "build_chem_kb_bundle.py").is_file():
            self.skipTest("private knowledge compiler is not part of the clean-room repository")
        compiler = load_compiler()
        first = compiler.serialize_bundle(compiler.compile_bundle())
        second = compiler.serialize_bundle(compiler.compile_bundle())
        self.assertEqual(first, second)
        self.assertEqual(first, compiler.OUTPUT.read_bytes())
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "build_chem_kb_bundle.py"), "--check"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bundle_contract_and_path_hygiene(self):
        payload = chem_kb.BUNDLE_PATH.read_bytes()
        bundle = json.loads(payload)
        self.assertEqual(bundle["counts"], {"rules": 1477, "reusable_cases": 12, "example_catalog": 406, "examples_total": 418, "block_types": 73})
        self.assertEqual(len({rule["rule_id"] for rule in bundle["rules"]}), 1477)
        self.assertLess(len(payload), 1_500_000)
        self.assertNotIn(b"\r\n", payload)
        self.assertIsNone(re.search(rb"(?<![A-Za-z0-9])[A-Za-z]:[\\/]", payload))
        self.assertFalse(list((SKILL_ROOT / "assets").rglob("*.db")))
        self.assertFalse(list((SKILL_ROOT / "assets").rglob("*.sqlite")))
        self.assertFalse(any("tokens" in rule for rule in bundle["rules"]))
        self.assertNotIn(b'"tokens":', payload)
        self.assertNotIn(b"%USERPROFILE%", payload.upper())
        self.assertTrue(all(item.get("snippet") for item in bundle["reference_index"]))

    def test_bundle_uses_public_groups_and_neutral_paths(self):
        bundle = json.loads(chem_kb.BUNDLE_PATH.read_text(encoding="utf-8"))
        allowed_prefixes = ("aspen_v15_", "domain_")
        for rule in bundle["rules"]:
            with self.subTest(rule=rule["rule_id"]):
                self.assertTrue(rule["group_id"].startswith(allowed_prefixes))
                self.assertTrue(rule["source_path"].startswith("kb/topics/"))
                self.assertTrue(rule["source_path"].endswith(".json"))
        for case in bundle["reusable_cases"]:
            self.assertTrue(case["source_relative_path"].startswith("catalog/reusable/"))
        for example in bundle["example_catalog"]:
            self.assertTrue(example["relative_path"].startswith("catalog/"))
        payload = chem_kb.BUNDLE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("<" + "redacted" + ">", payload)
        self.assertEqual(len({rule["text"] for rule in bundle["rules"]}), 1477)
        self.assertEqual(len({case["source_relative_path"] for case in bundle["reusable_cases"]}), 12)
        self.assertEqual(len({item["relative_path"] for item in bundle["example_catalog"]}), 406)

    def test_apis_work_with_network_forbidden(self):
        engine = chem_kb.get_engine()
        with (
            patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")),
            patch.object(request, "urlopen", side_effect=AssertionError("network forbidden")),
        ):
            self.assertEqual(engine.recommend_property_method(["H2O", "ETHANOL"])["recommended_method"], "NRTL")
            self.assertTrue(engine.search_rules(query="distillation", top_k=3))
            self.assertTrue(engine.search_cases(components=["H2O", "MEA", "CO2"], top_k=1))

    def test_cli_recommend_and_flowsheet_advise(self):
        recommend = subprocess.run(
            [sys.executable, "-B", str(SCRIPT_DIR / "chem_kb.py"), "recommend-props", "--components", "H2O,ETHANOL", "--json"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(recommend.returncode, 0, recommend.stderr)
        self.assertEqual(json.loads(recommend.stdout.decode("utf-8"))["recommended_method"], "NRTL")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "spec.json"
            path.write_text(json.dumps(process_spec(["H2O", "ETHANOL"], "PENG-ROB")), encoding="utf-8")
            advise = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_DIR / "flowsheet_spec.py"), "advise", str(path), "--json"],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        self.assertEqual(advise.returncode, 0, advise.stderr)
        self.assertTrue(any(item["code"] == "PROPERTY_POLAR_EOS" for item in json.loads(advise.stdout.decode("utf-8"))["warnings"]))

    def test_advise_cli_rejects_invalid_and_empty_json_without_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, contents in (("invalid.json", "{not-json"), ("empty.json", "")):
                with self.subTest(name=name):
                    path = Path(directory).resolve() / name
                    path.write_text(contents, encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, "-B", str(SCRIPT_DIR / "flowsheet_spec.py"), "advise", str(path), "--json"],
                        cwd=ROOT,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn(b"Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
