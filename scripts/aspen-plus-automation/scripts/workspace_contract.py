"""Path and source-copy contracts for Aspen task workspaces."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path


class WorkspaceContractError(ValueError):
    """Raised when a path would violate the workspace boundary."""


def require_inside(workspace: Path, candidate: Path, label: str) -> Path:
    """Return a resolved candidate only when it is inside the workspace."""
    resolved_workspace = Path(workspace).resolve()
    resolved_candidate = Path(candidate).resolve()
    try:
        resolved_candidate.relative_to(resolved_workspace)
    except ValueError as exc:
        raise WorkspaceContractError(
            f"{label} must be inside workspace {resolved_workspace}: {resolved_candidate}"
        ) from exc
    return resolved_candidate


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_source_to_work(source: Path, workspace: Path) -> tuple[Path, str, str]:
    """Copy an original case into ``workspace/work`` and return both hashes."""
    resolved_source = Path(source).resolve()
    if not resolved_source.is_file():
        raise FileNotFoundError(f"source file does not exist: {resolved_source}")

    resolved_workspace = Path(workspace).resolve()
    if not resolved_workspace.exists():
        raise FileNotFoundError(f"workspace does not exist: {resolved_workspace}")
    if not resolved_workspace.is_dir():
        raise NotADirectoryError(f"workspace is not a directory: {resolved_workspace}")
    work_directory = resolved_workspace / "work"
    destination = require_inside(
        resolved_workspace, work_directory / resolved_source.name, "work copy"
    )
    work_directory.mkdir(parents=True, exist_ok=True)
    shutil.copy2(resolved_source, destination)
    return destination, _sha256(resolved_source), _sha256(destination)
