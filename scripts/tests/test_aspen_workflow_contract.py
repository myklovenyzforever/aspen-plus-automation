from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPT_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


create_workspace = load_module("contract_create_workspace", "create_task_workspace.py")
workspace_contract = load_module("contract_workspace", "workspace_contract.py")
run_evidence = load_module("contract_run_evidence", "run_evidence.py")
flowsheet_spec = load_module("contract_flowsheet_spec", "flowsheet_spec.py")
run_case = load_module("contract_run_case", "run_case_and_verify.py")
BUILDER_SPEC = importlib.util.spec_from_file_location(
    "contract_plugin_builder",
    ROOT / "scripts" / "build_aspen_agent_plugin.py",
)
plugin_builder = importlib.util.module_from_spec(BUILDER_SPEC)
assert BUILDER_SPEC.loader is not None
BUILDER_SPEC.loader.exec_module(plugin_builder)


class _DataNode:
    def NextIncomplete(self, _path):
        return 0


class _Tree:
    def FindNode(self, path):
        return _DataNode() if path == r"\Data" else object()


class _FakeApp:
    IsRunning = False

    def __init__(self):
        self.Tree = _Tree()
        self.readback = {"PRODUCT": {"value": 1.0, "unit": "kmol/hr"}}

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


MINIMAL_SPEC = {
    "name": "contract-demo",
    "property_method": "PENG-ROB",
    "components": ["WATER", "ETHANOL"],
    "streams": [{
        "id": "FEED",
        "temperature": {"value": 300, "unit": "K"},
        "pressure": {"value": 1, "unit": "bar"},
        "flow": {"value": 10, "unit": "kmol/hr"},
        "composition": {"WATER": 0.5, "ETHANOL": 0.5},
    }],
    "blocks": [{"id": "FLASH", "type": "FLASH2"}],
    "connections": [{"from": "FEED", "to": "FLASH:FEED"}],
}


class AspenWorkflowContractTests(unittest.TestCase):
    def test_task_workspace_starts_with_requirements_and_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            task_root = root / "任务文件夹"
            task_root.mkdir()
            workspace = create_workspace.create_task_workspace("蒸馏/基线", task_root)
            requirements = workspace / "任务要求.md"
            self.assertTrue(requirements.is_file())
            self.assertIn("# 任务要求", requirements.read_text(encoding="utf-8"))
            context = json.loads((workspace / "task_context.json").read_text(encoding="utf-8"))
            self.assertEqual(context["stage"], "CREATED")
            self.assertEqual(context["authorization"]["allow_run"], False)

    def test_workspace_containment_rejects_external_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            with self.assertRaises(workspace_contract.WorkspaceContractError):
                workspace_contract.require_inside(workspace, root / "outside.txt", "result")

    def test_history_summary_has_stable_fields_and_zero_diagnostic_counts(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.his"
            path.write_text("Summary of Simulation Errors\nERRORS 0 0 0\nWARNINGS 0 0 0\n", encoding="utf-8")
            summary = run_evidence.summarize_history(path)
            self.assertEqual(summary["status"], "NO_ERROR_WARNING_LINES_FOUND")
            self.assertEqual(summary["errors"], 0)
            self.assertEqual(summary["warnings"], 0)
            self.assertEqual(summary["crossover"], 0)
            self.assertEqual(
                set(summary),
                {"status", "encoding", "errors", "warnings", "crossover", "error_lines", "warning_lines", "summary_counts"},
            )

    def test_semantic_spec_validates_offline_without_com(self):
        self.assertEqual(flowsheet_spec.validate_spec(MINIMAL_SPEC), [])
        operations = flowsheet_spec.build_plan(MINIMAL_SPEC)
        self.assertTrue(any(item["op"] == "build_block" for item in operations))

    def test_unified_runner_writes_only_contract_outputs_inside_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.apwz"
            source.write_bytes(b"source case")
            apps = [_FakeApp(), _FakeApp()]
            summary = run_case.run_case(
                workspace,
                source,
                allow_run=True,
                app_factory=lambda: apps.pop(0),
            )
            self.assertEqual(summary["status"], "PASS")
            for name in ("input_snapshot.json", "latest_run.his", "result.apwz", "run.rep", "readback.json", "run_summary.json", "run_summary.md"):
                output = workspace / name
                self.assertTrue(output.is_file(), name)
                self.assertTrue(output.resolve().is_relative_to(workspace.resolve()))

    @unittest.skipUnless(
        (ROOT / "scripts/aspen-plus-automation/SKILL.md").is_file(),
        "SKILL.md absent in zero-skill mode",
    )
    def test_share_package_contains_workflow_and_excludes_runtime_artifacts(self):
        with tempfile.TemporaryDirectory() as temp:
            dist = Path(temp).resolve() / "dist"
            zip_path = dist / "portable.zip"
            package = plugin_builder.build_package(
                project_root=ROOT,
                dist_dir=dist,
                zip_path=zip_path,
            )
            golden = "assets/rplug_golden/Optimization-Example-1.bkp"
            required = {
                "SKILL.md",
                "scripts/create_task_workspace.py",
                "scripts/workspace_contract.py",
                "scripts/run_evidence.py",
                "scripts/flowsheet_spec.py",
                "scripts/run_case_and_verify.py",
                "scripts/rplug_com.py",
                "manifest.json",
            }
            disk_files = {
                path.relative_to(package).as_posix(): path.read_bytes()
                for path in package.rglob("*")
                if path.is_file()
            }
            if (ROOT / golden).is_file():
                required.add(golden)
            self.assertTrue(required <= disk_files.keys())
            golden_readme = "assets/rplug_golden/README.md"
            self.assertEqual(golden_readme in disk_files, (ROOT / golden_readme).is_file())
            self.assertFalse((package / "skill" / "SKILL.md").exists())
            self.assertEqual(
                {name for name in disk_files if Path(name).suffix.lower() == ".bkp"},
                {golden} if (ROOT / golden).is_file() else set(),
            )
            forbidden_suffixes = {".apw", ".apwz", ".his", ".log", ".pyc", ".pyo", ".rep"}
            self.assertFalse(any(Path(name).suffix.lower() in forbidden_suffixes for name in disk_files))
            self.assertFalse(any("__pycache__" in name or "任务文件夹" in name for name in disk_files))
            manifest = json.loads(disk_files["manifest.json"].decode("utf-8"))
            self.assertEqual(manifest["version"], "2.0.0")
            self.assertEqual(manifest["skill_entry"], "SKILL.md")
            with zipfile.ZipFile(zip_path) as archive:
                archived_files = {}
                for info in archive.infolist():
                    self.assertFalse(info.is_dir())
                    self.assertTrue(info.filename.startswith(package.name + "/"))
                    relative = info.filename.split("/", 1)[1]
                    archived_files[relative] = archive.read(info)
            self.assertEqual(set(archived_files), set(disk_files))
            for relative, content in disk_files.items():
                self.assertEqual(archived_files[relative], content, relative)
            self.assertFalse(any(Path(name).suffix.lower() in forbidden_suffixes for name in archived_files))
            self.assertFalse(any("__pycache__" in name or "任务文件夹" in name for name in archived_files))


if __name__ == "__main__":
    unittest.main()
