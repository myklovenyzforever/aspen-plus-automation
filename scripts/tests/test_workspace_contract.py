import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "aspen-plus-automation" / "scripts" / "workspace_contract.py"
SPEC = importlib.util.spec_from_file_location("workspace_contract", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class WorkspaceContractTests(unittest.TestCase):
    def test_require_inside_accepts_workspace_descendant(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve() / "workspace"
            workspace.mkdir()
            candidate = workspace / "output" / "result.rep"
            self.assertEqual(
                MODULE.require_inside(workspace, candidate, "output"),
                candidate.resolve(),
            )

    def test_require_inside_rejects_path_outside_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            with self.assertRaises(MODULE.WorkspaceContractError) as context:
                MODULE.require_inside(workspace, root / "outside.txt", "output")
            self.assertIn("output", str(context.exception))

    def test_copy_source_to_work_preserves_bytes_and_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            source = root / "case.bkp"
            source.write_bytes(b"\x00Aspen case\n\xff")
            source_digest = hashlib.sha256(source.read_bytes()).hexdigest()

            copied, actual_source_digest, copied_digest = MODULE.copy_source_to_work(
                source, workspace
            )

            self.assertEqual(copied, (workspace / "work" / source.name).resolve())
            self.assertEqual(actual_source_digest, source_digest)
            self.assertEqual(copied_digest, source_digest)
            self.assertEqual(copied.read_bytes(), source.read_bytes())
            self.assertEqual(source.read_bytes(), b"\x00Aspen case\n\xff")

    def test_copy_source_to_work_rejects_missing_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            with self.assertRaises(FileNotFoundError):
                MODULE.copy_source_to_work(root / "missing.bkp", workspace)

    def test_copy_source_to_work_rejects_missing_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "case.bkp"
            source.write_bytes(b"case")
            workspace = root / "missing-workspace"
            with self.assertRaises(FileNotFoundError):
                MODULE.copy_source_to_work(source, workspace)
            self.assertFalse(workspace.exists())

    def test_copy_source_to_work_rejects_workspace_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "case.bkp"
            source.write_bytes(b"case")
            workspace = root / "workspace"
            workspace.write_text("not a directory", encoding="utf-8")
            with self.assertRaises(NotADirectoryError):
                MODULE.copy_source_to_work(source, workspace)


if __name__ == "__main__":
    unittest.main()
