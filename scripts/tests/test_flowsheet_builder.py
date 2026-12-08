from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
BUILDER_SCRIPT = SCRIPT_DIR / "flowsheet_builder.py"
try:
    MODULE_SPEC = importlib.util.spec_from_file_location("flowsheet_builder", BUILDER_SCRIPT)
    assert MODULE_SPEC and MODULE_SPEC.loader
    flowsheet_builder = importlib.util.module_from_spec(MODULE_SPEC)
    MODULE_SPEC.loader.exec_module(flowsheet_builder)
except FileNotFoundError:
    flowsheet_builder = None


def measurement(value, unit):
    return {"value": value, "unit": unit}


def feed(stream_id="FEED", components=("WATER", "ETHANOL")):
    return {
        "id": stream_id,
        "role": "feed",
        "temperature": measurement(300, "K"),
        "pressure": measurement(1, "bar"),
        "flow": measurement(10, "kmol/hr"),
        "composition": {component: 1 / len(components) for component in components},
    }


def heater_spec():
    return {
        "name": "heater-contract",
        "property_method": "PENG-ROB",
        "components": ["WATER", "ETHANOL"],
        "streams": [feed(), {"id": "PRODUCT", "role": "product"}],
        "blocks": [{
            "id": "H1",
            "type": "HEATER",
            "parameters": {"TEMP": 350, "PRES": 1},
        }],
        "connections": [
            {"from": "FEED", "to": "H1:IN"},
            {"from": "H1:OUT", "to": "PRODUCT"},
        ],
        "results": [{
            "path": r"\Data\Streams\PRODUCT\Output\RES_TEMP",
            "unit": "K",
            "comparator": "==",
            "value": 350,
            "tolerance": 0.1,
            "required": True,
        }],
    }


def rstoic_flash_spec():
    return {
        "name": "rstoic-flash-contract",
        "property_method": "PENG-ROB",
        "components": ["CH4", "H2O", "CO", "H2"],
        "streams": [
            {
                "id": "FEED",
                "role": "feed",
                "temperature": measurement(700, "K"),
                "pressure": measurement(1, "bar"),
                "flow": measurement(10, "kmol/hr"),
                "composition": {"CH4": 0.5, "H2O": 0.5},
            },
            {"id": "RXOUT", "role": "intermediate"},
            {"id": "VAP", "role": "product"},
            {"id": "LIQ", "role": "product"},
        ],
        "blocks": [
            {
                "id": "R1",
                "type": "RSTOIC",
                "parameters": {
                    "TEMP": 700,
                    "PRES": 1,
                    "STOIC": [{"CH4": -1, "H2O": -1, "CO": 1, "H2": 3}],
                    "CONV": [{"component": "CH4", "fraction": 0.5}],
                },
            },
            {
                "id": "F1",
                "type": "FLASH2",
                "parameters": {"TEMP": 350, "PRES": 1},
            },
        ],
        "connections": [
            {"from": "FEED", "to": "R1:IN"},
            {"from": "R1:OUT", "to": "RXOUT"},
            {"from": "RXOUT", "to": "F1:FEED"},
            {"from": "F1:VAP", "to": "VAP"},
            {"from": "F1:LIQ", "to": "LIQ"},
        ],
    }


def mixer_split_spec():
    spec = {
        "name": "mixer-split-contract",
        "property_method": "PENG-ROB",
        "components": ["WATER", "ETHANOL"],
        "streams": [
            feed("F1"),
            feed("F2"),
            {"id": "MIXED", "role": "intermediate"},
            {"id": "P1", "role": "product"},
            {"id": "P2", "role": "product"},
        ],
        "blocks": [
            {"id": "M1", "type": "MIXER"},
            {
                "id": "S1",
                "type": "FSPLIT",
                "parameters": {"MOLE-FRAC": {"P1": 0.6}},
            },
        ],
        "connections": [
            {"from": "F1", "to": "M1:IN1"},
            {"from": "F2", "to": "M1:IN2"},
            {"from": "M1:OUT", "to": "MIXED"},
            {"from": "MIXED", "to": "S1:IN"},
            {"from": "S1:OUT1", "to": "P1"},
            {"from": "S1:OUT2", "to": "P2"},
        ],
    }
    spec["streams"][0]["composition"] = {"WATER": 1.0}
    spec["streams"][1]["composition"] = {"ETHANOL": 1.0}
    return spec


def design_spec_case():
    spec = heater_spec()
    spec["design_specs"] = [{
        "id": "DS1",
        "defines": [{
            "name": "TOUT",
            "type": "TEMP",
            "stream": "PRODUCT",
            "substream": "MIXED",
        }],
        "expression": "TOUT",
        "target": 350,
        "tolerance": 0.0001,
        "vary": {
            "kind": "BLOCK-VAR",
            "block": "H1",
            "sentence": "PARAM",
            "variable": "TEMP",
        },
        "limits": [300, 400],
        "residual": {
            "path": "report:design-spec:DS1:error",
            "unit": "-",
            "comparator": "<=",
            "value": 0.000001,
            "tolerance": 0,
            "required": True,
        },
    }]
    return spec


def recycle_case():
    return {
        "name": "tear-contract",
        "property_method": "PENG-ROB",
        "components": ["WATER", "ETHANOL"],
        "streams": [
            feed(),
            {"id": "S1", "role": "intermediate"},
            {"id": "PRODUCT", "role": "product"},
            {
                "id": "RECYCLE",
                "role": "tear",
                "temperature": measurement(310, "K"),
                "pressure": measurement(1, "bar"),
                "flow": measurement(10, "kmol/hr"),
                "composition_basis": "MOLE-FLOW",
                "composition": {"WATER": 5, "ETHANOL": 5},
            },
        ],
        "blocks": [
            {"id": "MIX", "type": "MIXER"},
            {"id": "SPLIT", "type": "FSPLIT", "parameters": {"MOLE-FRAC": {"PRODUCT": 0.5}}},
        ],
        "connections": [
            {"from": "FEED", "to": "MIX:IN1"},
            {"from": "MIX:OUT", "to": "S1"},
            {"from": "S1", "to": "SPLIT:IN"},
            {"from": "SPLIT:OUT1", "to": "PRODUCT"},
            {"from": "SPLIT:OUT2", "to": "RECYCLE"},
            {"from": "RECYCLE", "to": "MIX:IN2"},
        ],
        "recycle": {
            "tears": ["RECYCLE"],
            "method": "BROYDEN",
            "max_iterations": 100,
            "tolerance": 0.000001,
            "reconcile": True,
        },
    }


class DesignSpecRecycleTests(unittest.TestCase):
    def test_design_spec_is_after_blocks_and_contains_full_declaration(self):
        text = flowsheet_builder.build_inp(design_spec_case())
        self.assertLess(text.index("BLOCK H1 HEATER"), text.index("DESIGN-SPEC DS1"))
        self.assertLess(text.index("DESIGN-SPEC DS1"), text.index("EO-CONV-OPTI"))
        self.assertIn("DEFINE TOUT STREAM-VAR STREAM=PRODUCT SUBSTREAM=MIXED VARIABLE=TEMP", text)
        self.assertIn('SPEC "TOUT" TO "350"', text)
        self.assertIn('TOL-SPEC "0.0001"', text)
        self.assertIn("VARY BLOCK-VAR BLOCK=H1 SENTENCE=PARAM VARIABLE=TEMP", text)
        self.assertIn('LIMITS "300" "400"', text)

    def test_design_spec_vary_requires_an_explicit_initial_parameter(self):
        spec = design_spec_case()
        spec["design_specs"][0]["vary"]["variable"] = "MISSING"
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "VARY"):
            flowsheet_builder.build_inp(spec)

    def test_design_spec_requires_vary_limits_and_residual(self):
        for key in ("limits", "residual"):
            with self.subTest(missing=key):
                spec = design_spec_case()
                del spec["design_specs"][0][key]
                with self.assertRaisesRegex(flowsheet_builder.SpecError, key):
                    flowsheet_builder.build_inp(spec)

    def test_design_spec_residual_is_passed_to_runner(self):
        observed = {}

        def fake_runner(_workspace, _source, **kwargs):
            observed.update(kwargs)
            return {
                "status": "PASS",
                "diagnostics": [],
                "targets": [dict(target, status="PASS") for target in kwargs["targets"]],
            }

        with tempfile.TemporaryDirectory() as directory:
            summary = flowsheet_builder.build_from_spec(
                design_spec_case(),
                Path(directory).resolve(),
                allow_run=True,
                runner=fake_runner,
            )
        self.assertEqual(summary["status"], "PASS")
        self.assertEqual(len(observed["targets"]), 2)
        self.assertIn("report:design-spec:DS1:error", observed["targets"][1]["path"])

    def test_recycle_writes_initial_and_convergence_and_calls_reconcile(self):
        observed = {}

        def fake_runner(_workspace, _source, **kwargs):
            observed.update(kwargs)
            return {"status": "PASS", "diagnostics": [], "targets": []}

        text = flowsheet_builder.build_inp(recycle_case())
        self.assertIn("STREAM RECYCLE", text)
        self.assertIn("MOLE-FLOW WATER 5 / ETHANOL 5", text)
        self.assertIn("PARAM TEAR-METHOD=BROYDEN TOL=1e-06", text)
        self.assertIn("BROYDEN MAXIT=100", text)
        self.assertIn("CONVERGENCE CV BROYDEN\n    TEAR RECYCLE", text)
        with tempfile.TemporaryDirectory() as directory:
            summary = flowsheet_builder.build_from_spec(
                recycle_case(),
                Path(directory).resolve(),
                allow_run=True,
                runner=fake_runner,
            )
        self.assertEqual(summary["status"], "PASS")
        self.assertIs(observed["reconcile"], True)

    def test_tear_requires_initial_values_and_cycle_membership(self):
        missing_initial = recycle_case()
        del missing_initial["streams"][3]["pressure"]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "pressure"):
            flowsheet_builder.build_inp(missing_initial)
        wrong_tear = recycle_case()
        wrong_tear["recycle"]["tears"] = ["S1"]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "tear"):
            flowsheet_builder.build_inp(wrong_tear)


def acceptance(path, unit, comparator, value):
    return {
        "path": path,
        "unit": unit,
        "comparator": comparator,
        "value": value,
        "tolerance": 0,
        "required": True,
    }


def heatx_case():
    return {
        "name": "heatx-contract",
        "property_method": "PENG-ROB",
        "components": ["WATER", "ETHANOL"],
        "streams": [
            feed("HOT-IN"),
            feed("COLD-IN"),
            {"id": "HOT-OUT", "role": "product"},
            {"id": "COLD-OUT", "role": "product"},
        ],
        "blocks": [{
            "id": "HX1",
            "type": "HEATX",
            "parameters": {
                "CALC-TYPE": "DESIGN",
                "SPEC": "DUTY",
                "VALUE": measurement(15000, "W"),
                "PRES-HOT": measurement(-0.1, "bar"),
                "PRES-COLD": measurement(-0.05, "bar"),
                "MIN-TAPP": measurement(5, "K"),
                "U-OPTION": "PHASE",
                "F-OPTION": "CONSTANT",
                "CALC-METHOD": "SHORTCUT",
            },
            "outputs": {
                "DUTY": acceptance(r"\Data\Blocks\HX1\Output\HX_DUTY", "W", ">", 0),
                "LMTD": dict(
                    acceptance("derived:heatx:LMTD", "K", ">", 5),
                    streams={"hot_in": "HOT-IN", "hot_out": "HOT-OUT", "cold_in": "COLD-IN", "cold_out": "COLD-OUT"},
                ),
                "MIN_TAPP": dict(
                    acceptance("derived:heatx:MIN_TAPP", "K", ">=", 5),
                    streams={"hot_in": "HOT-IN", "hot_out": "HOT-OUT", "cold_in": "COLD-IN", "cold_out": "COLD-OUT"},
                ),
            },
        }],
        "connections": [
            {"from": "HOT-IN", "to": "HX1:HOT-IN"},
            {"from": "COLD-IN", "to": "HX1:COLD-IN"},
            {"from": "HX1:HOT-OUT", "to": "HOT-OUT"},
            {"from": "HX1:COLD-OUT", "to": "COLD-OUT"},
        ],
    }


def radfrac_case():
    return {
        "name": "radfrac-contract",
        "property_method": "PENG-ROB",
        "components": ["WATER", "ETHANOL"],
        "streams": [feed(), {"id": "DIST", "role": "product"}, {"id": "BOT", "role": "product"}],
        "blocks": [{
            "id": "C1",
            "type": "RADFRAC",
            "parameters": {
                "NSTAGE": 20,
                "ALGORITHM": "STANDARD",
                "MAXOL": 100,
                "DAMPING": "NONE",
                "CONDENSER": "PARTIAL-V",
                "REBOILER": "KETTLE",
                "FEEDS": [{"stream": "FEED", "stage": 10}],
                "PRODUCTS": [
                    {"stream": "DIST", "stage": 1, "phase": "V"},
                    {"stream": "BOT", "stage": 20, "phase": "L"},
                ],
                "PRESSURE": [{"stage": 1, "value": 1.2, "unit": "bar"}],
                "COL-SPECS": {
                    "MOLE-B": 5,
                    "MOLE-RR": 3,
                    "DP-STAGE": measurement(0.001, "bar"),
                },
                "SPECS": [{
                    "id": 1,
                    "type": "MOLE-FRAC",
                    "value": 0.99,
                    "components": ["ETHANOL"],
                    "streams": ["DIST"],
                }],
                "VARIES": [{"id": 1, "variable": "MOLE-B", "lower": 1, "upper": 10}],
            },
        }],
        "connections": [
            {"from": "FEED", "to": "C1:FEED"},
            {"from": "C1:OUT1", "to": "DIST"},
            {"from": "C1:OUT2", "to": "BOT"},
        ],
    }


class HeatXRadFracTests(unittest.TestCase):
    def test_heatx_emits_four_ports_spec_pressure_drops_and_outputs(self):
        spec = heatx_case()
        text = flowsheet_builder.build_inp(spec)
        self.assertIn("BLOCK HX1 IN=HOT-IN COLD-IN OUT=HOT-OUT COLD-OUT", text)
        self.assertIn("DUTY=15000", text)
        self.assertIn("PRES-HOT=-0.1 PRES-COLD=-0.05", text)
        self.assertIn("FEEDS HOT=HOT-IN COLD=COLD-IN", text)
        self.assertIn("OUTLETS-HOT HOT-OUT", text)
        self.assertIn("OUTLETS-COLD COLD-OUT", text)
        requested = flowsheet_builder.build_plan(spec)[-2]["requested"]
        self.assertEqual(len(requested), 3)
        self.assertTrue({item["path"] for item in requested} >= {r"\Data\Blocks\HX1\Output\HX_DUTY", "derived:heatx:LMTD", "derived:heatx:MIN_TAPP"})

    def test_heatx_temperature_spec_uses_direct_v15_keyword(self):
        spec = heatx_case()
        spec["blocks"][0]["parameters"] = {
            "CALC-TYPE": "RATING", "SPEC": "T-COLD", "VALUE": measurement(125, "C"),
            "AREA": measurement(1.5, "M2"), "PRES-HOT": measurement(-0.3, "bar"),
            "PRES-COLD": measurement(-0.1, "bar"), "MIN-TAPP": measurement(10, "K"),
            "U-OPTION": "PHASE", "F-OPTION": "CONSTANT", "CALC-METHOD": "SHORTCUT",
        }
        text = flowsheet_builder.build_inp(spec)
        self.assertIn("CALC-TYPE=RATING T-COLD=398.15", text)
        self.assertIn("AREA=1.5", text)
        self.assertNotIn("SPEC=T-COLD", text)

    def test_heatx_requires_both_pressure_drops_and_output_declarations(self):
        missing_drop = heatx_case()
        del missing_drop["blocks"][0]["parameters"]["PRES-COLD"]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "PRES-COLD"):
            flowsheet_builder.build_inp(missing_drop)
        missing_output = heatx_case()
        del missing_output["blocks"][0]["outputs"]["MIN_TAPP"]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "MIN_TAPP"):
            flowsheet_builder.build_inp(missing_output)

    def test_radfrac_emits_stages_feeds_products_pressure_and_specs(self):
        text = flowsheet_builder.build_inp(radfrac_case())
        self.assertIn("PARAM NSTAGE=20 ALGORITHM=STANDARD MAXOL=100 DAMPING=NONE", text)
        self.assertIn("COL-CONFIG CONDENSER=PARTIAL-V REBOILER=KETTLE", text)
        self.assertIn("FEEDS FEED 10", text)
        self.assertIn("PRODUCTS DIST 1 V / BOT 20 L", text)
        self.assertIn("P-SPEC 1 1.2", text)
        self.assertIn("COL-SPECS MOLE-B=5 MOLE-RR=3 DP-STAGE=0.001 <bar>", text)
        self.assertIn("SPEC 1 MOLE-FRAC 0.99 COMPS=ETHANOL STREAMS=DIST", text)
        self.assertIn("VARY 1 MOLE-B 1 10", text)

    def test_v15_radfrac_case_is_feasible_and_preserves_full_contract(self):
        from scripts.tests.v15_integration_driver import get_spec

        spec = get_spec("radfrac")
        parameters = spec["blocks"][0]["parameters"]
        self.assertEqual(parameters["NSTAGE"], 20)
        self.assertEqual(parameters["CONDENSER"], "TOTAL")
        self.assertEqual(parameters["REBOILER"], "KETTLE")
        self.assertEqual(parameters["FEEDS"], [{"stream": "FEED", "stage": 10}])
        self.assertEqual(parameters["PRODUCTS"], [
            {"stream": "DIST", "stage": 1, "phase": "L"},
            {"stream": "BOT", "stage": 20, "phase": "L"},
        ])
        self.assertEqual(parameters["PRESSURE"], [{"stage": 1, "value": 1.2, "unit": "bar"}])
        self.assertEqual(parameters["COL-SPECS"], {
            "MOLE-B": 5,
            "MOLE-RR": 3,
            "DP-STAGE": measurement(0.001, "bar"),
        })
        self.assertEqual(parameters["VARIES"], [{"id": 1, "variable": "MOLE-B", "lower": 1, "upper": 10}])
        self.assertEqual(spec["results"], [{
            "path": r"\Data\Streams\DIST\Output\MOLEFRAC\MIXED\BENZENE",
            "unit": "-",
            "comparator": ">=",
            "value": 0.99,
            "tolerance": 0.0001,
            "required": True,
        }])
        text = flowsheet_builder.build_inp(spec)
        self.assertIn("FEEDS FEED 10", text)
        self.assertIn("PRODUCTS DIST 1 L / BOT 20 L", text)
        self.assertIn("P-SPEC 1 1.2", text)
        self.assertIn("COL-SPECS MOLE-B=5 MOLE-RR=3 DP-STAGE=0.001 <bar>", text)
        self.assertIn("SPEC 1 MOLE-FRAC 0.99 COMPS=BENZENE STREAMS=DIST", text)
        self.assertIn("VARY 1 MOLE-B 1 10", text)
        requested = flowsheet_builder.build_plan(spec)[-2]["requested"]
        self.assertEqual(requested, spec["results"])

    def test_radfrac_rejects_more_than_two_operating_specifications(self):
        spec = radfrac_case()
        spec["blocks"][0]["parameters"]["COL-SPECS"]["MOLE-D"] = 5
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "two operating"):
            flowsheet_builder.build_inp(spec)

    def test_partial_vapor_condenser_requires_stage_one_vapor_product(self):
        spec = radfrac_case()
        spec["blocks"][0]["parameters"]["PRODUCTS"][0]["phase"] = "L"
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "PARTIAL-V"):
            flowsheet_builder.build_inp(spec)


def powerlaw_rplug_case():
    return {
        "name": "rplug-powerlaw-contract",
        "property_method": "PENG-ROB",
        "components": ["CO", "H2", "CH3OH"],
        "streams": [
            {
                "id": "FEED",
                "role": "feed",
                "temperature": measurement(500, "K"),
                "pressure": measurement(10, "bar"),
                "flow": measurement(10, "kmol/hr"),
                "composition": {"CO": 0.5, "H2": 0.5},
            },
            {"id": "PRODUCT", "role": "product"},
        ],
        "blocks": [{
            "id": "R1",
            "type": "RPLUG",
            "parameters": {
                "TYPE": "ADIABATIC",
                "LENGTH": measurement(3.3, "m"),
                "DIAM": measurement(0.5, "m"),
                "NTUBE": 2,
                "PHASE": "V",
                "CAT-PRESENT": "NO",
                "REACTION_SET": "R-1",
            },
        }],
        "connections": [
            {"from": "FEED", "to": "R1:IN"},
            {"from": "R1:OUT", "to": "PRODUCT"},
        ],
        "reactions": [{
            "id": "R-1",
            "type": "POWERLAW",
            "reactions": [{
                "phase": "V",
                "concentration_basis": "PARTIALPRES",
                "pressure_unit": "N/SQM",
                "rate_unit": "KMOL/CUM-S",
                "pre_exponential": 6.3e-16,
                "activation_energy": measurement(50.43, "kJ/mol"),
                "t_reference": measurement(0, "K"),
                "stoichiometry": {"CO": -1, "H2": -2, "CH3OH": 1},
                "exponents": {"CO": 1, "H2": 2, "CH3OH": 0},
            }],
        }],
    }


def rcstr_case():
    return {
        "name": "rcstr-powerlaw-contract",
        "property_method": "NRTL",
        "components": [
            {"id": "ETHANOL", "name": "ETHANOL", "type": "CONV"},
            {"id": "ACETIC-A", "name": "ACETIC-ACID", "type": "CONV"},
            {"id": "ETHYL-AC", "name": "ETHYL-ACETATE", "type": "CONV"},
            {"id": "WATER", "name": "WATER", "type": "CONV"},
        ],
        "streams": [
            {
                "id": "FEED",
                "role": "feed",
                "temperature": measurement(328.15, "K"),
                "pressure": measurement(2, "bar"),
                "flow": measurement(10, "kmol/hr"),
                "composition": {"ETHANOL": 0.5, "ACETIC-A": 0.5},
            },
            {"id": "PRODUCT", "role": "product"},
        ],
        "blocks": [{
            "id": "C1",
            "type": "RCSTR",
            "parameters": {
                "VOL": measurement(5, "m3"),
                "TEMP": measurement(328.15, "K"),
                "PRES": measurement(2, "bar"),
                "NPHASE": 1,
                "PHASE": "L",
                "REACTION_SET": "R-L",
            },
        }],
        "connections": [
            {"from": "FEED", "to": "C1:IN"},
            {"from": "C1:OUT", "to": "PRODUCT"},
        ],
        "reactions": [{
            "id": "R-L",
            "type": "POWERLAW",
            "reactions": [{
                "phase": "L",
                "concentration_basis": "MOLECONC",
                "rate_unit": "KMOL/CUM-S",
                "pre_exponential": 0.2479,
                "activation_energy": measurement(32.11, "kJ/mol"),
                "t_reference": measurement(298.15, "K"),
                "stoichiometry": {"ETHANOL": -1, "ACETIC-A": -1, "ETHYL-AC": 1, "WATER": 1},
                "exponents": {"ETHANOL": 1, "ACETIC-A": 1, "ETHYL-AC": 0, "WATER": 0},
            }],
        }],
    }


def lhhw_case():
    spec = json.loads(json.dumps(powerlaw_rplug_case()))
    spec["name"] = "rplug-lhhw-contract"
    spec["blocks"][0]["parameters"].update({
        "CAT-PRESENT": "YES",
        "CAT-RHO": measurement(1866, "kg/m3"),
        "BED-VOIDAGE": 0.25,
    })
    reaction_set = spec["reactions"][0]
    reaction = reaction_set["reactions"][0]
    reaction_set["type"] = "LHHW"
    reaction["rate_unit"] = "KMOL/KG-S"
    reaction.pop("exponents")
    reaction.update({
        "forward_exponents": {"CO": 1, "H2": 2, "CH3OH": 0},
        "reverse_exponents": {"CO": 0, "H2": 0, "CH3OH": 1},
        "forward_equilibrium": {"A": 0, "B": 0, "C": 0, "D": 0},
        "reverse_equilibrium": {"A": 75.707, "B": -13818, "C": -3.2095, "D": 0},
    })
    return spec


class KineticReactorTests(unittest.TestCase):
    def test_powerlaw_rplug_emits_reaction_set_and_binding(self):
        text = flowsheet_builder.build_inp(powerlaw_rplug_case())
        self.assertLess(text.index("BLOCK R1 RPLUG"), text.index("EO-CONV-OPTI"))
        self.assertLess(text.index("EO-CONV-OPTI"), text.index("REACTIONS R-1 POWERLAW"))
        self.assertIn("PARAM TYPE=ADIABATIC LENGTH=3.3 DIAM=0.5 NTUBE=2 PHASE=V CAT-PRESENT=NO", text)
        self.assertIn("REACTIONS RXN-IDS=R-1", text)
        self.assertIn("REAC-DATA 1 PHASE=V CBASIS=PARTIALPRES", text)
        self.assertIn("RATE-CON 1 PRE-EXP=6.3e-16 ACT-ENERGY=50430000 T-REF=0", text)
        self.assertIn("STOIC 1 MIXED CO -1 / H2 -2 / CH3OH 1", text)
        self.assertIn("POWLAW-EXP 1 MIXED CO 1 / MIXED H2 2 / MIXED CH3OH 0", text)

    def test_rcstr_emits_volume_and_reaction_binding(self):
        text = flowsheet_builder.build_inp(rcstr_case())
        self.assertIn("PARAM VOL=5 TEMP=328.15 PRES=2 NPHASE=1 PHASE=L", text)
        self.assertIn("REACTIONS RXN-IDS=R-L", text)
        self.assertIn("REACTIONS R-L POWERLAW", text)

    def test_rcstr_component_objects_emit_ids_database_names_and_types(self):
        text = flowsheet_builder.build_inp(rcstr_case())
        self.assertIn(
            "COMPONENTS\n    ETHANOL ETHANOL CONV /\n    ACETIC-A ACETIC-ACID CONV /\n"
            "    ETHYL-AC ETHYL-ACETATE CONV /\n    WATER WATER CONV",
            text,
        )
        self.assertIn("MOLE-FRAC ETHANOL 0.5 / ACETIC-A 0.5", text)
        self.assertIn("STOIC 1 MIXED ETHANOL -1 / ACETIC-A -1 / ETHYL-AC 1 / WATER 1", text)
        self.assertIn(
            "POWLAW-EXP 1 MIXED ETHANOL 1 / MIXED ACETIC-A 1 / MIXED ETHYL-AC 0 / MIXED WATER 0",
            text,
        )

    def test_v15_rcstr_spec_preserves_component_objects(self):
        from scripts.tests.v15_integration_driver import get_spec

        spec = get_spec("rcstr")
        self.assertTrue(all(isinstance(component, dict) for component in spec["components"]))
        self.assertEqual(spec["property_method"], "IDEAL")
        self.assertEqual(spec["reactions"][0]["reactions"][0]["pre_exponential"], 2.479e-7)
        self.assertEqual(spec["results"][0]["path"], r"\Data\Streams\PRODUCT\Output\MOLEFLOW\MIXED\ETHYL-AC")

    def test_lhhw_emits_driving_force_and_equilibrium(self):
        text = flowsheet_builder.build_inp(lhhw_case())
        self.assertIn("DFORCE-EXP-1 1 MIXED CO 1 / MIXED H2 2 / MIXED CH3OH 0", text)
        self.assertIn("DFORCE-EXP-2 1 MIXED CO 0 / MIXED H2 0 / MIXED CH3OH 1", text)
        self.assertIn("DFORCE-EQ-1 REACNO=1 A=0 B=0 C=0 D=0", text)
        self.assertIn("DFORCE-EQ-2 REACNO=1 A=75.707 B=-13818 C=-3.2095 D=0", text)
        self.assertIn("CAT-RHO=1866 BED-VOIDAGE=0.25", text)

    def test_reaction_requires_complete_exponents_and_known_binding(self):
        missing_exponent = powerlaw_rplug_case()
        del missing_exponent["reactions"][0]["reactions"][0]["exponents"]["H2"]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "exponents"):
            flowsheet_builder.build_inp(missing_exponent)
        unknown_set = powerlaw_rplug_case()
        unknown_set["blocks"][0]["parameters"]["REACTION_SET"] = "MISSING"
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "REACTION_SET"):
            flowsheet_builder.build_inp(unknown_set)

    def test_reaction_phase_and_catalyst_basis_are_checked(self):
        wrong_phase = powerlaw_rplug_case()
        wrong_phase["blocks"][0]["parameters"]["PHASE"] = "L"
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "phase"):
            flowsheet_builder.build_inp(wrong_phase)
        missing_catalyst = lhhw_case()
        missing_catalyst["blocks"][0]["parameters"]["CAT-PRESENT"] = "NO"
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "CAT-PRESENT"):
            flowsheet_builder.build_inp(missing_catalyst)

    def test_adsorption_form_is_explicitly_rejected(self):
        spec = lhhw_case()
        spec["reactions"][0]["reactions"][0]["adsorption"] = {"terms": []}
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "adsorption"):
            flowsheet_builder.build_inp(spec)


class V15IntegrationDriverTests(unittest.TestCase):
    def _run_driver_offline(self, case):
        from unittest import mock
        from scripts.tests import v15_integration_driver as driver

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve() / "driver workspace"
            workspace.mkdir()
            completed = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
            builder_module = sys.modules["flowsheet_builder"]
            with (
                mock.patch.object(driver.tempfile, "mkdtemp", return_value=str(workspace)),
                mock.patch.object(builder_module, "run_case", side_effect=AssertionError("offline build must not run Aspen")),
                mock.patch.object(driver.subprocess, "run", return_value=completed) as run,
                mock.patch.object(driver.sys, "argv", ["v15_integration_driver.py", case]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                driver.main()
            command = run.call_args.args[0]
            case_path = Path(command[command.index("--case") + 1])
            return {
                "case_name": case_path.name,
                "case_text": case_path.read_text(encoding="utf-8"),
                "files": {path.name for path in workspace.iterdir()},
                "process_spec": json.loads((workspace / "process_spec.json").read_text(encoding="utf-8")),
                "targets": json.loads((workspace / "targets.json").read_text(encoding="utf-8")),
            }

    def _assert_golden_driver(self, case, reaction_type):
        import hashlib

        golden = flowsheet_builder.rplug_com.DEFAULT_GOLDEN
        approved_digest = "943857cf38ae626c7a0d6959c2e95f3f27b6bce58ac7a267416e89d3fd78de7d"
        source_before = hashlib.sha256(golden.read_bytes()).hexdigest()
        self.assertEqual(source_before, approved_digest)
        observed = self._run_driver_offline(case)
        self.assertEqual(hashlib.sha256(golden.read_bytes()).hexdigest(), source_before)
        self.assertEqual(observed["case_name"], "build.bkp")
        self.assertNotIn("build.inp", observed["files"])
        spec = observed["process_spec"]
        self.assertEqual(spec["reactions"][0]["id"], "R-2")
        self.assertEqual(spec["blocks"][0]["parameters"]["REACTION_SET"], "R-2")
        text = " ".join(observed["case_text"].split())
        self.assertIn('? REACTIONS POWERLAW "R-1" ?', text)
        self.assertIn(f'? REACTIONS {reaction_type} "R-2" ? ; "SI_MOLE" ;', text)
        self.assertIn('REACTIONS RXN-ID = ( "R-2" )', text)

    @unittest.skipUnless(flowsheet_builder.rplug_com.has_golden_bkp(), "optional golden BKP not present")
    def test_rplug_driver_uses_approved_golden_bkp(self):
        self._assert_golden_driver("rplug", "POWERLAW")

    @unittest.skipUnless(flowsheet_builder.rplug_com.has_golden_bkp(), "optional golden BKP not present")
    def test_lhhw_driver_uses_approved_golden_bkp(self):
        self._assert_golden_driver("lhhw", "LHHW")

    def test_inp_driver_cases_keep_equivalent_inputs_and_targets(self):
        from scripts.tests import v15_integration_driver as driver

        for case in ("heater", "heatx", "radfrac"):
            with self.subTest(case=case):
                observed = self._run_driver_offline(case)
                spec = driver.get_spec(case)
                self.assertEqual(observed["case_name"], "build.inp")
                self.assertNotIn("build.bkp", observed["files"])
                self.assertEqual(observed["case_text"], flowsheet_builder.build_inp(spec))
                if case == "heatx":
                    expected_targets = list(spec["blocks"][0]["outputs"].values())
                else:
                    expected_targets = spec["results"]
                self.assertEqual(observed["targets"], expected_targets)


class FlowsheetBuilderTests(unittest.TestCase):
    def setUp(self):
        if flowsheet_builder is None:
            self.fail("flowsheet_builder.py is required")

    def test_heater_contract_emits_feed_topology_and_parameters(self):
        text = flowsheet_builder.build_inp(heater_spec())
        self.assertIsInstance(text, str)
        self.assertIn("PROPERTIES PENG-ROB", text)
        self.assertIn("BLOCK H1 IN=FEED OUT=PRODUCT", text)
        self.assertIn("SUBSTREAM MIXED TEMP=300 PRES=1 MOLE-FLOW=10", text)
        self.assertIn("MOLE-FRAC WATER 0.5 / ETHANOL 0.5", text)
        self.assertIn("BLOCK H1 HEATER\n    PARAM TEMP=350 PRES=1", text)
        self.assertNotIn("STREAM PRODUCT", text)
        self.assertEqual(text, flowsheet_builder.build_inp(heater_spec()))

    def test_every_planned_operation_has_an_executor(self):
        plan = flowsheet_builder.build_plan(heater_spec())
        missing = {operation["op"] for operation in plan} - set(flowsheet_builder.OPERATION_EXECUTORS)
        self.assertEqual(missing, set())
        self.assertEqual(plan[-1]["op"], "save_and_verify")

    def test_rstoic_flash_contract_emits_reaction_and_two_products(self):
        text = flowsheet_builder.build_inp(rstoic_flash_spec())
        self.assertIn("BLOCK R1 IN=FEED OUT=RXOUT", text)
        self.assertIn("BLOCK F1 IN=RXOUT OUT=VAP LIQ", text)
        self.assertIn("STOIC 1 MIXED CH4 -1 / H2O -1 / CO 1 / H2 3", text)
        self.assertIn("CONV 1 MIXED CH4 0.5", text)
        self.assertIn("BLOCK F1 FLASH2\n    PARAM TEMP=350 PRES=1", text)

    def test_mixer_and_fsplit_contract_uses_explicit_ports_and_split(self):
        text = flowsheet_builder.build_inp(mixer_split_spec())
        self.assertIn("BLOCK M1 IN=F1 F2 OUT=MIXED", text)
        self.assertIn("BLOCK S1 IN=MIXED OUT=P1 P2", text)
        self.assertIn("BLOCK S1 FSPLIT\n    FRAC P1 0.6", text)

    def test_measurement_units_are_converted_to_declared_inp_units(self):
        spec = heater_spec()
        spec["streams"][0]["temperature"] = measurement(25, "C")
        spec["streams"][0]["pressure"] = measurement(101.325, "kPa")
        spec["blocks"][0]["parameters"]["TEMP"] = measurement(100, "C")
        text = flowsheet_builder.build_inp(spec)
        self.assertIn("IN-UNITS SI TEMP=K PRES=BAR", text)
        self.assertIn("SUBSTREAM MIXED TEMP=298.15 PRES=1.01325", text)
        self.assertIn("PARAM TEMP=373.15 PRES=1", text)

    def test_unsupported_measurement_unit_is_rejected(self):
        spec = heater_spec()
        spec["streams"][0]["temperature"] = measurement(300, "furlong")
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "unit"):
            flowsheet_builder.build_inp(spec)

    def test_rstoic_conversion_is_never_silently_defaulted(self):
        spec = rstoic_flash_spec()
        del spec["blocks"][0]["parameters"]["CONV"]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "CONV"):
            flowsheet_builder.build_inp(spec)

    def test_block_input_completeness_is_checked_before_writing_inp(self):
        spec = heater_spec()
        spec["blocks"][0]["parameters"] = {}
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "HEATER"):
            flowsheet_builder.build_inp(spec)

    def test_rendered_inp_is_linted_before_it_is_written(self):
        def invalid_writer(_document, _block):
            return ["BLOCK H1 FSPLIT", "    PARAM FRAC=0.5"]

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            with mock.patch.dict(flowsheet_builder.BLOCK_WRITERS, {"HEATER": invalid_writer}):
                with self.assertRaisesRegex(flowsheet_builder.SpecError, "INP002"):
                    flowsheet_builder.build_from_spec(heater_spec(), workspace)
            self.assertEqual(list(workspace.iterdir()), [])

    def test_offline_build_writes_inp_and_advisory_without_calling_runner(self):
        spec = heater_spec()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()

            def forbidden_runner(*args, **kwargs):
                raise AssertionError("offline build must not call run_case")

            summary = flowsheet_builder.build_from_spec(
                spec,
                workspace,
                allow_run=False,
                runner=forbidden_runner,
            )
            input_path = workspace / "build.inp"
            self.assertEqual(summary["status"], "BUILT")
            self.assertEqual(summary["input_path"], str(input_path.resolve()))
            self.assertTrue(input_path.is_file())
            advisory_path = workspace / "engineering_advisory.json"
            self.assertTrue(advisory_path.is_file())
            self.assertEqual(summary["advisory_path"], str(advisory_path.resolve()))
            self.assertEqual(summary["advisory_warning_count"], len(json.loads(advisory_path.read_text(encoding="utf-8"))["warnings"]))
            self.assertEqual(set(workspace.iterdir()), {input_path, advisory_path})

    def test_advisory_failure_does_not_block_build_or_leave_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            with mock.patch("chem_kb.advise_spec", side_effect=RuntimeError("advisor failed")):
                summary = flowsheet_builder.build_from_spec(heater_spec(), workspace)
            self.assertEqual(summary["status"], "BUILT")
            self.assertTrue((workspace / "build.inp").is_file())
            advisory_path = workspace / "engineering_advisory.json"
            self.assertTrue(advisory_path.is_file())
            advisory = json.loads(advisory_path.read_text(encoding="utf-8"))
            self.assertTrue(any(item["code"] == "ADVISORY_UNAVAILABLE" for item in advisory["warnings"]))
            self.assertFalse(list(workspace.glob(".engineering_advisory.*.tmp")))

    def test_run_uses_public_runner_and_accepts_matching_required_result(self):
        spec = heater_spec()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            app_factory = lambda: object()

            def fake_run_case(case_workspace, source_case, *, allow_run, timeout, app_factory=None, targets=None):
                self.assertEqual(Path(case_workspace), workspace)
                self.assertEqual(Path(source_case), workspace / "build.inp")
                self.assertIn("BLOCK H1 HEATER", Path(source_case).read_text(encoding="utf-8"))
                return {
                    "status": "PASS",
                    "diagnostics": [],
                    "runner_observation": {
                        "allow_run": allow_run,
                        "timeout": timeout,
                        "app_factory_supplied": app_factory is not None,
                        "targets": targets,
                    },
                    "targets": [dict(targets[0], status="PASS")] if targets else [],
                    "readback": {"values": {"streams": {"PRODUCT": {"temperature": {
                        "path": r"\Data\Streams\PRODUCT\Output\RES_TEMP",
                        "value": 350.05,
                        "unit": "K",
                    }}}}},
                }

            summary = flowsheet_builder.build_from_spec(
                spec,
                workspace,
                allow_run=True,
                runner=fake_run_case,
                timeout=37,
                app_factory=app_factory,
            )
            self.assertEqual(summary["status"], "PASS")
            self.assertEqual(summary["result_checks"][0]["status"], "PASS")
            self.assertEqual(summary["runner_observation"], {
                "allow_run": True,
                "timeout": 37,
                "app_factory_supplied": True,
                "targets": spec["results"],
            })

    def test_runner_target_failure_is_not_overridden_by_readback(self):
        spec = heater_spec()
        failed_target = dict(spec["results"][0], status="FAIL", reason="OUT_OF_TOLERANCE")
        summary_with_failed_target = fake_summary(350.05, "K")
        summary_with_failed_target["targets"] = [failed_target]
        with tempfile.TemporaryDirectory() as directory:
            summary = flowsheet_builder.build_from_spec(
                spec,
                Path(directory).resolve(),
                allow_run=True,
                runner=lambda *args, **kwargs: summary_with_failed_target,
            )
        self.assertEqual(summary["status"], "NOT_DELIVERABLE")
        self.assertEqual(summary["result_checks"], [failed_target])

    def test_empty_runner_targets_fall_back_to_declared_readback(self):
        spec = heater_spec()
        spec["results"][0]["value"] = 400
        empty_targets = fake_summary(350.05, "K")
        empty_targets["targets"] = []
        with tempfile.TemporaryDirectory() as directory:
            summary = flowsheet_builder.build_from_spec(
                spec,
                Path(directory).resolve(),
                allow_run=True,
                runner=lambda *args, **kwargs: empty_targets,
            )
        self.assertEqual(summary["status"], "NOT_DELIVERABLE")
        self.assertEqual(len(summary["result_checks"]), 1)
        self.assertEqual(summary["result_checks"][0]["status"], "FAIL")

    def test_failed_required_result_downgrades_runner_pass(self):
        spec = heater_spec()
        spec["results"][0]["value"] = 400
        with tempfile.TemporaryDirectory() as directory:
            summary = flowsheet_builder.build_from_spec(
                spec,
                Path(directory).resolve(),
                allow_run=True,
                runner=lambda *args, **kwargs: fake_summary(350.05, "K"),
            )
            self.assertEqual(summary["status"], "NOT_DELIVERABLE")
            self.assertEqual(summary["result_checks"][0]["status"], "FAIL")

    def test_optional_and_unit_mismatched_results_do_not_create_false_pass(self):
        optional = heater_spec()
        optional["results"][0]["required"] = False
        optional["results"][0]["value"] = 400
        mismatch = heater_spec()
        mismatch["results"][0]["unit"] = "C"
        nonfinite = heater_spec()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            optional_summary = flowsheet_builder.build_from_spec(
                optional,
                root,
                allow_run=True,
                runner=lambda *args, **kwargs: fake_summary(350.05, "K"),
            )
            mismatch_summary = flowsheet_builder.build_from_spec(
                mismatch,
                root,
                allow_run=True,
                runner=lambda *args, **kwargs: fake_summary(350.05, "K"),
            )
            nonfinite_summary = flowsheet_builder.build_from_spec(
                nonfinite,
                root,
                allow_run=True,
                runner=lambda *args, **kwargs: fake_summary(math.nan, "K"),
            )
        self.assertEqual(optional_summary["status"], "PASS")
        self.assertEqual(optional_summary["result_checks"][0]["status"], "FAIL")
        self.assertEqual(mismatch_summary["status"], "NOT_DELIVERABLE")
        self.assertIn("unit", mismatch_summary["result_checks"][0]["message"])
        self.assertEqual(nonfinite_summary["status"], "NOT_DELIVERABLE")


class BuildFromInputCliTests(unittest.TestCase):
    def test_spec_cli_defaults_to_offline_inp_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "task"
            workspace.mkdir()
            spec_path = root / "process spec.json"
            spec_path.write_text(json.dumps(heater_spec()), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_DIR / "build_from_input.py"),
                    "--spec",
                    str(spec_path),
                    "--workspace",
                    str(workspace),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([path.name for path in workspace.iterdir()], ["build.inp", "engineering_advisory.json"])
            self.assertIn("BLOCK H1 HEATER", (workspace / "build.inp").read_text(encoding="utf-8"))
            self.assertTrue((workspace / "engineering_advisory.json").is_file())

    def test_legacy_inp_cli_keeps_runner_and_copy_contract(self):
        from unittest import mock

        module_spec = importlib.util.spec_from_file_location(
            "build_from_input_test",
            SCRIPT_DIR / "build_from_input.py",
        )
        assert module_spec and module_spec.loader
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.inp"
            source.write_text("TITLE 'legacy'\n", encoding="utf-8")

            def fake_supervised_run(case_workspace, source_case, *, allow_run, **_kwargs):
                self.assertTrue(allow_run)
                self.assertEqual(Path(source_case), source.resolve())
                Path(case_workspace, "result.apwz").write_bytes(b"apwz")
                Path(case_workspace, "run.rep").write_text("report", encoding="utf-8")
                return {"status": "PASS", "worker_returncode": 0}

            with (
                mock.patch.object(
                    module,
                    "run_case_via_formal_cli",
                    create=True,
                    side_effect=fake_supervised_run,
                ) as supervised,
                mock.patch.object(
                    module,
                    "run_case",
                    side_effect=AssertionError("formal CLI must not use synchronous run_case"),
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                status = module.main([
                    "--inp",
                    str(source),
                    "--workspace",
                    str(workspace),
                    "--save",
                    str(workspace / "delivery.apwz"),
                    "--report",
                    str(workspace / "delivery.rep"),
                ])
            self.assertEqual(status, 0)
            supervised.assert_called_once()
            self.assertEqual((workspace / "delivery.apwz").read_bytes(), b"apwz")
            self.assertEqual((workspace / "delivery.rep").read_text(encoding="utf-8"), "report")


class TrustedRunnerIntegrationTests(unittest.TestCase):
    def test_real_run_case_completes_with_fake_com_warm_and_cold(self):
        if flowsheet_builder is None:
            self.fail("flowsheet_builder.py is required")
        with tempfile.TemporaryDirectory() as directory:
            apps = [_BuilderApp(), _BuilderApp()]
            summary = flowsheet_builder.build_from_spec(
                heater_spec(),
                Path(directory).resolve(),
                allow_run=True,
                app_factory=lambda: apps.pop(0),
            )
            self.assertEqual(summary["status"], "PASS", summary.get("diagnostics"))
            self.assertEqual(summary["targets"][0]["status"], "PASS")
            self.assertEqual(summary["cold_reopen"]["status"], "PASS")
            self.assertTrue(summary["delivery_complete"])
            self.assertEqual(apps, [])


class _DataNode:
    def NextIncomplete(self, _path):
        return 0


class _TargetLeaf:
    Value = 350.05
    UnitString = "K"


class _BuilderTree:
    def __init__(self):
        self._data = _DataNode()
        self._target = _TargetLeaf()

    def FindNode(self, path):
        if path == r"\Data":
            return self._data
        if "RES_TEMP" in path:
            return self._target
        return None


class _BuilderApp:
    IsRunning = False

    def __init__(self):
        self.Tree = _BuilderTree()
        self.readback = {"streams": {"PRODUCT": {"temperature": {
            "path": r"\Data\Streams\PRODUCT\Output\RES_TEMP",
            "value": 350.05,
            "unit": "K",
        }}}}

    def InitFromFile2(self, path, _visible):
        Path(path).with_suffix(".his").write_text("RUN COMPLETED NORMALLY\n", encoding="utf-8")

    def Reinitialize(self):
        return None

    def Run2(self, asynchronous):
        assert asynchronous is False

    def SaveAs2(self, path, _overwrite):
        Path(path).write_bytes(b"fake apwz")

    def Export(self, _kind, path):
        Path(path).write_text("fake report\n", encoding="utf-8")

    def Quit(self):
        return None


def fake_summary(value, unit):
    return {
        "status": "PASS",
        "diagnostics": [],
        "readback": {"values": {"streams": {"PRODUCT": {"temperature": {
            "path": r"\Data\Streams\PRODUCT\Output\RES_TEMP",
            "value": value,
            "unit": unit,
        }}}}},
    }


if __name__ == "__main__":
    unittest.main()
