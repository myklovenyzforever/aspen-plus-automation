from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import importlib.util as _importlib_util


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "aspen-plus-automation" / "scripts" / "aspen_plus_bridge.py"
SPEC = importlib.util.spec_from_file_location("aspen_plus_bridge", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class _Tree:
    def FindNode(self, path):
        return None if path.endswith("MISSING") else object()


class _App:
    Tree = _Tree()

    def Run2(self, asynchronous):
        self.async_value = asynchronous


class BridgeDiagnosticsTests(unittest.TestCase):
    def test_demo_copies_discovered_example_into_temporary_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            install = root / "Aspen Plus V15.0"
            source = install / "GUI" / "Examples" / "Midstream" / "sour.apwz"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"example")
            opened = []
            opened_contents = []
            saved = []

            class FakeAspenPlus:
                def __init__(self, case):
                    self.case = Path(case)

                def open(self, case):
                    path = Path(case)
                    opened.append(path)
                    opened_contents.append(path.read_bytes())

                def get(self, _path):
                    return 1.0, "C"

                def set(self, _path, _value):
                    pass

                def run(self):
                    pass

                def save_as(self, path):
                    saved.append(Path(path))

                def close(self):
                    return {"status": "CLOSED", "verified": True}

            output = root / "demo-result.apwz"
            with (
                mock.patch.object(MODULE, "aspen_install_dirs", return_value=[str(install)]),
                mock.patch.object(MODULE, "AspenPlus", FakeAspenPlus),
            ):
                MODULE._demo(output)

            self.assertEqual(len(opened), 1)
            self.assertNotEqual(opened[0], source)
            self.assertEqual(opened_contents, [b"example"])
            self.assertFalse(opened[0].exists())
            self.assertEqual(saved, [output])
            self.assertEqual(source.read_bytes(), b"example")

    def test_demo_defaults_output_to_temporary_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            install = root / "Aspen Plus V15.0"
            source = install / "GUI" / "Examples" / "Midstream" / "sour.apwz"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"example")
            saved = []

            class FakeAspenPlus:
                def __init__(self, case):
                    pass

                def open(self, case):
                    pass

                def get(self, _path):
                    return 1.0, "C"

                def set(self, _path, _value):
                    pass

                def run(self):
                    pass

                def save_as(self, path):
                    saved.append(Path(path))

                def close(self):
                    return {"status": "CLOSED", "verified": True}

            output_root = root / "aspen-demo-output-test"
            output_root.mkdir()
            with (
                mock.patch.object(MODULE, "aspen_install_dirs", return_value=[str(install)]),
                mock.patch.object(MODULE, "AspenPlus", FakeAspenPlus),
                mock.patch.object(MODULE.tempfile, "mkdtemp", return_value=str(output_root)),
            ):
                MODULE._demo()
            self.assertEqual(saved, [output_root / "aspen_demo_result.apwz"])

    def test_demo_rejects_unconfirmed_close(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            install = root / "Aspen Plus V15.0"
            source = install / "GUI" / "Examples" / "Midstream" / "sour.apwz"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"example")

            class FakeAspenPlus:
                def __init__(self, case):
                    pass

                def open(self, case):
                    pass

                def get(self, _path):
                    return 1.0, "C"

                def set(self, _path, _value):
                    pass

                def run(self):
                    pass

                def save_as(self, _path):
                    pass

                def close(self):
                    return {"status": "CLOSE_PENDING", "verified": False}

            with (
                mock.patch.object(MODULE, "aspen_install_dirs", return_value=[str(install)]),
                mock.patch.object(MODULE, "AspenPlus", FakeAspenPlus),
            ):
                with self.assertRaisesRegex(MODULE.AspenConnectionError, "close was not confirmed"):
                    MODULE._demo(root / "demo-result.apwz")

    def test_missing_node_has_actionable_context(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp).resolve() / "case.apwz"
            workspace = Path(temp).resolve() / "task"
            workspace.mkdir()
            bridge = MODULE.AspenPlus(_App(), case=str(case), workspace=str(workspace))
            with self.assertRaises(MODULE.NodeNotFoundError) as context:
                bridge.get(r"\\Data\\MISSING")
            message = str(context.exception)
            self.assertIn(r"\\Data\\MISSING", message)
            self.assertIn("operation=find", message)
            self.assertIn(str(workspace), message)

    def test_run_forces_synchronous_mode(self):
        app = _App()
        MODULE.AspenPlus(app).run(async_run=True)
        self.assertIs(app.async_value, False)

    def test_save_rejects_output_outside_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            bridge = MODULE.AspenPlus(_App(), workspace=str(workspace))
            with self.assertRaises(MODULE.WorkspaceContractError):
                bridge.save_as(str(root / "outside.apwz"))

    def test_builders_refuse_missing_workspace_without_creating_it(self):
        for name in ("build_from_input.py", "build_styrene_column.py"):
            path = SCRIPT.parent / name
            spec = _importlib_util.spec_from_file_location("builder_" + name.replace(".", "_"), path)
            module = _importlib_util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(module)
            with tempfile.TemporaryDirectory() as temp:
                missing = Path(temp).resolve() / "missing-task"
                args = ["--workspace", str(missing)]
                if name == "build_from_input.py":
                    args.extend(["--inp", str(Path(temp).resolve() / "input.inp")])
                with self.assertRaises(SystemExit):
                    module.main(args)
                self.assertFalse(missing.exists())


class BridgeRunSupervisionTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(MODULE, "supervise_worker", None)))
        self.assertTrue(callable(getattr(MODULE, "run_sync", None)))

    def test_library_run_uses_shared_status_and_rejects_timeout(self):
        from unittest import mock

        app = _App()
        result = {
            "status": "TIMEOUT",
            "timed_out": True,
            "run_status": {"uosstat": None},
        }
        with mock.patch.object(MODULE, "run_sync", return_value=result) as run_sync:
            with self.assertRaises(MODULE.AspenConnectionError):
                MODULE.AspenPlus(app).run(timeout=0.1)
        self.assertEqual(run_sync.call_args.args[:2], (app, 0.1))

    def test_non_finite_cli_values_are_rejected(self):
        for value in ("NaN", "Infinity", "-Infinity", "inf"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MODULE._coerce(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                MODULE._ensure_finite(value)

    def test_formal_run_cli_uses_independent_worker(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            case = root / "case.apwz"
            case.write_bytes(b"case")
            supervised = {
                "status": "COMPLETED",
                "returncode": 0,
                "stdout": "Run2 OK\n",
                "stderr": "",
            }
            with mock.patch.object(MODULE, "supervise_worker", return_value=supervised) as supervise:
                returncode = MODULE.main(
                    [
                        "--open", str(case),
                        "--run",
                        "--workspace", str(workspace),
                        "--run-id", "bridge-run",
                        "--hard-timeout", "0.2",
                    ]
                )

        self.assertEqual(returncode, 0)
        command = supervise.call_args.args[0]
        self.assertIn("--worker", command)
        self.assertIn("bridge-run", command)
        self.assertEqual(supervise.call_args.kwargs["timeout"], 0.2)
        self.assertEqual(supervise.call_args.kwargs["run_id"], "bridge-run")


if __name__ == "__main__":
    unittest.main()
