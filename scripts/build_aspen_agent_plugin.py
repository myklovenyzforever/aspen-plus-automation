"""Build a portable Aspen Plus agent package without network or Aspen access."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from urllib.parse import unquote, urlsplit
import shutil
import stat
import sys
import tempfile
import zipfile


PROJECT_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_NAME = "aspen-plus-automation"
DEFAULT_VERSION = "2.0.0"
DEFAULT_DIST = PROJECT_ROOT / "dist"
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
SKILL_ENTRY = "SKILL.md"
REQUIRES_PYTHON = ">=3.10"
APPROVED_GOLDEN = "assets/rplug_golden/Optimization-Example-1.bkp"
APPROVED_GOLDEN_SHA256 = "943857cf38ae626c7a0d6959c2e95f3f27b6bce58ac7a267416e89d3fd78de7d"
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$")
REQUIRED_PROJECT_ASSETS = frozenset()
PROJECT_ASSET_ALLOWLIST = frozenset({APPROVED_GOLDEN, "assets/rplug_golden/README.md"})
RUNTIME_DEPENDENCIES = {
    "build_verify_install_and_offline_tests": "Python standard library only",
    "aspen_com": [{
        "distribution": "pywin32",
        "bundled": False,
        "installation": "separate; the package never downloads dependencies",
    }],
}
EXTERNAL_RUNTIME = {
    "platform": "Windows",
    "application": "separately installed and licensed Aspen Plus",
    "interface": "Apwn.Document COM through aspen_connection.py",
    "bundled": False,
    "network": "not used by build, verification, installation, or offline tests",
    "validation_boundary": (
        "Offline checks do not establish Aspen compatibility. Golden RPLUG evidence is "
        "limited to the documented local V15 shape and does not imply V14 or general model support."
    ),
}
ENTRY_POINTS = {
    "verify_package": "verify_package.py",
    "create_task_workspace": "scripts/create_task_workspace.py",
    "flowsheet_spec": "scripts/flowsheet_spec.py",
    "inp_lint": "scripts/inp_lint.py",
    "build_from_input": "scripts/build_from_input.py",
    "run_case_and_verify": "scripts/run_case_and_verify.py",
    "flowsheet_builder": "scripts/flowsheet_builder.py",
    "flowsheet_patch": "scripts/flowsheet_patch.py",
    "scenario_runner": "scripts/scenario_runner.py",
    "optimizer_adapter": "scripts/optimizer_adapter.py",
    "rplug_com": "scripts/rplug_com.py",
    "chem_kb": "scripts/chem_kb.py",
    "error_taxonomy": "scripts/error_taxonomy.py",
    "repair_planner": "scripts/repair_planner.py",
    "self_heal": "scripts/self_heal.py",
    "engineering_extractor": "scripts/engineering_extractor.py",
    "deliver_tea_lca": "scripts/deliver_tea_lca.py",
}
RUN_CASE_DEPENDENCIES = (
    "scripts/aspen_connection.py",
    "scripts/run_case_and_verify.py",
    "scripts/run_evidence.py",
    "scripts/spec_types.py",
    "scripts/workspace_contract.py",
)
CHEM_KB_DEPENDENCIES = (
    "scripts/chem_kb.py",
    "scripts/block_registry.py",
    "assets/kb/chem_kb_bundle.json",
)
TEA_LCA_DEPENDENCIES = (
    "scripts/deliver_tea_lca.py",
    "scripts/tea_lca_schema.py",
    "scripts/tea_engine.py",
    "scripts/xlsx_writer.py",
    "scripts/engineering_extractor.py",
    "scripts/balance_engine.py",
    "scripts/lca_engine.py",
    "scripts/thermo_analysis.py",
    "scripts/block_registry.py",
    "assets/economics/presets.json",
)
FLOWSHEET_SPEC = (
    "scripts/flowsheet_spec.py",
    "scripts/spec_types.py",
    *CHEM_KB_DEPENDENCIES,
)
BUILDER_DEPENDENCIES = (
    "scripts/flowsheet_builder.py",
    "scripts/flowsheet_spec.py",
    "scripts/inp_lint.py",
    "scripts/rplug_com.py",
    *CHEM_KB_DEPENDENCIES,
    *RUN_CASE_DEPENDENCIES,
)
SELF_HEAL_DEPENDENCIES = (
    "scripts/self_heal.py",
    "scripts/error_taxonomy.py",
    "scripts/repair_planner.py",
    "scripts/flowsheet_patch.py",
    "scripts/aspen_plus_bridge.py",
    "scripts/flowsheet_spec.py",
    "scripts/aspen_connection.py",
    "scripts/run_case_and_verify.py",
    "scripts/run_evidence.py",
    "scripts/workspace_contract.py",
    "scripts/spec_types.py",
    *CHEM_KB_DEPENDENCIES,
)
ENTRY_POINT_DEPENDENCIES = {
    "verify_package": ("verify_package.py",),
    "create_task_workspace": ("scripts/create_task_workspace.py",),
    "flowsheet_spec": FLOWSHEET_SPEC,
    "inp_lint": ("scripts/inp_lint.py", "scripts/block_registry.py"),
    "build_from_input": tuple(dict.fromkeys((
        "scripts/build_from_input.py", "scripts/aspen_plus_bridge.py",
        *BUILDER_DEPENDENCIES, *SELF_HEAL_DEPENDENCIES, *TEA_LCA_DEPENDENCIES,
    ))),
    "run_case_and_verify": tuple(dict.fromkeys((*RUN_CASE_DEPENDENCIES, *TEA_LCA_DEPENDENCIES))),
    "flowsheet_builder": BUILDER_DEPENDENCIES,
    "flowsheet_patch": (
        "scripts/flowsheet_patch.py",
        "scripts/aspen_plus_bridge.py",
        "scripts/flowsheet_spec.py",
        *CHEM_KB_DEPENDENCIES,
        *RUN_CASE_DEPENDENCIES,
    ),
    "scenario_runner": ("scripts/scenario_runner.py", *RUN_CASE_DEPENDENCIES),
    "optimizer_adapter": (
        "scripts/optimizer_adapter.py",
        "scripts/scenario_runner.py",
        *RUN_CASE_DEPENDENCIES,
    ),
    "rplug_com": ("scripts/rplug_com.py",),
    "chem_kb": ("scripts/chem_kb.py", "scripts/spec_types.py", "scripts/block_registry.py", "assets/kb/chem_kb_bundle.json"),
    "error_taxonomy": ("scripts/error_taxonomy.py", "scripts/run_evidence.py"),
    "repair_planner": (
        "scripts/repair_planner.py", "scripts/flowsheet_patch.py", "scripts/aspen_plus_bridge.py",
        "scripts/flowsheet_spec.py", "scripts/aspen_connection.py", "scripts/run_case_and_verify.py",
        "scripts/run_evidence.py", "scripts/workspace_contract.py", "scripts/spec_types.py",
        *CHEM_KB_DEPENDENCIES,
    ),
    "self_heal": SELF_HEAL_DEPENDENCIES,
    "engineering_extractor": (
        "scripts/engineering_extractor.py", "scripts/balance_engine.py",
        "scripts/lca_engine.py", "scripts/thermo_analysis.py", "scripts/block_registry.py",
    ),
    "deliver_tea_lca": TEA_LCA_DEPENDENCIES,
}

SKILL_ALLOWLIST = frozenset({
    "SKILL.md",
    "agents/openai.yaml",
    "scripts/aspen_connection.py",
    "scripts/aspen_plus_bridge.py",
    "scripts/block_registry.py",
    "scripts/build_from_input.py",
    "scripts/build_styrene_column.py",
    "scripts/chem_kb.py",
    "scripts/create_task_workspace.py",
    "scripts/error_taxonomy.py",
    "scripts/engineering_extractor.py",
    "scripts/deliver_tea_lca.py",
    "scripts/tea_lca_schema.py",
    "scripts/tea_engine.py",
    "scripts/xlsx_writer.py",
    "assets/economics/presets.json",
    "scripts/balance_engine.py",
    "scripts/lca_engine.py",
    "scripts/thermo_analysis.py",
    "scripts/flowsheet_builder.py",
    "scripts/flowsheet_patch.py",
    "scripts/flowsheet_spec.py",
    "scripts/inp_lint.py",
    "scripts/optimizer_adapter.py",
    "scripts/repair_planner.py",
    "scripts/rplug_com.py",
    "scripts/run_case_and_verify.py",
    "scripts/run_evidence.py",
    "scripts/scenario_runner.py",
    "scripts/self_heal.py",
    "scripts/spec_types.py",
    "scripts/workspace_contract.py",
    "references/agent-connection-methods.md",
    "references/aspen-plus-textbook-guide.md",
    "references/calculator-flowsheeting-options.md",
    "references/column-splitting-and-heat-integration.md",
    "references/connection-layer-guide.md",
    "references/diagnostic-tools.md",
    "references/distillation-case-library.md",
    "references/double-effect-distillation-and-design-spec.md",
    "references/double-effect-user-workflow.md",
    "references/engineering-modeling-basics.md",
    "references/input-file-and-rstoic.md",
    "references/kinetic-reactor-input-workflow-320-322.md",
    "references/li-ruijiang-rplug-kinetics-validation.md",
    "references/modeling-guide.md",
    "references/natural-language-workflow.md",
    "references/reactor-flash-column-example.md",
    "references/run-verification-and-reconcile.md",
    "references/styrene-recycle-and-dewatering.md",
    "references/variables-and-troubleshooting.md",
    "references/knowledge/01-流程规划与边界.md",
    "references/knowledge/02-组分与物性方法.md",
    "references/knowledge/03-物性数据与回归.md",
    "references/knowledge/04-反应器.md",
    "references/knowledge/05-精馏与吸收.md",
    "references/knowledge/06-换热与热集成.md",
    "references/knowledge/07-压力变化与输送.md",
    "references/knowledge/08-分离与固体.md",
    "references/knowledge/09-循环撕裂与收敛.md",
    "references/knowledge/10-设计规定与优化.md",
    "references/knowledge/11-动态与安全泄放.md",
    "references/knowledge/12-结果读取与验证.md",
    "references/knowledge/13-经济性与公用工程.md",
    "references/knowledge/14-自动化与文件格式.md",
    "references/knowledge/AspenPlus流程建模通用手册.md",
    "references/knowledge/index.md",
    "assets/kb/chem_kb_bundle.json",
    "assets/column-split/bt_split.inp",
    "assets/column-split/bt_split_hx.inp",
    "assets/column-split/bt_split_no_hx.inp",
    "assets/column-split/styrene_heatpump.inp",
})
OPTIONAL_SOURCE_FILES = frozenset({
    "agents/openai.yaml",
}).union(path for path in SKILL_ALLOWLIST if path.startswith("references/") and path.endswith(".md"))
REQUIRED_SOURCE_FILES = SKILL_ALLOWLIST - OPTIONAL_SOURCE_FILES
TEMPLATE_FILES = {
    "README.md": "README.md",
    "LICENSE.txt": "LICENSE.txt",
    "THIRD_PARTY_NOTICES.md": "THIRD_PARTY_NOTICES.md",
    "verify_package.py": "verify_package.py",
    "examples/heater_process_spec.json": "examples/heater_process_spec.json",
    "examples/dme_methanol_dehydration/README.md": "examples/dme_methanol_dehydration/README.md",
    "examples/dme_methanol_dehydration/process_spec.json": "examples/dme_methanol_dehydration/process_spec.json",
    "examples/dme_methanol_dehydration/tea_lca_config.json": "examples/dme_methanol_dehydration/tea_lca_config.json",
    "package_tests/test_offline_package.py": "tests/test_offline_package.py",
}
OPTIONAL_TEMPLATE_FILES = frozenset({"README.md"})
REQUIRED_PACKAGE_FILES = frozenset({
    SKILL_ENTRY,
    "tests/test_offline_package.py",
    "tests/test_skill_efficiency.py",
    "examples/heater_process_spec.json",
    "LICENSE.txt",
    "THIRD_PARTY_NOTICES.md",
}).union(
    path
    for dependencies in ENTRY_POINT_DEPENDENCIES.values()
    for path in dependencies
)

FORBIDDEN_DIRECTORIES = frozenset({
    "__pycache__", ".git", ".hg", ".svn", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox", ".venv", "venv", "node_modules", "dist",
    "build", "runs", "evidence", "任务文件夹",
})
FORBIDDEN_SUFFIXES = frozenset({
    ".apw", ".apwz", ".bak", ".bkp", ".db", ".his", ".jks", ".key",
    ".kdbx", ".keystore", ".log", ".old", ".p12", ".pem", ".pfx",
    ".pyc", ".pyo", ".rep", ".sqlite", ".temp", ".tmp", ".zip",
})
FORBIDDEN_NAMES = frozenset({
    "credential.json", "credentials.json", "id_dsa", "id_ecdsa", "id_ed25519",
    "id_rsa", "input_snapshot.json", "latest_run.his", "readback.json",
    "result.apwz", "run.rep", "run_summary.json", "run_summary.md",
    "secret.json", "secrets.json", "task_context.json", "token.json",
})


class PackageBuildError(ValueError):
    pass


def is_forbidden_path(path: str | Path | PurePosixPath) -> bool:
    text = str(path).replace("\\", "/")
    normalized = PurePosixPath(text).as_posix()
    parts = PurePosixPath(text).parts
    for index, part in enumerate(parts):
        lowered = part.casefold()
        if lowered in FORBIDDEN_DIRECTORIES or (index < len(parts) - 1 and lowered.startswith("run-")):
            return True
        if lowered in FORBIDDEN_NAMES or lowered == ".env" or lowered.startswith(".env."):
            return True
        suffix = PurePosixPath(lowered).suffix
        if suffix in FORBIDDEN_SUFFIXES and not (suffix == ".bkp" and normalized == APPROVED_GOLDEN):
            return True
    return False


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction and is_junction():
        return True
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _ensure_regular_file(root: Path, path: Path) -> None:
    relative = path.relative_to(root)
    current = root
    for part in ("", *relative.parts):
        if part:
            current = current / part
        if _is_link(current):
            raise PackageBuildError(f"symbolic links and junctions are not allowed: {current}")
    if not path.is_file():
        raise PackageBuildError(f"not a regular file: {path}")


def collect_source_files(skill_root: str | Path) -> dict[str, Path]:
    root = Path(skill_root)
    collected: dict[str, Path] = {}
    for relative in sorted(SKILL_ALLOWLIST):
        if is_forbidden_path(PurePosixPath(relative)):
            raise PackageBuildError(f"allowlisted path is forbidden: {relative}")
        source = root / Path(relative)
        if not source.exists() and not source.is_symlink():
            continue
        _ensure_regular_file(root, source)
        collected[relative] = source
    return collected


def collect_project_assets(project_root: str | Path, *, include_golden_bkp: bool = True) -> dict[str, Path]:
    root = Path(project_root)
    collected: dict[str, Path] = {}
    golden_available = include_golden_bkp and (root / APPROVED_GOLDEN).is_file()
    allowlist = {APPROVED_GOLDEN, "assets/rplug_golden/README.md"} if golden_available else set()
    for relative in sorted(allowlist):
        if is_forbidden_path(PurePosixPath(relative)):
            raise PackageBuildError(f"allowlisted asset path is forbidden: {relative}")
        source = root / Path(relative)
        if not source.exists() and not source.is_symlink():
            continue
        _ensure_regular_file(root, source)
        if relative == APPROVED_GOLDEN and _sha256(source) != APPROVED_GOLDEN_SHA256:
            raise PackageBuildError(f"approved golden SHA-256 mismatch: {source}")
        collected[relative] = source
    return collected


def _collect_template_files(packaging_root: Path) -> dict[str, Path]:
    collected: dict[str, Path] = {}
    for source_name, destination_name in TEMPLATE_FILES.items():
        source = packaging_root / source_name
        if not source.exists() and not source.is_symlink():
            if source_name in OPTIONAL_TEMPLATE_FILES:
                continue
            raise PackageBuildError(f"required packaging template is missing: {source}")
        _ensure_regular_file(packaging_root, source)
        if is_forbidden_path(PurePosixPath(destination_name)):
            raise PackageBuildError(f"template destination is forbidden: {destination_name}")
        collected[destination_name] = source
    return collected


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_files(root: Path) -> list[Path]:
    if not root.is_dir() or _is_link(root):
        raise PackageBuildError(f"package root is not a real directory: {root}")
    files: list[Path] = []
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if _is_link(path):
            raise PackageBuildError(f"symbolic links and junctions are not allowed: {path}")
        if is_forbidden_path(PurePosixPath(relative)):
            raise PackageBuildError(f"forbidden package path: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise PackageBuildError(f"not a regular package file: {path}")
        files.append(path)
    return sorted(files, key=lambda item: item.relative_to(root).as_posix())


def _valid_manifest_path(value: object) -> bool:
    if not isinstance(value, str) or not value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and not PureWindowsPath(value).drive
        and value not in {".", ".."}
        and all(part not in {"", ".", ".."} for part in path.parts)
        and path.as_posix() == value
    )


def _read_manifest(package_root: Path) -> dict:
    manifest_path = package_root / "manifest.json"
    _ensure_regular_file(package_root, manifest_path)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackageBuildError(f"invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("hash_algorithm") != "sha256":
        raise PackageBuildError("manifest must declare sha256")
    if not isinstance(manifest.get("version"), str) or not SEMVER_RE.fullmatch(manifest["version"]):
        raise PackageBuildError("manifest version must be strict SemVer")
    entries = manifest.get("files")
    if not isinstance(entries, list):
        raise PackageBuildError("manifest files must be a list")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise PackageBuildError("manifest file entry must be an object")
        path = entry.get("path")
        digest = entry.get("sha256")
        size = entry.get("size")
        if not _valid_manifest_path(path) or path == "manifest.json" or path in seen:
            raise PackageBuildError(f"invalid or duplicate manifest path: {path}")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PackageBuildError(f"invalid sha256 for {path}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise PackageBuildError(f"invalid size for {path}")
        seen.add(path)
    return manifest


def _verify_contract(manifest: dict, actual: set[str]) -> None:
    if not isinstance(manifest.get("version"), str) or not SEMVER_RE.fullmatch(manifest["version"]):
        raise PackageBuildError("manifest version must be strict SemVer")
    bundled = manifest.get("golden_rplug_bkp_bundled")
    if not isinstance(bundled, bool) or bundled != (APPROVED_GOLDEN in actual):
        raise PackageBuildError("golden_rplug_bkp_bundled must match golden BKP presence")
    if manifest.get("skill_entry") != SKILL_ENTRY:
        raise PackageBuildError(f"manifest skill_entry must be {SKILL_ENTRY}")
    if manifest.get("entry_points") != ENTRY_POINTS:
        raise PackageBuildError("manifest entry_points do not match the portable contract")
    dependencies = manifest.get("entry_point_dependencies")
    if not isinstance(dependencies, dict) or set(dependencies) != set(ENTRY_POINT_DEPENDENCIES):
        raise PackageBuildError("manifest entry_point_dependencies do not match the portable contract")
    for name, base_required in ENTRY_POINT_DEPENDENCIES.items():
        required = (*base_required, APPROVED_GOLDEN) if bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else base_required
        declared = dependencies.get(name)
        if (
            not isinstance(declared, list)
            or any(not isinstance(path, str) for path in declared)
            or len(declared) != len(set(declared))
            or set(declared) != set(required)
        ):
            raise PackageBuildError(f"invalid entry_point_dependencies for {name}")
    required_paths = {
        path
        for name, paths in ENTRY_POINT_DEPENDENCIES.items()
        for path in ((*paths, APPROVED_GOLDEN) if bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else paths)
    }
    missing = required_paths - actual
    if missing:
        raise PackageBuildError(f"entry point dependencies missing: {sorted(missing)}")


def strip_markdown_non_prose(text: str) -> str:
    """Remove fenced code, HTML comments, and inline code before link scanning."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    lines: list[str] = []
    fence_character: str | None = None
    fence_length = 0
    for line in text.splitlines(keepends=True):
        if fence_character is None:
            opening = re.match(r"^\s*(`{3,}|~{3,})", line)
            if opening:
                marker = opening[1]
                fence_character = marker[0]
                fence_length = len(marker)
                lines.append("\n" if line.endswith("\n") else "")
                continue
            lines.append(line)
            continue
        closing = re.match(
            rf"^\s*{re.escape(fence_character)}{{{fence_length},}}\s*$",
            line.rstrip("\r\n"),
        )
        lines.append("\n" if line.endswith("\n") else "")
        if closing:
            fence_character = None
            fence_length = 0
    return re.sub(r"(`+).*?\1", "", "".join(lines), flags=re.DOTALL)


def verify_reference_links(package_root: str | Path) -> int:
    """Verify local Markdown links from the skill entry and included references."""
    root = Path(package_root).resolve()
    skill = root / SKILL_ENTRY
    if not skill.is_file():
        return 0
    documents = [skill, *sorted((root / "references").rglob("*.md"))]
    checked = 0
    pattern = re.compile(r"\]\(\s*<?([^\s)>]+)>?(?:\s+[\"'][^\"']*[\"'])?\)")
    for document in documents:
        text = strip_markdown_non_prose(document.read_text(encoding="utf-8-sig"))
        for target in pattern.findall(text):
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            relative = unquote(parsed.path)
            destination = (document.parent / relative).resolve()
            try:
                destination.relative_to(root)
            except ValueError as exc:
                raise PackageBuildError(f"reference escapes package: {document.name}: {target}") from exc
            if not destination.is_file():
                raise PackageBuildError(f"missing reference: {document.relative_to(root).as_posix()}: {target}")
            checked += 1
    return checked


def verify_built_package(package_root: str | Path, expected_version: str | None = None) -> int:
    root = Path(package_root)
    verify_reference_links(root)
    manifest = _read_manifest(root)
    if expected_version is not None and manifest["version"] != expected_version:
        raise PackageBuildError(f"manifest version mismatch: expected {expected_version}, found {manifest['version']}")
    entries = manifest["files"]
    files = _tree_files(root)
    actual = {path.relative_to(root).as_posix() for path in files}
    expected = {entry["path"] for entry in entries} | {"manifest.json"}
    if actual != expected:
        raise PackageBuildError(
            f"package/manifest mismatch; missing={sorted(expected - actual)}, extra={sorted(actual - expected)}"
        )
    _verify_contract(manifest, actual)
    required_missing = REQUIRED_PACKAGE_FILES - actual
    if required_missing:
        raise PackageBuildError(f"required package files missing: {sorted(required_missing)}")
    for entry in entries:
        path = root / str(entry["path"])
        if path.stat().st_size != entry["size"]:
            raise PackageBuildError(f"size mismatch: {entry['path']}")
        if _sha256(path) != entry["sha256"]:
            raise PackageBuildError(f"sha256 mismatch: {entry['path']}")
    return len(entries)


def _manifest_dependencies(golden_rplug_bkp_bundled: bool) -> dict[str, list[str]]:
    return {
        name: list(dict.fromkeys((*paths, APPROVED_GOLDEN))) if golden_rplug_bkp_bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else list(paths)
        for name, paths in ENTRY_POINT_DEPENDENCIES.items()
    }


def _write_manifest(package_root: Path, version: str, golden_rplug_bkp_bundled: bool) -> None:
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version.strip()):
        raise PackageBuildError("version must be strict SemVer")
    entries = []
    for path in _tree_files(package_root):
        relative = path.relative_to(package_root).as_posix()
        if relative == "manifest.json":
            continue
        entries.append({"path": relative, "sha256": _sha256(path), "size": path.stat().st_size})
    manifest = {
        "format_version": 1,
        "package": PACKAGE_NAME,
        "version": version.strip(),
        "skill_entry": SKILL_ENTRY,
        "requires_python": REQUIRES_PYTHON,
        "runtime_dependencies": RUNTIME_DEPENDENCIES,
        "external_runtime": EXTERNAL_RUNTIME,
        "entry_points": ENTRY_POINTS,
        "entry_point_dependencies": _manifest_dependencies(golden_rplug_bkp_bundled),
        "golden_rplug_bkp_bundled": golden_rplug_bkp_bundled,
        "hash_algorithm": "sha256",
        "files": entries,
    }
    (package_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def create_deterministic_zip(package_root: str | Path, zip_path: str | Path) -> Path:
    root = Path(package_root)
    destination = Path(zip_path)
    verify_built_package(root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent
    )
    os.close(file_descriptor)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for path in _tree_files(root):
                relative = path.relative_to(root).as_posix()
                info = zipfile.ZipInfo(f"{root.name}/{relative}", date_time=FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(info, path.read_bytes())
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination


def _copy_source(source: Path, destination: Path) -> None:
    data = source.read_bytes()
    if b"PRIVATE KEY-----" in data:
        raise PackageBuildError(f"private key material detected: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)


def build_package(
    project_root: str | Path = PROJECT_ROOT,
    dist_dir: str | Path = DEFAULT_DIST,
    zip_path: str | Path | None = None,
    version: str = DEFAULT_VERSION,
    include_golden_bkp: bool = True,
) -> Path:
    project = Path(project_root)
    skill_root = project / "scripts" / PACKAGE_NAME
    packaging_root = project / "packaging"
    dist = Path(dist_dir)
    sources = collect_source_files(skill_root)
    missing = sorted(REQUIRED_SOURCE_FILES - sources.keys())
    if missing:
        raise PackageBuildError(f"required skill files missing: {missing}")
    assets = collect_project_assets(project, include_golden_bkp=include_golden_bkp)
    golden_rplug_bkp_bundled = APPROVED_GOLDEN in assets
    templates = _collect_template_files(packaging_root)
    installer_source = packaging_root / "install_aspen_agent_plugin.py"
    _ensure_regular_file(packaging_root, installer_source)
    dist.mkdir(parents=True, exist_ok=True)
    if _is_link(dist):
        raise PackageBuildError(f"distribution directory cannot be a link: {dist}")
    target = dist / PACKAGE_NAME
    with tempfile.TemporaryDirectory(prefix=".plugin-build-", dir=dist) as workspace_name:
        workspace = Path(workspace_name)
        staged = workspace / PACKAGE_NAME
        staged.mkdir()
        for relative, source in sources.items():
            _copy_source(source, staged / Path(relative))
        for relative, source in assets.items():
            _copy_source(source, staged / Path(relative))
        for relative, source in templates.items():
            _copy_source(source, staged / Path(relative))
        _copy_source(
            project / "scripts" / "tests" / "test_skill_efficiency.py",
            staged / "tests" / "test_skill_efficiency.py",
        )
        verify_reference_links(staged)
        _write_manifest(staged, version, golden_rplug_bkp_bundled)
        verify_built_package(staged)
        staged_installer = workspace / "install_aspen_agent_plugin.py"
        _copy_source(installer_source, staged_installer)
        previous = workspace / "previous"
        existed = target.exists() or target.is_symlink()
        if existed:
            os.replace(target, previous)
        try:
            os.replace(staged, target)
        except Exception:
            if existed:
                os.replace(previous, target)
            raise
        os.replace(staged_installer, dist / "install_aspen_agent_plugin.py")
    if zip_path is not None:
        create_deterministic_zip(target, zip_path)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--dist", type=Path, default=DEFAULT_DIST, help="distribution directory")
    parser.add_argument("--version", default=DEFAULT_VERSION, help="package version written to manifest.json")
    parser.add_argument("--exclude-golden-bkp", action="store_true", help="omit the optional local golden BKP template")
    parser.add_argument(
        "--zip",
        dest="zip_path",
        nargs="?",
        const=PACKAGE_NAME + ".zip",
        help="also create a deterministic ZIP; a relative path is resolved under --dist",
    )
    args = parser.parse_args(argv)
    zip_path = None
    if args.zip_path is not None:
        zip_path = Path(args.zip_path)
        if not zip_path.is_absolute():
            zip_path = args.dist / zip_path
    try:
        package = build_package(
            args.project_root, args.dist, zip_path,
            version=args.version, include_golden_bkp=not args.exclude_golden_bkp,
        )
    except (OSError, PackageBuildError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(package)
    if zip_path is not None:
        print(zip_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
