import contextlib
import io
import json
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "aspen-plus-automation" / "scripts" / "create_task_workspace.py"
SPEC = importlib.util.spec_from_file_location("create_task_workspace", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class CreateTaskWorkspaceTests(unittest.TestCase):
    def test_empty_root_starts_at_001(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            created = MODULE.create_task_workspace("乙苯脱氢", root)
            self.assertEqual(created, root / "001-乙苯脱氢")
            self.assertTrue(created.is_dir())
            requirements = created / "任务要求.md"
            context = created / "task_context.json"
            self.assertTrue(requirements.is_file())
            self.assertTrue(context.is_file())
            template = requirements.read_text(encoding="utf-8")
            for heading in ("用户明确事实", "工程假设", "未知项", "授权范围", "当前阶段"):
                self.assertIn(heading, template)
            metadata = json.loads(context.read_text(encoding="utf-8"))
            self.assertEqual(metadata["stage"], "CREATED")

    def test_number_uses_maximum_numeric_prefix_and_ignores_other_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "001-old").mkdir()
            (root / "003-new").mkdir()
            (root / "notes").mkdir()
            (root / "12-no-dash").mkdir()
            (root / "004-file.txt").write_text("file", encoding="utf-8")
            self.assertEqual(MODULE.next_task_number(root), 13)

    def test_invalid_windows_characters_are_replaced(self):
        self.assertEqual(MODULE.clean_task_name('A<B>:"C/D\\E|F?G*'), "A_B___C_D_E_F_G_")
        self.assertEqual(MODULE.clean_task_name("名称.   "), "名称")

    def test_empty_or_cleaned_empty_name_is_rejected(self):
        with self.assertRaises(ValueError):
            MODULE.clean_task_name("   ...   ")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                MODULE.create_task_workspace("   ", Path(directory).resolve())

    def test_existing_target_is_reported_without_replacing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "001-existing").mkdir()
            target = root / "002-same"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("keep", encoding="utf-8")
            with patch.object(MODULE, "next_task_number", return_value=2):
                with self.assertRaises(FileExistsError):
                    MODULE.create_task_workspace("same", root)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_failed_initialization_cleans_up_partial_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            original_write_text = Path.write_text
            calls = 0

            def fail_on_context_write(path, *args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return original_write_text(path, *args, **kwargs)
                raise OSError("injected initialization failure")

            with patch.object(Path, "write_text", new=fail_on_context_write):
                with self.assertRaises(OSError):
                    MODULE.create_task_workspace("partial", root)

            self.assertFalse((root / "001-partial").exists())
            self.assertEqual(MODULE.next_task_number(root), 1)

    def test_invalid_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with self.assertRaises(FileNotFoundError):
                MODULE.next_task_number(root / "missing")
            file_path = root / "file"
            file_path.write_text("x", encoding="utf-8")
            with self.assertRaises(NotADirectoryError):
                MODULE.create_task_workspace("task", file_path)

    def test_created_path_stays_inside_supplied_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            created = MODULE.create_task_workspace("task", root)
            self.assertEqual(created.parent.resolve(), root.resolve())

    def test_environment_task_root_is_used_without_project_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {"ASPEN_TASK_ROOT": str(root)}):
                created = MODULE.create_task_workspace("environment")
            self.assertEqual(created, root / "001-environment")

    def test_cli_task_root_overrides_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            cli_root = base / "cli"
            environment_root = base / "environment"
            cli_root.mkdir()
            environment_root.mkdir()
            output = io.StringIO()
            with patch.dict(os.environ, {"ASPEN_TASK_ROOT": str(environment_root)}):
                with contextlib.redirect_stdout(output):
                    result = MODULE.main([
                        "--task-name",
                        "portable",
                        "--task-root",
                        str(cli_root),
                    ])
            self.assertEqual(result, 0)
            self.assertTrue((cli_root / "001-portable").is_dir())
            self.assertEqual(list(environment_root.iterdir()), [])
            self.assertEqual(output.getvalue().strip(), str(cli_root / "001-portable"))


if __name__ == "__main__":
    unittest.main()
