import json
import importlib.util
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "aspen-plus-automation" / "scripts" / "flowsheet_spec.py"
sys.path.insert(0, str(SCRIPT.parent))
MODULE_SPEC = importlib.util.spec_from_file_location("flowsheet_spec", SCRIPT)
assert MODULE_SPEC and MODULE_SPEC.loader
flowsheet_spec = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(flowsheet_spec)


MINIMAL_SPEC = {
    "name": "demo",
    "property_method": "PENG-ROB",
    "components": ["WATER", "ETHANOL"],
    "streams": [
        {
            "id": "FEED",
            "temperature": {"value": 300, "unit": "K"},
            "pressure": {"value": 1, "unit": "bar"},
            "flow": {"value": 10, "unit": "kmol/hr"},
            "composition": {"WATER": 0.5, "ETHANOL": 0.5},
        }
    ],
    "blocks": [{"id": "FLASH", "type": "FLASH2"}],
    "connections": [{"from": "FEED", "to": "FLASH:FEED"}],
}


class FlowsheetSpecCliTests(unittest.TestCase):
    def run_cli(self, payload):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "input.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(SCRIPT), "validate", str(path)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )

    def test_valid_spec_returns_plan(self):
        result = self.run_cli(MINIMAL_SPEC)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VALID", result.stdout)
        self.assertIn("build_block", result.stdout)

    def test_missing_stream_composition_is_rejected(self):
        invalid = json.loads(json.dumps(MINIMAL_SPEC))
        invalid["streams"][0].pop("composition")
        result = self.run_cli(invalid)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("composition", result.stderr.lower())


class FlowsheetSpecSemanticTests(unittest.TestCase):
    def copy_spec(self):
        return json.loads(json.dumps(MINIMAL_SPEC))

    def errors(self, spec):
        return flowsheet_spec.validate_spec(spec)

    def test_legacy_offline_spec_without_authorization_is_valid(self):
        self.assertEqual(self.errors(self.copy_spec()), [])

    def test_stream_composition_must_reference_declared_component(self):
        spec = self.copy_spec()
        spec["streams"][0]["composition"] = {"WATER": 0.5, "METHANOL": 0.5}
        errors = self.errors(spec)
        self.assertTrue(any("unknown component" in error.lower() for error in errors))

    def test_component_object_with_long_database_name_is_valid(self):
        spec = self.copy_spec()
        spec["components"] = [{"id": "ETHYL-AC", "name": "ETHYL-ACETATE", "type": "CONV"}]
        spec["streams"][0]["composition"] = {"ETHYL-AC": 1.0}
        spec["results"] = [{
            "path": r"\Data\Streams\PRODUCT\Output\MOLEFLOW\MIXED\ETHYL-AC",
            "unit": "kmol/hr",
            "comparator": ">",
            "value": 0,
            "tolerance": 0,
            "required": True,
        }]
        self.assertEqual(self.errors(spec), [])

    def test_long_component_string_gets_object_form_hint(self):
        spec = self.copy_spec()
        spec["components"] = ["ETHYL-ACETATE"]
        spec["streams"][0]["composition"] = {"ETHYL-ACETATE": 1.0}
        errors = self.errors(spec)
        self.assertTrue(any("8" in error and "object" in error.lower() for error in errors))

    def test_component_object_id_over_eight_is_rejected(self):
        spec = self.copy_spec()
        spec["components"] = [{"id": "ETHYL-ACETATE", "name": "ETHYL-ACETATE"}]
        spec["streams"][0]["composition"] = {"ETHYL-ACETATE": 1.0}
        errors = self.errors(spec)
        self.assertTrue(any(".id" in error and "8" in error and "shorter" in error.lower() for error in errors))

    def test_result_path_rejects_database_name_instead_of_id(self):
        spec = self.copy_spec()
        spec["components"] = [{"id": "ETHYL-AC", "name": "ETHYL-ACETATE"}]
        spec["streams"][0]["composition"] = {"ETHYL-AC": 1.0}
        spec["results"] = [{
            "path": r"\Data\Streams\PRODUCT\Output\MOLEFLOW\MIXED\ETHYL-ACETATE",
            "unit": "kmol/hr",
            "comparator": ">",
            "value": 0,
            "tolerance": 0,
            "required": True,
        }]
        errors = self.errors(spec)
        self.assertTrue(any("unknown component" in error.lower() and "ETHYL-ACETATE" in error for error in errors))

    def test_boolean_and_nonfinite_numbers_are_rejected(self):
        spec = self.copy_spec()
        spec["streams"][0]["composition"]["WATER"] = True
        spec["streams"][0]["flow"]["value"] = math.inf
        errors = self.errors(spec)
        self.assertTrue(any("finite" in error.lower() for error in errors))
        self.assertTrue(any("numeric" in error.lower() for error in errors))

    def test_model_type_is_case_folded_and_compr_is_supported(self):
        spec = self.copy_spec()
        spec["blocks"][0]["type"] = " fLaSh2 "
        self.assertEqual(self.errors(spec), [])
        operation = next(op for op in flowsheet_spec.build_plan(spec) if op["op"] == "build_block")
        self.assertEqual(operation["type"], "FLASH2")
        spec["blocks"][0]["type"] = "COMPR"
        spec["blocks"][0]["parameters"] = {"PRES": 2}
        self.assertEqual(self.errors(spec), [])
        operation = next(op for op in flowsheet_spec.build_plan(spec) if op["op"] == "build_block")
        self.assertEqual(operation["type"], "COMPR")
        spec["blocks"][0]["type"] = "UNKNOWN"
        self.assertTrue(any("unsupported" in error.lower() for error in self.errors(spec)))

    def test_radfrac_requires_complete_stage_and_feed_configuration(self):
        spec = self.copy_spec()
        spec["blocks"] = [{"id": "COLUMN", "type": "RADFRAC", "parameters": {"nstage": 20}}]
        self.assertTrue(any("feeds" in error.lower() for error in self.errors(spec)))

    def test_radfrac_bottom_flow_cannot_exceed_total_feed(self):
        from scripts.tests.test_flowsheet_builder import radfrac_case
        spec = radfrac_case()
        spec["blocks"][0]["parameters"]["COL-SPECS"]["MOLE-B"] = 20
        errors = self.errors(spec)
        self.assertTrue(any("exceeds total feed flow 10" in error for error in errors))
        spec["blocks"][0]["parameters"]["COL-SPECS"]["MOLE-B"] = 5
        spec["blocks"][0]["parameters"]["VARIES"][0]["upper"] = 50
        errors = self.errors(spec)
        self.assertTrue(any("VARIES.upper=50 exceeds total feed flow 10" in error for error in errors))

    def test_fsplit_rejects_negative_remainder_fractions_and_flows(self):
        from scripts.tests.test_flowsheet_builder import mixer_split_spec

        spec = mixer_split_spec()
        split = next(block for block in spec["blocks"] if block["type"] == "FSPLIT")
        split["parameters"] = {"MOLE-FRAC": {"P1": 0.6, "P2": 0.5}}
        self.assertTrue(any("MOLE-FRAC must sum to at most 1" in error for error in self.errors(spec)))
        split["parameters"] = {"MOLE-FRAC": {"P1": 0.6, "P2": 0.4}}
        self.assertEqual(self.errors(spec), [])

        split["parameters"] = {"MOLE-FLOW": {"P1": 12, "P2": 9}}
        self.assertTrue(any("MOLE-FLOW must sum to at most total feed flow 20" in error for error in self.errors(spec)))
        split["parameters"] = {"MOLE-FLOW": {"P1": 12, "P2": 8}}
        self.assertEqual(self.errors(spec), [])

    def test_heatx_requires_complete_parameter_configuration(self):
        spec = self.copy_spec()
        spec["blocks"] = [{"id": "HX", "type": "HEATX", "parameters": {}}]
        self.assertTrue(any("heatx" in error.lower() and "parameters" in error.lower() for error in self.errors(spec)))

    def test_result_requires_data_path(self):
        spec = self.copy_spec()
        spec["results"] = [{"unit": "C"}]
        errors = self.errors(spec)
        self.assertTrue(any("result" in error.lower() and "path" in error.lower() for error in errors))

    def test_authorization_values_must_be_booleans_but_are_not_consent(self):
        spec = self.copy_spec()
        spec["authorization"] = {"allow_run": "yes"}
        errors = self.errors(spec)
        self.assertTrue(any("authorization" in error.lower() and "boolean" in error.lower() for error in errors))

    def test_bidirectional_connections_require_explicit_block_port(self):
        spec = self.copy_spec()
        spec["connections"] = [{"from": "FEED", "to": "FLASH"}]
        errors = self.errors(spec)
        self.assertTrue(any("port" in error.lower() for error in errors))

    def test_duplicate_stream_producer_and_consumer_are_rejected(self):
        spec = self.copy_spec()
        spec["streams"] += [
            {"id": "PRODUCT"},
            {"id": "PRODUCT2"},
        ]
        spec["connections"] = [
            {"from": "FEED", "to": "FLASH:IN"},
            {"from": "FEED", "to": "FLASH:FEED"},
            {"from": "FLASH:VAP", "to": "PRODUCT"},
            {"from": "FLASH:LIQ", "to": "PRODUCT"},
        ]
        errors = self.errors(spec)
        self.assertTrue(any("consumer" in error.lower() for error in errors))
        self.assertTrue(any("producer" in error.lower() for error in errors))

    def test_incomplete_reaction_and_design_spec_declarations_are_rejected(self):
        spec = self.copy_spec()
        spec["reactions"] = [{"id": "R1", "type": "POWERLAW"}]
        spec["design_specs"] = [{"id": "DS1"}]
        self.assertTrue(any("required" in error.lower() for error in self.errors(spec)))
        with self.assertRaises(flowsheet_spec.SpecError):
            flowsheet_spec.build_plan(spec)

    def test_ids_are_unique_after_case_folding_across_collections(self):
        spec = self.copy_spec()
        spec["blocks"][0]["id"] = "feed"
        self.assertTrue(any("duplicate" in error.lower() and "id" in error.lower() for error in self.errors(spec)))

    def test_composition_component_ids_are_case_folded_for_duplicates(self):
        spec = self.copy_spec()
        spec["streams"][0]["composition"] = {"water": 0.5, "WATER": 0.5}
        self.assertTrue(any("duplicate" in error.lower() for error in self.errors(spec)))

    def test_disconnected_block_is_rejected(self):
        spec = self.copy_spec()
        spec["blocks"].append({"id": "H2", "type": "HEATER"})
        self.assertTrue(any("connected" in error.lower() for error in self.errors(spec)))

    def test_unknown_block_port_is_rejected(self):
        spec = self.copy_spec()
        spec["connections"] = [{"from": "FEED", "to": "FLASH:TYPO"}]
        self.assertTrue(any("port" in error.lower() for error in self.errors(spec)))

    def test_stream_endpoint_cannot_have_a_port(self):
        spec = self.copy_spec()
        spec["connections"] = [{"from": "FEED:RAW", "to": "FLASH:FEED"}]
        self.assertTrue(any("stream" in error.lower() and "port" in error.lower() for error in self.errors(spec)))

    def test_explicit_stream_role_must_match_graph(self):
        spec = self.copy_spec()
        spec["streams"][0]["role"] = "product"
        self.assertTrue(any("role" in error.lower() for error in self.errors(spec)))

    def test_product_stream_may_omit_feed_inputs(self):
        spec = self.copy_spec()
        spec["streams"][0]["role"] = "feed"
        spec["streams"].append({"id": "PRODUCT", "role": "product"})
        spec["connections"].append({"from": "FLASH:VAP", "to": "PRODUCT"})
        self.assertEqual(self.errors(spec), [])

    def test_cycle_requires_a_declared_tear_stream(self):
        spec = self.copy_spec()
        spec["blocks"] = [
            {"id": "MIX", "type": "MIXER"},
            {"id": "SPLIT", "type": "FSPLIT"},
        ]
        spec["streams"].extend({"id": name} for name in ("S1", "PRODUCT", "RECYCLE"))
        spec["connections"] = [
            {"from": "FEED", "to": "MIX:IN1"},
            {"from": "MIX:OUT", "to": "S1"},
            {"from": "S1", "to": "SPLIT:IN"},
            {"from": "SPLIT:OUT1", "to": "PRODUCT"},
            {"from": "SPLIT:OUT2", "to": "RECYCLE"},
            {"from": "RECYCLE", "to": "MIX:IN2"},
        ]
        self.assertTrue(any("tear" in error.lower() for error in self.errors(spec)))

    def test_unknown_block_parameter_is_rejected(self):
        spec = self.copy_spec()
        spec["blocks"][0]["parameters"] = {"MYSTERY": 1}
        self.assertTrue(any("parameter" in error.lower() for error in self.errors(spec)))

    def test_flow_and_pressure_must_be_physical(self):
        spec = self.copy_spec()
        spec["streams"][0]["flow"]["value"] = -1
        spec["streams"][0]["pressure"]["value"] = 0
        errors = self.errors(spec)
        self.assertTrue(any("flow" in error.lower() and "negative" in error.lower() for error in errors))
        self.assertTrue(any("pressure" in error.lower() and "positive" in error.lower() for error in errors))

    def test_result_declaration_requires_all_acceptance_fields(self):
        spec = self.copy_spec()
        result = {
            "path": r"\Data\Streams\FEED\Output\RES_TEMP",
            "unit": "K",
            "comparator": "==",
            "value": 300,
            "tolerance": 0.1,
            "required": True,
        }
        spec["results"] = [result]
        self.assertEqual(self.errors(spec), [])
        for key in ("unit", "comparator", "value", "tolerance", "required"):
            invalid = self.copy_spec()
            incomplete = dict(result)
            incomplete.pop(key)
            invalid["results"] = [incomplete]
            self.assertTrue(any(key in error.lower() for error in self.errors(invalid)), key)

    def test_result_comparator_tolerance_and_required_are_strict(self):
        spec = self.copy_spec()
        result = {
            "path": r"\Data\Streams\FEED\Output\RES_TEMP",
            "unit": "K",
            "comparator": "~",
            "value": math.inf,
            "tolerance": -1,
            "required": "yes",
        }
        spec["results"] = [result]
        errors = self.errors(spec)
        for expected in ("comparator", "finite", "tolerance", "required"):
            self.assertTrue(any(expected in error.lower() for error in errors), expected)

    def test_nested_block_parameter_must_be_finite(self):
        spec = self.copy_spec()
        spec["blocks"][0]["parameters"] = {"TEMP": math.nan}
        self.assertTrue(any("finite" in error.lower() for error in self.errors(spec)))


if __name__ == "__main__":
    unittest.main()
