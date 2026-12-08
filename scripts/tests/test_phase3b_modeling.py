from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(ROOT))

import flowsheet_builder
import rplug_com
from block_registry import validate_parameters as validate_registry_parameters
from chem_kb import advise_spec
from flowsheet_spec import validate_spec
from inp_lint import lint_inp_text
from scripts.tests import test_flowsheet_builder as fixtures
from scripts.tests import test_flowsheet_patch as patch_fixtures


def measurement(value, unit):
    return {"value": value, "unit": unit}


def reactor_spec(block_type, parameters):
    streams = [
        {
            "id": "FEED", "role": "feed",
            "temperature": measurement(500, "K"), "pressure": measurement(10, "bar"),
            "flow": measurement(10, "kmol/hr"), "composition": {"CO": 0.5, "H2": 0.5},
        },
        {"id": "PRODUCT", "role": "product"},
    ]
    connections = [
        {"from": "FEED", "to": "R1:FEED"},
        {"from": "R1:PRODUCT", "to": "PRODUCT"},
    ]
    if block_type == "REQUIL":
        streams.append({"id": "LIQUID", "role": "product"})
        connections = [
            {"from": "FEED", "to": "R1:FEED"},
            {"from": "R1:VAP", "to": "PRODUCT"},
            {"from": "R1:LIQ", "to": "LIQUID"},
        ]
    return {
        "name": f"{block_type.lower()}-contract",
        "property_method": "PENG-ROB",
        "components": ["CO", "H2", "CO2", "H2O", "CH3OH", "N2"],
        "streams": streams,
        "blocks": [{"id": "R1", "type": block_type, "parameters": parameters}],
        "connections": connections,
    }


class Phase3BReactorTests(unittest.TestCase):
    def assert_clean(self, spec, *fragments):
        self.assertEqual(validate_spec(spec), [])
        text = flowsheet_builder.build_inp(spec)
        self.assertEqual(lint_inp_text(text), [])
        for fragment in fragments:
            self.assertIn(fragment, text)
        return text

    def test_rgibbs_multi_feed_and_inert_fractions(self):
        spec = reactor_spec("RGIBBS", {
            "PRES": measurement(10, "bar"), "TEMP": measurement(700, "K"),
            "NPHASE": 1, "VALID-PHASES": "VAPOR-ONLY", "INERTS": {"N2": 0.1},
        })
        spec["streams"].insert(1, {
            "id": "STEAM", "role": "feed", "temperature": measurement(400, "K"),
            "pressure": measurement(10, "bar"), "flow": measurement(2, "kmol/hr"),
            "composition": {"H2O": 1.0},
        })
        spec["connections"].insert(1, {"from": "STEAM", "to": "R1:FEED2"})
        self.assert_clean(spec, "BLOCK R1 IN=FEED STEAM OUT=PRODUCT", "INERTS N2 0.1")

    def test_rgibbs_without_inerts_does_not_render_mass_yield(self):
        text = self.assert_clean(
            reactor_spec("RGIBBS", {"PRES": 10, "TEMP": 700}),
            "BLOCK R1 RGIBBS", "PARAM TEMP=700 PRES=10",
        )
        self.assertNotIn("INERTS", text)
        self.assertNotIn("MASS-YIELD", text)

    def test_requil_stoichiometry_and_temperature_approach(self):
        spec = reactor_spec("REQUIL", {
            "PRES": measurement(10, "bar"), "DUTY": measurement(0, "W"),
            "STOIC": [{"CO": -1, "H2O": -1, "CO2": 1, "H2": 1}],
            "TEMP-APPROACH": {1: measurement(5, "K")},
        })
        self.assert_clean(
            spec,
            "BLOCK R1 IN=FEED OUT=PRODUCT LIQUID",
            "PARAM NREAC=1 DUTY=0 PRES=10",
            "STOIC 1 CO -1 * / H2O -1 * / CO2 1 * / H2 1 *",
            "TAPP-SPEC 1 5",
            "TAPP-CHECK 1 NONE",
        )

    def test_ryield_conservation_and_conceptual_warning(self):
        spec = reactor_spec("RYIELD", {
            "PRES": measurement(10, "bar"), "TEMP": measurement(700, "K"),
            "MASS-YIELD": {"CO2": 0.4, "H2O": 0.6},
        })
        self.assert_clean(spec, "MASS-YIELD MIXED COMPS=CO2 H2O YIELDS=0.4 0.6")
        warnings = advise_spec(spec)["warnings"]
        self.assertTrue(any(item["code"] == "CONCEPTUAL_REACTOR" and item["severity"] == "MEDIUM" for item in warnings))
        spec["blocks"][0]["parameters"]["MASS-YIELD"]["CO2"] = 0.5
        self.assertTrue(any("sum to 1" in error for error in validate_spec(spec)))

    def test_nested_component_keys_require_strings_and_unique_casefolding(self):
        cases = [
            ("SEP", {"FRACS": {1: {"WATER": 0.5}}}),
            ("SEP", {"FRACS": {"PRODUCT": {1: 0.5}}}),
            ("SEP2", {"FRACS": {1: 0.5}}),
            ("RYIELD", {"PRES": 10, "TEMP": 700, "MASS-YIELD": {1: 1}}),
            ("RYIELD", {"PRES": 10, "TEMP": 700, "MASS-YIELD": {"CO2": 0.4, " co2 ": 0.6}}),
            ("SEP", {"FRACS": {"PRODUCT": {"WATER": 0.4, " water ": 0.6}}}),
            ("SEP2", {"FRACS": {"WATER": 0.4, " water ": 0.6}}),
            ("RGIBBS", {"PRES": 10, "TEMP": 700, "INERTS": {"N2": 0.4, " n2 ": 0.6}}),
        ]
        for block_type, parameters in cases:
            with self.subTest(block_type=block_type, parameters=parameters), self.assertRaises(ValueError):
                validate_registry_parameters(
                    block_type, parameters,
                    components={"water", "co2", "n2"}, stream_ids={"product", "product1"},
                    output_streams=["PRODUCT", "PRODUCT1"],
                )

    def test_generic_rplug_route_and_explicit_switch(self):
        spec = copy.deepcopy(fixtures.powerlaw_rplug_case())
        spec["blocks"][0]["parameters"].update({
            "TYPE": "T-SPEC", "TEMP": measurement(500, "K"), "PDROP": measurement(0.1, "bar"),
        })
        self.assertFalse(rplug_com.matches_golden_candidate(spec))
        self.assert_clean(spec, "T-SPEC 0 500 / 1 500", "PDROP=0.1 <bar>")
        spec["blocks"][0]["parameters"].pop("TEMP")
        spec["blocks"][0]["parameters"]["T-SPEC"] = [
            {"location": 0.0, "temp": measurement(450, "K")},
            {"location": 1.0, "temp": measurement(550, "K")},
        ]
        self.assertIn("T-SPEC 0 450 / 1 550", flowsheet_builder.build_inp(spec))
        spec["rplug_backend"] = "golden_bkp"
        with tempfile.TemporaryDirectory() as directory:
            expected_error = flowsheet_builder.SpecError if rplug_com.has_golden_bkp() else rplug_com.RplugSpecError
            expected_message = "extended block parameters" if rplug_com.has_golden_bkp() else "rplug_backend"
            with self.assertRaisesRegex(expected_error, expected_message):
                flowsheet_builder.build_from_spec(spec, Path(directory).resolve(), allow_run=False)

    def test_generic_rplug_auto_handles_non_methanol_and_recycle(self):
        non_methanol = copy.deepcopy(fixtures.powerlaw_rplug_case())
        non_methanol["components"] = ["CO", "H2", "CH4"]
        reaction = non_methanol["reactions"][0]["reactions"][0]
        reaction["stoichiometry"] = {"CO": -1, "H2": -2, "CH4": 1}
        reaction["exponents"] = {"CO": 1, "H2": 2, "CH4": 0}
        self.assertFalse(rplug_com.matches_golden_candidate(non_methanol))
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            summary = flowsheet_builder.build_from_spec(non_methanol, workspace, allow_run=False)
            self.assertEqual(Path(summary["input_path"]).name, "build.inp")

        loop = copy.deepcopy(fixtures.powerlaw_rplug_case())
        loop["streams"] = [
            loop["streams"][0],
            {"id": "REC", "role": "tear", "temperature": measurement(500, "K"),
             "pressure": measurement(10, "bar"), "flow": measurement(5, "kmol/hr"),
             "composition_basis": "MOLE-FLOW", "composition": {"CO": 2.5, "H2": 2.5}},
            {"id": "MIXOUT", "role": "intermediate"},
            {"id": "RXOUT", "role": "intermediate"},
            loop["streams"][1],
        ]
        loop["blocks"] = [
            {"id": "M1", "type": "MIXER"}, loop["blocks"][0],
            {"id": "S1", "type": "FSPLIT", "parameters": {"MOLE-FRAC": {"PRODUCT": 0.5}}},
        ]
        loop["connections"] = [
            {"from": "FEED", "to": "M1:IN1"}, {"from": "REC", "to": "M1:IN2"},
            {"from": "M1:OUT", "to": "MIXOUT"}, {"from": "MIXOUT", "to": "R1:IN"},
            {"from": "R1:OUT", "to": "RXOUT"}, {"from": "RXOUT", "to": "S1:IN"},
            {"from": "S1:OUT1", "to": "PRODUCT"}, {"from": "S1:OUT2", "to": "REC"},
        ]
        loop["recycle"] = {"tears": ["REC"], "method": "WEGSTEIN", "max_iterations": 50, "tolerance": 0.001}
        self.assertFalse(rplug_com.matches_golden_candidate(loop))
        self.assertIn("CONVERGENCE CV WEGSTEIN", flowsheet_builder.build_inp(loop))


class Phase3BCalculatorRecycleTests(unittest.TestCase):
    def calculator_spec(self):
        spec = copy.deepcopy(fixtures.heater_spec())
        spec["calculators"] = [{
            "id": "C1",
            "defines": [
                {"name": "PT", "mode": "READ", "kind": "STREAM-VAR", "stream": "PRODUCT",
                 "substream": "MIXED", "variable": "TEMP"},
                {"name": "FT", "mode": "WRITE", "kind": "STREAM-VAR", "stream": "FEED",
                 "substream": "MIXED", "variable": "TEMP"},
            ],
            "fortran_lines": ["FT = PT + 1"],
            "execute": {"when": "BEFORE", "block": "H1"},
        }]
        return spec

    def test_calculator_compiles_with_fixed_records_and_skeleton(self):
        spec = self.calculator_spec()
        self.assertEqual(validate_spec(spec), [])
        text = flowsheet_builder.build_inp(spec)
        self.assertEqual(lint_inp_text(text), [])
        self.assertIn("DATABANKS 'APV150 ASPENPCD'", text)
        self.assertIn("SOLVE\n    RUN-MODE MODE=SIM\n\nFLOWSHEET", text)
        self.assertLess(text.index("DATABANKS"), text.index("COMPONENTS"))
        self.assertLess(text.index("PROPERTIES"), text.index("SOLVE"))
        self.assertLess(text.index("SOLVE"), text.index("FLOWSHEET"))
        self.assertEqual(text.count("\nSOLVE\n"), 1)
        self.assertIn("F     FT = PT + 1", text)
        self.assertIn("READ-VARS PT", text)
        self.assertIn("WRITE-VARS FT", text)
        self.assertIn("EXECUTE BEFORE BLOCK H1", text)

    def test_calculator_rejects_product_write_long_id_and_dangerous_fortran(self):
        spec = self.calculator_spec()
        spec["calculators"][0]["defines"][1]["stream"] = "PRODUCT"
        self.assertTrue(any("only external FEED" in error for error in validate_spec(spec)))
        for stream_id in ("MID", "R1"):
            with self.subTest(stream=stream_id):
                spec = self.two_loop_spec()
                spec["calculators"] = [{
                    "id": "C1",
                    "defines": [
                        {"name": "FV", "mode": "READ", "kind": "STREAM-VAR", "stream": "FEED",
                         "substream": "MIXED", "variable": "TEMP"},
                        {"name": "TV", "mode": "WRITE", "kind": "STREAM-VAR", "stream": stream_id,
                         "substream": "MIXED", "variable": "TEMP"},
                    ],
                    "fortran_lines": ["TV = FV"],
                }]
                self.assertTrue(any("only external FEED" in error for error in validate_spec(spec)))
        spec = self.calculator_spec()
        spec["calculators"][0]["id"] = "TOOLONGID"
        self.assertTrue(any("at most 8" in error for error in validate_spec(spec)))
        spec = self.calculator_spec()
        spec["calculators"][0]["fortran_lines"] = ["CALL SYSTEM('calc')"]
        self.assertTrue(any("dangerous" in error for error in validate_spec(spec)))

    def test_calculator_block_var_read_allowed_and_all_writes_forbidden(self):
        spec = self.calculator_spec()
        spec["calculators"][0]["defines"][0] = {
            "name": "PT", "mode": "READ", "kind": "BLOCK-VAR", "block": "H1",
            "sentence": "PARAM", "variable": "TEMP",
        }
        self.assertEqual(validate_spec(spec), [])
        self.assertIn("DEFINE PT BLOCK-VAR BLOCK=H1 SENTENCE=PARAM VARIABLE=TEMP", flowsheet_builder.build_inp(spec))

        write_block_var = copy.deepcopy(spec)
        write_block_var["calculators"][0]["defines"][1] = {
            "name": "FT", "mode": "WRITE", "kind": "BLOCK-VAR", "block": "H1",
            "sentence": "PARAM", "variable": "TEMP",
        }
        errors = validate_spec(write_block_var)
        self.assertTrue(any("WRITE BLOCK-VAR is forbidden" in error for error in errors))

        rstoic = copy.deepcopy(write_block_var)
        rstoic["blocks"][0].update({
            "type": "RSTOIC",
            "parameters": {
                "TEMP": 350, "PRES": 1, "STOIC": [{"WATER": -1, "ETHANOL": 1}], "CONV": [0.5],
            },
        })
        rstoic["calculators"][0]["defines"][1]["variable"] = "CONV"
        self.assertTrue(any("WRITE BLOCK-VAR is forbidden" in error for error in validate_spec(rstoic)))

        fsplit = copy.deepcopy(fixtures.mixer_split_spec())
        fsplit["calculators"] = [{
            "id": "C1",
            "defines": [
                {"name": "PT", "mode": "READ", "kind": "STREAM-VAR", "stream": "P1",
                 "substream": "MIXED", "variable": "TEMP"},
                {"name": "FR", "mode": "WRITE", "kind": "BLOCK-VAR", "block": "S1",
                 "sentence": "PARAM", "variable": "FRAC"},
            ],
            "fortran_lines": ["FR = 0.5 * PT"],
        }]
        self.assertTrue(any("WRITE BLOCK-VAR is forbidden" in error for error in validate_spec(fsplit)))

    def test_calculator_folds_long_fortran_records_at_column_72(self):
        spec = self.calculator_spec()
        spec["calculators"][0]["fortran_lines"] = [
            "FT = PT + 1 + 2 + 3 + 4 + 5 + 6 + 7 + 8 + 9 + 10 + 11 + 12 + 13 + 14 + 15"
        ]
        text = flowsheet_builder.build_inp(spec)
        self.assertEqual(lint_inp_text(text), [])
        records = [line for line in text.splitlines() if line.startswith("F     ") or line.startswith("     &")]
        self.assertGreaterEqual(len(records), 2)
        self.assertTrue(all(len(line) <= 72 for line in records))
        self.assertTrue(records[1].startswith("     &"))

    def test_fortran_wrapping_never_splits_quoted_literals(self):
        spec = self.calculator_spec()
        literal = "A" * 35 + " " + "B" * 24
        statement = f"FT = '{literal}' + PT + 1"
        spec["calculators"][0]["fortran_lines"] = [statement]
        text = flowsheet_builder.build_inp(spec)
        records = [line for line in text.splitlines() if line.startswith("F     ") or line.startswith("     &")]
        self.assertGreaterEqual(len(records), 2)
        self.assertTrue(all(len(line) <= 72 for line in records))
        rebuilt = records[0][6:] + " " + " ".join(line[6:] for line in records[1:])
        self.assertEqual(rebuilt, statement)
        for record in records:
            self.assertEqual(record.count("'") % 2, 0)
        self.assertIn(literal, " ".join(records))

        spec["calculators"][0]["fortran_lines"] = ["FT = " + "A" * 70]
        with self.assertRaisesRegex(flowsheet_builder.SpecError, "safe split point"):
            flowsheet_builder.build_inp(spec)

    def two_loop_spec(self):
        spec = {
            "name": "two-loop-contract", "property_method": "PENG-ROB",
            "components": ["WATER", "ETHANOL"],
            "streams": [
                fixtures.feed("FEED"),
                {"id": "R1", "role": "tear", "temperature": measurement(300, "K"),
                 "pressure": measurement(1, "bar"), "flow": measurement(5, "kmol/hr"),
                 "composition_basis": "MOLE-FLOW", "composition": {"WATER": 2.5, "ETHANOL": 2.5}},
                {"id": "MID", "role": "intermediate"},
                {"id": "X1", "role": "intermediate"},
                {"id": "X2", "role": "intermediate"},
                {"id": "R2", "role": "tear", "temperature": measurement(300, "K"),
                 "pressure": measurement(1, "bar"), "flow": measurement(5, "kmol/hr"),
                 "composition_basis": "MOLE-FLOW", "composition": {"WATER": 2.5, "ETHANOL": 2.5}},
                {"id": "PRODUCT", "role": "product"},
            ],
            "blocks": [
                {"id": "M1", "type": "MIXER"},
                {"id": "S1", "type": "FSPLIT", "parameters": {"MOLE-FRAC": {"MID": 0.5}}},
                {"id": "M2", "type": "MIXER"},
                {"id": "S2", "type": "FSPLIT", "parameters": {"MOLE-FRAC": {"PRODUCT": 0.5}}},
            ],
            "connections": [
                {"from": "FEED", "to": "M1:IN1"}, {"from": "R1", "to": "M1:IN2"},
                {"from": "M1:OUT", "to": "X1"}, {"from": "X1", "to": "S1:IN"},
                {"from": "S1:OUT1", "to": "MID"}, {"from": "S1:OUT2", "to": "R1"},
                {"from": "MID", "to": "M2:IN1"}, {"from": "R2", "to": "M2:IN2"},
                {"from": "M2:OUT", "to": "X2"}, {"from": "X2", "to": "S2:IN"},
                {"from": "S2:OUT1", "to": "PRODUCT"}, {"from": "S2:OUT2", "to": "R2"},
            ],
            "recycles": [
                {"id": "CV-1", "tears": ["R1"], "method": "WEGSTEIN", "max_iterations": 50, "tolerance": 0.001},
                {"id": "CV-2", "tears": ["R2"], "method": "NEWTON", "max_iterations": 80, "tolerance": 0.0001},
            ],
        }
        return spec

    def test_multiple_recycles_render_independent_convergence_blocks(self):
        spec = self.two_loop_spec()
        self.assertEqual(validate_spec(spec), [])
        text = flowsheet_builder.build_inp(spec)
        self.assertEqual(lint_inp_text(text), [])
        self.assertIn("PARAM TEAR-METHOD=WEGSTEIN TOL=0.0001", text)
        self.assertIn("WEGSTEIN MAXIT=50", text)
        self.assertIn("NEWTON MAXIT=80", text)
        self.assertIn("CONVERGENCE CV-1 WEGSTEIN\n    TEAR R1", text)
        self.assertIn("CONVERGENCE CV-2 NEWTON\n    TEAR R2", text)
        self.assertNotIn("CONVERGENCE CV-1 WEGSTEIN\n    PARAM", text)
        spec["recycles"] = spec["recycles"][:1]
        self.assertTrue(any("every cycle" in error for error in validate_spec(spec)))


class Phase3BPatchTests(unittest.TestCase):
    def semantic_state(self):
        state = copy.deepcopy(patch_fixtures.INITIAL_STATE)
        state["values"].update({
            r"\Data\Blocks\B1\Input\OPSETNAME": {"value": "PENG-ROB", "unit": ""},
            r"\Data\Blocks\B1\Input\BASIS_RR": {"value": 1.0, "unit": ""},
            r"\Data\Blocks\B1\Input\NSTAGE": {"value": 20, "unit": ""},
            r"\Data\Blocks\B1\Input\MAXOL": {"value": 50, "unit": ""},
            r"\Data\Blocks\B1\Input\DAMPING": {"value": "NONE", "unit": ""},
            r"\Data\Convergence\Convergence\CV-1\Input\METHOD": {"value": "WEGSTEIN", "unit": ""},
            r"\Data\Convergence\Convergence\CV-1\Input\MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Convergence\CV-1\Input\TOL": {"value": 0.001, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\TEAR_METHOD": {"value": "WEGSTEIN", "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\WEG_MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\BR_MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\NEW_MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\NEWTON_MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\SEC_MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\DIR_MAXIT": {"value": 50, "unit": ""},
            r"\Data\Convergence\Conv-Options\Input\TOL": {"value": 0.001, "unit": ""},
            r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\EXPR2": {"value": 0.9, "unit": ""},
            r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\TOL": {"value": 0.001, "unit": ""},
            r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\LOWER": {"value": 0.0, "unit": ""},
            r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\UPPER": {"value": 1.0, "unit": ""},
        })
        return state

    def fixture(self, directory, state):
        root = Path(directory).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        source = root / "source.bkp"
        source.write_bytes(patch_fixtures._case_bytes(state))
        app = patch_fixtures.FakeApp(state)
        connection = patch_fixtures.aspen_connection.AspenConnection(app=app)
        return source, workspace, app, connection

    def test_semantic_patch_schema_and_mock_com_readback(self):
        patch = {"operations": [
            {"op": "set_block_property_method", "block": "B1", "property_method": "NRTL"},
            {"op": "update_column_spec", "block": "B1", "specs": {
                "MOLE-RR": 2.5, "NSTAGE": 30, "MAXOL": 100, "DAMPING": "SEVERE",
            }, "units": {}},
            {"op": "update_tear", "convergence_id": "CV-1", "method": "BROYDEN",
             "max_iterations": 200, "tolerance": 0.00001},
            {"op": "upsert_design_spec", "id": "DS1", "target": 0.99,
             "tolerance": 0.0001, "lower": 0.0, "upper": 1.0},
        ]}
        self.assertEqual(patch_fixtures.flowsheet_patch.validate_patch(patch), [])
        with tempfile.TemporaryDirectory() as directory:
            source, workspace, app, connection = self.fixture(directory, self.semantic_state())
            original = source.read_bytes()
            result = patch_fixtures.flowsheet_patch.apply_patch(connection, source, patch, workspace)
            self.assertEqual(result["status"], "BUILT")
            self.assertEqual(len(result["parameter_changes"]), 4)
            self.assertEqual(app.Tree.FindNode(r"\Data\Blocks\B1\Input\OPSETNAME").Value, "NRTL")
            self.assertEqual(app.Tree.FindNode(r"\Data\Blocks\B1\Input\BASIS_RR").Value, 2.5)
            self.assertEqual(app.Tree.FindNode(r"\Data\Blocks\B1\Input\NSTAGE").Value, 30)
            self.assertEqual(app.Tree.FindNode(r"\Data\Convergence\Convergence\CV-1\Input\METHOD").Value, "BROYDEN")
            self.assertEqual(app.Tree.FindNode(r"\Data\Flowsheeting Options\Design-Spec\DS1\Input\EXPR2").Value, 0.99)
            self.assertEqual(source.read_bytes(), original)

    def test_update_tear_uses_method_specific_global_nodes_and_local_maxit(self):
        cases = [
            ("WEGSTEIN", "WEG_MAXIT"), ("BROYDEN", "BR_MAXIT"),
            ("NEWTON", "NEW_MAXIT"), ("SECANT", "SEC_MAXIT"), ("DIRECT", "DIR_MAXIT"),
        ]
        for method, node_name in cases:
            with self.subTest(method=method), tempfile.TemporaryDirectory() as directory:
                source, workspace, app, connection = self.fixture(directory, self.semantic_state())
                patch = {"operations": [{
                    "op": "update_tear", "method": method, "max_iterations": 123,
                }]}
                result = patch_fixtures.flowsheet_patch.apply_patch(connection, source, patch, workspace)
                self.assertEqual(result["status"], "BUILT")
                base = r"\Data\Convergence\Conv-Options\Input"
                self.assertEqual(app.Tree.FindNode(f"{base}\\TEAR_METHOD").Value, method)
                self.assertEqual(app.Tree.FindNode(f"{base}\\{node_name}").Value, 123)
                self.assertIsNone(app.Tree.FindNode(f"{base}\\MAXIT"))

        with tempfile.TemporaryDirectory() as directory:
            state = self.semantic_state()
            state["values"][r"\Data\Convergence\Conv-Options\Input\TEAR_METHOD"]["value"] = "BROYDEN"
            source, workspace, app, connection = self.fixture(directory, state)
            patch = {"operations": [{"op": "update_tear", "max_iterations": 77}]}
            patch_fixtures.flowsheet_patch.apply_patch(connection, source, patch, workspace)
            self.assertEqual(app.Tree.FindNode(r"\Data\Convergence\Conv-Options\Input\BR_MAXIT").Value, 77)

        with tempfile.TemporaryDirectory() as directory:
            state = self.semantic_state()
            del state["values"][r"\Data\Convergence\Conv-Options\Input\NEW_MAXIT"]
            source, workspace, app, connection = self.fixture(directory, state)
            patch = {"operations": [{"op": "update_tear", "method": "NEWTON", "max_iterations": 88}]}
            patch_fixtures.flowsheet_patch.apply_patch(connection, source, patch, workspace)
            self.assertEqual(app.Tree.FindNode(r"\Data\Convergence\Conv-Options\Input\NEWTON_MAXIT").Value, 88)

        with tempfile.TemporaryDirectory() as directory:
            source, workspace, app, connection = self.fixture(directory, self.semantic_state())
            patch = {"operations": [{"op": "update_tear", "convergence_id": "CV-1", "max_iterations": 99}]}
            patch_fixtures.flowsheet_patch.apply_patch(connection, source, patch, workspace)
            self.assertEqual(app.Tree.FindNode(r"\Data\Convergence\Convergence\CV-1\Input\MAXIT").Value, 99)
            self.assertEqual(app.Tree.FindNode(r"\Data\Convergence\Conv-Options\Input\WEG_MAXIT").Value, 50)

    def test_semantic_patch_schema_rejects_invalid_fields(self):
        invalid = [
            {"operations": [{"op": "set_block_property_method", "block": "B1", "property_method": "MAGIC"}]},
            {"operations": [{"op": "update_column_spec", "block": "B1", "specs": {}}]},
            {"operations": [{"op": "update_tear", "method": "WEGSTEIN"}], "rollback_on_run_failure": "yes"},
            {"operations": [{"op": "upsert_design_spec", "id": "DS1"}]},
        ]
        for patch in invalid:
            with self.subTest(patch=patch):
                self.assertTrue(patch_fixtures.flowsheet_patch.validate_patch(patch))

    def test_post_run_rollback_restores_checkpoint_and_source_hash(self):
        patch = {
            "operations": [{"op": "set", "path": patch_fixtures.TEMP_PATH, "value": 50.0}],
            "run": {"allow_run": True}, "rollback_on_run_failure": True,
        }

        def failed_runner(*_args, **_kwargs):
            return {"status": "NOT_DELIVERABLE", "delivery_complete": False, "targets": [], "diagnostics": ["failed"]}

        with tempfile.TemporaryDirectory() as directory:
            source, workspace, app, connection = self.fixture(directory, patch_fixtures.INITIAL_STATE)
            original = source.read_bytes()
            result = patch_fixtures.flowsheet_patch.apply_patch(
                connection, source, patch, workspace, run_case_func=failed_runner,
            )
            rollback = result["post_run_rollback"]
            self.assertTrue(rollback["verified"])
            self.assertTrue(rollback["checkpoint_verified"])
            self.assertTrue(rollback["source_hash_unchanged"])
            self.assertEqual(result["checkpoint_sha256"], rollback["checkpoint_sha256"])
            self.assertEqual(app.Tree.FindNode(patch_fixtures.TEMP_PATH).Value, 25.0)
            self.assertEqual(source.read_bytes(), original)
            run_dir = workspace / "patches" / result["patch_id"]
            self.assertEqual((run_dir / "work.apwz").read_bytes(), (run_dir / "checkpoint.apwz").read_bytes())

    def test_rollback_refuses_a_tampered_checkpoint(self):
        patch = {
            "patch_id": "patch-001",
            "operations": [{"op": "set", "path": patch_fixtures.TEMP_PATH, "value": 50.0}],
            "run": {"allow_run": True}, "rollback_on_run_failure": True,
        }

        def tampering_runner(_workspace, _source_case, **_kwargs):
            checkpoint = workspace / "patches" / "patch-001" / "checkpoint.apwz"
            checkpoint.write_bytes(checkpoint.read_bytes() + b"tampered")
            return {"status": "NOT_DELIVERABLE", "delivery_complete": False, "targets": [], "diagnostics": ["failed"]}

        with tempfile.TemporaryDirectory() as directory:
            source, workspace, app, connection = self.fixture(directory, patch_fixtures.INITIAL_STATE)
            result = patch_fixtures.flowsheet_patch.apply_patch(
                connection, source, patch, workspace, run_case_func=tampering_runner,
            )
            rollback = result["post_run_rollback"]
            self.assertFalse(rollback["verified"])
            self.assertFalse(rollback["checkpoint_verified"])
            self.assertFalse(rollback["work_copy_restored"])
            self.assertTrue(any("SHA-256 mismatch" in error for error in rollback["errors"]))
            self.assertEqual(app.Tree.FindNode(patch_fixtures.TEMP_PATH).Value, 50.0)


class Phase3BRadFracTests(unittest.TestCase):
    def absorber(self):
        spec = copy.deepcopy(fixtures.radfrac_case())
        parameters = spec["blocks"][0]["parameters"]
        parameters.update({
            "CONDENSER": "NONE", "REBOILER": "NONE",
            "FEEDS": [{"stream": "FEED", "stage": 1}],
            "PRODUCTS": [
                {"stream": "DIST", "stage": 1, "phase": "V"},
                {"stream": "BOT", "stage": 20, "phase": "L"},
            ],
            "COL-SPECS": {}, "SPECS": [], "VARIES": [],
        })
        return spec

    def test_absorber_zero_dof_and_offline_guards(self):
        spec = self.absorber()
        self.assertEqual(validate_spec(spec), [])
        text = flowsheet_builder.build_inp(spec)
        self.assertNotIn("COL-SPECS", text)
        spec["blocks"][0]["parameters"]["COL-SPECS"] = {"DP-STAGE": measurement(0.001, "bar")}
        self.assertIn("COL-SPECS DP-STAGE=0.001 <bar>", flowsheet_builder.build_inp(spec))
        bad = copy.deepcopy(spec)
        bad["blocks"][0]["parameters"]["FEEDS"][0]["stage"] = 2
        self.assertTrue(any("stage-1 feed" in error for error in validate_spec(bad)))
        bad = copy.deepcopy(spec)
        bad["blocks"][0]["parameters"]["COL-SPECS"]["MOLE-D"] = 1
        self.assertTrue(any("zero operating" in error for error in validate_spec(bad)))

    def test_side_draw_mass_specs_and_stage_temperature(self):
        spec = copy.deepcopy(fixtures.radfrac_case())
        spec["streams"].append({"id": "SIDE", "role": "product"})
        spec["connections"].append({"from": "C1:OUT3", "to": "SIDE"})
        parameters = spec["blocks"][0]["parameters"]
        parameters["PRODUCTS"].append({"stream": "SIDE", "stage": 10, "phase": "W"})
        parameters["COL-SPECS"] = {
            "MASS-B": measurement(1, "t/hr"), "MASS-RR": 2,
        }
        parameters["SPECS"] = [
            {"id": 1, "type": "MASS-FRAC", "value": 0.99,
             "components": ["ETHANOL", "WATER"], "streams": ["DIST", "BOT"]},
            {"id": 2, "type": "TEMP", "value": measurement(100, "C"), "stage": 1},
        ]
        parameters["VARIES"] = [
            {"id": 1, "variable": "MASS-B", "lower": 500, "upper": 2000},
            {"id": 2, "variable": "MASS-RR", "lower": 1, "upper": 5},
        ]
        self.assertEqual(validate_spec(spec), [])
        text = flowsheet_builder.build_inp(spec)
        self.assertEqual(lint_inp_text(text), [])
        self.assertIn("PRODUCTS DIST 1 V / BOT 20 L / SIDE 10 W", text)
        self.assertIn("COL-SPECS MASS-B=1000 MASS-RR=2", text)
        self.assertIn("SPEC 1 MASS-FRAC 0.99 COMPS=ETHANOL WATER STREAMS=DIST BOT", text)
        self.assertIn("SPEC 2 TEMP 373.15 STAGE=1", text)


if __name__ == "__main__":
    unittest.main()
