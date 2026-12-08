"""Build, install, and drift-check the repository's portable Aspen skill."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile

from build_aspen_agent_plugin import PROJECT_ROOT, build_package, verify_built_package


PACKAGE_NAME = "aspen-plus-automation"
SKILL_HOST_DIRECTORIES = frozenset({".agents", ".codex", ".claude", ".kimi-code"})


class SyncError(RuntimeError):
    pass


def default_target(home: str | Path | None = None) -> Path:
    base = Path.home() if home is None else Path(home)
    return base / ".agents" / "skills" / PACKAGE_NAME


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


def validate_target_path(
    target: str | Path,
    project_root: str | Path,
    *,
    allow_custom: bool = False,
) -> Path:
    """Reject unsafe or ambiguous installation destinations before any writes."""
    candidate = Path(target).expanduser().absolute()
    project = Path(project_root).expanduser().resolve()
    home = Path.home().resolve()
    if candidate.parent == candidate:
        raise SyncError(f"refusing filesystem root target: {candidate}")

    for path in (candidate, *candidate.parents):
        if _is_link(path):
            raise SyncError(f"refusing target or parent link: {path}")
    resolved = candidate.resolve()
    for path in (resolved, *resolved.parents):
        if _is_link(path):
            raise SyncError(f"refusing resolved target or parent link: {path}")
    if resolved.parent == resolved:
        raise SyncError(f"refusing filesystem root target: {resolved}")
    if resolved == project or project.is_relative_to(resolved) or resolved.is_relative_to(project):
        raise SyncError(f"target overlaps project root: {resolved}")
    if resolved == home or home.is_relative_to(resolved):
        raise SyncError(f"target is user home or its ancestor: {resolved}")

    conventional = any(
        part.casefold() in SKILL_HOST_DIRECTORIES
        and index + 1 < len(resolved.parts)
        and resolved.parts[index + 1].casefold() == "skills"
        for index, part in enumerate(resolved.parts)
    )
    if not conventional and resolved.name != PACKAGE_NAME and not allow_custom:
        raise SyncError(
            f"custom target requires --allow-custom-target: {resolved}"
        )
    return resolved


def _make_tree_writable(root: str | Path) -> None:
    base = Path(root)
    for path in (base, *base.rglob("*")):
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
            path.chmod(mode | stat.S_IWRITE)
        except OSError as exc:
            raise SyncError(f"could not clear read-only attribute: {path}: {exc}") from exc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_map(root: str | Path) -> dict[str, Path]:
    base = Path(root)
    if not base.is_dir() or _is_link(base):
        raise SyncError(f"not a real package directory: {base}")
    files: dict[str, Path] = {}
    for path in base.rglob("*"):
        relative = path.relative_to(base).as_posix()
        if _is_link(path):
            raise SyncError(f"link is not allowed: {relative}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise SyncError(f"not a regular file: {relative}")
        files[relative] = path
    return files


def _manifest_files(package: str | Path) -> set[str]:
    manifest_path = Path(package) / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"cannot read manifest.json: {exc}") from exc
    entries = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        raise SyncError("manifest files must be a list")
    result: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise SyncError("invalid manifest file entry")
        path = PurePosixPath(entry["path"])
        if path.is_absolute() or ".." in path.parts or entry["path"] in result:
            raise SyncError(f"unsafe or duplicate manifest path: {entry['path']}")
        result.add(entry["path"])
    return result


def compare_packages(expected: str | Path, target: str | Path) -> list[str]:
    expected_root = Path(expected)
    target_root = Path(target)
    expected_files = _file_map(expected_root)
    if not target_root.exists():
        return [f"MISSING TARGET: {target_root}"]
    target_files = _file_map(target_root)
    differences: list[str] = []
    expected_manifest = expected_root / "manifest.json"
    target_manifest = target_root / "manifest.json"
    if not target_manifest.is_file():
        differences.append("MISSING: manifest.json")
    elif expected_manifest.read_bytes() != target_manifest.read_bytes():
        differences.append("MODIFIED: manifest.json")
    for relative in sorted(expected_files.keys() - target_files.keys()):
        differences.append(f"MISSING: {relative}")
    for relative in sorted(target_files.keys() - expected_files.keys()):
        differences.append(f"EXTRA: {relative}")
    for relative in sorted(expected_files.keys() & target_files.keys()):
        if relative == "manifest.json":
            continue
        if _sha256(expected_files[relative]) != _sha256(target_files[relative]):
            differences.append(f"MODIFIED: {relative}")
    return differences


def _run(command: list[str], *, cwd: Path | None = None) -> None:
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False)
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode:
        raise SyncError(f"command failed ({result.returncode}): {' '.join(command)}")


def _backup(target: Path, backup_root: str | Path | None) -> Path | None:
    if not target.exists():
        return None
    base = Path(backup_root) if backup_root is not None else Path(tempfile.mkdtemp(prefix="aspen-skill-backup-"))
    base.mkdir(parents=True, exist_ok=True)
    backup = base / target.name
    if backup.exists():
        raise SyncError(f"backup destination already exists: {backup}")
    _file_map(target)
    shutil.copytree(target, backup)
    _make_tree_writable(target)
    _make_tree_writable(backup)
    return backup


def _build(project_root: str | Path, workspace: Path) -> Path:
    package = build_package(project_root=project_root, dist_dir=workspace / "dist")
    verify_built_package(package)
    return package


def sync(
    target: str | Path | None = None,
    *,
    project_root: str | Path = PROJECT_ROOT,
    backup_root: str | Path | None = None,
    allow_custom: bool = False,
) -> int:
    destination = default_target() if target is None else Path(target)
    destination = validate_target_path(destination, project_root, allow_custom=allow_custom)
    with tempfile.TemporaryDirectory(prefix="aspen-skill-sync-") as temporary:
        package = _build(project_root, Path(temporary))
        if destination.exists():
            expected = _manifest_files(package)
            actual = set(_file_map(destination))
            stale = sorted(actual - expected - {"manifest.json"})
            print(f"Existing installation: {destination}")
            print(f"Stale files outside new manifest: {len(stale)}")
            for relative in stale:
                print(f"  STALE: {relative}")
        backup = _backup(destination, backup_root)
        if backup is not None:
            print(f"Backup: {backup}")
        installer = package.parent / "install_aspen_agent_plugin.py"
        _run([
            sys.executable, "-B", str(installer),
            "--target", str(destination), "--force",
        ], cwd=package.parent)
        _run([
            sys.executable, "-B", str(package / "verify_package.py"), str(destination),
        ], cwd=package)
        differences = compare_packages(package, destination)
        if differences:
            raise SyncError("post-sync drift check failed: " + "; ".join(differences))
    print(f"OK: synchronized and verified {destination}")
    return 0


def check(
    target: str | Path | None = None,
    *,
    project_root: str | Path = PROJECT_ROOT,
    allow_custom: bool = False,
) -> int:
    destination = default_target() if target is None else Path(target)
    destination = validate_target_path(destination, project_root, allow_custom=allow_custom)
    with tempfile.TemporaryDirectory(prefix="aspen-skill-check-") as temporary:
        package = _build(project_root, Path(temporary))
        differences = compare_packages(package, destination)
    if differences:
        print(f"DRIFT: {destination}")
        for difference in differences:
            print(f"  {difference}")
        return 1
    print(f"OK: no drift in {destination}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("sync", "check"):
        command = commands.add_parser(name)
        command.add_argument("--target", type=Path)
        command.add_argument("--allow-custom-target", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "sync":
            return sync(args.target, allow_custom=args.allow_custom_target)
        return check(args.target, allow_custom=args.allow_custom_target)
    except (OSError, ValueError, SyncError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
