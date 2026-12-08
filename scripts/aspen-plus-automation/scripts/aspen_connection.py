"""Canonical Aspen Plus COM connection layer.

Every script or agent that needs Aspen Plus COM automation must obtain its
session through this module (library import or CLI) instead of calling
``win32com.client.Dispatch("Apwn.Document")`` on its own.  The helpers here
encode every V14/V15 COM difference this project has hit, so callers stay
version-portable:

* open: ``.bkp``/``.apw`` via ``InitFromArchive2`` (``InitFromFile2`` on a
  ``.bkp`` rewrites the file into a tiny input-summary backup); ``.inp`` and
  ``.apwz`` via ``InitFromFile2``.
* reinitialize: V15 spells it ``Reinit``, V14 ``Reinitialize``.
* element enumeration: V15 collections are 0-based, V14-era wrappers 1-based.
* NextIncomplete: V15 returns a ``(path, code)`` SAFEARRAY, older wrappers an
  int; both are normalized to the integer completion code.
* headless runs: ``Visible = False`` plus ``SuppressDialogs = True`` (without
  the latter an engine error can still raise a modal dialog on V15 and block
  the calling process).
* run: synchronous ``Run2(False)`` with an ``IsRunning`` poll only after it
  returns; formal CLI runs use an independent worker for hard deadlines.

CLI subcommands (safe to run from any working directory):

  python aspen_connection.py diagnose [--json]
      Offline environment report: Python, pywin32, COM registration, Aspen
      install directories, leftover AspenPlus.exe processes.  Never starts
      Aspen.  Run this first on a new machine or session.

  python aspen_connection.py connect-check [--case PATH] [--run] [--json]
      Live end-to-end proof: dispatch, identify, open (a case or nothing),
      read the \\Data tree, optionally reinitialize + run, then quit.

  python aspen_connection.py cleanup [--json]
      Terminate leftover AspenPlus.exe processes after a crashed session.

Exit-code taxonomy:
  0 OK, 10 DISPATCH_FAILED, 20 OPEN_FILE_FAILED, 30 TREE_READ_FAILED,
  40 RUN_FAILED, 50 PYWIN32_IMPORT_FAILED, 51 COM_INITIALIZE_FAILED,
  99 UNEXPECTED_FAILURE.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import subprocess
import sys
import tempfile
import threading
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, cast

from spec_types import DiagnoseReportDict

DEFAULT_PROGID = "Apwn.Document"
DEFAULT_TIMEOUT = 180
DEFAULT_DISPATCH_RETRIES = 2
DEFAULT_DISPATCH_BACKOFF_SECONDS = 1.5

# Opening these with InitFromFile2 rewrites the file (a .bkp becomes a tiny
# input-summary backup), so archive formats must go through InitFromArchive2.
ARCHIVE_SUFFIXES = frozenset({".bkp", ".apw"})

RECONCILE_TEAR_STREAM_FLAGS = 67108864 | 4 | 64 | 32 | 1048576 | 1

_ASPEN_PROCESS_NAMES = frozenset({"aspenplus.exe"})

EXIT_CODES = {
    "OK": 0,
    "DISPATCH_FAILED": 10,
    "OPEN_FILE_FAILED": 20,
    "TREE_READ_FAILED": 30,
    "RUN_FAILED": 40,
    "PYWIN32_IMPORT_FAILED": 50,
    "COM_INITIALIZE_FAILED": 51,
    "UNEXPECTED_FAILURE": 99,
}


class AspenConnectionError(RuntimeError):
    """Connection-layer failure with a stable category for exit codes."""

    def __init__(self, category: str, message: str, original: Exception | None = None):
        super().__init__(message)
        self.category = category
        self.original = original


# ---------------------------------------------------------------------------
# Pure helpers operating on any ``app`` COM object (fake-friendly)
# ---------------------------------------------------------------------------


def open_case(app: Any, path: str | Path, *, init_visible: bool = False) -> str:
    """Open a case on ``app`` using the suffix-appropriate COM call.

    Returns the method name used.  Raises AspenConnectionError(OPEN_FILE_FAILED)
    when the file is missing or Aspen rejects it. A co-located BKP blocks INP opens.
    """
    resolved = Path(path).expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    resolved = resolved.resolve()
    if not resolved.is_file():
        raise AspenConnectionError(
            "OPEN_FILE_FAILED", f"case file does not exist: {resolved}"
        )
    suffix = resolved.suffix.lower()
    if suffix == ".inp" and any(
        sibling.suffix.lower() == ".bkp" and sibling.is_file()
        for sibling in resolved.parent.iterdir()
    ):
        raise AspenConnectionError(
            "BKP_CO_LOCATED_UNSAFE",
            f"refusing to open .inp in directory containing .bkp ({resolved.parent}); "
            "copy to an isolated work directory first",
        )
    try:
        if suffix in ARCHIVE_SUFFIXES:
            app.InitFromArchive2(str(resolved))
            return "InitFromArchive2"
        app.InitFromFile2(str(resolved), bool(init_visible))
        return "InitFromFile2"
    except Exception as exc:
        raise AspenConnectionError(
            "OPEN_FILE_FAILED", f"opening case failed: {resolved}", exc
        ) from exc


def reinitialize(app: Any) -> str | None:
    """Reinitialize the flowsheet, tolerating both V14/V15 spellings.

    Returns the method name that was called, or None when neither exists.
    An exception raised by the call itself propagates: a failing reinit is a
    real error, not a missing capability.
    """
    for name in ("Reinitialize", "Reinit"):
        try:
            func = getattr(app, name)
        except Exception:
            continue
        if callable(func):
            func()
            return name
    return None


def reconcile(
    app: Any,
    *,
    base_converged: bool,
    flags: int = RECONCILE_TEAR_STREAM_FLAGS,
) -> dict[str, Any]:
    """Copy converged tear results into inputs after an approved base run."""
    if base_converged is not True:
        raise AspenConnectionError(
            "RUN_FAILED", "a converged base run is required before Reconcile"
        )
    if isinstance(flags, bool) or not isinstance(flags, int) or flags < 0:
        raise ValueError("Reconcile flags must be a non-negative integer")
    try:
        method = getattr(app, "Reconcile", None)
    except Exception as exc:
        raise AspenConnectionError(
            "RUN_FAILED", f"Reconcile lookup failed: {exc}", exc
        ) from exc
    if not callable(method):
        raise AspenConnectionError(
            "RUN_FAILED", "app.Reconcile is unavailable; tear inputs were not updated"
        )
    try:
        method(flags)
    except Exception as exc:
        raise AspenConnectionError(
            "RUN_FAILED", f"app.Reconcile({flags}) failed: {exc}", exc
        ) from exc
    return {
        "status": "INVOKED",
        "flags": flags,
        "tear_input_initialization": True,
    }


reconcile_tear_streams = reconcile


def hide_ui(app: Any) -> list[str]:
    """Best-effort headless setup; returns the properties actually applied.

    ``SuppressDialogs`` matters on V15: without it an engine/COM exception can
    open a modal "unexpected error" dialog and block the calling process.
    """
    applied: list[str] = []
    for name, value in (("Visible", False), ("SuppressDialogs", True)):
        try:
            setattr(app, name, value)
        except Exception:
            continue
        applied.append(f"{name}={value}")
    return applied


def normalize_next_incomplete(value: Any) -> int | None:
    """Normalize a completion code; unreadable or unknown input returns None."""

    def integer_code(candidate: Any) -> int | None:
        if candidate is None or isinstance(candidate, bool):
            return None
        if isinstance(candidate, str):
            text = candidate.strip()
            if not text:
                return None
            try:
                return int(text)
            except ValueError:
                return None
        if isinstance(candidate, int):
            return candidate
        if isinstance(candidate, float):
            if math.isfinite(candidate) and candidate.is_integer():
                return int(candidate)
            return None
        return None

    if isinstance(value, (tuple, list)):
        if not value:
            return None
        for candidate in value:
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                code = integer_code(candidate)
                if code is not None:
                    return code
        return integer_code(value[0])
    return integer_code(value)


def next_incomplete(app: Any) -> int | None:
    """Read ``\\Data.NextIncomplete("")``; None means unavailable/unknown."""
    try:
        data = app.Tree.FindNode(r"\Data")
        if data is None:
            return None
        return normalize_next_incomplete(data.NextIncomplete(""))
    except Exception:
        return None


RUN_STATUS_NODE_PATH = r"\Data\Results Summary\Run-Status\Output"
# Codes read as quick in-tree run evidence.  Empirical V15 (41.0) finding,
# 2026-10-24 controlled two-case experiment (clean vs injected severe error):
# UOSSTAT discriminated the runs (0 clean / 1 with UOS errors) while the
# legacy PER_ERROR==0 recipe from older projects stayed 1 in BOTH runs and is
# not portable.  The .his scan remains the authoritative error check.
_RUN_STATUS_CODES = (
    "UOSSTAT",
    "UOSSTAT2",
    "PER_ERROR",
    "CSSTAT",
    "RSTAT",
    "SSTAT",
    "ITSTAT",
)


def run_status_codes(app: Any) -> dict[str, int | None]:
    """Read the in-tree Run-Status codes; unreadable members become None.

    Returns the raw codes as evidence, not a verdict; use ``uosstat == 0``
    as the quick clean-signal and the .his scan for the formal check.
    """
    codes: dict[str, int | None] = {}
    try:
        node = app.Tree.FindNode(RUN_STATUS_NODE_PATH)
        if node is None:
            return {name.lower(): None for name in _RUN_STATUS_CODES}
        for child in node.Elements:
            try:
                name = child.Name
            except Exception:
                continue
            if name not in _RUN_STATUS_CODES:
                continue
            try:
                value = child.Value
            except Exception:
                codes[name] = None
                continue
            codes[name] = None if value is None else int(value)
    except Exception:
        return {name.lower(): None for name in _RUN_STATUS_CODES}
    lowered = {key.lower(): value for key, value in codes.items()}
    for name in _RUN_STATUS_CODES:
        lowered.setdefault(name.lower(), None)
    return lowered


def iter_element_names(elements: Any) -> list[str]:
    """Enumerate child names of a Tree collection on any COM wrapper base.

    Tries direct iteration first (works through the enumerator), then both
    0-based (V15) and 1-based (V14) ``Item(i)`` indexing, deduplicating by
    name.  Order follows first sight; duplicates from double probing collapse.
    """
    names: list[str] = []
    seen: set[str] = set()

    def record(child: Any) -> None:
        if child is None:
            return
        name = None
        for attr in ("Name", "name"):
            try:
                name = getattr(child, attr)
            except Exception:
                continue
            if name is not None:
                break
        if not name:
            return
        text = str(name)
        if text not in seen:
            seen.add(text)
            names.append(text)

    try:
        for child in elements:
            record(child)
    except Exception:
        pass

    try:
        count = int(elements.Count)
    except Exception:
        count = -1

    if count >= 0:
        for base in (1, 0):
            for index in range(base, count + base):
                try:
                    record(elements.Item(index))
                except Exception:
                    continue
    return names


def _read_is_running(source: Any) -> bool | None:
    if source is None:
        return None
    try:
        value = getattr(source, "IsRunning")
    except Exception:
        return None
    if callable(value):
        try:
            value = value()
        except Exception:
            return None
    try:
        return bool(value)
    except Exception:
        return None


def _is_running(app: Any) -> bool | None:
    for source in (app, getattr(app, "Engine", None)):
        state = _read_is_running(source)
        if state is not None:
            return state
    return None


def _pump_com_messages() -> None:
    try:
        import pythoncom

        pythoncom.PumpWaitingMessages()
    except Exception:
        pass


class _optional_run_lock:
    """Cross-process exclusive lock around Run2 when ASPEN_RUN_LOCK=1 (opt-in, 2026-11-19).

    Several Aspen Plus V15 engines solving at the same time on one workstation crashed with RPC failures; the lock
    serialises the solves of independent worker processes while their other work (model building, PSA, I/O) overlaps.
    """

    def __enter__(self):
        self._fh = None
        if os.environ.get("ASPEN_RUN_LOCK") != "1":
            return self
        import msvcrt
        import tempfile
        self._fh = open(os.path.join(tempfile.gettempdir(), "aspen_run2.lock"), "a+b")
        while True:
            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                time.sleep(2.0)

    def __exit__(self, *exc):
        if self._fh is not None:
            import msvcrt
            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self._fh.close()
        return False


def run_sync(
    app: Any,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    poll_seconds: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run synchronously and poll only after ``Run2(False)`` returns.

    This library API cannot interrupt a blocked COM call.  Formal CLI runs use
    ``supervise_worker`` for a parent-enforced hard deadline.
    """
    started = monotonic()
    try:
        with _optional_run_lock():
            app.Run2(False)
    except Exception as exc:
        raise AspenConnectionError("RUN_FAILED", "app.Run2(False) failed", exc) from exc

    result: dict[str, Any] = {
        "status": "COMPLETED",
        "elapsed_seconds": 0.0,
        "timed_out": False,
        "is_running_supported": True,
        "run_status": None,
    }
    while True:
        elapsed = monotonic() - started
        result["elapsed_seconds"] = round(elapsed, 3)
        running = _is_running(app)
        requested = False
        if running and stop_requested is not None:
            try:
                requested = bool(stop_requested())
            except Exception as exc:
                result["stop_request_error"] = str(exc)

        if (timeout and elapsed > timeout) or requested:
            result["timed_out"] = bool(timeout and elapsed > timeout)
            result["status"] = "TIMEOUT" if result["timed_out"] else "STOPPED"
            if running:
                try:
                    app.Engine.Stop()
                    result["stopped"] = True
                except Exception:
                    result["stopped"] = False
            result["run_status"] = run_status_codes(app)
            return result
        if running is None:
            result["is_running_supported"] = False
            result["status"] = "COMPLETED"
            result["run_status"] = run_status_codes(app)
            return result
        if not running:
            result["status"] = "COMPLETED"
            result["run_status"] = run_status_codes(app)
            return result

        _pump_com_messages()
        sleep(poll_seconds)


def quit_app(app: Any) -> str | None:
    """Close the document/session with a Close -> Quit fallback cascade.

    Returns the method name that succeeded, or None when everything failed
    (caller should then consider a leftover-process cleanup).
    """
    for name, args in (("Close", (False,)), ("Close", ()), ("Quit", ())):
        try:
            func = getattr(app, name)
        except Exception:
            continue
        if callable(func):
            try:
                func(*args)
                return name
            except Exception:
                continue
    return None


def close_owned_app(
    app: Any,
    owned_pids: Iterable[int] | None,
    *,
    timeout: float = 5.0,
    poll_seconds: float = 0.1,
    snapshot: Callable[[], set[int]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Close an app and confirm only its owned PIDs exit within a bounded wait."""
    timeout = float(timeout)
    poll_seconds = float(poll_seconds)
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("close timeout must be non-negative and finite")
    if not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("close poll_seconds must be positive and finite")
    owned = None if owned_pids is None else frozenset(int(pid) for pid in owned_pids)
    report: dict[str, Any] = {
        "status": "CLOSE_PENDING",
        "verified": False,
        "close_call_returned": False,
        "close_method": None,
        "fallback_quit_called": False,
        "ownership_status": "UNKNOWN" if owned is None else ("OWNED" if owned else "NO_OWNED_PIDS"),
        "owned_pids": sorted(owned or ()),
        "pending_pids": [],
    }
    started = monotonic()
    method = quit_app(app)
    report["close_method"] = method
    report["close_call_returned"] = method is not None
    if owned is None:
        report["detail"] = "close call returned; process exit is unverified without owned PIDs"
        return report
    if not owned:
        report["detail"] = "no newly created Aspen PID was attributed; process exit is unverified"
        return report

    snapshot = snapshot or aspen_pid_snapshot

    def wait_until(deadline: float) -> list[int]:
        while True:
            try:
                pending = sorted(owned & snapshot())
            except Exception as exc:
                report["scan_error"] = f"{type(exc).__name__}: {exc}"
                return sorted(owned)
            remaining = deadline - monotonic()
            if not pending or remaining <= 0:
                return pending
            sleep(min(poll_seconds, remaining))

    deadline = started + timeout
    first_deadline = started + timeout / 2.0 if method == "Close" else deadline
    pending = wait_until(first_deadline)
    if pending and method == "Close" and monotonic() < deadline:
        try:
            app.Quit()
            report["fallback_quit_called"] = True
        except Exception as exc:
            report["fallback_error"] = f"{type(exc).__name__}: {exc}"
        pending = wait_until(deadline)
    report["pending_pids"] = pending
    if not pending and "scan_error" not in report:
        report["status"] = "CLOSED"
        report["verified"] = True
    return report


# ---------------------------------------------------------------------------
# COM plumbing: per-thread initialization and dispatch with retry
# ---------------------------------------------------------------------------

_COM_STATE = threading.local()


def ensure_com_initialized() -> Any:
    """CoInitialize the current thread once per nested ensure call."""
    try:
        import pythoncom
    except Exception as exc:
        raise AspenConnectionError(
            "PYWIN32_IMPORT_FAILED",
            "pywin32 import failed; install with: python -m pip install pywin32",
            exc,
        ) from exc
    if getattr(_COM_STATE, "init_count", 0) == 0:
        try:
            pythoncom.CoInitialize()
        except Exception as exc:
            raise AspenConnectionError(
                "COM_INITIALIZE_FAILED", "pythoncom.CoInitialize() failed", exc
            ) from exc
    _COM_STATE.init_count = getattr(_COM_STATE, "init_count", 0) + 1
    return pythoncom


def co_uninitialize_all() -> None:
    """Release every CoInitialize this thread holds through this module."""
    try:
        import pythoncom
    except Exception:
        _COM_STATE.init_count = 0
        return
    while getattr(_COM_STATE, "init_count", 0):
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass
        _COM_STATE.init_count -= 1


def dispatch_document(
    progid: str = DEFAULT_PROGID,
    *,
    retries: int = DEFAULT_DISPATCH_RETRIES,
    backoff_seconds: float = DEFAULT_DISPATCH_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Any, int]:
    """Dispatch the Aspen COM document with retry on transient failures.

    COM server start-up ("Server execution failed", license checkout races)
    is routinely transient, so retry before reporting DISPATCH_FAILED.
    Returns ``(app, attempts)``.
    """
    ensure_com_initialized()
    try:
        import win32com.client
    except Exception as exc:
        raise AspenConnectionError(
            "PYWIN32_IMPORT_FAILED",
            "pywin32 import failed; install with: python -m pip install pywin32",
            exc,
        ) from exc

    last_exc: Exception | None = None
    for attempt in range(1, retries + 2):
        try:
            return win32com.client.Dispatch(progid), attempt
        except Exception as exc:
            last_exc = exc
            if attempt <= retries:
                sleep(backoff_seconds * attempt)
    raise AspenConnectionError(
        "DISPATCH_FAILED",
        f"Dispatch({progid!r}) failed after {retries + 1} attempt(s)",
        last_exc,
    )


# ---------------------------------------------------------------------------
# Environment introspection (no Aspen process is started)
# ---------------------------------------------------------------------------


def com_registration(progid: str = DEFAULT_PROGID) -> dict[str, Any]:
    """Read the COM registration facts for ``progid`` from the registry."""
    info: dict[str, Any] = {"progid": progid, "registered": False}
    try:
        import winreg
    except ImportError:
        info["error"] = "winreg unavailable (not Windows)"
        return info

    def read(path: str) -> str | None:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path) as key:
                value, _kind = winreg.QueryValueEx(key, "")
                return str(value)
        except OSError:
            return None

    info["description"] = read(progid)
    info["curver"] = read(f"{progid}\\CurVer")
    versioned = info["curver"] or progid
    info["clsid"] = read(f"{versioned}\\CLSID")
    if info["clsid"]:
        for subkey in ("LocalServer32", "InprocServer32"):
            server = read(f"CLSID\\{info['clsid']}\\{subkey}")
            if server:
                info["server"] = {"key": subkey, "path": server}
                break
    info["registered"] = bool(info["description"] or info["curver"] or info["clsid"])
    return info


def aspen_install_dirs() -> list[str]:
    """Locate installed 'Aspen Plus V*' directories from known roots.

    Roots are the conventional Program Files locations plus the parent of
    whatever directory serves COM (LocalServer32 path), so an install on a
    non-standard drive is still found through its registration.
    """
    program_dirs = (
        os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"), "C:/Program Files",
        "C:/Program Files (x86)", "D:/Program Files",
    )
    roots = {Path(base) / "AspenTech" for base in program_dirs if base}
    server = (com_registration().get("server") or {}).get("path") or ""
    match = re.match(r'^\s*"?(.+?\.(?:exe|dll))(?:"|\s|$)', server, re.IGNORECASE)
    active = None
    if match:
        for parent in Path(match[1]).parents:
            if parent.is_absolute() and parent.name.lower().startswith("aspen plus v"):
                active = parent.resolve()
                roots.add(active.parent)
                break

    installed = {entry.resolve() for root in roots for entry in root.glob("Aspen Plus V*")
                 if entry.is_dir()}
    return [str(path) for path in sorted(installed, key=lambda path: (path != active, path))]


def _parse_tasklist_csv(text: str) -> list[dict[str, str]]:
    """Parse ``tasklist /FO CSV`` output by COLUMN POSITION, not header name.

    tasklist localizes its CSV header on non-English Windows ("映像名称"
    instead of "Image Name"), so name-based lookup silently finds nothing.
    The column ORDER is stable across locales: 0=image name, 1=PID.
    """
    reader = csv.reader(io.StringIO(text))
    rows: list[dict[str, str]] = []
    for fields in reader:
        if len(fields) >= 2:
            rows.append(
                {"image name": fields[0].strip(), "pid": fields[1].strip()}
            )
    return rows


def _decode_console_bytes(data: bytes) -> str:
    """Decode console-command output regardless of the system code page.

    Python 3.15 defaults to UTF-8 text mode, but tasklist/taskkill on a
    Chinese Windows system emit GBK; a strict decode would crash the capture
    reader thread.  ASCII fields (image names, PIDs) survive any fallback.
    """
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def leftover_aspen_processes(*, strict: bool = False) -> list[dict[str, Any]]:
    """List Aspen processes; strict ownership scans propagate scan failures."""
    try:
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV"],
            capture_output=True,
            timeout=30,
        )
    except Exception as exc:
        if strict:
            raise AspenConnectionError("UNEXPECTED_FAILURE", "tasklist scan failed", exc) from exc
        return []
    if completed.returncode != 0:
        detail = _decode_console_bytes(completed.stderr or completed.stdout or b"").strip()
        if strict:
            raise AspenConnectionError(
                "UNEXPECTED_FAILURE", f"tasklist scan failed: {detail or completed.returncode}"
            )
        return []
    processes = []
    for row in _parse_tasklist_csv(_decode_console_bytes(completed.stdout or b"")):
        name = row.get("image name", "")
        if name.lower() not in _ASPEN_PROCESS_NAMES:
            continue
        try:
            pid = int(row.get("pid", ""))
        except ValueError:
            continue
        processes.append({"pid": pid, "name": name})
    return processes


def aspen_pid_snapshot() -> set[int]:
    return {int(item["pid"]) for item in leftover_aspen_processes(strict=True)}


def record_new_aspen_pids(
    path: str | Path,
    run_id: str,
    before: set[int],
) -> list[int]:
    path = Path(path)
    owned = aspen_pid_snapshot() - set(before)
    existing: set[int] = set()
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("run_id") == run_id:
                existing = {int(pid) for pid in payload.get("owned_pids", [])}
        except Exception:
            existing = set()
    owned = sorted(existing | owned)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"run_id": run_id, "owned_pids": owned, "complete": True},
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return owned


def terminate_leftover_processes() -> dict[str, Any]:
    """Force-terminate leftover AspenPlus.exe processes; report per PID."""
    report: dict[str, Any] = {"found": [], "terminated": [], "failed": []}
    for process in leftover_aspen_processes():
        report["found"].append(process)
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(process["pid"]), "/F", "/T"],
                capture_output=True,
                timeout=30,
            )
            if completed.returncode == 0:
                report["terminated"].append(process["pid"])
            else:
                report["failed"].append(
                    {
                        "pid": process["pid"],
                        "detail": _decode_console_bytes(completed.stderr or b"").strip(),
                    }
                )
        except Exception as exc:
            report["failed"].append({"pid": process["pid"], "detail": str(exc)})
    return report


def _terminate_pid(pid: int) -> tuple[bool, str]:
    try:
        completed = subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/F"],
            capture_output=True,
            timeout=30,
        )
    except Exception as exc:
        return False, str(exc)
    if completed.returncode == 0:
        return True, ""
    detail = _decode_console_bytes(completed.stderr or completed.stdout or b"").strip()
    return False, detail or f"taskkill exited {completed.returncode}"


def _read_owned_pids(path: Path, run_id: str) -> list[int] | None:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if payload.get("run_id") != run_id or payload.get("complete") is not True:
        return None
    values = payload.get("owned_pids")
    if not isinstance(values, list):
        return None
    try:
        pids = {int(value) for value in values if not isinstance(value, bool)}
    except (TypeError, ValueError, OverflowError):
        return None
    if len(pids) != len(values) or any(pid <= 0 for pid in pids):
        return None
    return sorted(pids)


def _request_worker_stop(path: Path, run_id: str) -> dict[str, Any]:
    report: dict[str, Any] = {"path": str(path), "written": False, "error": None}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "requested_at": datetime.now().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )
        report["written"] = True
    except Exception as exc:
        report["error"] = str(exc)
    return report


def _cleanup_owned_worker(
    process: Any,
    ownership_path: Path,
    run_id: str,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "worker_pid": getattr(process, "pid", None),
        "worker_terminated": False,
        "ownership_status": "UNKNOWN",
        "owned_aspen_pids": [],
        "terminated_aspen_pids": [],
        "already_exited_aspen_pids": [],
        "failed": [],
        "pending_cleanup": True,
    }
    try:
        process.kill()
        report["worker_terminated"] = True
    except Exception as exc:
        report["failed"].append({"pid": process.pid, "detail": f"worker kill failed: {exc}"})

    owned = _read_owned_pids(ownership_path, run_id)
    if owned is None:
        report["detail"] = (
            "Aspen PID ownership is unknown or belongs to another run; "
            "no Aspen GUI process was killed"
        )
        return report
    report["ownership_status"] = "RUN_ID_MATCHED"
    report["owned_aspen_pids"] = owned
    try:
        current = aspen_pid_snapshot()
    except Exception as exc:
        report["ownership_status"] = "CURRENT_PID_SCAN_FAILED"
        report["failed"].append({"pid": None, "detail": str(exc)})
        report["pending_cleanup"] = True
        return report
    for pid in owned:
        if pid not in current:
            report["already_exited_aspen_pids"].append(pid)
            continue
        success, detail = _terminate_pid(pid)
        if success:
            report["terminated_aspen_pids"].append(pid)
        else:
            report["failed"].append({"pid": pid, "detail": detail})
    report["pending_cleanup"] = bool(
        not report["worker_terminated"] or report["failed"]
    )
    return report


def _timeout_output(exc: subprocess.TimeoutExpired) -> tuple[bytes, bytes]:
    stdout = exc.output if isinstance(exc.output, bytes) else b""
    stderr = exc.stderr if isinstance(exc.stderr, bytes) else b""
    return stdout or b"", stderr or b""


def supervise_worker(
    argv: list[str | Path],
    *,
    timeout: float,
    evidence_dir: str | Path,
    run_id: str,
    stop_grace: float = 0.5,
    popen_factory: Callable[..., Any] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run an independent Python worker with a parent-enforced hard deadline."""
    if not argv:
        raise ValueError("worker argv must not be empty")
    timeout = float(timeout)
    stop_grace = float(stop_grace)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("worker timeout must be positive and finite")
    if not math.isfinite(stop_grace) or stop_grace < 0:
        raise ValueError("stop_grace must be non-negative and finite")
    evidence_dir = Path(evidence_dir).resolve()
    ownership_path = evidence_dir / "owned-pids.json"
    stop_path = evidence_dir / "stop-request.json"
    started = monotonic()
    factory = popen_factory or subprocess.Popen
    process = factory(
        [str(item) for item in argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    result: dict[str, Any] = {
        "run_id": run_id,
        "worker_pid": getattr(process, "pid", None),
        "status": "FAILED",
        "timed_out": False,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "cleanup": None,
        "stop_request": None,
    }
    remaining = max(0.0, timeout - (monotonic() - started))
    try:
        stdout, stderr = process.communicate(timeout=remaining)
    except subprocess.TimeoutExpired as first_timeout:
        result["timed_out"] = True
        result["status"] = "TIMEOUT"
        result["stop_request"] = _request_worker_stop(stop_path, run_id)
        try:
            stdout, stderr = process.communicate(timeout=stop_grace)
            result["stop_request"]["acknowledged"] = True
            result["cleanup"] = {
                "worker_pid": getattr(process, "pid", None),
                "worker_terminated": True,
                "pending_cleanup": False,
                "terminated_aspen_pids": [],
                "detail": "worker exited after the engine-stop request",
            }
        except subprocess.TimeoutExpired:
            result["stop_request"]["acknowledged"] = False
            result["cleanup"] = _cleanup_owned_worker(process, ownership_path, run_id)
            result["cleanup"]["engine_stop_acknowledged"] = False
            try:
                stdout, stderr = process.communicate(timeout=5.0)
            except subprocess.TimeoutExpired as final_timeout:
                stdout, stderr = _timeout_output(final_timeout)
                if not stdout or not stderr:
                    first_out, first_err = _timeout_output(first_timeout)
                    stdout = stdout or first_out
                    stderr = stderr or first_err
                result["cleanup"]["pending_cleanup"] = True
                result["cleanup"]["detail"] = (
                    "worker output pipes did not close after owned-process cleanup"
                )
                for stream in (
                    getattr(process, "stdout", None),
                    getattr(process, "stderr", None),
                ):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
    else:
        result["status"] = "COMPLETED" if process.returncode == 0 else "FAILED"
    result["returncode"] = process.returncode
    result["stdout"] = _decode_console_bytes(stdout or b"")
    result["stderr"] = _decode_console_bytes(stderr or b"")
    result["elapsed_seconds"] = round(monotonic() - started, 3)
    return result


def diagnose_report() -> DiagnoseReportDict:
    """Assemble the offline connectivity report (never starts Aspen)."""
    report: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "python": {
            "executable": sys.executable,
            "version": sys.version.split()[0],
            "platform": sys.platform,
        },
        "pywin32": {"importable": False},
        "com_registration": com_registration(),
        "aspen_install_dirs": aspen_install_dirs(),
        "leftover_aspen_processes": leftover_aspen_processes(),
    }
    try:
        import pythoncom  # noqa: F401
        import win32com.client  # noqa: F401

        report["pywin32"] = {"importable": True}
    except Exception as exc:
        report["pywin32"] = {"importable": False, "detail": str(exc)}

    problems = []
    if not report["pywin32"]["importable"]:
        problems.append("PYWIN32_IMPORT_FAILED")
    if not report["com_registration"].get("registered"):
        problems.append("DISPATCH_FAILED: Apwn.Document is not registered")
    report["verdict"] = "READY" if not problems else "NOT_READY"
    report["problems"] = problems
    report["note"] = (
        "Ready means dispatch prerequisites hold. A license checkout or a live "
        "run still has to be proven with: aspen_connection.py connect-check"
    )
    return cast(DiagnoseReportDict, report)


# ---------------------------------------------------------------------------
# High-level session object
# ---------------------------------------------------------------------------


@dataclass
class ConnectionInfo:
    """Facts about one dispatch, safe to serialize as evidence."""

    progid: str
    connected_at: str
    dispatch_attempts: int = 1
    app_name: str | None = None
    app_version: str | None = None
    com_curver: str | None = None
    com_server: str | None = None
    install_dirs: list[str] = field(default_factory=list)


class AspenConnection:
    """One Aspen Plus COM session with the canonical behaviors applied.

    Use as a context manager for automatic cleanup::

        with AspenConnection() as conn:
            conn.open(case_path)
            conn.reinitialize()
            conn.run(timeout=300)

    ``app=`` injection is supported for tests; an injected app is never
    dispatched or quit by this object.
    """

    def __init__(
        self,
        *,
        progid: str = DEFAULT_PROGID,
        visible: bool = False,
        suppress_dialogs: bool = True,
        app: Any = None,
    ):
        self.progid = progid
        self.visible = visible
        self.suppress_dialogs = suppress_dialogs
        self.app = app
        self.case: Path | None = None
        self._owns_app = app is None
        self._baseline_pids: set[int] | None = None
        self._owned_pids: set[int] | None = None
        self._ownership_error: str | None = None
        self.last_close: dict[str, Any] | None = None
        self.info = ConnectionInfo(
            progid=progid, connected_at=datetime.now().isoformat(timespec="seconds")
        )

    # -- lifecycle ---------------------------------------------------------

    def connect(
        self,
        *,
        retries: int = DEFAULT_DISPATCH_RETRIES,
        backoff_seconds: float = DEFAULT_DISPATCH_BACKOFF_SECONDS,
    ) -> "AspenConnection":
        if self.app is not None:
            if not self.visible:
                hide_ui(self.app)
            return self
        self.last_close = None
        self._baseline_pids = None
        self._owned_pids = None
        self._ownership_error = None
        try:
            before = aspen_pid_snapshot()
            self._baseline_pids = before
        except Exception as exc:
            before = None
            self._ownership_error = f"baseline PID scan failed: {type(exc).__name__}: {exc}"
        app, attempts = dispatch_document(
            self.progid, retries=retries, backoff_seconds=backoff_seconds
        )
        self.app = app
        if before is not None:
            try:
                self._owned_pids = aspen_pid_snapshot() - before
            except Exception as exc:
                self._ownership_error = f"owned PID scan failed: {type(exc).__name__}: {exc}"
        self.info.dispatch_attempts = attempts
        if not self.visible:
            hide_ui(self.app)
        self._refresh_identity()
        return self

    def _refresh_identity(self) -> None:
        for attribute, target in (("Name", "app_name"), ("Version", "app_version")):
            try:
                value = getattr(self.app, attribute)
            except Exception:
                continue
            if value is not None and not callable(value):
                setattr(self.info, target, str(value))
        registration = com_registration(self.progid)
        self.info.com_curver = registration.get("curver")
        self.info.com_server = (registration.get("server") or {}).get("path")
        self.info.install_dirs = aspen_install_dirs()

    def close(
        self,
        *,
        timeout: float = 5.0,
        poll_seconds: float = 0.1,
    ) -> dict[str, Any] | None:
        if self.app is not None and self._owns_app:
            self.last_close = close_owned_app(
                self.app,
                self._owned_pids,
                timeout=timeout,
                poll_seconds=poll_seconds,
            )
            if self._ownership_error:
                self.last_close["ownership_error"] = self._ownership_error
        self.app = None
        return self.last_close

    def __enter__(self) -> "AspenConnection":
        return self.connect()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # -- session operations ------------------------------------------------

    def open(self, path: str | Path, *, init_visible: bool = False) -> "AspenConnection":
        open_case(self.app, path, init_visible=init_visible)
        self.case = Path(path).resolve()
        return self

    def reinitialize(self) -> str | None:
        return reinitialize(self.app)

    def run(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        return run_sync(self.app, timeout, stop_requested=stop_requested)

    def next_incomplete(self) -> int | None:
        return next_incomplete(self.app)

    def node(self, path: str) -> Any:
        try:
            node = self.app.Tree.FindNode(path)
        except Exception as exc:
            raise AspenConnectionError(
                "TREE_READ_FAILED", f"Tree.FindNode({path!r}) raised", exc
            ) from exc
        if node is None:
            raise AspenConnectionError(
                "TREE_READ_FAILED",
                f"Tree node not found: {path} (case={self.case})",
            )
        return node

    def get(self, path: str) -> tuple[Any, str]:
        node = self.node(path)
        return node.Value, str(getattr(node, "UnitString", "") or "")

    def set(self, path: str, value: Any) -> "AspenConnection":
        def require_finite(candidate: Any) -> None:
            if isinstance(candidate, float) and not math.isfinite(candidate):
                raise AspenConnectionError(
                    "TREE_READ_FAILED", f"non-finite value at {path}: {candidate}"
                )
            if isinstance(candidate, (list, tuple)):
                for item in candidate:
                    require_finite(item)

        require_finite(value)
        node = self.node(path)
        node.Value = value
        actual = node.Value
        require_finite(actual)
        if actual != value:
            raise AspenConnectionError(
                "TREE_READ_FAILED",
                f"write readback mismatch at {path}: {actual!r} != {value!r}",
            )
        return self

    def list_children(self, path: str) -> list[str]:
        return iter_element_names(self.node(path).Elements)

    def list_streams(self) -> list[str]:
        return self.list_children(r"\Data\Streams")

    def list_blocks(self) -> list[str]:
        return self.list_children(r"\Data\Blocks")

    def save_as(self, path: str | Path) -> "AspenConnection":
        self.app.SaveAs2(str(Path(path).resolve()), True)
        return self

    def export(self, path: str | Path, kind: int = 2) -> "AspenConnection":
        """Export a report (kind=2) / input file (4) / bkp (1) from the run."""
        self.app.Export(kind, str(Path(path).resolve()))
        return self


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_diagnose(args: argparse.Namespace) -> int:
    report = diagnose_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"verdict: {report['verdict']}")
        print(f"python: {report['python']['version']} ({sys.executable})")
        print(f"pywin32 importable: {report['pywin32']['importable']}")
        registration = report["com_registration"]
        print(f"COM {registration['progid']}: registered={registration['registered']}")
        for key in ("description", "curver", "clsid"):
            if registration.get(key):
                print(f"  {key}: {registration[key]}")
        if registration.get("server"):
            print(f"  server: {registration['server']['key']} -> {registration['server']['path']}")
        for directory in report["aspen_install_dirs"]:
            print(f"install dir: {directory}")
        leftovers = report["leftover_aspen_processes"]
        print(f"leftover AspenPlus.exe processes: {len(leftovers)}")
        for process in leftovers:
            print(f"  pid={process['pid']} name={process['name']}")
        for problem in report["problems"]:
            print(f"problem: {problem}")
    if not report["pywin32"]["importable"]:
        return EXIT_CODES["PYWIN32_IMPORT_FAILED"]
    if not report["com_registration"].get("registered"):
        return EXIT_CODES["DISPATCH_FAILED"]
    return EXIT_CODES["OK"]


def _cmd_cleanup(args: argparse.Namespace) -> int:
    report = terminate_leftover_processes()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        for process in report["found"]:
            print(f"found: pid={process['pid']} name={process['name']}")
        for pid in report["terminated"]:
            print(f"terminated: pid={pid}")
        for failure in report["failed"]:
            print(f"failed: pid={failure['pid']} detail={failure['detail']}")
        if not report["found"]:
            print("no leftover AspenPlus.exe processes found")
    return EXIT_CODES["OK"] if not report["failed"] else EXIT_CODES["UNEXPECTED_FAILURE"]


def _cmd_connect_check(args: argparse.Namespace) -> int:
    result: dict[str, Any] = {"checks": []}

    def check(name: str, status: str, detail: str = "") -> None:
        result["checks"].append({"name": name, "status": status, "detail": detail})

    evidence_dir = Path(args.evidence_dir).resolve() if args.evidence_dir else None
    before = aspen_pid_snapshot() if args.worker and evidence_dir else None
    if args.run_id:
        result["run_id"] = args.run_id
    connection = AspenConnection(visible=args.visible)
    try:
        if before is not None:
            try:
                connection.connect()
            finally:
                record_new_aspen_pids(
                    evidence_dir / "owned-pids.json", args.run_id, before
                )
        else:
            connection.connect()
        check("dispatch", "PASS", f"attempts={connection.info.dispatch_attempts}")
        for field_name in ("app_name", "app_version", "com_curver", "com_server"):
            if getattr(connection.info, field_name):
                check(f"identity.{field_name}", "PASS", getattr(connection.info, field_name))
        if args.case:
            connection.open(args.case)
            check("open_case", "PASS", str(connection.case))
        connection.node(r"\Data")
        check("tree_read", "PASS", r"\Data reachable")
        try:
            streams = connection.list_streams()
            check("enumerate_streams", "PASS", f"{len(streams)} stream(s)")
        except AspenConnectionError as exc:
            check("enumerate_streams", "SKIPPED", str(exc))
        required = {"dispatch", "tree_read"}
        if args.case:
            required.add("open_case")
        if args.run:
            required.update(
                {"reinitialize", "run", "input_completeness", "run_status_uosstat"}
            )
            method = connection.reinitialize()
            check("reinitialize", "PASS" if method else "FAIL", method or "unavailable")
            if args.worker and evidence_dir:
                def stop_requested() -> bool:
                    try:
                        payload = json.loads(
                            (evidence_dir / "stop-request.json").read_text(encoding="utf-8")
                        )
                        return payload.get("run_id") == args.run_id
                    except Exception:
                        return False

                run_result = connection.run(
                    timeout=args.timeout, stop_requested=stop_requested
                )
            else:
                run_result = connection.run(timeout=args.timeout)
            run_ok = run_result["status"] == "COMPLETED" and not run_result.get(
                "timed_out", False
            )
            check(
                "run",
                "PASS" if run_ok else "FAIL",
                json.dumps(run_result, sort_keys=True, allow_nan=False),
            )
            incomplete = connection.next_incomplete()
            check(
                "input_completeness",
                "PASS" if incomplete == 0 else "FAIL",
                f"NextIncomplete={incomplete}",
            )
            codes = run_result.get("run_status") or {}
            uosstat = codes.get("uosstat")
            check(
                "run_status_uosstat",
                "PASS" if uosstat == 0 else "FAIL",
                json.dumps(codes, sort_keys=True, allow_nan=False),
            )
        checks_ok = all(
            item["status"] == "PASS"
            for item in result["checks"]
            if item["name"] in required
        )
        result["verdict"] = "OK" if checks_ok else "RUN_FAILED"
        result["info"] = asdict(connection.info)
        return EXIT_CODES["OK"] if checks_ok else EXIT_CODES["RUN_FAILED"]
    except AspenConnectionError as exc:
        result["verdict"] = exc.category
        result["detail"] = str(exc)
        return EXIT_CODES.get(exc.category, EXIT_CODES["UNEXPECTED_FAILURE"])
    except Exception as exc:
        result["verdict"] = "UNEXPECTED_FAILURE"
        result["detail"] = f"{type(exc).__name__}: {exc}"
        return EXIT_CODES["UNEXPECTED_FAILURE"]
    finally:
        close_report = connection.close()
        if isinstance(close_report, dict):
            result["close"] = close_report
            result["closed"] = close_report.get("status") == "CLOSED"
            result["pending_pids"] = close_report.get("pending_pids", [])
        else:
            result["closed"] = True
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
        else:
            print(f"verdict: {result.get('verdict')}")
            for item in result["checks"]:
                line = f"  {item['name']}: {item['status']}"
                if item["detail"]:
                    line += f" ({item['detail']})"
                print(line)
            if result.get("detail"):
                print(f"detail: {result['detail']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Canonical Aspen Plus COM connection layer (diagnose / connect-check / cleanup)."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    diagnose = subparsers.add_parser("diagnose", help="offline environment report (never starts Aspen)")
    diagnose.add_argument("--json", action="store_true", help="print JSON instead of text")
    diagnose.set_defaults(func=_cmd_diagnose)

    cleanup = subparsers.add_parser("cleanup", help="terminate leftover AspenPlus.exe processes")
    cleanup.add_argument("--json", action="store_true", help="print JSON instead of text")
    cleanup.set_defaults(func=_cmd_cleanup)

    connect_check = subparsers.add_parser(
        "connect-check", help="live dispatch + tree read (+ optional case open and run)"
    )
    connect_check.add_argument("--case", metavar="PATH", help="case file to open (.inp/.apwz/.bkp)")
    connect_check.add_argument("--run", action="store_true", help="reinitialize and run the case once")
    connect_check.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="run timeout in seconds")
    connect_check.add_argument("--hard-timeout", type=float, help=argparse.SUPPRESS)
    connect_check.add_argument("--stop-grace", type=float, default=0.5, help=argparse.SUPPRESS)
    connect_check.add_argument("--visible", action="store_true", help="keep the Aspen UI visible")
    connect_check.add_argument("--json", action="store_true", help="print JSON instead of text")
    connect_check.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    connect_check.add_argument("--run-id", help=argparse.SUPPRESS)
    connect_check.add_argument("--evidence-dir", type=Path, help=argparse.SUPPRESS)
    connect_check.set_defaults(func=_cmd_connect_check)
    return parser


def _supervise_connect_check(args: argparse.Namespace) -> int:
    run_id = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="aspen-connect-check-") as temp:
        evidence_dir = Path(temp) / f"run-{run_id}"
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "connect-check",
            "--run",
            "--timeout", str(args.timeout),
            "--worker",
            "--run-id", run_id,
            "--evidence-dir", str(evidence_dir),
        ]
        if args.case:
            command.extend(["--case", str(Path(args.case).resolve())])
        if args.visible:
            command.append("--visible")
        if args.json:
            command.append("--json")
        hard_timeout = args.hard_timeout
        if hard_timeout is None:
            hard_timeout = max(30.0, float(args.timeout) + 30.0)
        supervision = supervise_worker(
            command,
            timeout=hard_timeout,
            stop_grace=args.stop_grace,
            evidence_dir=evidence_dir,
            run_id=run_id,
        )
        if supervision["status"] == "TIMEOUT":
            result = {
                "verdict": "TIMEOUT",
                "run_id": run_id,
                "checks": [],
                "closed": False,
                "supervision": supervision,
            }
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
            else:
                print("verdict: TIMEOUT")
                print(json.dumps(supervision, ensure_ascii=False, sort_keys=True, allow_nan=False))
            return EXIT_CODES["RUN_FAILED"]
        sys.stdout.write(supervision["stdout"])
        sys.stderr.write(supervision["stderr"])
        returncode = supervision["returncode"]
        return int(returncode) if returncode is not None else EXIT_CODES["UNEXPECTED_FAILURE"]


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "connect-check" and args.run and not args.worker:
        return _supervise_connect_check(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
