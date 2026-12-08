"""Create an isolated workspace for a new Aspen automation task."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
from pathlib import Path


_NUMBERED_DIRECTORY = re.compile(r"^(\d+)-")
_INVALID_WINDOWS_CHARACTERS = re.compile(r'[<>:"/\\|?*]')
_REQUIREMENTS_TEMPLATE = """# 任务要求

## 用户明确事实

- 待补充

## 工程假设

- 待补充

## 未知项

- 待补充

## 授权范围

- 复制案例：未授权
- 打开 Aspen：未授权
- 运行案例：未授权
- 交付结果：未授权

## 验收目标

- 待补充

## 当前阶段

CREATED
"""


def clean_task_name(name: str) -> str:
    """Return a Windows-safe task name or raise ValueError."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("task name must be a non-empty string")
    cleaned = _INVALID_WINDOWS_CHARACTERS.sub("_", name).rstrip(" .")
    if not cleaned:
        raise ValueError("task name is empty after Windows filename cleanup")
    return cleaned


def _require_directory(path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"task root does not exist: {resolved}")
    if not resolved.is_dir():
        raise NotADirectoryError(f"task root is not a directory: {resolved}")
    return resolved


def next_task_number(task_root: Path) -> int:
    """Return one greater than the largest numbered direct child directory."""
    root = _require_directory(Path(task_root))
    maximum = 0
    for child in root.iterdir():
        if not child.is_dir():
            continue
        match = _NUMBERED_DIRECTORY.match(child.name)
        if match:
            maximum = max(maximum, int(match.group(1)))
    return maximum + 1


def create_task_workspace(task_name: str, task_root: Path | None = None) -> Path:
    """Create and return a numbered task directory under the task root."""
    if task_root is not None:
        root_setting = Path(task_root)
    else:
        environment_root = os.environ.get("ASPEN_TASK_ROOT")
        root_setting = (
            Path(environment_root).expanduser()
            if environment_root and environment_root.strip()
            else Path.cwd() / "任务文件夹"
        )
    root = _require_directory(root_setting)
    cleaned_name = clean_task_name(task_name)
    number = next_task_number(root)
    target = root / f"{number:03d}-{cleaned_name}"
    target.mkdir()
    try:
        (target / "任务要求.md").write_text(_REQUIREMENTS_TEMPLATE, encoding="utf-8")
        context = {
            "task_name": cleaned_name,
            "workspace": str(target.resolve()),
            "stage": "CREATED",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "authorization": {
                "allow_copy": False,
                "allow_open": False,
                "allow_run": False,
                "allow_delivery": False,
            },
        }
        (target / "task_context.json").write_text(
            json.dumps(context, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target.resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create an Aspen automation task workspace")
    parser.add_argument("--task-name", required=True, help="Human-readable task name")
    parser.add_argument("--task-root", type=Path, help="Existing task root; overrides ASPEN_TASK_ROOT")
    args = parser.parse_args(argv)
    print(create_task_workspace(args.task_name, args.task_root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
