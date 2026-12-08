from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT / "scripts"))


def load_module(name: str):
    path = PACKAGE_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


flowsheet_spec = load_module("flowsheet_spec")
create_task_workspace = load_module("create_task_workspace")
rplug_com = load_module("rplug_com")
chem_kb = load_module("chem_kb")


class OfflinePackageTests(unittest.TestCase):
    def test_skill_entry_is_at_package_root_with_sibling_content(self):
        manifest = json.loads((PACKAGE_ROOT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["skill_entry"], "SKILL.md")
        self.assertTrue((PACKAGE_ROOT / "SKILL.md").is_file())
        for relative in ("scripts", "assets", "examples", "tests"):
            self.assertTrue((PACKAGE_ROOT / relative).is_dir(), relative)
        self.assertFalse((PACKAGE_ROOT / "skill").exists())

    def test_manifest_entry_points_and_dependencies_exist(self):
        manifest = json.loads((PACKAGE_ROOT / "manifest.json").read_text(encoding="utf-8"))
        entry_points = manifest["entry_points"]
        dependencies = manifest.get("entry_point_dependencies", {})
        for name, relative in entry_points.items():
            with self.subTest(entry_point=name):
                self.assertTrue((PACKAGE_ROOT / relative).is_file(), relative)
                self.assertIn(name, dependencies)
                self.assertIn(relative, dependencies[name])
                for dependency in dependencies[name]:
                    self.assertTrue((PACKAGE_ROOT / dependency).is_file(), dependency)

    def test_rplug_golden_is_optional_and_matches_manifest(self):
        expected = PACKAGE_ROOT / "assets" / "rplug_golden" / "Optimization-Example-1.bkp"
        manifest = json.loads((PACKAGE_ROOT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(rplug_com.DEFAULT_GOLDEN, expected)
        self.assertEqual(rplug_com.has_golden_bkp(), manifest["golden_rplug_bkp_bundled"])
        self.assertEqual(expected.is_file(), manifest["golden_rplug_bkp_bundled"])

    def test_dme_example_is_present_and_sanitized(self):
        example = PACKAGE_ROOT / "examples" / "dme_methanol_dehydration"
        self.assertTrue((example / "process_spec.json").is_file())
        self.assertTrue((example / "tea_lca_config.json").is_file())
        self.assertEqual(flowsheet_spec.validate_spec(json.loads((example / "process_spec.json").read_text(encoding="utf-8"))), [])

    def test_example_spec_validates_and_builds_an_offline_plan(self):
        spec = json.loads(
            (PACKAGE_ROOT / "examples" / "heater_process_spec.json").read_text(encoding="utf-8")
        )
        self.assertEqual(flowsheet_spec.validate_spec(spec), [])
        operations = flowsheet_spec.build_plan(spec)
        self.assertTrue(any(operation["op"] == "build_block" for operation in operations))

    def test_chem_kb_recommendation_and_advisory_run_offline(self):
        recommendation = subprocess.run(
            [
                sys.executable,
                "-B",
                "scripts/chem_kb.py",
                "recommend-props",
                "--components",
                "H2O,ETHANOL",
                "--temp-c",
                "25,100",
                "--pres-bar",
                "1,2",
                "--json",
            ],
            cwd=PACKAGE_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(recommendation.returncode, 0, recommendation.stderr)
        self.assertEqual(json.loads(recommendation.stdout)["recommended_method"], "NRTL")
        advisory = subprocess.run(
            [
                sys.executable,
                "-B",
                "scripts/chem_kb.py",
                "advise",
                "examples/heater_process_spec.json",
                "--json",
            ],
            cwd=PACKAGE_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(advisory.returncode, 0, advisory.stderr)
        payload = json.loads(advisory.stdout)
        self.assertIn("property_check", payload)
        self.assertTrue(payload["property_check"]["compatible"])
        self.assertEqual(payload["property_check"]["recommended_method"], "PENG-ROB")

    def test_task_workspace_accepts_an_explicit_temporary_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            created = create_task_workspace.create_task_workspace("portable", root)
            self.assertEqual(created, root / "001-portable")
            self.assertTrue((created / "任务要求.md").is_file())

    def test_task_workspace_uses_environment_root_without_project_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {"ASPEN_TASK_ROOT": str(root)}):
                created = create_task_workspace.create_task_workspace("environment")
            self.assertEqual(created, root / "001-environment")


if __name__ == "__main__":
    unittest.main()
