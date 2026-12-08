from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
SKILL_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import chem_kb  # noqa: E402
from block_registry import validate_parameters as validate_registry_parameters  # noqa: E402
from flowsheet_builder import build_from_spec, build_inp  # noqa: E402
from flowsheet_spec import SpecError, validate_spec  # noqa: E402
from inp_lint import lint_inp_text  # noqa: E402


def measurement(value, unit):
    return {"value": value, "unit": unit}


def feed(stream_id="FEED", components=("WATER", "ETHANOL")):
    return {
        "id": stream_id,
        "temperature": measurement(300, "K"),
        "pressure": measurement(1, "bar"),
        "flow": measurement(10, "kmol/hr"),
        "composition": {component: 1 / len(components) for component in components},
    }


def single_block(block_type, parameters=None, *, method="NRTL", extra_outputs=()):
    output_count = 3 if block_type == "FLASH3" else 2 if block_type in {"DECANTER", "SEP", "SEP2"} else 1 + len(extra_outputs)
    outputs = ["PRODUCT", *extra_outputs]
    while len(outputs) < output_count:
        outputs.append(f"PRODUCT{len(outputs)}")
    spec = {
        "name": f"phase3a-{block_type.lower()}",
        "property_method": method,
        "components": ["WATER", "ETHANOL", "CO2", "H2"],
        "streams": [feed(), *({"id": item} for item in outputs)],
        "blocks": [{"id": "B1", "type": block_type, "parameters": parameters or {}}],
        "connections": [{"from": "FEED", "to": "B1:IN"}],
    }
    if block_type == "FLASH3":
        ports = ["VAP", "LIQ1", "LIQ2"]
    elif block_type == "DECANTER":
        ports = ["LIQ1", "LIQ2"]
    elif block_type == "SEP":
        ports = ["OUT1", "OUT2"]
    elif block_type == "SEP2":
        ports = ["TOP", "BOT"]
    elif block_type == "MCOMPR":
        ports = ["OUT", *(("LIQ",) if extra_outputs else ())]
    else:
        ports = ["OUT"]
    for stream_id, port in zip(outputs, ports):
        spec["connections"].append({"from": f"B1:{port}", "to": stream_id})
    return spec


class Phase3APropertyTests(unittest.TestCase):
    def test_henry_chemistry_and_options_render_cleanly(self):
        spec = single_block("PUMP", {"POWER": measurement(1, "HP")})
        spec["henry_components"] = {"id": "HC-1", "components": ["CO2", "H2"]}
        spec["chemistry"] = {
            "id": "MEA-CHEM", "true_comps": True,
            "reactions": [{"type": "EQUIL", "stoichiometry": {"CO2": -1, "WATER": -1, "H2": 1}}],
        }
        spec["property_options"] = {
            "free_water": "STEAM-TA", "solu_water": 2, "true_comps": True,
            "secondary_method": "uniquac",
        }
        self.assertEqual(validate_spec(spec), [])
        text = build_inp(spec)
        self.assertIn("HENRY-COMPS HC-1 CO2 H2", text)
        self.assertIn("HENRY-COMPS=HC-1", text)
        self.assertIn("CHEMISTRY=MEA-CHEM", text)
        self.assertIn("TRUE-COMPS=YES", text)
        self.assertIn("FREE-WATER=STEAM-TA", text)
        self.assertIn("SOLU-WATER=2", text)
        self.assertIn(" / &\n    UNIQUAC", text)
        self.assertIn("CHEMISTRY MEA-CHEM", text)
        self.assertEqual(lint_inp_text(text), [])

    def test_default_henry_id_and_chemistry_string(self):
        spec = single_block("HEATER", {"TEMP": 310, "PRES": 1})
        spec["henry_components"] = ["CO2", "H2"]
        spec["chemistry"] = "MEA-CHEM"
        text = build_inp(spec)
        self.assertIn("HENRY-COMPS HC-1 CO2 H2", text)
        self.assertIn("CHEMISTRY=MEA-CHEM", text)

    def test_property_extensions_reject_invalid_declarations(self):
        cases = [
            ("henry_components", {"id": "TOO-LONG-ID", "components": ["CO2"]}),
            ("henry_components", ["UNKNOWN"]),
            ("henry_components", []),
            ("chemistry", {"id": "TOO-LONG-ID", "reactions": []}),
            ("chemistry", {"id": "R1", "reactions": [{"type": "BAD", "stoichiometry": {"CO2": -1, "H2": 1}}]}),
            ("chemistry", {"id": "R1", "true_comps": "yes"}),
            ("property_options", {"secondary_method": "NOT-A-METHOD"}),
            ("property_options", {"true_comps": 1}),
            ("property_options", {"unknown": True}),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                spec = single_block("HEATER", {"TEMP": 310, "PRES": 1})
                spec[key] = value
                self.assertTrue(validate_spec(spec))

    def test_all_activity_methods_are_valid_block_overrides(self):
        for method in ("UNIQUAC", "UNIQ-RK", "UNIQ-HOC", "NRTL", "NRTL-RK", "NRTL-HOC", "UNIFAC", "UNIFAC-LL"):
            for block_type in ("FLASH3", "DECANTER"):
                with self.subTest(method=method, block_type=block_type):
                    text = f"PROPERTIES PENG-ROB\nBLOCK B1 {block_type}\n  PROPERTIES {method}\n"
                    self.assertEqual(lint_inp_text(text), [])

    def test_decanter_inherits_bare_cubic_is_rejected(self):
        with self.assertRaises(SpecError):
            build_inp(single_block("DECANTER", {"PRES": 1, "TEMP": 320}, method="PENG-ROB"))

    def test_radfrac_activity_override_suppresses_high_inp014(self):
        spec = single_block("HEATER", {"TEMP": 320, "PRES": 1}, method="PENG-ROB")
        spec["components"] = ["WATER", "TOLUENE"]
        spec["streams"][0]["composition"] = {"WATER": 0.5, "TOLUENE": 0.5}
        spec["blocks"] = [{"id": "C1", "type": "RADFRAC", "property_method": "NRTL"}]
        warnings = chem_kb.advise_spec(spec)["warnings"]
        self.assertFalse(any(item["code"] == "INP014" and item["severity"] == "HIGH" for item in warnings))

    def test_block_property_override_validation_and_rendering(self):
        spec = single_block("FLASH3", {"TEMP": 320, "PRES": 1}, method="PENG-ROB")
        self.assertTrue(any("INP014" in error for error in validate_spec(spec)) is False)
        with self.assertRaises(SpecError):
            build_inp(spec)
        spec["blocks"][0]["property_method"] = "NRTL-RK"
        text = build_inp(spec)
        self.assertIn("BLOCK B1 FLASH3\n    PARAM", text)
        self.assertIn("    PROPERTIES NRTL-RK", text)
        self.assertEqual(lint_inp_text(text), [])
        spec["blocks"][0]["property_method"] = "NOT-A-METHOD"
        self.assertTrue(any("property_method" in error for error in validate_spec(spec)))


class Phase3ABlockTests(unittest.TestCase):
    def assert_clean(self, spec, *fragments):
        self.assertEqual(validate_spec(spec), [])
        text = build_inp(spec)
        self.assertEqual(lint_inp_text(text), [])
        for fragment in fragments:
            self.assertIn(fragment, text)
        return text

    def test_pump_power_units_and_efficiencies(self):
        text = self.assert_clean(
            single_block("PUMP", {"POWER": measurement(1, "HP"), "EFF": 0.8, "DEFF": 0.9}),
            "BLOCK B1 PUMP", "POWER=745.69987158227", "EFF=0.8", "DEFF=0.9",
        )
        self.assertNotIn("PARAM \n", text)

    def test_compr_types_and_specs(self):
        for key, value in (("PRES", measurement(200, "kPa")), ("DELP", 2), ("PRATIO", 2), ("POWER", measurement(1, "MW"))):
            with self.subTest(key=key):
                self.assert_clean(single_block("COMPR", {"TYPE": "POLYTROPIC", key: value, "SEFF": 0.8}), "BLOCK B1 COMPR", "TYPE=POLYTROPIC")
        with self.assertRaises(SpecError):
            build_inp(single_block("COMPR", {"PRES": 2, "PRATIO": 2}))

    def test_mcompr_cooler_and_optional_liquid(self):
        text = self.assert_clean(
            single_block(
                "MCOMPR", {
                    "NSTAGE": 3, "PRATIO": measurement(1.5, "1"),
                    "SEFF": measurement(0.8, "1"), "MEFF": measurement(0.9, "1"),
                    "COOLER-TEMP": measurement(40, "C"), "COOLER-PDROP": measurement(100, "kPa"),
                },
                extra_outputs=("LIQUID",),
            ),
            "BLOCK B1 MCOMPR", "NSTAGE=3", "TYPE=ISENTROPIC", "COOLER TEMP=313.15", "PDROP=1 <bar>", "FLASH LIQ=LIQUID",
        )
        self.assertIn("    BLOCK B1 IN=FEED OUT=PRODUCT LIQUID", text)
        flowsheet_line = next(line for line in text.splitlines() if line.strip().startswith("BLOCK B1 IN="))
        self.assertNotIn("LIQ=", flowsheet_line)
        self.assertIn("    FLASH LIQ=LIQUID", text)
        for params in ({"NSTAGE": 1, "PRES": 2}, {"NSTAGE": 2}, {"NSTAGE": 2, "PRES": 2, "PRATIO": 2}):
            with self.subTest(params=params), self.assertRaises(SpecError):
                build_inp(single_block("MCOMPR", params))

    def test_valve_aliases(self):
        for key in ("P-OUT", "PRES", "P-DROP", "DELP"):
            with self.subTest(key=key):
                self.assert_clean(single_block("VALVE", {key: 1}), "BLOCK B1 VALVE")
        self.assert_clean(single_block("VALVE", {"P-OUT": 1, "VALID-PHASES": "VAP-LIQ"}), "VALID-PHASES=VAP-LIQ")
        with self.assertRaises(SpecError):
            build_inp(single_block("VALVE", {"P-OUT": 1, "PRES": 1}))
        with self.assertRaises(SpecError):
            build_inp(single_block("VALVE", {"P-OUT": 1, "VALID-PHASES": "VAP-LIQ-FREEWATER"}))

    def test_requil_nreac_must_match_stoichiometry(self):
        parameters = {"PRES": 10, "DUTY": 0, "STOIC": [{"CO": -1, "H2O": -1, "CO2": 1, "H2": 1}], "NREAC": 1}
        components = {"co", "h2o", "co2", "h2"}
        validate_registry_parameters("REQUIL", parameters, components=components, stream_ids=set())
        for invalid in (2, True):
            with self.subTest(nreac=invalid), self.assertRaisesRegex(ValueError, "NREAC"):
                validate_registry_parameters("REQUIL", {**parameters, "NREAC": invalid},
                                             components=components, stream_ids=set())

    def test_rgibbs_long_valid_phases_maps_to_v15_short_token(self):
        text = self.assert_clean(
            single_block("RGIBBS", {"PRES": 10, "TEMP": 700, "VALID-PHASES": "VAPOR-LIQUID-LIQUID"}),
            "VALID-PHASES=VAP-LIQ-LIQ",
        )
        self.assertNotIn("VALID-PHASES=VAPOR-LIQUID-LIQUID", text)

    def test_flash3_exactly_two_specs_and_feed_alias(self):
        self.assert_clean(single_block("FLASH3", {"PRES": 1, "DUTY": 0}), "BLOCK B1 FLASH3", "PRES=1", "DUTY=0")
        spec = single_block("FLASH3", {"TEMP": 320, "PRES": 1})
        spec["connections"][0]["to"] = "B1:FEED"
        self.assert_clean(spec)
        for params in ({"TEMP": 320}, {"TEMP": 320, "PRES": 1, "VFRAC": 0.5}):
            with self.subTest(params=params), self.assertRaises(SpecError):
                build_inp(single_block("FLASH3", params))

    def test_decanter_multifeed_and_l2_settings(self):
        spec = single_block("DECANTER", {"PRES": 1, "TEMP": 320, "L2-COMPS": ["ETHANOL"], "L2-CUTOFF": 0.2})
        spec["streams"].append(feed("FEED2"))
        spec["connections"][0]["to"] = "B1:IN1"
        spec["connections"].append({"from": "FEED2", "to": "B1:IN2"})
        self.assert_clean(spec, "BLOCK B1 DECANTER", "L2-COMPS ETHANOL", "L2-CUTOFF=0.2")
        with self.assertRaises(SpecError):
            build_inp(single_block("DECANTER", {"PRES": 1, "TEMP": 320, "DUTY": 0}))

    def test_sep_fractions_leave_one_outlet_and_sum_bounds(self):
        spec = single_block("SEP", {"FRACS": {"PRODUCT": {"WATER": 0.7, "ETHANOL": 0.2}}}, extra_outputs=("OTHER",))
        self.assert_clean(spec, "BLOCK B1 SEP", "FRAC STREAM=PRODUCT SUBSTREAM=MIXED COMPS=WATER ETHANOL FRACS=0.7 0.2")
        spec["blocks"][0]["parameters"]["FRACS"]["OTHER"] = {"WATER": 0.4}
        self.assertTrue(validate_spec(spec))
        with self.assertRaises(SpecError):
            build_inp(single_block("SEP", {"FRACS": {"PRODUCT": {"WATER": 1}, "OTHER": {"ETHANOL": 1}}}, extra_outputs=("OTHER",)))

    def test_sep2_aliases_and_concept_warning(self):
        spec = single_block("SEP2", {"FRACS": {"WATER": 0.9, "ETHANOL": 0.1}})
        self.assert_clean(spec, "BLOCK B1 SEP2", "COMPS=WATER ETHANOL FRACS=0.9 0.1")
        advisory = chem_kb.advise_spec(spec)
        warning = next(item for item in advisory["warnings"] if item["code"] == "CONCEPTUAL_SEPARATOR")
        self.assertEqual(warning["severity"], "MEDIUM")
        sep = single_block("SEP", {"FRACS": {"PRODUCT": {"WATER": 0.8}}}, extra_outputs=("OTHER",))
        self.assertTrue(any(item["code"] == "CONCEPTUAL_SEPARATOR" for item in chem_kb.advise_spec(sep)["warnings"]))

    def test_mheatx_paired_channels_and_degrees_of_freedom(self):
        spec = {
            "name": "mheatx", "property_method": "NRTL", "components": ["WATER", "ETHANOL"],
            "streams": [feed("HOT"), feed("COLD"), {"id": "HOTOUT"}, {"id": "COLDOUT"}],
            "blocks": [{"id": "MX", "type": "MHEATX", "parameters": {"MIN-TAPP": 5, "STREAMS": [
                {"in": "HOT", "out": "HOTOUT", "side": "HOT", "TEMP": measurement(80, "C")},
                {"in": "COLD", "out": "COLDOUT", "side": "COLD", "PDROP": 0.1},
            ]}}],
            "connections": [
                {"from": "HOT", "to": "MX:HOT-IN1"}, {"from": "COLD", "to": "MX:COLD-IN1"},
                {"from": "MX:HOT-OUT1", "to": "HOTOUT"}, {"from": "MX:COLD-OUT1", "to": "COLDOUT"},
            ],
        }
        text = self.assert_clean(
            spec,
            "HOT-SIDE IN=HOT OUT=HOTOUT TEMP=353.15",
            "COLD-SIDE IN=COLD OUT=COLDOUT PRES=-0.1",
        )
        self.assertNotIn("STREAMS=", text)
        zero_drop = copy.deepcopy(spec)
        zero_drop["blocks"][0]["parameters"]["STREAMS"][1]["PDROP"] = 0
        self.assertIn("COLD-SIDE IN=COLD OUT=COLDOUT PRES=0", self.assert_clean(zero_drop))
        direct_pressure = copy.deepcopy(spec)
        record = direct_pressure["blocks"][0]["parameters"]["STREAMS"][1]
        del record["PDROP"]
        record["PRES"] = measurement(2, "bar")
        with self.assertRaises(SpecError):
            build_inp(direct_pressure)
        negative_drop = copy.deepcopy(spec)
        negative_drop["blocks"][0]["parameters"]["STREAMS"][1]["PDROP"] = -0.1
        with self.assertRaises(SpecError):
            build_inp(negative_drop)
        for mutate in ("all", "none", "mismatch"):
            bad = copy.deepcopy(spec)
            if mutate == "all":
                bad["blocks"][0]["parameters"]["STREAMS"][1]["TEMP"] = 300
            elif mutate == "none":
                del bad["blocks"][0]["parameters"]["STREAMS"][0]["TEMP"]
                del bad["blocks"][0]["parameters"]["STREAMS"][1]["PDROP"]
            else:
                bad["blocks"][0]["parameters"]["STREAMS"][0]["out"] = "COLDOUT"
            with self.subTest(mutate=mutate), self.assertRaises(SpecError):
                build_inp(bad)

    def test_new_block_port_contracts(self):
        for block_type, params, outputs in (
            ("PUMP", {"PRES": 2}, ()),
            ("FLASH3", {"TEMP": 320, "PRES": 1}, ("VAP",)),
            ("SEP2", {"FRACS": {"WATER": 1}}, ("BOT",)),
        ):
            spec = single_block(block_type, params)
            spec["connections"] = spec["connections"][:1 + len(outputs)]
            with self.subTest(block_type=block_type), self.assertRaises(SpecError):
                build_inp(spec)


class Phase3AIntegrationTests(unittest.TestCase):
    def test_compression_heater_flash3_decanter_pump_is_built_without_inp014(self):
        spec = {
            "name": "phase3a-combined", "property_method": "PENG-ROB",
            "components": ["WATER", "ETHANOL", "CO2", "H2"],
            "streams": [
                feed(), {"id": "COMPRESSED"}, {"id": "HOT"}, {"id": "VAP"},
                {"id": "AQUEOUS"}, {"id": "ORGANIC"}, {"id": "PUMPED"},
            ],
            "blocks": [
                {"id": "K1", "type": "COMPR", "parameters": {"PRES": measurement(20, "bar"), "SEFF": 0.8}},
                {"id": "H1", "type": "HEATER", "parameters": {"TEMP": 330, "PRES": 20}},
                {"id": "F1", "type": "FLASH3", "property_method": "NRTL", "parameters": {"TEMP": 320, "PRES": 18}},
                {"id": "D1", "type": "DECANTER", "property_method": "UNIQUAC", "parameters": {"PRES": 17, "TEMP": 315}},
                {"id": "P1", "type": "PUMP", "parameters": {"PRES": 25, "EFF": 0.8}},
            ],
            "connections": [
                {"from": "FEED", "to": "K1:IN"}, {"from": "K1:OUT", "to": "COMPRESSED"},
                {"from": "COMPRESSED", "to": "H1:IN"}, {"from": "H1:OUT", "to": "HOT"},
                {"from": "HOT", "to": "F1:IN"}, {"from": "F1:VAP", "to": "VAP"},
                {"from": "F1:LIQ1", "to": "AQUEOUS"}, {"from": "F1:LIQ2", "to": "ORGANIC"},
                {"from": "ORGANIC", "to": "D1:IN"}, {"from": "D1:LIQ1", "to": "AQUEOUS2"},
                {"from": "D1:LIQ2", "to": "ORGANIC2"}, {"from": "ORGANIC2", "to": "P1:IN"},
                {"from": "P1:OUT", "to": "PUMPED"},
            ],
        }
        spec["streams"].extend([{"id": "AQUEOUS2"}, {"id": "ORGANIC2"}])
        with tempfile.TemporaryDirectory() as directory:
            result = build_from_spec(spec, directory)
            self.assertEqual(result["status"], "BUILT")
            advisory = json.loads((Path(directory).resolve() / "engineering_advisory.json").read_text(encoding="utf-8"))
            self.assertEqual(lint_inp_text(Path(result["input_path"]).read_text(encoding="utf-8")), [])
        self.assertFalse([item for item in advisory["warnings"] if item["code"] == "INP014" and item["severity"] == "HIGH"])


if __name__ == "__main__":
    unittest.main()
