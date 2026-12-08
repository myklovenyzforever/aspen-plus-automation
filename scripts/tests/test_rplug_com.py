from __future__ import annotations

import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(ROOT))

from flowsheet_builder import build_from_spec, SpecError
import rplug_com
from scripts.tests import test_flowsheet_builder as fixtures


def golden_powerlaw_case():
    spec = copy.deepcopy(fixtures.powerlaw_rplug_case())
    spec["reactions"][0]["id"] = "R-2"
    spec["blocks"][0]["parameters"]["REACTION_SET"] = "R-2"
    return spec


def golden_lhhw_case():
    spec = copy.deepcopy(fixtures.lhhw_case())
    spec["reactions"][0]["id"] = "R-2"
    spec["blocks"][0]["parameters"]["REACTION_SET"] = "R-2"
    return spec


def normalized(path):
    return " ".join(path.read_text(encoding="utf-8").split())


class OptionalGoldenRplugTests(unittest.TestCase):
    def test_missing_golden_auto_falls_back_to_native_inp(self):
        spec = golden_powerlaw_case()
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory).resolve() / "missing.bkp"
            self.assertFalse(rplug_com.uses_rplug(spec, golden_path=missing))
            with mock.patch.object(rplug_com, "DEFAULT_GOLDEN", missing):
                summary = build_from_spec(spec, directory, allow_run=False)
            self.assertEqual(summary["status"], "BUILT")
            self.assertEqual(Path(summary["input_path"]).name, "build.inp")
            text = (Path(directory).resolve() / "build.inp").read_text(encoding="utf-8")
            self.assertIn("RPLUG", text)
            self.assertIn("POWERLAW", text)
            self.assertFalse((Path(directory).resolve() / "build.bkp").exists())

    def test_explicit_golden_backend_requires_local_template(self):
        spec = golden_powerlaw_case()
        spec["rplug_backend"] = "golden_bkp"
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(rplug_com.RplugSpecError, "rplug_backend"):
                rplug_com.uses_rplug(spec, golden_path=Path(directory).resolve() / "missing.bkp")


@unittest.skipUnless(rplug_com.has_golden_bkp(), "optional local golden BKP not present")
class GoldenRplugBuilderTests(unittest.TestCase):
    def test_offline_build_writes_configured_bkp_without_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()

            def forbidden(*args, **kwargs):
                raise AssertionError("offline golden build must not invoke COM or run_case")

            summary = build_from_spec(
                golden_powerlaw_case(),
                workspace,
                allow_run=False,
                runner=forbidden,
                app_factory=forbidden,
            )
            input_path = workspace / "build.bkp"
            self.assertEqual(summary["status"], "BUILT")
            self.assertEqual(summary["input_path"], str(input_path.resolve()))
            advisory_path = workspace / "engineering_advisory.json"
            self.assertTrue(advisory_path.is_file())
            self.assertEqual(summary["advisory_path"], str(advisory_path.resolve()))
            self.assertEqual(set(workspace.iterdir()), {input_path, advisory_path})
            text = normalized(input_path)
            self.assertIn("BLKID = R1 BLKTYPE = RPLUG", text)
            self.assertIn("? BLOCK RPLUG R1 ?", text)
            self.assertIn("DSET BLOCK R1 RPLUG", text)
            self.assertIn("FLOWBASE = MOLE TOTFLOW = 10 <-89> <3>", text)
            self.assertIn("PRES = 10 <20> <5>", text)
            self.assertNotIn("PRES = 2. <20> <5>", text)
            self.assertIn("CID = CO ANAME = CO OUTNAME = CO", text)
            self.assertIn("CID = CH3OH ANAME = CH4O OUTNAME = CH3OH", text)
            self.assertIn('PROPERTIES "MOLEC-STRUCT" CO ? ?', text)
            self.assertIn('PROPERTIES "MOLEC-STRUCT" CH3OH ? ?', text)
            self.assertIn('GPROPERTIES GBASEOPSET = "PENG-ROB" GOPSETNAME = "PENG-ROB"', text)
            self.assertNotIn('PROPERTIES "OPTION-SETS" NRTL', text)
            self.assertIn('? REACTIONS POWERLAW "R-1" ?', text)
            self.assertIn('? REACTIONS POWERLAW "R-2" ? ; "SI_MOLE" ;', text)
            self.assertIn("PRE-EXP = 6.3e-16 <0> <0> ACT-ENERGY = 50430000 <39> <1> T-REF = 0 <22> <1>", text)
            self.assertIn("STOIC-CID = CO", text)
            self.assertIn("STOIC-CID1 = CH3OH", text)
            self.assertIn('REACTIONS RXN-ID = ( "R-2" )', text)
            self.assertIn('CONSTRAINT "C-1"', text)
            self.assertNotIn('OPTIMIZATION "O-1"', text)
            self.assertNotIn("DSET OPTIMIZATION O-1", text)
            self.assertNotIn("$OLVER01", text)

    def test_generated_bkp_lines_fit_the_v15_record_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            build_from_spec(golden_powerlaw_case(), workspace, allow_run=False)
            lines = (workspace / "build.bkp").read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(max(map(len, lines)), 132)

    def test_run_uses_golden_bkp_and_forwards_results(self):
        spec = golden_powerlaw_case()
        spec["results"] = [{
            "path": r"\Data\Streams\PRODUCT\Output\MOLEFLOW\MIXED\CH3OH",
            "unit": "kmol/hr",
            "comparator": ">",
            "value": 0,
            "tolerance": 0,
            "required": True,
        }]
        observed = {}
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            app_factory = lambda: object()

            def fake_runner(case_workspace, source_case, **kwargs):
                observed["workspace"] = case_workspace
                observed["source"] = source_case
                observed["kwargs"] = kwargs
                observed["text"] = Path(source_case).read_text(encoding="utf-8")
                return {
                    "status": "PASS",
                    "diagnostics": [],
                    "targets": [dict(target, status="PASS") for target in kwargs["targets"]],
                }

            summary = build_from_spec(
                spec,
                workspace,
                allow_run=True,
                runner=fake_runner,
                app_factory=app_factory,
            )
        self.assertEqual(summary["status"], "PASS")
        self.assertTrue(summary["builder"]["delivery_verified"])
        self.assertEqual(Path(observed["source"]).suffix, ".bkp")
        self.assertEqual(Path(observed["source"]).name, "build.bkp")
        self.assertIn('REACTIONS POWERLAW "R-2"', observed["text"])
        self.assertTrue(observed["kwargs"]["allow_run"])
        self.assertIs(observed["kwargs"]["app_factory"], app_factory)
        self.assertEqual(observed["kwargs"]["targets"], spec["results"])

    def test_mixed_rplug_flowsheet_requires_explicit_golden_backend(self):
        spec = golden_powerlaw_case()
        spec["streams"][1] = {"id": "MID", "role": "intermediate"}
        spec["streams"].append({"id": "PRODUCT", "role": "product"})
        spec["connections"][1]["to"] = "MID"
        spec["blocks"].append({
            "id": "C1",
            "type": "RCSTR",
            "parameters": {
                "VOL": fixtures.measurement(5, "m3"),
                "TEMP": fixtures.measurement(500, "K"),
                "PRES": fixtures.measurement(10, "bar"),
                "NPHASE": 1,
                "PHASE": "V",
                "REACTION_SET": "R-2",
            },
        })
        spec["connections"].extend([
            {"from": "MID", "to": "C1:IN"},
            {"from": "C1:OUT", "to": "PRODUCT"},
        ])
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            summary = build_from_spec(spec, workspace, allow_run=False)
            self.assertEqual(Path(summary["input_path"]).name, "build.inp")
            self.assertIn("BLOCK R1 RPLUG", (workspace / "build.inp").read_text(encoding="utf-8"))
            spec["rplug_backend"] = "golden_bkp"
            with self.assertRaisesRegex(SpecError, "exactly one RPLUG"):
                build_from_spec(spec, workspace, allow_run=False)

    def test_original_reaction_id_is_reserved(self):
        spec = golden_powerlaw_case()
        spec["reactions"][0]["id"] = "R-1"
        spec["blocks"][0]["parameters"]["REACTION_SET"] = "R-1"
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SpecError, "reserved"):
                build_from_spec(spec, Path(directory).resolve(), allow_run=False)

    def test_lhhw_build_emits_native_driving_force_and_catalyst(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            summary = build_from_spec(golden_lhhw_case(), workspace, allow_run=False)
            self.assertEqual(summary["status"], "BUILT")
            text = normalized(workspace / "build.bkp")
            self.assertIn('? REACTIONS LHHW "R-2" ? ; "SI_MOLE" ;', text)
            self.assertIn("STOIC-CID = CO STOIC-SUBS = MIXED COEF = -1 <0> <0> EXPONENT = 1 <0> <0> EXPON = 0", text)
            self.assertIn("STOIC-CID = H2 STOIC-SUBS = MIXED COEF = -2 <0> <0> EXPONENT = 2 <0> <0> EXPON = 0", text)
            self.assertIn("STOIC-CID1 = CH3OH STOIC-SUBS1 = MIXED COEF1 = 1 <0> <0> EXPONENT1 = 0 <0> <0> EXPON1 = 1", text)
            self.assertIn("DFORCE-EQ-1 REACNO-DF1 = 1 DF1-A = 0 <0> <0> DF1-B = 0", text)
            self.assertIn("DF2-A = 75.707 <0> <0> DF2-B = -13818 <0> <0> DF2-C = -3.2095", text)
            self.assertIn("CAT-PRESENT = YES BED-VOIDAGE = 0.25 <0> <0> CAT-RHO = 1.866 <3> <3>", text)
            self.assertNotIn("ADSORP", text)

    def test_lhhw_rejects_unverified_nonzero_d_coefficient(self):
        spec = golden_lhhw_case()
        spec["reactions"][0]["reactions"][0]["forward_equilibrium"]["D"] = 1
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SpecError, "D coefficients"):
                build_from_spec(spec, Path(directory).resolve(), allow_run=False)

    def test_powerlaw_catalyst_parameters_are_not_silently_ignored(self):
        spec = golden_powerlaw_case()
        spec["blocks"][0]["parameters"].update({
            "CAT-PRESENT": "YES",
            "CAT-RHO": fixtures.measurement(1866, "kg/m3"),
            "BED-VOIDAGE": 0.25,
        })
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SpecError, "CAT-PRESENT"):
                build_from_spec(spec, Path(directory).resolve(), allow_run=False)

    def test_rplug_accepts_component_objects_without_changing_ids(self):
        spec = golden_powerlaw_case()
        spec["components"] = [
            {"id": "CO", "name": "CARBON-MONOXIDE", "type": "CONV"},
            {"id": "H2", "name": "HYDROGEN", "type": "CONV"},
            {"id": "CH3OH", "name": "METHANOL", "type": "CONV"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            summary = build_from_spec(spec, workspace, allow_run=False)
            self.assertEqual(summary["status"], "BUILT")
            text = normalized(workspace / "build.bkp")
            self.assertIn("CID = CH3OH ANAME = CH4O OUTNAME = CH3OH", text)
            self.assertIn('REACTIONS RXN-ID = ( "R-2" )', text)

    def test_non_rplug_build_keeps_inp_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            summary = build_from_spec(fixtures.heater_spec(), workspace, allow_run=False)
            self.assertEqual(summary["status"], "BUILT")
            self.assertEqual(Path(summary["input_path"]).name, "build.inp")
            self.assertIn("BLOCK H1 HEATER", (workspace / "build.inp").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
