"""Aspen Plus COM automation bridge with supervised formal CLI runs."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from workspace_contract import WorkspaceContractError, require_inside  # noqa: E402

from aspen_connection import (  # noqa: E402
    DEFAULT_TIMEOUT,
    AspenConnectionError,
    aspen_install_dirs,
    aspen_pid_snapshot,
    close_owned_app,
    dispatch_document,
    iter_element_names,
    next_incomplete,
    open_case,
    quit_app,
    record_new_aspen_pids,
    reinitialize as _reinitialize_app,
    run_sync,
    supervise_worker,
)


class NodeNotFoundError(RuntimeError):
    """Actionable error for a missing Aspen tree node."""

    def __init__(self, path: str, operation: str, case: str | None, workspace: str | None):
        self.path = path
        self.operation = operation
        self.case = str(Path(case).resolve()) if case else None
        self.workspace = str(Path(workspace).resolve()) if workspace else None
        super().__init__(
            f"Aspen node not found (operation={operation}): {path} "
            f"(case={self.case}, workspace={self.workspace})"
        )


def _ensure_finite(value: Any, label: str = "value") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} must be finite, got {value}")
    if isinstance(value, str) and value.strip().casefold() in {
        "nan", "+nan", "-nan", "inf", "+inf", "-inf",
        "infinity", "+infinity", "-infinity",
    }:
        raise ValueError(f"{label} must be finite, got {value!r}")
    if isinstance(value, (list, tuple)):
        for item in value:
            _ensure_finite(item, label)


class AspenPlus:
    """Thin wrapper around the Apwn.Document COM interface."""

    def __init__(self, app=None, *, case: str | None = None, workspace: str | None = None):
        self._owns_app = app is None
        self._baseline_pids: set[int] | None = None
        self._owned_pids: set[int] | None = None
        self._ownership_error: str | None = None
        self.last_close: dict[str, Any] | None = None
        if app is None:
            try:
                self._baseline_pids = aspen_pid_snapshot()
            except Exception as exc:
                self._ownership_error = f"baseline PID scan failed: {type(exc).__name__}: {exc}"
            app, _attempts = dispatch_document()
            if self._baseline_pids is not None:
                try:
                    self._owned_pids = aspen_pid_snapshot() - self._baseline_pids
                except Exception as exc:
                    self._ownership_error = f"owned PID scan failed: {type(exc).__name__}: {exc}"
        self.app = app
        self.case = case
        self.workspace = workspace
        self.last_run: dict[str, Any] | None = None
        self.reinitialize_method: str | None = None

    def open(self, path: str) -> "AspenPlus":
        self.case = os.path.abspath(path)
        open_case(self.app, self.case)
        return self

    def run(
        self,
        async_run: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> "AspenPlus":
        del async_run
        self.last_run = run_sync(
            self.app,
            timeout,
            stop_requested=stop_requested,
        )
        if self.last_run["status"] != "COMPLETED" or self.last_run.get("timed_out"):
            raise AspenConnectionError(
                "RUN_FAILED", f"run did not complete: {self.last_run['status']}"
            )
        uosstat = (self.last_run.get("run_status") or {}).get("uosstat")
        if uosstat not in (None, 0):
            raise AspenConnectionError("RUN_FAILED", f"UOSSTAT is nonzero: {uosstat}")
        return self

    def reinitialize(self) -> "AspenPlus":
        self.reinitialize_method = _reinitialize_app(self.app)
        return self

    def node(self, path: str):
        try:
            node = self.app.Tree.FindNode(path)
        except Exception as exc:
            raise NodeNotFoundError(path, "find", self.case, self.workspace) from exc
        if node is None:
            raise NodeNotFoundError(path, "find", self.case, self.workspace)
        return node

    def get(self, path: str):
        node = self.node(path)
        return node.Value, node.UnitString

    def set(self, path: str, value) -> "AspenPlus":
        _ensure_finite(value, f"set value at {path}")
        node = self.node(path)
        try:
            node.Value = value
            actual = node.Value
            _ensure_finite(actual, f"readback at {path}")
        except Exception as exc:
            raise NodeNotFoundError(path, "set", self.case, self.workspace) from exc
        if actual != value:
            raise RuntimeError(f"Aspen write readback mismatch at {path}: {actual!r} != {value!r}")
        return self

    def save_as(self, path: str) -> "AspenPlus":
        output = Path(path).resolve()
        if self.workspace:
            output = require_inside(Path(self.workspace), output, "save output")
        self.app.SaveAs2(str(output), True)
        return self

    def list_streams(self):
        return iter_element_names(self.node(r"\Data\Streams").Elements)

    def close(self) -> dict[str, Any] | None:
        if self.app is None:
            return self.last_close
        if self._owns_app:
            report = close_owned_app(self.app, self._owned_pids)
            if self._ownership_error:
                report["ownership_error"] = self._ownership_error
        else:
            method = quit_app(self.app)
            report = {
                "status": "CLOSE_CALLED" if method else "CLOSE_FAILED",
                "verified": False,
                "close_method": method,
                "detail": "injected app is not owned by this wrapper",
            }
        self.last_close = report
        self.app = None
        return report


def run_case_via_formal_cli(
    workspace: str | Path,
    source_case: str | Path,
    *,
    allow_run: bool,
    acceptance: str = "strict-zero",
    reconcile: bool = False,
    timeout: float = 180,
    targets: Any = None,
    hard_timeout: float | None = None,
    stop_grace: float = 0.5,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Use the formal runner's independent worker, not a new COM session in this process."""
    if allow_run is not True:
        raise PermissionError("allow_run=True is required before Aspen execution")
    if not isinstance(reconcile, bool):
        raise ValueError("reconcile must be boolean")

    import contextlib
    import io
    from run_case_and_verify import main as formal_main, new_run_id

    workspace = Path(workspace).resolve()
    source_case = Path(source_case).resolve()
    run_id = run_id or new_run_id()
    argv = [
        "--workspace", str(workspace),
        "--case", str(source_case),
        "--allow-run",
        "--acceptance", acceptance,
        "--timeout", str(timeout),
        "--stop-grace", str(stop_grace),
        "--run-id", run_id,
    ]
    if reconcile:
        argv.append("--reconcile")
    if hard_timeout is not None:
        argv.extend(["--hard-timeout", str(hard_timeout)])

    stdout = io.StringIO()
    stderr = io.StringIO()
    with tempfile.TemporaryDirectory(prefix=".formal-run-", dir=workspace) as temp:
        if targets is not None:
            targets_path = Path(temp) / "targets.json"
            targets_path.write_text(
                json.dumps(targets, ensure_ascii=False, allow_nan=False),
                encoding="utf-8",
            )
            argv.extend(["--targets", str(targets_path)])
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            returncode = formal_main(argv)

    stdout_text = stdout.getvalue()
    stderr_text = stderr.getvalue()
    try:
        summary = json.loads(stdout_text) if stdout_text.strip() else None
    except json.JSONDecodeError:
        summary = None
    if not isinstance(summary, dict):
        summary = {
            "status": "NOT_DELIVERABLE",
            "run_id": run_id,
            "source_case": str(source_case),
            "workspace": str(workspace),
            "delivery_complete": False,
            "targets": [],
            "readback": {"quantitative": False, "values": {}},
            "cold_reopen": {
                "status": "NOT_RUN",
                "comparison": {"status": "NOT_RUN", "mismatches": []},
            },
            "diagnostics": [
                f"formal runner did not return a JSON summary (exit code {returncode})"
            ],
        }
        if stdout_text:
            summary["worker_stdout"] = stdout_text
    summary["formal_cli_returncode"] = int(returncode)
    supervision = summary.get("supervision")
    if not stderr_text and isinstance(supervision, dict):
        stderr_text = str(supervision.get("stderr") or "")
    if stderr_text:
        sys.stderr.write(stderr_text)
    worker_returncode = (
        supervision.get("returncode")
        if isinstance(supervision, dict)
        else returncode
    )
    if worker_returncode is None:
        worker_returncode = returncode
    summary["worker_returncode"] = worker_returncode
    summary["worker_stderr"] = stderr_text
    if returncode != 0 and summary.get("status") in {"PASS", "BUILT"}:
        summary["status"] = "NOT_DELIVERABLE"
        summary["delivery_complete"] = False
        summary["delivery_verified"] = False
        diagnostics = summary.setdefault("diagnostics", [])
        diagnostics.append(f"worker exited {returncode} despite a success summary")
    return summary


def _coerce(value: str):
    try:
        return int(value)
    except ValueError:
        pass
    try:
        converted = float(value)
    except ValueError:
        return value
    if not math.isfinite(converted):
        raise ValueError(f"value must be finite: {value!r}")
    return converted


def _demo(output: str | Path | None = None):
    candidates = (Path(root) / "GUI/Examples/Midstream/sour.apwz" for root in aspen_install_dirs())
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        raise FileNotFoundError("Aspen example GUI/Examples/Midstream/sour.apwz was not found")
    with tempfile.TemporaryDirectory(prefix="aspen-demo-") as work:
        case = shutil.copy2(source, Path(work) / source.name)
        aspen = AspenPlus(case=case)
        try:
            aspen.open(case)
            print("Opened:", case)

            def report(label):
                print(f"\n{label}")
                for path in (
                    r"\Data\Streams\FEED\Input\TEMP\MIXED",
                    r"\Data\Streams\FEED\Input\PRES\MIXED",
                    r"\Data\Streams\BOT1\Output\RES_TEMP",
                    r"\Data\Streams\BOT2\Output\RES_TEMP",
                ):
                    value, unit = aspen.get(path)
                    print(f"  {path} = {value!r} [{unit}]")

            report("BEFORE")
            aspen.set(r"\Data\Streams\FEED\Input\TEMP\MIXED", 50.0)
            print("\nSet FEED Input TEMP -> 50 C")
            aspen.run()
            print("Run2 OK")
            report("AFTER")

            if output is None:
                output_root = Path(tempfile.mkdtemp(prefix="aspen-demo-output-"))
                out = output_root / "aspen_demo_result.apwz"
            else:
                out = Path(output).expanduser().resolve()
                out.parent.mkdir(parents=True, exist_ok=True)
            aspen.save_as(out)
            print("\nSaved:", out)
        finally:
            close_report = aspen.close()
            if not close_report or not close_report.get("verified"):
                print(
                    f"WARNING: Aspen close was not confirmed: {close_report}",
                    file=sys.stderr,
                )
        if not close_report or not close_report.get("verified"):
            raise AspenConnectionError(
                "CLOSE_FAILED",
                f"demo output saved but Aspen close was not confirmed: {close_report}",
            )


def _stop_request_check(evidence_dir: Path, run_id: str) -> Callable[[], bool]:
    def requested() -> bool:
        try:
            payload = json.loads(
                (evidence_dir / "stop-request.json").read_text(encoding="utf-8")
            )
            return payload.get("run_id") == run_id
        except Exception:
            return False

    return requested


def _run_bridge_worker(args: argparse.Namespace) -> int:
    evidence_dir = Path(args.evidence_dir).resolve() if args.evidence_dir else None
    before = aspen_pid_snapshot() if args.worker and evidence_dir else None
    aspen = None
    try:
        if before is not None:
            try:
                aspen = AspenPlus(case=args.open, workspace=args.workspace)
            finally:
                record_new_aspen_pids(
                    evidence_dir / "owned-pids.json", args.run_id, before
                )
        else:
            aspen = AspenPlus(case=args.open, workspace=args.workspace)
        aspen.open(args.open)
        print("Opened:", args.open)
        if args.streams:
            print("\nStreams:", ", ".join(aspen.list_streams()))
        for item in args.set or []:
            path, separator, value = item.rpartition("=")
            if not separator or not path:
                raise ValueError(f"--set expects PATH=VALUE, got: {item}")
            coerced = _coerce(value)
            aspen.set(path, coerced)
            print(f"Set {path} = {coerced}")
        if args.run:
            aspen.reinitialize()
            if aspen.reinitialize_method is None:
                raise AspenConnectionError("RUN_FAILED", "Reinitialize/Reinit is unavailable")
            stop_requested = None
            if before is not None and evidence_dir is not None:
                stop_requested = _stop_request_check(evidence_dir, args.run_id)
            aspen.run(timeout=args.timeout, stop_requested=stop_requested)
            incomplete = next_incomplete(aspen.app)
            if incomplete != 0:
                raise AspenConnectionError(
                    "RUN_FAILED", f"NextIncomplete is not proven zero: {incomplete}"
                )
            uosstat = (aspen.last_run.get("run_status") or {}).get("uosstat")
            if uosstat != 0:
                raise AspenConnectionError("RUN_FAILED", f"UOSSTAT is not proven zero: {uosstat}")
            print("Run2 OK")
        for path in args.get or []:
            value, unit = aspen.get(path)
            _ensure_finite(value, f"result at {path}")
            print(f"{path} = {value!r} [{unit}]")
        if args.save:
            aspen.save_as(args.save)
            print("Saved:", os.path.abspath(args.save))
        return 0
    except Exception as exc:
        print(f"Bridge failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if aspen is not None:
            aspen.close()


def _write_supervision(evidence_dir: Path, run_id: str, payload: dict[str, Any]) -> None:
    if not evidence_dir.is_dir():
        return
    record = dict(payload)
    record.setdefault("run_id", run_id)
    (evidence_dir / "supervision.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _supervise_bridge_with_evidence(
    args: argparse.Namespace,
    evidence_dir: Path,
    run_id: str,
) -> int:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--open", str(Path(args.open).resolve()),
        "--run",
        "--timeout", str(args.timeout),
        "--worker",
        "--run-id", run_id,
        "--evidence-dir", str(evidence_dir),
    ]
    if args.workspace:
        command.extend(["--workspace", str(Path(args.workspace).resolve())])
    if args.streams:
        command.append("--streams")
    for group, flag in ((args.set, "--set"), (args.get, "--get")):
        if group:
            command.append(flag)
            command.extend(group)
    if args.save:
        command.extend(["--save", str(Path(args.save).resolve())])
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
    _write_supervision(evidence_dir, run_id, supervision)
    if supervision["status"] == "TIMEOUT":
        print("Bridge failed: TIMEOUT", file=sys.stderr)
        print(json.dumps(supervision, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 1
    sys.stdout.write(supervision["stdout"])
    sys.stderr.write(supervision["stderr"])
    returncode = supervision["returncode"]
    return int(returncode) if returncode is not None else 1


def _supervise_bridge(args: argparse.Namespace) -> int:
    run_id = args.run_id or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        print(f"Bridge failed: invalid run-id: {run_id!r}", file=sys.stderr)
        return 2
    if args.workspace:
        workspace = Path(args.workspace).resolve()
        evidence_dir = require_inside(
            workspace, workspace / "evidence" / f"run-{run_id}", "bridge evidence"
        )
        return _supervise_bridge_with_evidence(args, evidence_dir, run_id)
    with tempfile.TemporaryDirectory(prefix="aspen-bridge-") as temp:
        evidence_dir = Path(temp) / f"run-{run_id}"
        return _supervise_bridge_with_evidence(args, evidence_dir, run_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--open", metavar="PATH", help="case file (.bkp/.apwz)")
    parser.add_argument("--run", action="store_true", help="run the simulation")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--hard-timeout", type=float)
    parser.add_argument("--stop-grace", type=float, default=0.5)
    parser.add_argument("--run-id")
    parser.add_argument("--get", nargs="+", metavar="PATH", help="variable paths to read")
    parser.add_argument("--set", nargs="+", metavar="PATH=VALUE", help="variable paths to write")
    parser.add_argument("--save", metavar="PATH", help="save result copy")
    parser.add_argument("--workspace", metavar="PATH", help="task workspace for all outputs")
    parser.add_argument("--streams", action="store_true", help="list stream names")
    parser.add_argument("--demo", action="store_true", help="run built-in demo")
    parser.add_argument("--demo-output", type=Path, help="explicit output APWZ for --demo")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--evidence-dir", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.demo:
        _demo(args.demo_output)
        return 0
    if not args.open:
        parser.error("--open PATH is required (or use --demo)")
    if args.save and not args.workspace:
        parser.error("--workspace is required when --save is used")
    if args.workspace:
        workspace = Path(args.workspace).resolve()
        if not workspace.is_dir():
            parser.error(f"workspace does not exist: {workspace}")
        args.workspace = str(workspace)
    if args.run and not args.worker:
        return _supervise_bridge(args)
    return _run_bridge_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
