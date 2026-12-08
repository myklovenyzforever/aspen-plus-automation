"""Install a verified portable Aspen agent package to a user or custom directory."""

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


PACKAGE_NAME = "aspen-plus-automation"
HOST_DIRECTORIES = {
    "antigravity": (".agents", "skills"),
    "agents": (".agents", "skills"),
    "kimi": (".kimi-code", "skills"),
    "codex": (".codex", "skills"),
    "claude": (".claude", "skills"),
}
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


class InstallError(ValueError):
    pass


def default_target(host: str, home: str | Path | None = None) -> Path:
    if host not in HOST_DIRECTORIES:
        raise InstallError(f"unsupported host: {host}")
    base = Path.home() if home is None else Path(home)
    return base.joinpath(*HOST_DIRECTORIES[host], PACKAGE_NAME)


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


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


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
        raise InstallError(f"not a real package directory: {root}")
    result: dict[str, Path] = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if _is_link(path):
            raise InstallError(f"link is not allowed: {relative}")
        if _forbidden(relative):
            raise InstallError(f"forbidden package path: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise InstallError(f"not a regular file: {relative}")
        result[relative] = path
    return result


def load_manifest(package_root: str | Path) -> dict:
    root = Path(package_root)
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallError(f"cannot read manifest.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise InstallError("manifest root must be an object")
    if not isinstance(manifest.get("version"), str) or not SEMVER_RE.fullmatch(manifest["version"]):
        raise InstallError("manifest version must be strict SemVer")
    return manifest


def _verify_contract(manifest: dict, actual: set[str]) -> None:
    if not isinstance(manifest.get("version"), str) or not SEMVER_RE.fullmatch(manifest["version"]):
        raise InstallError("manifest version must be strict SemVer")
    bundled = manifest.get("golden_rplug_bkp_bundled")
    if not isinstance(bundled, bool) or bundled != (APPROVED_GOLDEN in actual):
        raise InstallError("golden_rplug_bkp_bundled must match golden BKP presence")
    if manifest.get("skill_entry") != SKILL_ENTRY:
        raise InstallError(f"manifest skill_entry must be {SKILL_ENTRY}")
    if manifest.get("entry_points") != ENTRY_POINTS:
        raise InstallError("manifest entry_points do not match the portable contract")
    dependencies = manifest.get("entry_point_dependencies")
    if not isinstance(dependencies, dict) or set(dependencies) != set(ENTRY_POINT_DEPENDENCIES):
        raise InstallError("manifest entry_point_dependencies do not match the portable contract")
    for name, base_required in ENTRY_POINT_DEPENDENCIES.items():
        required = (*base_required, APPROVED_GOLDEN) if bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else base_required
        declared = dependencies.get(name)
        if (
            not isinstance(declared, list)
            or any(not isinstance(path, str) for path in declared)
            or len(declared) != len(set(declared))
            or set(declared) != set(required)
        ):
            raise InstallError(f"invalid entry_point_dependencies for {name}")
    required_paths = {
        path
        for name, paths in ENTRY_POINT_DEPENDENCIES.items()
        for path in ((*paths, APPROVED_GOLDEN) if bundled and name in {"flowsheet_builder", "build_from_input", "rplug_com"} else paths)
    }
    missing = required_paths - actual
    if missing:
        raise InstallError(f"entry point dependencies missing: {sorted(missing)}")


def verify_installation(package_root: str | Path, expected_version: str | None = None) -> int:
    root = Path(package_root)
    actual = _actual_files(root)
    manifest = load_manifest(root)
    if expected_version is not None and manifest["version"] != expected_version:
        raise InstallError(f"manifest version mismatch: expected {expected_version}, found {manifest['version']}")
    if manifest.get("hash_algorithm") != "sha256":
        raise InstallError("manifest must declare sha256")
    entries = manifest.get("files")
    if not isinstance(entries, list):
        raise InstallError("manifest files must be a list")
    expected: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise InstallError("manifest entry must be an object")
        path = entry.get("path")
        digest = entry.get("sha256")
        size = entry.get("size")
        if not _valid_path(path) or path == "manifest.json" or path in expected:
            raise InstallError(f"invalid or duplicate manifest path: {path}")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise InstallError(f"invalid sha256: {path}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise InstallError(f"invalid size: {path}")
        expected.add(path)
    if set(actual) != expected | {"manifest.json"}:
        missing = sorted(expected - actual.keys())
        extra = sorted(actual.keys() - expected - {"manifest.json"})
        raise InstallError(f"manifest/file mismatch; missing={missing}, extra={extra}")
    _verify_contract(manifest, set(actual))
    missing_required = REQUIRED_FILES - actual.keys()
    if missing_required:
        raise InstallError(f"missing required files: {sorted(missing_required)}")
    for entry in entries:
        relative = str(entry["path"])
        path = actual[relative]
        if path.stat().st_size != entry["size"]:
            raise InstallError(f"size mismatch: {relative}")
        if _sha256(path) != entry["sha256"]:
            raise InstallError(f"sha256 mismatch: {relative}")
    return len(entries)


def _zip_destination(root: Path, info: zipfile.ZipInfo) -> Path:
    name = info.filename
    if (
        not name
        or "\\" in name
        or name.endswith("/") and not info.is_dir()
        or PureWindowsPath(name).drive
    ):
        raise InstallError(f"unsafe ZIP path: {name}")
    path = PurePosixPath(name)
    parts = path.parts
    if path.is_absolute() or any(part in {"", ".", ".."} for part in parts):
        raise InstallError(f"unsafe ZIP path: {name}")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise InstallError(f"ZIP symbolic link is not allowed: {name}")
    if info.flag_bits & 0x1:
        raise InstallError(f"encrypted ZIP entry is not supported: {name}")
    return root.joinpath(*parts)


def _extract_package(zip_path: Path, workspace: Path) -> Path:
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise InstallError(f"cannot open ZIP: {exc}") from exc
    seen: set[str] = set()
    with archive:
        for info in archive.infolist():
            normalized = info.filename.rstrip("/")
            if normalized in seen:
                raise InstallError(f"duplicate ZIP entry: {normalized}")
            seen.add(normalized)
            destination = _zip_destination(workspace, info)
            if info.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info, "r") as source, destination.open("xb") as target:
                    shutil.copyfileobj(source, target)
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                raise InstallError(f"cannot extract ZIP entry {info.filename}: {exc}") from exc
    if (workspace / "manifest.json").is_file():
        return workspace
    children = list(workspace.iterdir())
    if len(children) == 1 and children[0].is_dir() and not _is_link(children[0]):
        return children[0]
    raise InstallError("ZIP must contain a manifest at its root or one package directory")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif _exists(path):
        path.unlink()


def _install_verified(source: Path, target: Path, dry_run: bool, force: bool, expected_version: str | None = None) -> Path:
    source = source.expanduser().absolute()
    if source == target or source in target.parents or target in source.parents:
        raise InstallError("source and target directories must not overlap")
    verify_installation(source, expected_version=expected_version)
    action = "replace" if _exists(target) else "install"
    if dry_run:
        print(f"DRY-RUN: would {action} {source} -> {target}")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".aspen-plugin-install-", dir=target.parent) as workspace_name:
        workspace = Path(workspace_name)
        staged = workspace / "package"
        shutil.copytree(source, staged)
        verify_installation(staged, expected_version=expected_version)
        previous = workspace / "previous"
        existed = _exists(target)
        if existed:
            if not force:
                raise FileExistsError(f"target already exists: {target}")
            os.replace(target, previous)
        try:
            os.replace(staged, target)
            verify_installation(target, expected_version=expected_version)
        except Exception:
            if _exists(target):
                _remove(target)
            if existed:
                os.replace(previous, target)
            raise
    print(f"Installed {source} -> {target}")
    return target


def install_package(
    target: str | Path,
    source_dir: str | Path | None = None,
    zip_path: str | Path | None = None,
    dry_run: bool = False,
    force: bool = False,
    expected_version: str | None = None,
) -> Path:
    destination = Path(target).expanduser().absolute()
    if destination.parent == destination:
        raise InstallError("refusing to install over a filesystem root")
    if _exists(destination) and not force:
        raise FileExistsError(f"target already exists: {destination}; use --force to replace it")
    if source_dir is not None and zip_path is not None:
        raise InstallError("choose either source_dir or zip_path, not both")
    if zip_path is not None:
        with tempfile.TemporaryDirectory(prefix="aspen-plugin-zip-") as workspace_name:
            source = _extract_package(Path(zip_path).expanduser().absolute(), Path(workspace_name))
            return _install_verified(source, destination, dry_run, force, expected_version)
    source = Path(source_dir) if source_dir is not None else Path(__file__).resolve().parent / PACKAGE_NAME
    return _install_verified(source, destination, dry_run, force, expected_version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", dest="zip_path", type=Path, help="install from a package ZIP")
    parser.add_argument("--host", choices=tuple(HOST_DIRECTORIES), default="kimi")
    parser.add_argument("--target", type=Path, help="exact installation directory; overrides the host default")
    parser.add_argument("--dry-run", action="store_true", help="verify and report without changing the target")
    parser.add_argument("--force", action="store_true", help="replace an existing target directory")
    parser.add_argument("--expected-version", help="require an exact manifest version")
    args = parser.parse_args(argv)
    target = args.target if args.target is not None else default_target(args.host)
    try:
        install_package(
            target,
            zip_path=args.zip_path,
            dry_run=args.dry_run,
            force=args.force,
            expected_version=args.expected_version,
        )
    except (OSError, InstallError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
