from __future__ import annotations

import copy
import math
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import block_registry  # noqa: E402
import chem_kb  # noqa: E402
from flowsheet_builder import build_inp  # noqa: E402
from flowsheet_spec import SpecError, validate_spec  # noqa: E402
from inp_lint import lint_inp_text  # noqa: E402


def measurement(value, unit):
    return {"value": value, "unit": unit}


def shortcut_spec(block_type, parameters, *, components=("WATER", "ETHANOL")):
    spec = {
        "name": f"phase5a-{block_type.lower()}",
        "property_method": "NRTL",
        "components": list(components),
        "streams": [
            {
                "id": "FEED",
                "temperature": measurement(320, "K"),
                "pressure": measurement(1, "bar"),
                "flow": measurement(10, "kmol/hr"),
                "composition": {component: 1 / len(components) for component in components},
            },
            {"id": "DIST"},
            {"id": "BOT"},
        ],
        "blocks": [{"id": "C1", "type": block_type, "parameters": parameters}],
        "connections": [
            {"from": "FEED", "to": "C1:IN"},
            {"from": "C1:TOP", "to": "DIST"},
            {"from": "C1:BOTTOM", "to": "BOT"},
        ],
    }
    return spec


def dstwu_parameters(**updates):
    parameters = {
        "LIGHTKEY": "ETHANOL", "RECOVL": 0.95,
        "HEAVYKEY": "WATER", "RECOVH": 0.05,
        "PTOP": measurement(1, "bar"), "PBOT": measurement(2, "bar"),
        "NSTAGE": 20,
    }
    parameters.update(updates)
    return parameters


def distl_parameters(**updates):
    parameters = {
        "NSTAGE": 20, "FEED-LOC": 10, "RR": 2.0,
        "PTOP": measurement(1, "bar"), "PBOT": measurement(2, "bar"), "D:F": 0.5,
    }
    parameters.update(updates)
    return parameters


class Phase5APropertyAndShortcutTests(unittest.TestCase):
    def test_property_method_whitelist_has_28_shared_entries(self):
        expected = {
            "PENG-ROB", "SRK", "RK-SOAVE", "PR-BM", "PSRK", "LK-PLOCK",
            "NRTL", "NRTL-RK", "NRTL-HOC", "UNIQUAC", "UNIQ-RK", "UNIQ-HOC",
            "UNIFAC", "UNIFAC-LL", "ELECNRTL", "ENRTL-RK", "ENRTL-HF",
            "IDEAL", "STEAM-TA", "SR-POLAR", "BK10", "PITZER", "WILSON", "PRSM",
            "CHAO-SEA", "GRAYSON", "BWR-LS", "HYSPR",
        }
        self.assertEqual(block_registry.LEGAL_PROPERTY_METHODS, expected)
        self.assertIs(chem_kb.LEGAL_PROPERTY_METHODS, block_registry.LEGAL_PROPERTY_METHODS)
        self.assertTrue({"CHAO-SEA", "GRAYSON", "BWR-LS", "HYSPR"} <= block_registry.PETROLEUM_EOS_METHODS)
        self.assertEqual(len(block_registry.ALLOWED_BLOCK_TYPES), 25)

    def test_new_property_methods_validate_as_global_and_block_methods(self):
        for method in ("CHAO-SEA", "GRAYSON", "BWR-LS", "HYSPR"):
            with self.subTest(method=method):
                spec = shortcut_spec("DSTWU", dstwu_parameters())
                spec["property_method"] = method
                spec["blocks"][0]["property_method"] = method
                self.assertEqual(validate_spec(spec), [])

    def test_dstwu_nstage_positive_and_negative_rr_render_cleanly(self):
        positive_rr = dstwu_parameters()
        positive_rr.pop("NSTAGE")
        positive_rr["RR"] = 1.8
        cases = [
            (dstwu_parameters(), "NSTAGE=20"),
            (positive_rr, "RR=1.8 OPT-NTRR=RR"),
        ]
        for parameters, fragment in cases:
            with self.subTest(fragment=fragment):
                spec = shortcut_spec("DSTWU", parameters)
                self.assertEqual(validate_spec(spec), [])
                text = build_inp(spec)
                self.assertIn(fragment, text)
                self.assertIn("BLOCK C1 IN=FEED OUT=DIST BOT", text)
                self.assertEqual(lint_inp_text(text), [])
        spec = shortcut_spec("DSTWU", {key: value for key, value in dstwu_parameters().items() if key != "NSTAGE"} | {"RR": -1.2})
        text = build_inp(spec)
        self.assertIn("RR=-1.2 OPT-NTRR=RR", text)

    def test_dstwu_rejects_mutual_exclusion_rr_and_recovery_boundaries(self):
        invalid = [
            (dstwu_parameters(RR=1.5), "requires exactly one of NSTAGE or RR"),
            ({key: value for key, value in dstwu_parameters().items() if key != "NSTAGE"}, "requires exactly one of NSTAGE or RR"),
            ({**{key: value for key, value in dstwu_parameters().items() if key != "NSTAGE"}, "RR": 0}, "RR must be > 0 or < -1"),
            ({**{key: value for key, value in dstwu_parameters().items() if key != "NSTAGE"}, "RR": -1}, "RR must be > 0 or < -1"),
            (dstwu_parameters(RECOVL=0), "RECOVL must be between 0 and 1"),
            (dstwu_parameters(RECOVL=1), "RECOVL must be between 0 and 1"),
            (dstwu_parameters(RECOVH=-0.1), "RECOVH must satisfy"),
            (dstwu_parameters(RECOVH=0.95), "RECOVH must satisfy"),
            (dstwu_parameters(LIGHTKEY="WATER"), "LIGHTKEY and HEAVYKEY must differ"),
            (dstwu_parameters(PTOP=measurement(3, "bar"), PBOT=measurement(2, "bar")), "requires 0 < PTOP <= PBOT"),
        ]
        for parameters, expected in invalid:
            with self.subTest(parameters=parameters):
                self.assertTrue(any(expected in error for error in validate_spec(shortcut_spec("DSTWU", parameters))))

    def test_distl_alias_and_boundaries(self):
        for key in ("D:F", "D_OVER_F"):
            with self.subTest(key=key):
                parameters = distl_parameters()
                parameters[key] = parameters.pop("D:F")
                spec = shortcut_spec("DISTL", parameters)
                self.assertEqual(validate_spec(spec), [])
                self.assertIn("D:F=0.5", build_inp(spec))
        invalid = [
            (distl_parameters(NSTAGE=2), "NSTAGE must be an integer >= 3"),
            (distl_parameters(**{"FEED-LOC": 1}), "FEED-LOC must satisfy"),
            (distl_parameters(**{"FEED-LOC": 20}), "FEED-LOC must satisfy"),
            (distl_parameters(RR=0), "RR must be > 0"),
            (distl_parameters(D_F=0.5), "unsupported parameter"),
            (distl_parameters(**{"D:F": 0}), "D:F must be between 0 and 1"),
            (distl_parameters(**{"D:F": 1}), "D:F must be between 0 and 1"),
            (distl_parameters(PTOP=measurement(3, "bar")), "requires 0 < PTOP <= PBOT"),
        ]
        for parameters, expected in invalid:
            with self.subTest(parameters=parameters):
                self.assertTrue(any(expected in error for error in validate_spec(shortcut_spec("DISTL", parameters))))
        parameters = distl_parameters()
        parameters["D_OVER_F"] = parameters.pop("D:F")
        self.assertEqual(validate_spec(shortcut_spec("DISTL", parameters)), [])

    def test_shortcut_column_advisory_is_info(self):
        advisory = chem_kb.advise_spec(shortcut_spec("DSTWU", dstwu_parameters()))
        warnings = [item for item in advisory["warnings"] if item["code"] == "SHORTCUT_COLUMN"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["severity"], "INFO")
        self.assertIn("RADFRAC", warnings[0]["message"])


def petroleum_spec():
    return {
        "name": "phase5a-petroleum",
        "property_method": "BK10",
        "components": ["WATER"],
        "pseudocomponents": [
            {"id": "PC40", "nbp": measurement(220, "C"), "mw": 180, "api": 35},
            {"id": "PC47", "nbp": measurement(400, "C"), "mw": 300},
        ],
        "assays": [{
            "id": "OIL1",
            "curve_type": "TBPLV",
            "api": 32,
            "distillation_curve": [
                {"pct": 0, "temp": measurement(300, "K")},
                {"pct": 50, "temp": measurement(500, "K")},
                {"pct": 100, "temp": measurement(700, "K")},
            ],
            "api_curve": [{"pct": 0, "api": 40}, {"pct": 100, "api": 25}],
            "light_ends": {"WATER": 0.05},
            "cut_ranges": {"lower_temp": measurement(300, "K"), "upper_temp": measurement(700, "K"), "increment": measurement(50, "K")},
        }],
        "assay_blends": [{
            "id": "MIX1",
            "assays": {"OIL1": 1.0},
            "cut_ranges": {"lower_temp": measurement(350, "K"), "upper_temp": measurement(650, "K"), "increment": measurement(25, "C")},
        }],
        "streams": [{
            "id": "FEED",
            "temperature": measurement(350, "K"),
            "pressure": measurement(1, "bar"),
            "flow": measurement(10, "kmol/hr"),
            "composition": {"WATER": 0.1, "PC40": 0.2, "OIL1": 0.3, "MIX1": 0.4},
        }, {"id": "PRODUCT"}],
        "blocks": [{"id": "H1", "type": "HEATER", "parameters": {"TEMP": measurement(360, "K"), "PRES": measurement(1, "bar")}}],
        "connections": [{"from": "FEED", "to": "H1:IN"}, {"from": "H1:OUT", "to": "PRODUCT"}],
    }


def flow_basis_spec(basis, flow):
    fraction = basis.endswith("FRAC")
    composition = {"WATER": 0.4, "ETHANOL": 0.6} if fraction else {"WATER": flow["value"] * 0.4, "ETHANOL": flow["value"] * 0.6}
    return {
        "name": "phase5a-flow-basis",
        "property_method": "NRTL",
        "components": ["WATER", "ETHANOL"],
        "streams": [{
            "id": "FEED", "temperature": measurement(300, "K"), "pressure": measurement(1, "bar"),
            "flow": flow, "composition_basis": basis, "composition": composition,
        }, {"id": "PRODUCT"}],
        "blocks": [{"id": "H1", "type": "HEATER", "parameters": {"TEMP": measurement(310, "K"), "PRES": measurement(1, "bar")}}],
        "connections": [{"from": "FEED", "to": "H1:IN"}, {"from": "H1:OUT", "to": "PRODUCT"}],
    }


class Phase5APetroleumAndFlowTests(unittest.TestCase):
    def test_explicit_pseudocomponents_assay_blend_and_component_whitelist(self):
        spec = petroleum_spec()
        self.assertEqual(validate_spec(spec), [])
        text = build_inp(spec)
        self.assertIn("PC40 PC40 PSEUDO", text)
        self.assertIn("PC47 PC47 PSEUDO", text)
        self.assertIn("PSEUDOS\n    PC-DEF PCID=PC40 NBP=493.15 MW=180 API=35 /", text)
        self.assertIn("PC-DEF PCID=PC47 NBP=673.15 MW=300", text)
        self.assertIn("OIL1 OIL1 ASSAY", text)
        self.assertIn("MIX1 MIX1 BLEND", text)
        self.assertIn("ASSAY OIL1\n    ASSAY-DATA API=32", text)
        self.assertIn("DIST-CURVE TBPLV 0 300 / 50 500 / 100 700", text)
        self.assertIn("GRAV-CURVE API 0 40 / 100 25", text)
        self.assertIn("LIGHT-ENDS WATER 0.05", text)
        self.assertIn("BLEND MIX1\n    ASSAYS OIL1 1", text)
        self.assertIn("PC-CALC", text)
        self.assertIn("MOLE-FRAC WATER 0.1 / PC40 0.2 / OIL1 0.3 / MIX1 0.4", text)
        self.assertEqual(lint_inp_text(text), [])

    def test_pseudocomponent_c47_shape_needs_no_api(self):
        spec = petroleum_spec()
        spec["pseudocomponents"] = [{"id": "C47", "nbp": measurement(673.15, "K"), "mw": 300}]
        spec["streams"][0]["composition"] = {"WATER": 0.5, "C47": 0.5}
        self.assertEqual(validate_spec(spec), [])
        text = build_inp(spec)
        self.assertIn("C47 C47 PSEUDO", text)
        self.assertIn("PC-DEF PCID=C47 NBP=673.15 MW=300", text)

    def test_petroleum_validation_rejects_bad_ids_properties_curves_and_blends(self):
        cases = []
        spec = petroleum_spec(); spec["pseudocomponents"][0].pop("nbp"); cases.append((spec, "nbp must convert"))
        spec = petroleum_spec(); spec["pseudocomponents"][0].pop("mw"); spec["pseudocomponents"][0].pop("api"); cases.append((spec, "requires at least one of mw, api, or sg"))
        spec = petroleum_spec(); spec["pseudocomponents"][0]["id"] = "WATER"; cases.append((spec, "duplicate component/assay/blend id"))
        spec = petroleum_spec(); spec["assays"][0]["distillation_curve"][1]["pct"] = 0; cases.append((spec, "percentages must be strictly increasing"))
        spec = petroleum_spec(); spec["assays"][0]["distillation_curve"][1]["temp"] = measurement(300, "K"); cases.append((spec, "values must be strictly increasing"))
        spec = petroleum_spec(); spec["assays"][0]["light_ends"] = {"WATER": 1}; cases.append((spec, "must sum to less than 1"))
        spec = petroleum_spec(); spec["assay_blends"][0]["assays"] = {"OIL1": 0.8}; cases.append((spec, "weights must sum to 1"))
        spec = petroleum_spec(); spec["assay_blends"][0]["assays"] = {"UNKNOWN": 1}; cases.append((spec, "references unknown assay"))
        for index, (spec, expected) in enumerate(cases):
            with self.subTest(case=index):
                self.assertTrue(any(expected in error for error in validate_spec(spec)))

    def test_all_six_composition_bases_render_expected_flow_keys(self):
        cases = [
            ("MOLE-FRAC", measurement(10, "kmol/hr"), "MOLE-FLOW=10"),
            ("MOLE-FLOW", measurement(10, "kmol/hr"), "MOLE-FLOW=10"),
            ("MASS-FRAC", measurement(10, "kg/hr"), "MASS-FLOW=10"),
            ("MASS-FLOW", measurement(10, "kg/hr"), "MASS-FLOW=10"),
            ("STDVOL-FRAC", measurement(10, "cum/hr"), "STDVOL-FLOW=10 <cum/hr>"),
            ("STDVOL-FLOW", measurement(10, "cum/hr"), "STDVOL-FLOW=10 <cum/hr>"),
        ]
        for basis, flow, fragment in cases:
            with self.subTest(basis=basis):
                spec = flow_basis_spec(basis, flow)
                self.assertEqual(validate_spec(spec), [])
                text = build_inp(spec)
                self.assertIn(fragment, text)
                self.assertIn(f"    {basis} ", text)
                self.assertEqual(lint_inp_text(text), [])

    def test_standard_volume_flow_units_convert_to_cum_per_hour(self):
        cases = [
            (measurement(1, "cum/s"), "3600"),
            (measurement(10, "l/min"), "0.6"),
            (measurement(100, "bbl/day"), "0.6624470622"),
        ]
        for flow, expected in cases:
            with self.subTest(flow=flow):
                text = build_inp(flow_basis_spec("STDVOL-FLOW", flow))
                self.assertIn(f"STDVOL-FLOW={expected} <cum/hr>", text)

    def test_flow_composition_scales_with_total_flow_unit_conversion(self):
        cases = [
            ("MOLE-FLOW", measurement(1, "kmol/s"), 3600.0, "MOLE-FLOW WATER 1440 / ETHANOL 2160"),
            ("MASS-FLOW", measurement(1, "kg/s"), 3600.0, "MASS-FLOW WATER 1440 / ETHANOL 2160"),
            ("STDVOL-FLOW", measurement(100, "bbl/day"), 0.6624470622, "STDVOL-FLOW WATER 0.26497882488 / ETHANOL 0.39746823732"),
        ]
        for basis, flow, expected_total, expected_components in cases:
            with self.subTest(basis=basis):
                spec = flow_basis_spec(basis, flow)
                self.assertEqual(validate_spec(spec), [])
                text = build_inp(spec)
                self.assertIn(expected_components, text)
                component_line = next(line for line in text.splitlines() if line.strip().startswith(basis + " "))
                values = []
                for token in component_line.strip().split()[1:]:
                    try:
                        values.append(float(token))
                    except ValueError:
                        pass
                self.assertTrue(math.isclose(math.fsum(values), expected_total, rel_tol=1e-9, abs_tol=1e-9))

    def test_petroleum_extensions_recommend_petroleum_fraction_family(self):
        recommendation = chem_kb.advise_spec(petroleum_spec())["property_check"]
        self.assertEqual(recommendation["family"], "petroleum-fraction")
        self.assertEqual(recommendation["recommended_method"], "BK10")
        self.assertEqual(
            [item["method"] for item in recommendation["candidates"]],
            ["BK10", "PENG-ROB", "GRAYSON", "CHAO-SEA"],
        )


def radfrac_reacdist_spec():
    return {
        "name": "phase5a-tame-reactive-distillation",
        "property_method": "NRTL",
        "components": ["MEOH", "IBUTENE", "TAME", "WATER"],
        "streams": [
            {
                "id": "FEED", "temperature": measurement(330, "K"), "pressure": measurement(1, "bar"),
                "flow": measurement(10, "kmol/hr"),
                "composition": {"MEOH": 0.25, "IBUTENE": 0.25, "TAME": 0.1, "WATER": 0.4},
            },
            {"id": "DIST"}, {"id": "BOT"},
        ],
        "blocks": [{
            "id": "C1", "type": "RADFRAC",
            "parameters": {
                "NSTAGE": 20, "ALGORITHM": "STANDARD", "MAXOL": 100,
                "CONDENSER": "TOTAL", "REBOILER": "KETTLE",
                "FEEDS": [{"stream": "FEED", "stage": 10}],
                "PRODUCTS": [{"stream": "DIST", "stage": 1, "phase": "L"}, {"stream": "BOT", "stage": 20, "phase": "L"}],
                "PRESSURE": [{"stage": 1, "value": 1, "unit": "bar"}, {"stage": 20, "value": 2, "unit": "bar"}],
                "COL-SPECS": {"D:F": 0.5, "MOLE-RR": 2},
                "REAC-STAGES": [{"stage1": 5, "stage2": 15, "reaction_set": "TAME-RXN"}],
                "HOLD-UP": [{"stage1": 5, "stage2": 15, "basis": "VOL", "value": measurement(0.3, "m3")}],
            },
        }],
        "connections": [
            {"from": "FEED", "to": "C1:IN"},
            {"from": "C1:DIST", "to": "DIST"},
            {"from": "C1:BOT", "to": "BOT"},
        ],
        "reactions": [{
            "id": "TAME-RXN", "type": "REAC-DIST",
            "reactions": [{
                "reaction_type": "KINETIC", "phase": "L", "concentration_basis": "MOLARITY",
                "stoichiometry": {"MEOH": -1, "IBUTENE": -1, "TAME": 1},
                "exponents": {"MEOH": 1, "IBUTENE": 1, "TAME": 0},
                "pre_exponential": 1.9e8,
                "activation_energy": measurement(60, "MJ/kmol"),
            }],
        }],
    }


class Phase5AReactiveDistillationTests(unittest.TestCase):
    def test_tame_kinetic_reactive_distillation_renders_clean_inp(self):
        spec = radfrac_reacdist_spec()
        self.assertEqual(validate_spec(spec), [])
        text = build_inp(spec)
        self.assertIn("REACTIONS TAME-RXN REAC-DIST", text)
        self.assertIn("REAC-DATA 1 PHASE=L CBASIS=MOLARITY", text)
        self.assertIn("RATE-CON 1 PRE-EXP=190000000 ACT-ENERGY=60000000", text)
        self.assertIn("REAC-STAGES 5 15 TAME-RXN", text)
        self.assertIn("HOLD-UP 5 15 VOL=0.3 <cum>", text)
        self.assertNotRegex(text, r"<[0-9]+>")
        self.assertEqual(lint_inp_text(text), [])

    def test_mass_holdup_compiles_with_si_mass_units(self):
        cases = [
            (measurement(100, "kg"), "100"),
            (measurement(100000, "g"), "100"),
            (measurement(0.1, "t"), "100"),
            (measurement(220.462262185, "lb"), "100"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                spec = radfrac_reacdist_spec()
                spec["blocks"][0]["parameters"]["HOLD-UP"] = [{
                    "stage1": 5, "stage2": 15, "basis": "MASS", "value": value,
                }]
                self.assertEqual(validate_spec(spec), [])
                text = build_inp(spec)
                mass_token = next(token for token in text.split() if token.startswith("MASS="))
                self.assertAlmostEqual(float(mass_token.split("=", 1)[1]), float(expected), places=8)
                self.assertEqual(lint_inp_text(text), [])

    def test_equil_reaction_requires_valid_equilibrium_dictionary(self):
        spec = radfrac_reacdist_spec()
        spec["blocks"][0]["parameters"].pop("HOLD-UP")
        reaction = spec["reactions"][0]["reactions"][0]
        for key in ("reaction_type", "exponents", "pre_exponential", "activation_energy"):
            reaction.pop(key)
        reaction["reaction_type"] = "EQUIL"
        self.assertTrue(any("equilibrium is required for EQUIL" in error for error in validate_spec(spec)))
        reaction["equilibrium"] = {"A": 1, "B": 0, "C": 0}
        self.assertTrue(any("equilibrium.D must be present and finite" in error for error in validate_spec(spec)))
        reaction["equilibrium"]["D"] = 0
        self.assertEqual(validate_spec(spec), [])

    def test_kinetic_reaction_requires_complete_holdup_coverage(self):
        spec = radfrac_reacdist_spec()
        spec["blocks"][0]["parameters"]["HOLD-UP"] = [{"stage1": 5, "stage2": 10, "basis": "VOL", "value": measurement(0.3, "m3")}]
        self.assertTrue(any("HOLD-UP coverage" in error for error in validate_spec(spec)))
        spec["blocks"][0]["parameters"].pop("HOLD-UP")
        self.assertTrue(any("HOLD-UP coverage" in error for error in validate_spec(spec)))

    def test_reacdist_reference_and_holdup_contract_errors(self):
        spec = radfrac_reacdist_spec()
        spec["blocks"][0]["parameters"]["REAC-STAGES"][0]["reaction_set"] = "UNKNOWN"
        self.assertTrue(any("unknown REAC-DIST" in error for error in validate_spec(spec)))
        spec = radfrac_reacdist_spec()
        spec["blocks"][0]["parameters"]["HOLDUP"] = spec["blocks"][0]["parameters"].pop("HOLD-UP")
        self.assertTrue(any("unsupported parameter" in error for error in validate_spec(spec)))
        spec = radfrac_reacdist_spec()
        spec["blocks"][0]["parameters"]["HOLD-UP"][0]["basis"] = "BAD"
        self.assertTrue(any("basis must be VOL or MASS" in error for error in validate_spec(spec)))

    def test_equilibrium_reacdist_does_not_require_holdup(self):
        spec = radfrac_reacdist_spec()
        spec["blocks"][0]["parameters"].pop("HOLD-UP")
        reaction = spec["reactions"][0]["reactions"][0]
        for key in ("reaction_type", "exponents", "pre_exponential", "activation_energy"):
            reaction.pop(key)
        reaction["reaction_type"] = "EQUIL"
        reaction["equilibrium"] = {"A": 1, "B": 0, "C": 0, "D": 0}
        self.assertEqual(validate_spec(spec), [])
        text = build_inp(spec)
        self.assertIn("K-STOIC 1 A=1 B=0 C=0 D=0", text)
        self.assertEqual(lint_inp_text(text), [])


class Phase5ALintTests(unittest.TestCase):
    @staticmethod
    def codes(text):
        return {issue.code for issue in lint_inp_text(text)}

    @staticmethod
    def messages(text, code):
        return [issue.message for issue in lint_inp_text(text) if issue.code == code]

    def test_inp016_dstwu_positive_and_negative_cases(self):
        valid = """
BLOCK C1 DSTWU
  PARAM LIGHTKEY=ETHANOL RECOVL=0.95 HEAVYKEY=WATER RECOVH=0.05 PTOP=1 PBOT=2 NSTAGE=20
"""
        self.assertEqual(self.codes(valid), set())
        invalid = [
            (valid.replace("NSTAGE=20", "NSTAGE=20 RR=1.5"), "requires exactly one of NSTAGE or RR"),
            (valid.replace(" NSTAGE=20", ""), "requires exactly one of NSTAGE or RR"),
            (valid.replace("NSTAGE=20", "RR=-1"), "RR must be > 0 or < -1"),
            (valid.replace("NSTAGE=20", "RR=0"), "RR must be > 0 or < -1"),
            (valid.replace("NSTAGE=20", "NSTAGE=2.5"), "NSTAGE must be an integer >= 2"),
            (valid.replace("NSTAGE=20", "NSTAGE=1"), "NSTAGE must be an integer >= 2"),
            (valid.replace(" LIGHTKEY=ETHANOL", ""), "DSTWU requires LIGHTKEY"),
            (valid.replace("PTOP=1 PBOT=2", "PTOP=3 PBOT=2"), "PTOP must not exceed PBOT"),
            (valid.replace("RECOVL=0.95", "RECOVL=1"), "RECOVL must be between 0 and 1"),
            (valid.replace("RECOVH=0.05", "RECOVH=0.95"), "RECOVH must satisfy"),
        ]
        for text, expected in invalid:
            with self.subTest(text=text):
                self.assertTrue(any(expected in message for message in self.messages(text, "INP016")))

    def test_inp017_distl_positive_and_negative_cases(self):
        valid = """
BLOCK C1 DISTL
  PARAM NSTAGE=20 FEED-LOC=10 RR=2 PTOP=1 PBOT=2 D:F=0.5
"""
        self.assertEqual(self.codes(valid), set())
        invalid = [
            (valid.replace(" D:F=0.5", ""), "DISTL requires D:F"),
            (valid.replace(" NSTAGE=20", ""), "DISTL requires NSTAGE"),
            (valid.replace("NSTAGE=20", "NSTAGE=20.5"), "NSTAGE must be an integer >= 3"),
            (valid.replace("NSTAGE=20", "NSTAGE=2"), "NSTAGE must be an integer >= 3"),
            (valid.replace("FEED-LOC=10", "FEED-LOC=10.5"), "FEED-LOC must be an integer"),
            (valid.replace("FEED-LOC=10", "FEED-LOC=1"), "FEED-LOC must satisfy"),
            (valid.replace("FEED-LOC=10", "FEED-LOC=20"), "FEED-LOC must satisfy"),
            (valid.replace("RR=2", "RR=0"), "RR must be > 0"),
            (valid.replace("D:F=0.5", "D:F=1"), "D:F must be between 0 and 1"),
            (valid.replace("PTOP=1 PBOT=2", "PTOP=3 PBOT=2"), "PTOP must not exceed PBOT"),
        ]
        for text, expected in invalid:
            with self.subTest(text=text):
                self.assertTrue(any(expected in message for message in self.messages(text, "INP017")))

    def test_inp020_reactive_distillation_holdup_and_typo(self):
        valid = """
REACTIONS R1 REAC-DIST
  REAC-DATA 1 PHASE=L CBASIS=MOLARITY
  RATE-CON 1 PRE-EXP=1 ACT-ENERGY=1
  STOIC 1 MIXED A -1 / B 1
BLOCK C1 RADFRAC
  REAC-STAGES 2 4 R1
  HOLD-UP 2 4 VOL=0.3 <cum>
"""
        self.assertEqual(self.codes(valid), set())
        missing = valid.replace("  HOLD-UP 2 4 VOL=0.3 <cum>\n", "")
        self.assertTrue(any("lacks HOLD-UP coverage for stages [2, 3, 4]" in message for message in self.messages(missing, "INP020")))
        self.assertTrue(any("uses HOLD-UP, not HOLDUP" in message for message in self.messages(valid.replace("HOLD-UP", "HOLDUP"), "INP020")))

    def test_inp020_accepts_v15_key_value_stage_ranges_and_reactype(self):
        valid = """
REACTIONS R1 REAC-DIST
  REAC-DATA 1 REACTYPE=KINETIC PRE-EXP=1 ACT-ENERGY=1
BLOCK C1 RADFRAC
  REAC-STAGES REAC-STAGE1=7 REAC-STAGE2=23 REACID="R1"
  HOLD-UP HOLD-STAGE1=7 HOLD-STAGE2=23 VOL=0.3 <cum>
"""
        self.assertEqual(self.codes(valid), set())
        partial = valid.replace("HOLD-STAGE2=23", "HOLD-STAGE2=10")
        self.assertTrue(any("lacks HOLD-UP coverage for stages [11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23]" in message for message in self.messages(partial, "INP020")))

    def test_inp021_pseudos_and_assay_curves(self):
        valid = """
COMPONENTS
  PC40 PC40 PSEUDO
  OIL1 OIL1 ASSAY
  CRUDE CRUDE BLEND
PSEUDOS
PC-DEF PCID=PC40 NBP=493.15 MW=180 API=35
ASSAY OIL1
ASSAY-DATA API=32
DIST-CURVE TBPLV 0 300 / 50 500 / 100 700
BLEND CRUDE
ASSAYS OIL1 1
PC-CALC
"""
        self.assertEqual(self.codes(valid), set())
        cases = [
            (valid.replace(" NBP=493.15", ""), "PSEUDOS entries require NBP"),
            (valid.replace("  PC40 PC40 PSEUDO\n", ""), "must also be declared in COMPONENTS with type PSEUDO"),
            (valid.replace("  OIL1 OIL1 ASSAY\n", ""), "must be declared in COMPONENTS with type ASSAY"),
            (valid.replace("  CRUDE CRUDE BLEND\n", ""), "must be declared in COMPONENTS with type BLEND"),
            (valid.replace("ASSAYS OIL1 1", "ASSAYS UNKNOWN 1"), "references undefined assay UNKNOWN"),
            (valid.replace("0 300 / 50 500", "0 300 / 0 500"), "percentages must be strictly increasing"),
            (valid.replace("0 300 / 50 500", "0 300 / 50 300"), "temperatures must be strictly increasing"),
        ]
        for text, expected in cases:
            with self.subTest(expected=expected):
                self.assertTrue(any(expected in message for message in self.messages(text, "INP021")))

    def test_inp015_calculator_order_rule_is_unchanged(self):
        text = """
DATABANKS 'APV150 ASPENPCD'
COMPONENTS
  WATER H2O
PROPERTIES NRTL
SOLVE
  RUN-MODE MODE=SIM
FLOWSHEET
"""
        self.assertEqual(self.codes(text), set())
        misplaced = text.replace("SOLVE\n  RUN-MODE MODE=SIM\nFLOWSHEET", "FLOWSHEET\nSOLVE\n  RUN-MODE MODE=SIM")
        self.assertIn("INP015", self.codes(misplaced))


if __name__ == "__main__":
    unittest.main()
