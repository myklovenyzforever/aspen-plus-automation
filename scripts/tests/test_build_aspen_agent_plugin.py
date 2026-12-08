from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[2]
PACKAGE_NAME = "aspen-plus-automation"
SKILL_SOURCE = Path("scripts") / PACKAGE_NAME
OPTIONAL_PACKAGE_SOURCES = {
    "agents/openai.yaml": SKILL_SOURCE / "agents/openai.yaml",
    "assets/rplug_golden/README.md": Path("assets/rplug_golden/README.md"),
    "README.md": Path("packaging/README.md"),
}


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


builder = load_module("build_aspen_agent_plugin", ROOT / "scripts" / "build_aspen_agent_plugin.py")
installer = load_module(
    "install_aspen_agent_plugin",
    ROOT / "packaging" / "install_aspen_agent_plugin.py",
)
package_verifier = load_module("package_verifier", ROOT / "packaging" / "verify_package.py")


def assert_discoverable_skill_root(test_case: unittest.TestCase, target: Path, project: Path = ROOT) -> None:
    required = ("SKILL.md", "scripts/aspen_connection.py")
    if (project / "assets/rplug_golden/Optimization-Example-1.bkp").is_file():
        required += ("assets/rplug_golden/Optimization-Example-1.bkp",)
    for relative in required:
        test_case.assertTrue((target / relative).is_file(), relative)
    for relative, source in OPTIONAL_PACKAGE_SOURCES.items():
        test_case.assertEqual((target / relative).is_file(), (project / source).is_file(), relative)
    test_case.assertFalse((target / "skill").exists())


@unittest.skipUnless(
    (ROOT / "scripts/aspen-plus-automation/SKILL.md").is_file(),
    "SKILL.md absent in zero-skill mode",
)
class BuildAspenAgentPluginTests(unittest.TestCase):
    def build(self, root: Path, zip_name: str = "plugin.zip") -> tuple[Path, Path]:
        dist = root / "dist"
        package = builder.build_package(
            project_root=ROOT,
            dist_dir=dist,
            zip_path=dist / zip_name,
        )
        return package, dist / zip_name

    def test_builder_cli_supports_default_zip_path(self):
        with tempfile.TemporaryDirectory() as directory:
            dist = Path(directory).resolve() / "dist"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = builder.main([
                    "--project-root",
                    str(ROOT),
                    "--dist",
                    str(dist),
                    "--zip",
                ])
            self.assertEqual(result, 0)
            self.assertTrue((dist / PACKAGE_NAME / "manifest.json").is_file())
            self.assertTrue((dist / f"{PACKAGE_NAME}.zip").is_file())

    def test_build_contains_required_layout_and_external_installer(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            assert_discoverable_skill_root(self, package)
            golden = "assets/rplug_golden/Optimization-Example-1.bkp"
            required = {
                "scripts/create_task_workspace.py",
                "scripts/chem_kb.py",
                "scripts/deliver_tea_lca.py",
                "scripts/tea_lca_schema.py",
                "scripts/tea_engine.py",
                "scripts/xlsx_writer.py",
                "assets/economics/presets.json",
                "scripts/block_registry.py",
                "scripts/flowsheet_spec.py",
                "scripts/inp_lint.py",
                "scripts/rplug_com.py",
                "scripts/spec_types.py",
                "assets/kb/chem_kb_bundle.json",
                "tests/test_offline_package.py",
                "tests/test_skill_efficiency.py",
                "examples/heater_process_spec.json",
                "verify_package.py",
                "LICENSE.txt",
                "THIRD_PARTY_NOTICES.md",
                "manifest.json",
            }
            actual = {
                path.relative_to(package).as_posix()
                for path in package.rglob("*")
                if path.is_file()
            }
            self.assertTrue(required <= actual, required - actual)
            unapproved_bkp = {
                name for name in actual
                if Path(name).suffix.lower() == ".bkp" and name != golden
            }
            self.assertEqual(unapproved_bkp, set())
            self.assertFalse(any(Path(name).suffix.lower() in {".apw", ".apwz", ".his", ".rep", ".pyc"} for name in actual))
            copied_installer = package.parent / "install_aspen_agent_plugin.py"
            self.assertEqual(
                copied_installer.read_bytes(),
                (ROOT / "packaging" / "install_aspen_agent_plugin.py").read_bytes(),
            )

    def test_exclude_golden_bkp_builds_optional_native_package(self):
        with tempfile.TemporaryDirectory() as directory:
            dist = Path(directory).resolve() / "dist"
            package = builder.build_package(ROOT, dist, version="2.0.0", include_golden_bkp=False)
            manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "2.0.0")
            self.assertFalse(manifest["golden_rplug_bkp_bundled"])
            self.assertFalse((package / builder.APPROVED_GOLDEN).exists())
            self.assertFalse((package / "assets/rplug_golden/README.md").exists())
            self.assertFalse(any(builder.APPROVED_GOLDEN in paths for paths in manifest["entry_point_dependencies"].values()))
            package_verifier.verify_package(package)
            installer.verify_installation(package)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(builder.main(["--project-root", str(ROOT), "--dist", str(dist), "--version", "2.0.0", "--exclude-golden-bkp", "--zip"]), 0)
            self.assertTrue((dist / f"{PACKAGE_NAME}.zip").is_file())

    def test_manifest_contains_versioned_runtime_metadata_and_entry_points(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "2.0.0")
            self.assertEqual(manifest["skill_entry"], "SKILL.md")
            self.assertEqual(manifest["requires_python"], ">=3.10")
            self.assertIn("pywin32", json.dumps(manifest["runtime_dependencies"]))
            self.assertEqual(manifest["external_runtime"]["platform"], "Windows")
            self.assertIn("Apwn.Document", manifest["external_runtime"]["interface"])
            self.assertFalse(manifest["external_runtime"]["bundled"])
            expected_entries = {
                "flowsheet_builder": "scripts/flowsheet_builder.py",
                "flowsheet_patch": "scripts/flowsheet_patch.py",
                "inp_lint": "scripts/inp_lint.py",
                "scenario_runner": "scripts/scenario_runner.py",
                "optimizer_adapter": "scripts/optimizer_adapter.py",
                "rplug_com": "scripts/rplug_com.py",
                "chem_kb": "scripts/chem_kb.py",
                "error_taxonomy": "scripts/error_taxonomy.py",
                "repair_planner": "scripts/repair_planner.py",
                "self_heal": "scripts/self_heal.py",
                "engineering_extractor": "scripts/engineering_extractor.py",
                "deliver_tea_lca": "scripts/deliver_tea_lca.py",
                "verify_package": "verify_package.py",
            }
            self.assertTrue(expected_entries.items() <= manifest["entry_points"].items())
            for relative in manifest["entry_points"].values():
                self.assertTrue((package / relative).is_file(), relative)

    def test_manifest_declares_entry_point_runtime_dependency_closure(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            dependencies = manifest.get("entry_point_dependencies", {})
            expected = {
                "flowsheet_spec": {
                    "scripts/flowsheet_spec.py", "scripts/spec_types.py",
                    "scripts/chem_kb.py", "scripts/block_registry.py", "assets/kb/chem_kb_bundle.json",
                },
                "inp_lint": {"scripts/inp_lint.py", "scripts/block_registry.py"},
                "flowsheet_builder": {
                    "scripts/flowsheet_builder.py", "scripts/inp_lint.py", "scripts/spec_types.py",
                    "scripts/chem_kb.py", "scripts/block_registry.py", "assets/kb/chem_kb_bundle.json",
                },
                "build_from_input": {
                    "scripts/build_from_input.py",
                    "scripts/aspen_plus_bridge.py",
                    "scripts/flowsheet_builder.py",
                    "scripts/flowsheet_spec.py",
                    "scripts/inp_lint.py",
                    "scripts/run_case_and_verify.py",
                    "scripts/aspen_connection.py",
                    "scripts/run_evidence.py",
                    "scripts/workspace_contract.py",
                    "scripts/rplug_com.py",
                    "scripts/spec_types.py",
                    "scripts/chem_kb.py",
                    "scripts/block_registry.py",
                    "assets/kb/chem_kb_bundle.json",
                    "assets/rplug_golden/Optimization-Example-1.bkp",
                    "scripts/error_taxonomy.py",
                    "scripts/repair_planner.py",
                    "scripts/self_heal.py",
                    "scripts/flowsheet_patch.py",
                    "scripts/deliver_tea_lca.py",
                    "scripts/tea_lca_schema.py",
                    "scripts/tea_engine.py",
                    "scripts/xlsx_writer.py",
                    "assets/economics/presets.json",
                },
                "run_case_and_verify": {
                    "scripts/run_case_and_verify.py", "scripts/aspen_connection.py",
                    "scripts/run_evidence.py", "scripts/spec_types.py", "scripts/workspace_contract.py",
                    "scripts/deliver_tea_lca.py", "scripts/tea_lca_schema.py", "scripts/tea_engine.py",
                    "scripts/xlsx_writer.py", "scripts/engineering_extractor.py", "scripts/balance_engine.py",
                    "scripts/lca_engine.py", "scripts/thermo_analysis.py", "scripts/block_registry.py",
                    "assets/economics/presets.json",
                },
                "error_taxonomy": {
                    "scripts/error_taxonomy.py", "scripts/run_evidence.py",
                },
                "repair_planner": {
                    "scripts/repair_planner.py", "scripts/flowsheet_patch.py",
                    "scripts/run_case_and_verify.py", "scripts/chem_kb.py",
                },
                "self_heal": {
                    "scripts/self_heal.py", "scripts/error_taxonomy.py", "scripts/repair_planner.py",
                    "scripts/flowsheet_patch.py", "scripts/run_case_and_verify.py", "scripts/run_evidence.py",
                    "scripts/chem_kb.py", "scripts/block_registry.py", "assets/kb/chem_kb_bundle.json",
                },
                "flowsheet_patch": {
                    "scripts/flowsheet_patch.py",
                    "scripts/aspen_plus_bridge.py",
                    "scripts/flowsheet_spec.py",
                    "scripts/run_case_and_verify.py",
                    "scripts/aspen_connection.py",
                    "scripts/run_evidence.py",
                    "scripts/spec_types.py",
                    "scripts/workspace_contract.py",
                    "scripts/block_registry.py",
                },
                "optimizer_adapter": {
                    "scripts/optimizer_adapter.py",
                    "scripts/scenario_runner.py",
                    "scripts/run_case_and_verify.py",
                    "scripts/aspen_connection.py",
                },
                "rplug_com": {
                    "scripts/rplug_com.py",
                    "assets/rplug_golden/Optimization-Example-1.bkp",
                },
                "chem_kb": {
                    "scripts/chem_kb.py",
                    "scripts/spec_types.py",
                    "scripts/block_registry.py",
                    "assets/kb/chem_kb_bundle.json",
                },
                "engineering_extractor": {
                    "scripts/engineering_extractor.py", "scripts/balance_engine.py",
                    "scripts/lca_engine.py", "scripts/thermo_analysis.py", "scripts/block_registry.py",
                },
                "deliver_tea_lca": {
                    "scripts/deliver_tea_lca.py", "scripts/tea_lca_schema.py", "scripts/tea_engine.py",
                    "scripts/xlsx_writer.py", "scripts/engineering_extractor.py", "scripts/balance_engine.py",
                    "scripts/lca_engine.py", "scripts/thermo_analysis.py", "scripts/block_registry.py",
                    "assets/economics/presets.json",
                },
            }
            if not manifest["golden_rplug_bkp_bundled"]:
                golden = "assets/rplug_golden/Optimization-Example-1.bkp"
                for paths in expected.values():
                    paths.discard(golden)
            for name, required in expected.items():
                with self.subTest(entry_point=name):
                    self.assertIn(name, dependencies)
                    self.assertTrue(required <= set(dependencies[name]))
                    for relative in dependencies[name]:
                        self.assertTrue((package / relative).is_file(), relative)

    def test_build_packages_only_the_remaining_optional_references(self):
        sources = builder.collect_source_files(ROOT / "scripts" / PACKAGE_NAME)
        references = {path for path in builder.SKILL_ALLOWLIST if path.startswith("references/")}
        self.assertTrue(references <= builder.OPTIONAL_SOURCE_FILES)
        retained = references & sources.keys()
        retained = {min(retained)} if retained else set()
        pruned = {path: source for path, source in sources.items() if path not in references - retained}
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(builder, "collect_source_files", return_value=pruned),
                patch.object(builder, "verify_reference_links", return_value=0),
            ):
                package = builder.build_package(ROOT, Path(directory).resolve() / "dist")
            remaining = {
                path.relative_to(package).as_posix()
                for path in (package / "references").rglob("*.md")
            }
            self.assertEqual(remaining, retained)

    def test_all_reference_documents_are_allowlisted_and_packaged(self):
        source_root = ROOT / "scripts" / PACKAGE_NAME
        expected = {
            path.relative_to(source_root).as_posix()
            for path in (source_root / "references").rglob("*.md")
        }
        self.assertEqual(len(expected), 35)
        self.assertTrue(expected <= builder.SKILL_ALLOWLIST)
        self.assertTrue(expected <= builder.OPTIONAL_SOURCE_FILES)
        with tempfile.TemporaryDirectory() as directory:
            package = builder.build_package(ROOT, Path(directory).resolve() / "dist")
            actual = {
                path.relative_to(package).as_posix()
                for path in (package / "references").rglob("*.md")
            }
            self.assertEqual(actual, expected)
            self.assertGreater(builder.verify_reference_links(package), 0)
            self.assertIn("references/diagnostic-tools.md", actual)
            self.assertEqual(len(list((package / "references" / "knowledge").glob("*.md"))), 16)

    def test_reference_link_scanner_ignores_non_prose_markdown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            references = root / "references"
            references.mkdir()
            (references / "diagnostic-tools.md").write_text("# Diagnostics\n", encoding="utf-8")
            (root / "SKILL.md").write_text(
                """# Skill

```markdown
[x](missing-fenced.md)
```
~~~
[x](missing-tilde.md)
~~~
`[x](missing-inline.md)`
<!-- [x](missing-comment.md) -->
[web](https://example.com)
[mail](mailto:someone@example.com)
[heading](#section)
[tool](references/diagnostic-tools.md#sec)
""",
                encoding="utf-8",
            )
            self.assertEqual(builder.verify_reference_links(root), 1)
            with (root / "SKILL.md").open("a", encoding="utf-8") as stream:
                stream.write("\n[broken](references/actually-missing.md)\n")
            with self.assertRaisesRegex(builder.PackageBuildError, "missing reference"):
                builder.verify_reference_links(root)

    def test_advertised_runtime_modules_are_required_sources(self):
        required = {
            "scripts/flowsheet_builder.py",
            "scripts/flowsheet_patch.py",
            "scripts/scenario_runner.py",
            "scripts/optimizer_adapter.py",
            "scripts/chem_kb.py",
            "scripts/error_taxonomy.py",
            "scripts/repair_planner.py",
            "scripts/self_heal.py",
            "scripts/engineering_extractor.py",
            "scripts/deliver_tea_lca.py",
            "scripts/tea_lca_schema.py",
            "scripts/tea_engine.py",
            "scripts/xlsx_writer.py",
            "assets/economics/presets.json",
            "scripts/balance_engine.py",
            "scripts/lca_engine.py",
            "scripts/thermo_analysis.py",
            "assets/kb/chem_kb_bundle.json",
        }
        for relative in required:
            with self.subTest(relative=relative):
                self.assertIn(relative, builder.REQUIRED_SOURCE_FILES)
                self.assertNotIn(relative, builder.OPTIONAL_SOURCE_FILES)

    def test_package_contract_rejects_nested_skill_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            manifest_path = package / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["skill_entry"] = "skill/SKILL.md"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            verifiers = (
                builder.verify_built_package,
                installer.verify_installation,
                package_verifier.verify_package,
            )
            for verify in verifiers:
                with self.subTest(verifier=verify.__module__):
                    with self.assertRaisesRegex(ValueError, "skill_entry"):
                        verify(package)

    def test_package_contract_rejects_incomplete_dependency_declaration(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            manifest_path = package / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["entry_point_dependencies"] = {
                "build_from_input": ["scripts/build_from_input.py"],
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            verifiers = (
                builder.verify_built_package,
                installer.verify_installation,
                package_verifier.verify_package,
            )
            for verify in verifiers:
                with self.subTest(verifier=verify.__module__):
                    with self.assertRaisesRegex(ValueError, "entry_point_dependencies"):
                        verify(package)

    def test_builder_cli_sets_custom_manifest_version(self):
        with tempfile.TemporaryDirectory() as directory:
            dist = Path(directory).resolve() / "dist"
            with contextlib.redirect_stdout(io.StringIO()):
                result = builder.main([
                    "--project-root",
                    str(ROOT),
                    "--dist",
                    str(dist),
                    "--version",
                    "2.3.4-rc.1",
                ])
            self.assertEqual(result, 0)
            manifest = json.loads((dist / PACKAGE_NAME / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "2.3.4-rc.1")

    def test_semver_contract_is_strict_and_consistent(self):
        for regex in (builder.SEMVER_RE, package_verifier.SEMVER_RE, installer.SEMVER_RE):
            for valid in ("2.0.0", "2.3.4-rc.1", "2.0.0+build.1"):
                with self.subTest(regex=regex.pattern, valid=valid):
                    self.assertIsNotNone(regex.fullmatch(valid))
            for invalid in ("01.0.0", "1.0.0-01", "1.0.0-a..b", "2.0"):
                with self.subTest(regex=regex.pattern, invalid=invalid):
                    self.assertIsNone(regex.fullmatch(invalid))

    def test_builder_rejects_invalid_semver(self):
        with tempfile.TemporaryDirectory() as directory:
            for invalid in ("01.0.0", "1.0.0-01", "1.0.0-a..b"):
                with self.subTest(version=invalid):
                    with self.assertRaisesRegex(builder.PackageBuildError, "SemVer"):
                        builder.build_package(ROOT, Path(directory).resolve() / "dist", version=invalid)

    def test_expected_version_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            with self.assertRaisesRegex(builder.PackageBuildError, "version mismatch"):
                builder.verify_built_package(package, expected_version="9.9.9")
            with self.assertRaisesRegex(package_verifier.PackageVerificationError, "version mismatch"):
                package_verifier.verify_package(package, expected_version="9.9.9")
            result = subprocess.run(
                [sys.executable, "-B", str(package / "verify_package.py"), str(package), "--expected-version", "9.9.9"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"version mismatch", result.stderr)

    def test_verify_package_zip_and_package_option(self):
        with tempfile.TemporaryDirectory() as directory:
            _package, zip_path = self.build(Path(directory).resolve())
            self.assertEqual(
                package_verifier.verify_package(zip_path, expected_version="2.0.0"),
                len(json.loads((_package / "manifest.json").read_text(encoding="utf-8"))["files"]),
            )
            result = subprocess.run(
                [sys.executable, "-B", str(_package / "verify_package.py"),
                 "--package", str(zip_path), "--expected-version", "2.0.0"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            mismatch = subprocess.run(
                [sys.executable, "-B", str(_package / "verify_package.py"),
                 "--package", str(zip_path), "--expected-version", "9.9.9"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn(b"version mismatch", mismatch.stderr)

    def test_verify_package_zip_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            zip_path = Path(directory).resolve() / "unsafe.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("../escape.txt", "unsafe")
            with self.assertRaisesRegex(package_verifier.PackageVerificationError, "unsafe ZIP path"):
                package_verifier.verify_package(zip_path)

    def test_document_cli_paths_resolve(self):
        import re

        def check_document(document: Path, base: Path) -> None:
            text = document.read_text(encoding="utf-8")
            paths = re.findall(r"((?:scripts|examples)/[A-Za-z0-9_./-]+\.(?:py|json|inp|md))", text)
            self.assertTrue(paths, document)
            for relative in paths:
                with self.subTest(document=document.name, path=relative):
                    self.assertTrue((base / relative).is_file(), relative)

        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            check_document(package / "README.md", package)
            check_document(package / "examples/dme_methanol_dehydration/README.md", package)
            if (ROOT / "README.md").is_file():
                check_document(ROOT / "README.md", ROOT)

    @unittest.skipUnless((ROOT / "assets/rplug_golden/Optimization-Example-1.bkp").is_file(), "optional golden BKP not present")
    def test_approved_golden_bkp_matches_source_and_approved_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            relative = "assets/rplug_golden/Optimization-Example-1.bkp"
            source = ROOT / relative
            packaged = package / relative
            self.assertTrue(packaged.is_file())
            self.assertEqual(packaged.read_bytes(), source.read_bytes())
            approved_digest = "943857cf38ae626c7a0d6959c2e95f3f27b6bce58ac7a267416e89d3fd78de7d"
            self.assertEqual(hashlib.sha256(packaged.read_bytes()).hexdigest(), approved_digest)
            manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            entries = {entry["path"]: entry["sha256"] for entry in manifest["files"]}
            self.assertEqual(entries[relative], approved_digest)
            bkp_files = [
                path.relative_to(package).as_posix()
                for path in package.rglob("*.bkp")
            ]
            self.assertEqual(bkp_files, [relative])
            self.assertFalse(builder.is_forbidden_path(PurePosixPath(relative)))
            self.assertTrue(builder.is_forbidden_path(PurePosixPath("assets/rplug_golden/other.bkp")))
            self.assertTrue(builder.is_forbidden_path(PurePosixPath("skill/assets/rplug_golden/Optimization-Example-1.bkp")))

    def test_manifest_independently_matches_every_packaged_file(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["hash_algorithm"], "sha256")
            entries = manifest["files"]
            self.assertEqual(
                [entry["path"] for entry in entries],
                sorted(entry["path"] for entry in entries),
            )
            expected = {entry["path"]: entry["sha256"] for entry in entries}
            actual = {
                path.relative_to(package).as_posix()
                for path in package.rglob("*")
                if path.is_file() and path.name != "manifest.json"
            }
            self.assertEqual(set(expected), actual)
            for relative, digest in expected.items():
                self.assertEqual(len(digest), 64)
                self.assertEqual(
                    hashlib.sha256((package / relative).read_bytes()).hexdigest(),
                    digest,
                    relative,
                )

    def test_deterministic_zip_has_stable_bytes_order_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            package, first_zip = self.build(Path(directory).resolve())
            second_zip = Path(directory).resolve() / "second.zip"
            builder.create_deterministic_zip(package, second_zip)
            self.assertEqual(first_zip.read_bytes(), second_zip.read_bytes())
            with zipfile.ZipFile(first_zip) as archive:
                infos = archive.infolist()
                names = [info.filename for info in infos]
                self.assertEqual(names, sorted(names))
                self.assertTrue(all(name.startswith(PACKAGE_NAME + "/") for name in names))
                self.assertTrue(all(not name.endswith("/") for name in names))
                self.assertTrue(all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in infos))
                self.assertTrue(all(info.create_system == 3 for info in infos))
                self.assertTrue(all(not stat.S_ISLNK(info.external_attr >> 16) for info in infos))

    def test_package_verifier_accepts_clean_package_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            command = [sys.executable, "-B", str(package / "verify_package.py"), str(package)]
            clean = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(clean.returncode, 0, clean.stderr)
            for relative in ("LICENSE.txt", *OPTIONAL_PACKAGE_SOURCES):
                path = package / relative
                if not path.is_file():
                    continue
                with self.subTest(path=relative):
                    contents = path.read_bytes()
                    altered = bytes([contents[0] ^ 1]) + contents[1:] if contents else b"X"
                    path.write_bytes(altered)
                    tampered = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
                    path.write_bytes(contents)
                    self.assertNotEqual(tampered.returncode, 0)
                    self.assertIn(b"sha256" if contents else b"size mismatch", tampered.stderr)

    def test_package_verifier_rejects_unmanifested_extra_file(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            (package / "unexpected.txt").write_text("extra", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(package / "verify_package.py"), str(package)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"unexpected.txt", result.stderr)

    def test_source_and_packaged_rplug_resolve_their_golden(self):
        source_module = load_module(
            "source_rplug_com",
            ROOT / "scripts" / "aspen-plus-automation" / "scripts" / "rplug_com.py",
        )
        source_golden = ROOT / "assets" / "rplug_golden" / "Optimization-Example-1.bkp"
        expected_source = source_golden if source_golden.is_file() else source_module.PORTABLE_GOLDEN
        self.assertEqual(source_module.DEFAULT_GOLDEN, expected_source)
        self.assertEqual(source_module.has_golden_bkp(), source_golden.is_file())
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            packaged_script = package / "scripts" / "rplug_com.py"
            self.assertTrue(packaged_script.is_file())
            module = load_module("packaged_rplug_com", packaged_script)
            expected = package / "assets" / "rplug_golden" / "Optimization-Example-1.bkp"
            self.assertEqual(module.DEFAULT_GOLDEN, expected)
            self.assertEqual(module.has_golden_bkp(), expected.is_file())

    def test_packaged_offline_tests_and_example_run_from_package_root(self):
        with tempfile.TemporaryDirectory() as directory:
            package, _ = self.build(Path(directory).resolve())
            tests = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                cwd=package,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )
            self.assertEqual(tests.returncode, 0, tests.stdout)
            example = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "scripts/flowsheet_spec.py",
                    "validate",
                    "examples/heater_process_spec.json",
                ],
                cwd=package,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(example.returncode, 0, example.stderr)
            self.assertTrue(example.stdout.startswith(b"VALID"))
            self.assertEqual(
                package_verifier.verify_package(package),
                len(json.loads((package / "manifest.json").read_text(encoding="utf-8"))["files"]),
            )


@unittest.skipUnless(
    (ROOT / "scripts/aspen-plus-automation/SKILL.md").is_file(),
    "SKILL.md absent in zero-skill mode",
)
class InstallAspenAgentPluginTests(unittest.TestCase):
    def test_host_defaults_install_discoverable_skill_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = builder.build_package(ROOT, root / "dist")
            home = root / "home"
            for host in ("antigravity", "agents", "kimi", "codex", "claude"):
                with self.subTest(host=host):
                    target = installer.default_target(host, home)
                    installer.install_package(target, source_dir=package, force=True)
                    assert_discoverable_skill_root(self, target)

    def test_install_and_zip_install_verify_result_in_temporary_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dist = root / "dist"
            package = builder.build_package(ROOT, dist, dist / "plugin.zip")
            directory_target = root / "directory-install"
            zip_target = root / "zip-install"
            self.assertEqual(installer.install_package(directory_target, source_dir=package), directory_target)
            self.assertEqual(
                installer.install_package(zip_target, zip_path=dist / "plugin.zip"),
                zip_target,
            )
            for target in (directory_target, zip_target):
                assert_discoverable_skill_root(self, target)
                self.assertEqual(installer.verify_installation(target), len(installer.load_manifest(target)["files"]))

    def test_installer_rejects_expected_version_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dist = root / "dist"
            package = builder.build_package(ROOT, dist, dist / "plugin.zip")
            target = root / "installed"
            with self.assertRaisesRegex(installer.InstallError, "version mismatch"):
                installer.install_package(target, source_dir=package, expected_version="9.9.9")
            self.assertFalse(target.exists())
            result = subprocess.run(
                [sys.executable, "-B", str(dist / "install_aspen_agent_plugin.py"),
                 "--zip", str(dist / "plugin.zip"), "--target", str(target), "--expected-version", "9.9.9"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"version mismatch", result.stderr)

    def test_copied_installer_cli_uses_sibling_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dist = root / "dist"
            builder.build_package(ROOT, dist)
            target = root / "installed-by-copy"
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(dist / "install_aspen_agent_plugin.py"),
                    "--host",
                    "kimi",
                    "--target",
                    str(target),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            assert_discoverable_skill_root(self, target)
            self.assertEqual(installer.verify_installation(target), len(installer.load_manifest(target)["files"]))

    def test_documented_offline_commands_run_from_external_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dist = root / "dist"
            package = builder.build_package(ROOT, dist, dist / "plugin.zip")
            target = root / "installed"
            installer.install_package(target, zip_path=dist / "plugin.zip")
            outside = root / "outside"
            outside.mkdir()
            task_root = root / "task-root"
            task_root.mkdir()
            commands = (
                (
                    "verify",
                    [sys.executable, "-B", str(target / "verify_package.py"), str(target)],
                ),
                (
                    "offline tests",
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        str(target / "tests"),
                        "-v",
                    ],
                ),
                (
                    "example",
                    [
                        sys.executable,
                        "-B",
                        str(target / "scripts" / "flowsheet_spec.py"),
                        "validate",
                        str(target / "examples" / "heater_process_spec.json"),
                    ],
                ),
                (
                    "task workspace",
                    [
                        sys.executable,
                        "-B",
                        str(target / "scripts" / "create_task_workspace.py"),
                        "--task-name",
                        "portable",
                        "--task-root",
                        str(task_root),
                    ],
                ),
            )
            for label, command in commands:
                with self.subTest(command=label):
                    result = subprocess.run(
                        command,
                        cwd=outside,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout)
                    if label == "example":
                        self.assertTrue(result.stdout.startswith(b"VALID"), result.stdout)
            self.assertTrue((task_root / "001-portable" / "任务要求.md").is_file())
            self.assertEqual(installer.verify_installation(target), len(installer.load_manifest(target)["files"]))

    def test_cli_existing_target_requires_explicit_force(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dist = root / "dist"
            builder.build_package(ROOT, dist)
            target = root / "existing"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("keep", encoding="utf-8")
            command = [
                sys.executable,
                "-B",
                str(dist / "install_aspen_agent_plugin.py"),
                "--target",
                str(target),
            ]
            refused = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
            replaced = subprocess.run(
                [*command, "--force"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(replaced.returncode, 0, replaced.stderr)
            self.assertFalse(marker.exists())
            assert_discoverable_skill_root(self, target)

    def test_existing_target_is_preserved_without_force(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = builder.build_package(ROOT, root / "dist")
            target = root / "existing"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("keep", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                installer.install_package(target, source_dir=package)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_force_replaces_existing_directory_and_removes_stale_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = builder.build_package(ROOT, root / "dist")
            target = root / "existing"
            target.mkdir()
            stale = target / "stale.txt"
            stale.write_text("stale", encoding="utf-8")
            installer.install_package(target, source_dir=package, force=True)
            self.assertFalse(stale.exists())
            self.assertTrue((target / "manifest.json").is_file())

    def test_invalid_source_cannot_replace_existing_target_even_with_force(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = builder.build_package(ROOT, root / "dist")
            (package / "LICENSE.txt").write_text("invalid", encoding="utf-8")
            target = root / "existing"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("keep", encoding="utf-8")
            with self.assertRaises(installer.InstallError):
                installer.install_package(target, source_dir=package, force=True)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_dry_run_does_not_create_target_or_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = builder.build_package(ROOT, root / "dist")
            target = root / "missing-parent" / "install"
            installer.install_package(target, source_dir=package, dry_run=True)
            self.assertFalse(target.exists())
            self.assertFalse(target.parent.exists())

    def test_cli_accepts_zip_host_target_and_dry_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dist = root / "dist"
            builder.build_package(ROOT, dist, dist / "plugin.zip")
            target = root / "custom-target"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = installer.main([
                    "--zip",
                    str(dist / "plugin.zip"),
                    "--host",
                    "claude",
                    "--target",
                    str(target),
                    "--dry-run",
                ])
            self.assertEqual(result, 0)
            self.assertIn("DRY-RUN", output.getvalue())
            self.assertFalse(target.exists())


class PackageFixtureTests(unittest.TestCase):
    def test_pruned_project_packages_when_it_has_a_skill_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project"
            dist = root / "dist"
            skill_entry = SKILL_SOURCE / "SKILL.md"
            sources = {
                *(SKILL_SOURCE / path for path in builder.SKILL_ALLOWLIST if not path.startswith("references/")),
                *(Path("packaging") / path for path in builder.TEMPLATE_FILES),
                Path(builder.APPROVED_GOLDEN),
                Path("packaging/install_aspen_agent_plugin.py"),
                Path("scripts/tests/test_skill_efficiency.py"),
            }
            omitted = {skill_entry, *OPTIONAL_PACKAGE_SOURCES.values()}
            for relative in sorted(sources - omitted):
                source = ROOT / relative
                if source.is_file():
                    copy = project / relative
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, copy)

            with self.assertRaisesRegex(builder.PackageBuildError, r"required skill files missing.*SKILL\.md"):
                builder.build_package(project, dist)
            self.assertFalse(dist.exists())

            (project / skill_entry).write_text(
                "---\nname: aspen-plus-automation\ndescription: Aspen Plus input conventions\n---\n\n"
                "Declare pressure and flow units explicitly.\n",
                encoding="utf-8",
            )
            archive = dist / "plugin.zip"
            package = builder.build_package(project, dist, archive)
            assert_discoverable_skill_root(self, package, project)
            self.assertFalse((package / "references").exists())
            expected_count = len(installer.load_manifest(package)["files"])
            self.assertEqual(package_verifier.verify_package(package), expected_count)
            installed = installer.install_package(root / "installed", zip_path=archive)
            assert_discoverable_skill_root(self, installed, project)
            self.assertEqual(installer.verify_installation(installed), expected_count)
            tests = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                cwd=installed, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False,
            )
            self.assertEqual(tests.returncode, 0, tests.stdout)

    def test_modified_golden_is_rejected_before_packaging(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            golden = project / "assets" / "rplug_golden" / "Optimization-Example-1.bkp"
            golden.parent.mkdir(parents=True)
            golden.write_bytes(b"not the approved golden")
            (golden.parent / "README.md").write_text("fixture", encoding="utf-8")
            with self.assertRaisesRegex(builder.PackageBuildError, "SHA-256"):
                builder.collect_project_assets(project)

    def test_source_allowlist_ignores_unlisted_tasks_runtime_and_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            skill = Path(directory).resolve() / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text("allowed", encoding="utf-8")
            unlisted = (
                "scripts/unlisted.py",
                "scripts/__pycache__/cached.pyc",
                "runs/run-1/result.apwz",
                "任务文件夹/001-private/task_context.json",
                ".env",
                "credentials.json",
                "id_rsa",
            )
            for relative in unlisted:
                path = skill / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("must not ship", encoding="utf-8")
            collected = builder.collect_source_files(skill)
            self.assertEqual(list(collected), ["SKILL.md"])

    def test_forbidden_path_rules_cover_caches_runtime_and_secret_names(self):
        forbidden = (
            ".env",
            ".env.production",
            "scripts/__pycache__/demo.pyc",
            "runs/run-1/latest_run.his",
            "任务文件夹/001-demo/result.apwz",
            "secrets/token.pem",
            "config/credentials.json",
            "id_rsa",
        )
        for name in forbidden:
            with self.subTest(name=name):
                self.assertTrue(builder.is_forbidden_path(PurePosixPath(name)))
        self.assertFalse(builder.is_forbidden_path(PurePosixPath("scripts/demo.py")))

    def test_allowlisted_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source.md"
            source.write_text("source", encoding="utf-8")
            skill = root / "skill"
            skill.mkdir()
            link = skill / "SKILL.md"
            try:
                link.symlink_to(source)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
            with self.assertRaises(builder.PackageBuildError):
                builder.collect_source_files(skill)

    def test_reparse_points_are_detected_without_path_is_junction(self):
        modules = (builder, installer, package_verifier)
        for module in modules:
            with self.subTest(module=module.__name__):
                self.assertTrue(hasattr(module, "os") and hasattr(module, "stat"))
                with (
                    patch.object(Path, "is_symlink", return_value=False),
                    patch.object(Path, "is_junction", None, create=True),
                    patch.object(module.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True),
                    patch.object(
                        module.os,
                        "lstat",
                        return_value=SimpleNamespace(st_file_attributes=0x400),
                    ),
                ):
                    self.assertTrue(module._is_link(Path("junction")))

    def test_default_host_targets_are_user_scoped(self):
        home = Path("temporary-home")
        expected = {
            "kimi": home / ".kimi-code" / "skills" / PACKAGE_NAME,
            "antigravity": home / ".agents" / "skills" / PACKAGE_NAME,
            "agents": home / ".agents" / "skills" / PACKAGE_NAME,
            "codex": home / ".codex" / "skills" / PACKAGE_NAME,
            "claude": home / ".claude" / "skills" / PACKAGE_NAME,
        }
        for host, target in expected.items():
            with self.subTest(host=host):
                self.assertEqual(installer.default_target(host, home), target)

    def test_zip_path_traversal_and_symlink_entries_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            cases = (
                ("../escape.txt", 0, "traversal"),
                ("plugin/link", (stat.S_IFLNK | 0o777) << 16, "symlink"),
            )
            for name, external_attr, label in cases:
                with self.subTest(name=name):
                    archive_path = root / f"{label}.zip"
                    with zipfile.ZipFile(archive_path, "w") as archive:
                        info = zipfile.ZipInfo(name)
                        info.external_attr = external_attr
                        archive.writestr(info, "bad")
                    target = root / f"target-{label}"
                    with self.assertRaises(installer.InstallError):
                        installer.install_package(target, zip_path=archive_path)
                    self.assertFalse(target.exists())
            self.assertFalse((root.parent / "escape.txt").exists())


if __name__ == "__main__":
    unittest.main()
