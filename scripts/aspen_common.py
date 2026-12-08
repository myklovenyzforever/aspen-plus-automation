from __future__ import annotations

import csv
import logging
import os
import platform
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Iterable, Iterator


# The canonical COM behaviors live in the aspen-plus-automation skill; this
# legacy library delegates to them so old entry points stop diverging.
_CANONICAL_SCRIPTS = Path(__file__).resolve().parent / "aspen-plus-automation" / "scripts"
if os.fspath(_CANONICAL_SCRIPTS) not in sys.path:
    sys.path.insert(0, os.fspath(_CANONICAL_SCRIPTS))

from aspen_connection import (  # noqa: E402
    aspen_pid_snapshot as _canonical_aspen_pid_snapshot,
    close_owned_app as _canonical_close_owned_app,
    dispatch_document as _canonical_dispatch_document,
    open_case as _canonical_open_case,
    quit_app as _canonical_quit_app,
    reinitialize as _canonical_reinitialize,
)


DEFAULT_PROGID = "Apwn.Document"
DEFAULT_TIMEOUT = 180


class AspenAutomationError(Exception):
    def __init__(self, category: str, message: str, original: Exception | None = None):
        super().__init__(message)
        self.category = category
        self.original = original


def parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"invalid boolean value: {value!r}")


def setup_logger(
    name: str,
    log_path: str | Path,
    console: bool = True,
    reset_handlers: bool = True,
) -> logging.Logger:
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if reset_handlers:
        logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
        logger.addHandler(console_handler)

    return logger


def log_exception(logger: logging.Logger, label: str) -> None:
    logger.error("%s traceback:\n%s", label, traceback.format_exc())


def safe_text(value: Any, max_len: int = 500) -> str:
    try:
        text = "" if value is None else str(value)
    except Exception as exc:
        text = f"<str failed: {type(exc).__name__}: {exc}>"
    text = text.replace("\r\n", "\\n").replace("\n", "\\n")
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


def resolve_existing_file(file_path: str | Path, category: str = "OPEN_FILE_FAILED") -> Path:
    path = Path(file_path).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.exists():
        raise AspenAutomationError(category, f"file does not exist: {path}")
    if not path.is_file():
        raise AspenAutomationError(category, f"path is not a file: {path}")
    return path


def import_pywin32(logger: logging.Logger | None = None) -> tuple[Any, Any]:
    try:
        import pythoncom  # type: ignore
        import win32com.client as win32  # type: ignore
    except Exception as exc:
        if logger:
            log_exception(logger, "PYWIN32_IMPORT_FAILED")
        raise AspenAutomationError(
            "PYWIN32_IMPORT_FAILED",
            "pywin32 import failed; install with: python -m pip install pywin32",
            exc,
        )
    return pythoncom, win32


def co_initialize(logger: logging.Logger | None = None) -> Any:
    pythoncom, _win32 = import_pywin32(logger)
    try:
        pythoncom.CoInitialize()
    except Exception as exc:
        if logger:
            log_exception(logger, "COM_INITIALIZE_FAILED")
        raise AspenAutomationError("COM_INITIALIZE_FAILED", "pythoncom.CoInitialize() failed", exc)
    if logger:
        logger.info("COM_INITIALIZE OK: pythoncom.CoInitialize()")
    return pythoncom


def co_uninitialize(pythoncom: Any, logger: logging.Logger | None = None) -> None:
    try:
        pythoncom.CoUninitialize()
        if logger:
            logger.info("COM_UNINITIALIZE OK: pythoncom.CoUninitialize()")
    except Exception:
        if logger:
            logger.warning("COM_UNINITIALIZE FAILED")
            log_exception(logger, "COM_UNINITIALIZE FAILED")


def log_environment(logger: logging.Logger, file_path: str | Path | None = None) -> None:
    logger.info("Python executable: %s", sys.executable)
    logger.info("Python version: %s", sys.version.replace("\n", " "))
    logger.info("Windows/platform: %s", platform.platform())
    logger.info("Working directory: %s", Path.cwd())
    if file_path:
        logger.info("Model path: %s", file_path)


def dispatch_aspen(progid: str, logger: logging.Logger) -> Any:
    logger.info("DISPATCH START: canonical dispatch_document(%r)", progid)
    try:
        app, attempts = _canonical_dispatch_document(progid)
    except Exception as exc:
        log_exception(logger, "DISPATCH_FAILED")
        raise AspenAutomationError(
            "DISPATCH_FAILED", f"dispatch_document({progid!r}) failed", exc
        )
    logger.info("DISPATCH OK after %s attempt(s): %r", attempts, app)
    return app


def open_bkp(app: Any, bkp_path: str | Path, logger: logging.Logger) -> None:
    path = resolve_existing_file(bkp_path)
    logger.info("OPEN_FILE START: canonical open_case(%r)", os.fspath(path))
    try:
        # Suffix-aware open: .bkp/.apw via InitFromArchive2 (InitFromFile2 on a
        # .bkp rewrites the file into a tiny input-summary backup); .apwz/.inp
        # via InitFromFile2, so .apwz cases no longer fail here.
        method = _canonical_open_case(app, path)
    except Exception as exc:
        log_exception(logger, "OPEN_FILE_FAILED")
        raise AspenAutomationError(
            "OPEN_FILE_FAILED", f"opening case failed: {path!s}", exc
        )
    logger.info("OPEN_FILE OK: %s -> %r", os.fspath(path), method)


def set_visible(app: Any, visible: bool, logger: logging.Logger) -> bool:
    logger.info("VISIBLE START: app.Visible = %s", visible)
    try:
        app.Visible = visible
    except Exception:
        logger.warning("DIAG_CODE: VISIBLE_FAILED")
        logger.warning("VISIBLE_FAILED: app.Visible assignment failed")
        log_exception(logger, "VISIBLE_FAILED")
        return False
    logger.info("VISIBLE OK: app.Visible = %s", visible)
    return True


def connect_aspen(
    bkp_path: str,
    visible: bool = True,
    progid: str = DEFAULT_PROGID,
    timeout: int = DEFAULT_TIMEOUT,
    logger: logging.Logger | None = None,
) -> Any:
    logger = logger or setup_logger(
        "aspen_common", Path("runs") / "aspen_common.log", console=True
    )
    del timeout  # Reserved for callers that want one connection-style signature.

    path = resolve_existing_file(bkp_path)
    logger.info("CONNECT START: progid=%s file=%s visible=%s", progid, path, visible)
    co_initialize(logger)
    app = dispatch_aspen(progid, logger)
    open_bkp(app, path, logger)
    set_visible(app, visible, logger)
    logger.info("CONNECT OK")
    return app


def connect_aspen_owned(
    bkp_path: str,
    visible: bool = True,
    progid: str = DEFAULT_PROGID,
    timeout: int = DEFAULT_TIMEOUT,
    logger: logging.Logger | None = None,
) -> tuple[Any, set[int] | None]:
    """Connect a raw app and capture only PIDs created during this connection."""
    before = _canonical_aspen_pid_snapshot()
    app = connect_aspen(
        bkp_path,
        visible=visible,
        progid=progid,
        timeout=timeout,
        logger=logger,
    )
    try:
        owned = _canonical_aspen_pid_snapshot() - before
    except Exception as exc:
        active_logger = logger or logging.getLogger("aspen_common")
        active_logger.warning(
            "OWNED_PID_CAPTURE FAILED: %s; close will remain unverified", exc
        )
        return app, None
    return app, owned


def safe_find_node(app: Any, path: str, logger: logging.Logger | None = None) -> Any | None:
    if logger:
        logger.info("TREE_FINDNODE START: %s", path)
    try:
        node = app.Tree.FindNode(path)
    except Exception as exc:
        if logger:
            log_exception(logger, f"TREE_FINDNODE_FAILED {path}")
        raise AspenAutomationError(
            "TREE_READ_FAILED", f"app.Tree.FindNode({path!r}) failed", exc
        )

    if node is None:
        if logger:
            logger.warning("TREE_FINDNODE MISSING: %s", path)
        return None
    if logger:
        logger.info("TREE_FINDNODE OK: %s", path)
    return node


def read_node_value(app: Any, path: str, logger: logging.Logger | None = None) -> Any:
    node = safe_find_node(app, path, logger)
    if node is None:
        raise AspenAutomationError("TREE_READ_FAILED", f"node not found: {path}")
    try:
        value = node.Value
    except Exception as exc:
        if logger:
            log_exception(logger, f"READ_NODE_VALUE_FAILED {path}")
        raise AspenAutomationError("TREE_READ_FAILED", f"node.Value failed: {path}", exc)
    if logger:
        logger.info("READ_NODE_VALUE OK: %s = %s", path, safe_text(value))
    return value


def write_node_value(
    app: Any, path: str, value: Any, logger: logging.Logger | None = None
) -> tuple[Any, Any]:
    node = safe_find_node(app, path, logger)
    if node is None:
        raise AspenAutomationError("TREE_READ_FAILED", f"node not found: {path}")
    try:
        old_value = node.Value
    except Exception as exc:
        if logger:
            log_exception(logger, f"WRITE_NODE_OLD_VALUE_FAILED {path}")
        raise AspenAutomationError("TREE_READ_FAILED", f"old node.Value failed: {path}", exc)

    if logger:
        logger.info("WRITE_NODE_VALUE START: %s old=%s new=%s", path, safe_text(old_value), safe_text(value))
    try:
        node.Value = value
    except Exception as exc:
        if logger:
            log_exception(logger, f"WRITE_NODE_VALUE_FAILED {path}")
        raise AspenAutomationError("TREE_READ_FAILED", f"node.Value assignment failed: {path}", exc)

    try:
        new_value = node.Value
    except Exception as exc:
        if logger:
            log_exception(logger, f"WRITE_NODE_NEW_VALUE_FAILED {path}")
        raise AspenAutomationError("TREE_READ_FAILED", f"new node.Value failed: {path}", exc)

    if logger:
        logger.info("WRITE_NODE_VALUE OK: %s old=%s new=%s", path, safe_text(old_value), safe_text(new_value))
    return old_value, new_value


def _engine_is_running(engine: Any, logger: logging.Logger) -> bool | None:
    try:
        state = engine.IsRunning
        if callable(state):
            state = state()
        return bool(state)
    except Exception:
        logger.warning("RUN_STATUS_UNKNOWN: app.Engine.IsRunning is unavailable")
        logger.info("IsRunning traceback:\n%s", traceback.format_exc())
        return None


def run_aspen(app: Any, timeout: int = DEFAULT_TIMEOUT, logger: logging.Logger | None = None) -> dict[str, Any]:
    """Run on the current COM thread; timeout polling starts only after Run2 returns."""
    logger = logger or logging.getLogger("aspen_common")
    started = time.monotonic()
    result: dict[str, Any] = {
        "status": "UNKNOWN",
        "elapsed_seconds": 0.0,
        "timed_out": False,
        "is_running_supported": True,
    }

    logger.info("RUN START: app.Engine.Run2(), timeout=%s", timeout)
    try:
        engine = app.Engine
    except Exception as exc:
        log_exception(logger, "RUN_FAILED getting app.Engine")
        raise AspenAutomationError("RUN_FAILED", "could not access app.Engine", exc)

    run2_errors: list[str] = []
    for args in ((1,), ()):
        try:
            logger.info("RUN_CALL START: app.Engine.Run2%r", args)
            engine.Run2(*args)
            result["run_call"] = f"Run2{args}"
            logger.info("RUN_CALL OK: app.Engine.Run2%r returned", args)
            break
        except Exception as exc:
            run2_errors.append(f"Run2{args}: {type(exc).__name__}: {exc}")
            logger.warning("RUN_CALL FAILED: app.Engine.Run2%r", args)
            logger.info("RUN_CALL traceback:\n%s", traceback.format_exc())
    else:
        raise AspenAutomationError(
            "RUN_FAILED",
            "app.Engine.Run2 failed for tested signatures: " + " | ".join(run2_errors),
        )

    while True:
        elapsed = time.monotonic() - started
        result["elapsed_seconds"] = round(elapsed, 3)
        running = _engine_is_running(engine, logger)

        if running is None:
            result["status"] = "RUN2_RETURNED_ISRUNNING_UNAVAILABLE"
            result["is_running_supported"] = False
            logger.warning("RUN STATUS: Run2 returned, but IsRunning could not be read")
            return result

        if not running:
            result["status"] = "COMPLETED"
            logger.info("RUN OK: completed in %.3f seconds", elapsed)
            return result

        if timeout and elapsed > timeout:
            result["status"] = "TIMEOUT"
            result["timed_out"] = True
            logger.error("RUN TIMEOUT: exceeded %s seconds", timeout)
            try:
                engine.Stop()
                logger.warning("RUN STOP: app.Engine.Stop() was called after timeout")
            except Exception:
                logger.warning("RUN STOP FAILED")
                log_exception(logger, "RUN STOP FAILED")
            return result

        try:
            import pythoncom  # type: ignore

            pythoncom.PumpWaitingMessages()
        except Exception:
            pass
        time.sleep(0.5)


def reinit_aspen(app: Any, logger: logging.Logger | None = None) -> None:
    logger = logger or logging.getLogger("aspen_common")
    logger.info("REINIT START")
    try:
        # Dual spelling: V15 "Reinit", V14 "Reinitialize".  An exception from
        # the call itself propagates as a real failure.
        method = _canonical_reinitialize(app)
    except Exception as exc:
        logger.warning("REINIT FAILED")
        log_exception(logger, "REINIT FAILED")
        raise AspenAutomationError("RUN_FAILED", "reinitialize call failed", exc)
    if method is None:
        logger.warning("REINIT FAILED")
        raise AspenAutomationError(
            "RUN_FAILED", "app exposes neither Reinitialize nor Reinit"
        )
    logger.info("REINIT OK via %s", method)


def close_aspen(
    app: Any,
    logger: logging.Logger | None = None,
    *,
    owned_pids: Iterable[int] | None = None,
    timeout: float = 5.0,
    poll_seconds: float = 0.1,
) -> dict[str, Any]:
    logger = logger or logging.getLogger("aspen_common")
    if owned_pids is not None:
        report = _canonical_close_owned_app(
            app,
            owned_pids,
            timeout=timeout,
            poll_seconds=poll_seconds,
        )
        if report["status"] == "CLOSED":
            logger.info("CLOSED: owned Aspen PID exit confirmed; pending_pids=[]")
        else:
            logger.warning(
                "CLOSE_PENDING: owned Aspen PID exit not confirmed; pending_pids=%s",
                report["pending_pids"],
            )
        return report

    logger.info("CLOSE CALL START: canonical quit cascade; PID ownership unavailable")
    method = _canonical_quit_app(app)
    report = {
        "status": "CLOSE_PENDING",
        "verified": False,
        "close_call_returned": method is not None,
        "close_method": method,
        "ownership_status": "UNKNOWN",
        "owned_pids": [],
        "pending_pids": [],
    }
    if method:
        logger.warning(
            "CLOSE_PENDING: app.%s() returned; process exit UNVERIFIED without owned PIDs",
            method,
        )
    else:
        logger.warning("CLOSE_PENDING: Close/Quit all failed; process exit UNVERIFIED")
    return report


class PopupMonitor:
    def __init__(self, logger: logging.Logger, interval: float = 2.0):
        self.logger = logger
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen: set[tuple[int, str]] = set()

    def start(self) -> "PopupMonitor":
        self.logger.warning(
            "AUTO_DISMISS START: conservative popup monitor enabled; it logs Aspen dialogs "
            "but does not press Enter or confirm important warnings."
        )
        self._thread = threading.Thread(target=self._loop, name="aspen-popup-monitor", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self.logger.info("AUTO_DISMISS STOP")

    def __enter__(self) -> "PopupMonitor":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _loop(self) -> None:
        try:
            import win32gui  # type: ignore
        except Exception:
            self.logger.warning("AUTO_DISMISS unavailable: win32gui import failed")
            return

        while not self._stop.is_set():
            try:
                self._scan_windows(win32gui)
            except Exception:
                self.logger.warning("AUTO_DISMISS scan failed")
                self.logger.info("AUTO_DISMISS traceback:\n%s", traceback.format_exc())
            self._stop.wait(self.interval)

    def _scan_windows(self, win32gui: Any) -> None:
        def callback(hwnd: int, _param: Any) -> None:
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd) or ""
            lower = title.lower()
            if "aspen" not in lower and "apwn" not in lower:
                return
            key = (hwnd, title)
            if key not in self._seen:
                self._seen.add(key)
                self.logger.warning("POPUP_OR_WINDOW_DETECTED: hwnd=%s title=%r", hwnd, title)

        win32gui.EnumWindows(callback, None)


class NullPopupMonitor:
    def __enter__(self) -> "NullPopupMonitor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def start(self) -> "NullPopupMonitor":
        return self

    def stop(self) -> None:
        return None


def optional_auto_dismiss_popups(
    enabled: bool = False, logger: logging.Logger | None = None
) -> PopupMonitor | NullPopupMonitor:
    if not enabled:
        return NullPopupMonitor()
    return PopupMonitor(logger or logging.getLogger("aspen_common"))


def get_node_name(node: Any, fallback: str = "") -> str:
    for attr in ("Name", "name"):
        try:
            value = getattr(node, attr)
            if value is not None:
                return str(value)
        except Exception:
            continue
    return fallback


def iter_node_elements(node: Any, logger: logging.Logger | None = None) -> Iterator[Any]:
    try:
        elements = node.Elements
    except Exception:
        if logger:
            logger.info("NODE_ELEMENTS unavailable for %r:\n%s", node, traceback.format_exc())
        return

    yielded: set[int] = set()
    try:
        for child in elements:
            if child is None:
                continue
            yielded.add(id(child))
            yield child
    except Exception:
        if logger:
            logger.info("NODE_ELEMENTS direct iteration failed:\n%s", traceback.format_exc())

    try:
        count = int(elements.Count)
    except Exception:
        count = -1

    if count < 0:
        return

    for start in (1, 0):
        for idx in range(start, count + start):
            try:
                child = elements.Item(idx)
            except Exception:
                continue
            if child is None or id(child) in yielded:
                continue
            yielded.add(id(child))
            yield child


def try_read_value(node: Any) -> tuple[bool, Any, str, str]:
    try:
        value = node.Value
        return True, value, type(value).__name__, ""
    except Exception as exc:
        return False, None, "", f"{type(exc).__name__}: {exc}"


def write_table_files(
    rows: list[dict[str, Any]],
    fieldnames: list[str],
    csv_path: str | Path | None = None,
    xlsx_path: str | Path | None = None,
    sheet_name: str = "Data",
    logger: logging.Logger | None = None,
) -> None:
    if csv_path:
        csv_file = Path(csv_path)
        csv_file.parent.mkdir(parents=True, exist_ok=True)
        with csv_file.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        if logger:
            logger.info("CSV_WRITE OK: %s rows=%s", csv_file, len(rows))

    if xlsx_path:
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font
        except Exception:
            if logger:
                logger.warning("XLSX_WRITE SKIPPED: openpyxl is not available")
            return

        xlsx_file = Path(xlsx_path)
        xlsx_file.parent.mkdir(parents=True, exist_ok=True)
        wb = Workbook()
        ws = wb.active
        ws.title = sheet_name[:31] or "Data"
        ws.append(fieldnames)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in rows:
            ws.append([row.get(name, "") for name in fieldnames])
        ws.freeze_panes = "A2"
        widths = {name: min(max(len(name), 12), 60) for name in fieldnames}
        for row in rows[:2000]:
            for name in fieldnames:
                widths[name] = min(max(widths[name], len(safe_text(row.get(name, ""), 120))), 60)
        for idx, name in enumerate(fieldnames, start=1):
            ws.column_dimensions[ws.cell(1, idx).column_letter].width = widths[name]
        wb.save(xlsx_file)
        if logger:
            logger.info("XLSX_WRITE OK: %s rows=%s", xlsx_file, len(rows))


def temp_search_dirs(model_path: str | Path | None = None) -> list[Path]:
    dirs: list[Path] = [Path.cwd()]
    if model_path:
        dirs.append(Path(model_path).resolve().parent)
    for env_name in ("TEMP", "TMP", "LOCALAPPDATA"):
        raw = os.environ.get(env_name)
        if raw:
            dirs.append(Path(raw))
    dirs.append(Path(tempfile.gettempdir()))

    unique: list[Path] = []
    seen: set[str] = set()
    for path in dirs:
        try:
            resolved = path.resolve()
        except Exception:
            continue
        key = os.fspath(resolved).lower()
        if resolved.exists() and key not in seen:
            unique.append(resolved)
            seen.add(key)
    return unique
