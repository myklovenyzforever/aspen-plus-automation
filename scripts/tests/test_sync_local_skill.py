from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
from pathlib import Path
import socket
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import build_aspen_agent_plugin as builder  # noqa: E402
import sync_local_skill as sync_tool  # noqa: E402


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "sync_test_installer", ROOT / "packaging" / "install_aspen_agent_plugin.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


installer = load_installer()


class SyncLocalSkillTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sync-skill-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.target = self.root / "installed" / builder.PACKAGE_NAME

    def install_fixture(self) -> Path:
        package = builder.build_package(ROOT, self.root / "fixture-dist")
        installer.install_package(self.target, source_dir=package)
        return package

    def call_with_output(self, function, *args, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = function(*args, **kwargs)
        return result, output.getvalue()

    def tree_hashes(self, root: Path) -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file()
        }

    def assert_rejected_without_writes(self, target: Path, *, project_root: Path = ROOT):
        before = self.tree_hashes(target) if target.is_dir() else {}
        backups = self.root / "must-not-exist"
        with patch.object(sync_tool, "_build", side_effect=AssertionError("build must not run")):
            with self.assertRaises(sync_tool.SyncError):
                sync_tool.sync(
                    target,
                    project_root=project_root,
                    backup_root=backups,
                )
            with self.assertRaises(sync_tool.SyncError):
                sync_tool.check(target, project_root=project_root)
        self.assertFalse(backups.exists())
        if target.is_dir():
            self.assertEqual(self.tree_hashes(target), before)

    def test_default_target_is_user_scoped(self):
        home = self.root / "home"
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(
                sync_tool.default_target(),
                home / ".agents" / "skills" / builder.PACKAGE_NAME,
            )

    def test_check_clean_installation_returns_zero(self):
        self.install_fixture()
        result, output = self.call_with_output(sync_tool.check, self.target, project_root=ROOT)
        self.assertEqual(result, 0, output)
        self.assertIn("no drift", output)

    def test_check_detects_tampering_without_modifying_target(self):
        self.install_fixture()
        skill = self.target / "SKILL.md"
        original = skill.read_bytes()
        skill.write_bytes(original + b"\ntampered\n")
        result, output = self.call_with_output(sync_tool.check, self.target, project_root=ROOT)
        self.assertEqual(result, 1)
        self.assertIn("MODIFIED: SKILL.md", output)
        self.assertEqual(skill.read_bytes(), original + b"\ntampered\n")

    def test_check_detects_missing_and_extra_files(self):
        package = self.install_fixture()
        missing = self.target / "LICENSE.txt"
        missing.unlink()
        extra = self.target / "legacy.txt"
        extra.write_text("legacy", encoding="utf-8")
        differences = sync_tool.compare_packages(package, self.target)
        self.assertIn("MISSING: LICENSE.txt", differences)
        self.assertIn("EXTRA: legacy.txt", differences)
        result, output = self.call_with_output(sync_tool.check, self.target, project_root=ROOT)
        self.assertEqual(result, 1)
        self.assertIn("MISSING: LICENSE.txt", output)
        self.assertIn("EXTRA: legacy.txt", output)

    def test_sync_backs_up_stale_files_and_removes_them(self):
        self.install_fixture()
        stale = self.target / "legacy.txt"
        stale.write_text("preserve me", encoding="utf-8")
        backups = self.root / "backups"
        result, output = self.call_with_output(
            sync_tool.sync,
            self.target,
            project_root=ROOT,
            backup_root=backups,
        )
        self.assertEqual(result, 0, output)
        self.assertFalse(stale.exists())
        backup = backups / builder.PACKAGE_NAME / "legacy.txt"
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), "preserve me")
        self.assertIn("Stale files outside new manifest: 1", output)
        self.assertEqual(sync_tool.check(self.target, project_root=ROOT), 0)

    def test_cli_check_uses_documented_exit_codes(self):
        self.install_fixture()
        result, output = self.call_with_output(
            sync_tool.main, ["check", "--target", str(self.target)]
        )
        self.assertEqual(result, 0, output)
        (self.target / "SKILL.md").write_text("tampered", encoding="utf-8")
        result, output = self.call_with_output(
            sync_tool.main, ["check", "--target", str(self.target)]
        )
        self.assertEqual(result, 1)
        self.assertIn("MODIFIED: SKILL.md", output)

    def test_rejects_project_root_and_repository_subdirectory(self):
        project = self.root / "project"
        skill = project / "scripts" / "aspen-plus-automation"
        skill.mkdir(parents=True)
        marker = project / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        self.assert_rejected_without_writes(project, project_root=project)
        self.assert_rejected_without_writes(skill, project_root=project)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_rejects_user_home_and_filesystem_root(self):
        home = self.root / "home"
        home.mkdir()
        marker = home / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        with patch.object(Path, "home", return_value=home):
            self.assert_rejected_without_writes(home)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
            with patch.object(sync_tool, "_build", side_effect=AssertionError("build must not run")):
                with self.assertRaises(sync_tool.SyncError):
                    sync_tool.sync(Path(self.root.anchor), project_root=ROOT, backup_root=self.root / "root-backup")
        self.assertFalse((self.root / "root-backup").exists())

    def test_rejects_symlink_in_target_parent_chain(self):
        real = self.root / "real"
        real.mkdir()
        link = self.root / "linked"
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        with self.assertRaisesRegex(sync_tool.SyncError, "link"):
            sync_tool.validate_target_path(link / builder.PACKAGE_NAME, ROOT)

    def test_custom_target_requires_explicit_opt_in(self):
        custom = self.root / "custom-install"
        with self.assertRaisesRegex(sync_tool.SyncError, "allow-custom-target"):
            sync_tool.validate_target_path(custom, ROOT)
        self.assertEqual(
            sync_tool.validate_target_path(custom, ROOT, allow_custom=True),
            custom.resolve(),
        )

    def test_sync_installs_into_missing_target(self):
        self.assertFalse(self.target.exists())
        result, output = self.call_with_output(
            sync_tool.sync,
            self.target,
            project_root=ROOT,
            backup_root=self.root / "backups",
        )
        self.assertEqual(result, 0, output)
        self.assertTrue((self.target / "SKILL.md").is_file())
        self.assertFalse((self.root / "backups").exists())

    def test_sync_replaces_empty_directory(self):
        self.target.mkdir(parents=True)
        result, output = self.call_with_output(
            sync_tool.sync,
            self.target,
            project_root=ROOT,
            backup_root=self.root / "backups",
        )
        self.assertEqual(result, 0, output)
        self.assertTrue((self.target / "SKILL.md").is_file())
        self.assertTrue((self.root / "backups" / builder.PACKAGE_NAME).is_dir())

    def test_sync_reports_and_backs_up_nested_untracked_files(self):
        self.install_fixture()
        nested = self.target / "old" / "nested" / "legacy.txt"
        nested.parent.mkdir(parents=True)
        nested.write_text("legacy", encoding="utf-8")
        result, output = self.call_with_output(
            sync_tool.sync,
            self.target,
            project_root=ROOT,
            backup_root=self.root / "backups",
        )
        self.assertEqual(result, 0, output)
        self.assertIn("STALE: old/nested/legacy.txt", output)
        self.assertFalse(nested.exists())
        backup = self.root / "backups" / builder.PACKAGE_NAME / "old" / "nested" / "legacy.txt"
        self.assertEqual(backup.read_text(encoding="utf-8"), "legacy")

    def test_backup_conflict_does_not_replace_target(self):
        self.install_fixture()
        before = self.tree_hashes(self.target)
        conflict = self.root / "backups" / builder.PACKAGE_NAME
        conflict.mkdir(parents=True)
        marker = conflict / "existing.txt"
        marker.write_text("existing", encoding="utf-8")
        with self.assertRaisesRegex(sync_tool.SyncError, "backup destination already exists"):
            sync_tool.sync(
                self.target,
                project_root=ROOT,
                backup_root=self.root / "backups",
            )
        self.assertEqual(self.tree_hashes(self.target), before)
        self.assertEqual(marker.read_text(encoding="utf-8"), "existing")

    def test_read_only_file_is_cleared_and_recovered(self):
        self.install_fixture()
        skill = self.target / "SKILL.md"
        original = skill.read_bytes()
        skill.chmod(stat.S_IREAD)
        self.addCleanup(lambda: skill.chmod(stat.S_IWRITE) if skill.exists() else None)
        result, output = self.call_with_output(
            sync_tool.sync,
            self.target,
            project_root=ROOT,
            backup_root=self.root / "backups",
        )
        self.assertEqual(result, 0, output)
        self.assertEqual(skill.read_bytes(), original)
        attributes = getattr(skill.stat(), "st_file_attributes", 0)
        self.assertFalse(attributes & getattr(stat, "FILE_ATTRIBUTE_READONLY", 0))
        backup = self.root / "backups" / builder.PACKAGE_NAME / "SKILL.md"
        self.assertEqual(backup.read_bytes(), original)

    def test_sync_and_check_are_offline(self):
        with (
            patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")),
            patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")),
        ):
            result, output = self.call_with_output(
                sync_tool.sync,
                self.target,
                project_root=ROOT,
                backup_root=self.root / "backups",
            )
            self.assertEqual(result, 0, output)
            self.assertEqual(sync_tool.check(self.target, project_root=ROOT), 0)


if __name__ == "__main__":
    unittest.main()
