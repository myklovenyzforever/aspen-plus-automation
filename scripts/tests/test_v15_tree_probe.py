from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "tests" / "v15_tree_probe.py"
SPEC = importlib.util.spec_from_file_location("v15_tree_probe", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class FakeElements:
    Count = 0

    def Item(self, _index):
        raise IndexError(_index)


class FakeNode:
    Elements = FakeElements()


class FakeTree:
    def __init__(self):
        self.paths: list[str] = []

    def FindNode(self, path):
        self.paths.append(path)
        return FakeNode()


class FakeApp:
    def __init__(self):
        self.Tree = FakeTree()


class FakeConnection:
    def __init__(self):
        self.app = FakeApp()
        self.opened = None

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        return False

    def open(self, case, *, init_visible=False):
        self.opened = (case, init_visible)


class V15TreeProbeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="v15-probe-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.case = self.root / "case.inp"
        self.case.write_text("case", encoding="utf-8")

    def call(self, argv, connection=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        active = connection or FakeConnection()
        with (
            mock.patch.object(MODULE, "AspenConnection", return_value=active),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = MODULE.main(argv)
        return result, stdout.getvalue(), stderr.getvalue(), active

    def test_default_output_uses_system_temp_and_returns_zero(self):
        result, stdout, stderr, connection = self.call(["--inp", str(self.case)])
        self.assertEqual(result, 0, stderr)
        match = re.search(r"^Output: (.+)$", stdout, re.MULTILINE)
        self.assertIsNotNone(match)
        output = Path(match[1])
        self.addCleanup(shutil.rmtree, output.parent, ignore_errors=True)
        self.assertTrue(output.is_file())
        self.assertNotEqual(output.parent, self.case.parent)
        self.assertIn("== InitFromFile2 OK ==", output.read_text(encoding="utf-8"))
        self.assertEqual(connection.opened, (self.case.resolve(), True))
        self.assertFalse((self.case.parent / "probe_output.txt").exists())

    def test_explicit_output_uses_correct_tree_path(self):
        output = self.root / "safe" / "probe.txt"
        result, stdout, stderr, connection = self.call(
            ["--inp", str(self.case), "--output", str(output)]
        )
        self.assertEqual(result, 0, stderr)
        self.assertTrue(output.is_file())
        self.assertIn(r"\Data\Blocks\HEATER\Input", connection.app.Tree.paths)
        self.assertNotIn(r"\Data\\Blocks\\HEATER\\Input", connection.app.Tree.paths)
        self.assertIn(f"Output: {output}", stdout)

    def test_input_file_and_input_directory_collisions_are_rejected_before_connect(self):
        original = hashlib.sha256(self.case.read_bytes()).hexdigest()
        candidates = (
            self.case,
            self.root / "other.txt",
        )
        for output in candidates:
            for force in (False, True):
                with self.subTest(output=output.name, force=force):
                    argv = ["--inp", str(self.case), "--output", str(output)]
                    if force:
                        argv.append("--force-output")
                    stderr = io.StringIO()
                    with (
                        mock.patch.object(MODULE, "AspenConnection") as connection,
                        contextlib.redirect_stderr(stderr),
                    ):
                        result = MODULE.main(argv)
                    self.assertEqual(result, 1)
                    self.assertIn("input case", stderr.getvalue())
                    self.assertEqual(
                        hashlib.sha256(self.case.read_bytes()).hexdigest(),
                        original,
                    )
                    connection.assert_not_called()
        self.assertFalse((self.root / "other.txt").exists())

    def test_existing_output_requires_force_and_force_allows_overwrite(self):
        output = self.root / "safe" / "probe.txt"
        output.parent.mkdir()
        output.write_text("old", encoding="utf-8")
        stderr = io.StringIO()
        with (
            mock.patch.object(MODULE, "AspenConnection") as connection,
            contextlib.redirect_stderr(stderr),
        ):
            result = MODULE.main(
                ["--inp", str(self.case), "--output", str(output)]
            )
        self.assertEqual(result, 1)
        self.assertIn("already exists", stderr.getvalue())
        self.assertEqual(output.read_text(encoding="utf-8"), "old")
        connection.assert_not_called()

        result, _stdout, stderr, _connection = self.call(
            ["--inp", str(self.case), "--output", str(output), "--force-output"]
        )
        self.assertEqual(result, 0, stderr)
        self.assertIn("== InitFromFile2 OK ==", output.read_text(encoding="utf-8"))

    def test_protected_repository_trees_are_rejected(self):
        contract = MODULE.load_contract(ROOT)
        task_root = ROOT / str(contract["task_root"])
        benchmark = task_root / str(contract["benchmark_task_glob"])
        if not benchmark.exists():
            matches = sorted(task_root.glob(str(contract["benchmark_task_glob"])))
            benchmark = matches[0] if matches else benchmark
        protected_outputs = tuple(
            ROOT / str(relative) / "probe.txt"
            for relative in (*contract["excluded_dirs"], benchmark.relative_to(ROOT))
        )
        for output in protected_outputs:
            with self.subTest(output=output):
                with self.assertRaisesRegex(ValueError, "protected tree"):
                    MODULE.validate_output_path(output, self.case, force_output=True)

    def test_output_in_bkp_directory_is_rejected_before_connect(self):
        protected = self.root / "protected"
        protected.mkdir()
        (protected / "other.bkp").write_bytes(b"backup")
        output = protected / "probe.txt"
        stderr = io.StringIO()
        with (
            mock.patch.object(MODULE, "AspenConnection") as connection,
            contextlib.redirect_stderr(stderr),
        ):
            result = MODULE.main(
                ["--inp", str(self.case), "--output", str(output)]
            )
        self.assertEqual(result, 1)
        self.assertIn("directory tree containing .bkp", stderr.getvalue())
        self.assertFalse(output.exists())
        connection.assert_not_called()

    def test_top_level_exception_returns_one_and_records_failure(self):
        class BrokenConnection:
            def __enter__(self):
                raise RuntimeError("boom")

            def __exit__(self, _exc_type, _exc, _tb):
                return False

        output = self.root / "safe" / "failure.txt"
        result, _stdout, _stderr, _connection = self.call(
            ["--inp", str(self.case), "--output", str(output)],
            connection=BrokenConnection(),
        )
        self.assertEqual(result, 1)
        self.assertIn("顶层异常: RuntimeError: boom", output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
