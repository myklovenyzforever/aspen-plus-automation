"""Verify a portable package using only its manifest and the standard library."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from zipfile import BadZipFile


SKILL_ENTRY = "SKILL.md"
APPROVED_GOLDEN = "assets/rplug_golden/Optimization-Example-1.bkp"
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$")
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
REQUIRED_FILES = frozenset({
    SKILL_ENTRY,
    "tests/test_offline_package.py",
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


class PackageVerificationError(ValueError):
    pass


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


def _forbidden(path: str) -> bool:
    normalized = PurePosixPath(path).as_posix()
    parts = PurePosixPath(path).parts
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


def _valid_path(value: object) -> bool:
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _actual_files(root: Path) -> dict[str, Path]:
    if not root.is_dir() or _is_link(root):
        raise PackageVerificationError(f"not a real package directory: {root}")
    result: dict[str, Path] = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if _is_link(path):
            raise PackageVerificationError(f"link is not allowed: {relative}")
        if _forbidden(relative):
            raise PackageVerificationError(f"forbidden package path: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise PackageVerificationError(f"not a regular file: {relative}")
        result[relative] = path
    return result


def _verify_contract(manifest: dict, actual: set[str]) -> None:
    if not isinstance(manifest.get("version"), str) or not SEMVER_RE.fullmatch(manifest["version"]):
        raise PackageVerificationError("manifest version must be strict SemVer")
    bundled = manifest.get("golden_rplug_bkp_bundled")
    if not isinstance(bundled, bool) or bundled != (APPROVED_GOLDEN in actual):
        raise PackageVerificationError("golden_rplug_bkp_bundled must match golden BKP presence")
    if manifest.get("skill_entry") != SKILL_ENTRY:
        raise PackageVerificationError(f"manifest skill_entry must be {SKILL_ENTRY}")
    if manifest.get("entry_points") != ENTRY_POINTS:
        raise PackageVerificationError("manifest entry_points do not match the portable contract")
    dependencies = manifest.get("entry_point_dependencies")
    if not isinstance(dependencies, dict) or set(dependencies) != set(ENTRY_POINT_DEPENDENCIES):
        raise PackageVerificationError("manifest entry_point_dependencies do not match the portable contract")
    for name, base_required in ENTRY_POINT_DEPENDENCIES.items():
        required = (*base_required, APPROVED_GOLDEN) if bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else base_required
        declared = dependencies.get(name)
        if (
            not isinstance(declared, list)
            or any(not isinstance(path, str) for path in declared)
            or len(declared) != len(set(declared))
            or set(declared) != set(required)
        ):
            raise PackageVerificationError(f"invalid entry_point_dependencies for {name}")
    required_paths = {
        path
        for name, paths in ENTRY_POINT_DEPENDENCIES.items()
        for path in ((*paths, APPROVED_GOLDEN) if bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else paths)
    }
    missing = required_paths - actual
    if missing:
        raise PackageVerificationError(f"entry point dependencies missing: {sorted(missing)}")


def _zip_destination(root: Path, info: zipfile.ZipInfo) -> Path:
    name = info.filename
    if (
        not name
        or "\\" in name
        or name.endswith("/") and not info.is_dir()
        or PureWindowsPath(name).drive
    ):
        raise PackageVerificationError(f"unsafe ZIP path: {name}")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise PackageVerificationError(f"unsafe ZIP path: {name}")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise PackageVerificationError(f"ZIP symbolic link is not allowed: {name}")
    if info.flag_bits & 0x1:
        raise PackageVerificationError(f"encrypted ZIP entry is not supported: {name}")
    return root.joinpath(*path.parts)


def _extract_zip_package(zip_path: Path, workspace: Path) -> Path:
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, BadZipFile) as exc:
        raise PackageVerificationError(f"cannot open ZIP: {exc}") from exc
    seen: set[str] = set()
    with archive:
        for info in archive.infolist():
            normalized = info.filename.rstrip("/")
            if normalized in seen:
                raise PackageVerificationError(f"duplicate ZIP entry: {normalized}")
            seen.add(normalized)
            destination = _zip_destination(workspace, info)
            if info.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info, "r") as source, destination.open("xb") as target:
                    shutil.copyfileobj(source, target)
            except (OSError, BadZipFile, RuntimeError) as exc:
                raise PackageVerificationError(f"cannot extract ZIP entry {info.filename}: {exc}") from exc
    if (workspace / "manifest.json").is_file():
        return workspace
    children = list(workspace.iterdir())
    if len(children) == 1 and children[0].is_dir() and not _is_link(children[0]):
        return children[0]
    raise PackageVerificationError("ZIP must contain a manifest at its root or one package directory")


def _verify_package_directory(root: Path, expected_version: str | None) -> int:
    actual = _actual_files(root)
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackageVerificationError(f"cannot read manifest.json: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("hash_algorithm") != "sha256":
        raise PackageVerificationError("manifest must declare sha256")
    entries = manifest.get("files")
    if not isinstance(entries, list):
        raise PackageVerificationError("manifest files must be a list")
    expected: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise PackageVerificationError("manifest entry must be an object")
        path = entry.get("path")
        digest = entry.get("sha256")
        size = entry.get("size")
        if not _valid_path(path) or path == "manifest.json" or path in expected:
            raise PackageVerificationError(f"invalid or duplicate manifest path: {path}")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PackageVerificationError(f"invalid sha256: {path}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise PackageVerificationError(f"invalid size: {path}")
        expected.add(path)
    if set(actual) != expected | {"manifest.json"}:
        missing = sorted(expected - actual.keys())
        extra = sorted(actual.keys() - expected - {"manifest.json"})
        raise PackageVerificationError(f"manifest/file mismatch; missing={missing}, extra={extra}")
    _verify_contract(manifest, set(actual))
    if expected_version is not None and manifest["version"] != expected_version:
        raise PackageVerificationError(f"manifest version mismatch: expected {expected_version}, found {manifest['version']}")
    missing_required = REQUIRED_FILES - actual.keys()
    if missing_required:
        raise PackageVerificationError(f"missing required files: {sorted(missing_required)}")
    for entry in entries:
        relative = str(entry["path"])
        path = actual[relative]
        if path.stat().st_size != entry["size"]:
            raise PackageVerificationError(f"size mismatch: {relative}")
        if _sha256(path) != entry["sha256"]:
            raise PackageVerificationError(f"sha256 mismatch: {relative}")
    return len(entries)


def verify_package(package_path: str | Path, expected_version: str | None = None) -> int:
    path = Path(package_path)
    if path.is_file():
        if path.suffix.lower() != ".zip":
            raise PackageVerificationError(f"unsupported package file: {path}")
        with tempfile.TemporaryDirectory(prefix="aspen-package-verify-") as workspace_name:
            root = _extract_zip_package(path, Path(workspace_name))
            return _verify_package_directory(root, expected_version)
    return _verify_package_directory(path, expected_version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", nargs="?", type=Path)
    parser.add_argument("--package", dest="package_option", type=Path)
    parser.add_argument("--expected-version", help="require an exact manifest version")
    args = parser.parse_args(argv)
    if args.package is not None and args.package_option is not None:
        if args.package.resolve() != args.package_option.resolve():
            print("ERROR: positional package and --package refer to different paths", file=sys.stderr)
            return 1
    selected = args.package_option or args.package or Path(__file__).resolve().parent
    try:
        count = verify_package(selected, expected_version=args.expected_version)
    except (OSError, PackageVerificationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"OK: {count} files verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
