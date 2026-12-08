"""Bounded transactional self-healing for supervised Aspen Plus runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Callable, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from error_taxonomy import compute_residual_score, diagnose_failure  # noqa: E402
from repair_planner import assert_patch_integrity, plan_repairs  # noqa: E402

_ARCHIVE_SUFFIXES = frozenset({".bkp", ".apw", ".apwz"})
_CASE_SUFFIXES = frozenset({".inp", ".bkp", ".apw", ".apwz"})


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_ledger(root: Path, ledger: dict[str, Any]) -> None:
    _atomic_write(root / "heal_ledger.json", json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n")
    lines = ["# Self-heal audit ledger", "", f"- Outcome: `{ledger['heal_outcome']}`",
             f"- Status: `{ledger['status']}`", f"- Attempts used: {ledger['attempts_used']}",
             f"- Source SHA-256 before: `{ledger['source_sha256_before']}`",
             f"- Source SHA-256 after: `{ledger['source_sha256_after']}`", "", "## Events", ""]
    for event in ledger["events"]:
        lines.append(f"- Attempt {event['attempt']}: `{event['decision']}`; residual={event['residual_score']:.12g}; {event.get('detail', '')}")
    _atomic_write(root / "heal_ledger.md", "\n".join(lines) + "\n")


def _pass(summary: Mapping[str, Any]) -> bool:
    return summary.get("status") == "PASS" and summary.get("delivery_complete") is True


def _assert_bkp_isolation(case_store: Path) -> None:
    forbidden = [path for path in case_store.rglob("*") if path.is_file() and path.suffix.lower() in {".inp", ".his", ".rep"}]
    if forbidden:
        raise RuntimeError(f"REPO002 isolation violation in case_store: {forbidden}")


def _diagnose(summary: Mapping[str, Any]) -> dict[str, Any]:
    from run_evidence import decode_history

    def evidence_text(artifact_key: str, fallback_name: str) -> str | None:
        artifacts = summary.get("artifacts")
        record = artifacts.get(artifact_key) if isinstance(artifacts, Mapping) else None
        candidate = Path(str(record.get("path", ""))) if isinstance(record, Mapping) else None
        if candidate is None or not candidate.is_file():
            evidence_dir = summary.get("evidence_dir")
            candidate = Path(str(evidence_dir)) / fallback_name if evidence_dir else None
        if candidate is None or not candidate.is_file():
            return None
        try:
            return decode_history(candidate.read_bytes())[0]
        except OSError:
            return None

    return diagnose_failure(
        run_summary=summary,
        history_text=evidence_text("history", "latest_run.his"),
        report_text=evidence_text("report", "run.rep"),
    )


def _run_runner(runner: Callable[..., dict[str, Any]], workspace: Path, case: Path, *,
                allow_run: bool, acceptance: str, reconcile: bool, timeout: float, targets: Any) -> dict[str, Any]:
    return runner(workspace, case, allow_run=allow_run, acceptance=acceptance,
                  reconcile=reconcile, timeout=timeout, targets=targets)


def _copy_verified(checkpoint: Path, active: Path, expected_sha256: str) -> None:
    if _sha256(checkpoint) != expected_sha256:
        raise RuntimeError("transaction checkpoint SHA-256 mismatch; refusing rollback")
    shutil.copy2(checkpoint, active)
    if _sha256(active) != expected_sha256:
        raise RuntimeError("rollback restored active case SHA-256 mismatch")


def _deliverable_source(summary: Mapping[str, Any], active: Path) -> Path:
    artifacts = summary.get("artifacts")
    if isinstance(artifacts, Mapping):
        result = artifacts.get("result_case")
        if isinstance(result, Mapping):
            candidate = Path(str(result.get("path", "")))
            if result.get("complete") is True and candidate.is_file():
                return candidate
    return active


def run_with_self_heal(
    workspace: str | Path, case_path: str | Path, *, allow_run: bool = False,
    max_attempts: int = 3, acceptance: str = "strict-zero", reconcile: bool = False,
    timeout: float = 180, targets: Any = None, spec: Mapping[str, Any] | None = None,
    conn: Any = None, runner: Callable[..., dict[str, Any]] | None = None,
    patch_applier: Callable[..., dict[str, Any]] | None = None,
    snapshot_reader: Callable[[Any, Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run a baseline and at most three checkpointed repair transactions."""
    if allow_run is not True:
        raise PermissionError("allow_run=True is required before Aspen execution")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 3:
        raise ValueError("max_attempts must be an integer from 1 to 3")
    if acceptance not in {"strict-zero", "documented-transient"}:
        raise ValueError("acceptance must be strict-zero or documented-transient")
    workspace = Path(workspace).resolve()
    source = Path(case_path).resolve()
    if not workspace.is_dir():
        raise FileNotFoundError(f"workspace does not exist: {workspace}")
    if not source.is_file():
        raise FileNotFoundError(f"source case does not exist: {source}")
    if source.suffix.lower() not in _CASE_SUFFIXES:
        raise ValueError(f"unsupported source case suffix: {source.suffix}")
    root = workspace / "self_heal"
    root.mkdir(parents=True, exist_ok=True)
    archive_store = root / "case_store"
    work_store = root / "work"
    archive_store.mkdir(exist_ok=True)
    work_store.mkdir(exist_ok=True)
    active_store = archive_store if source.suffix.lower() in _ARCHIVE_SUFFIXES else work_store
    active = active_store / f"active_case{source.suffix.lower()}"
    shutil.copy2(source, active)
    source_before = _sha256(source)
    active_before = _sha256(active)
    if source_before != active_before:
        raise RuntimeError("active case copy does not match source SHA-256")
    runner = runner or _default_runner
    patch_applier = patch_applier or _default_patch_applier
    attempted: set[str] = set()
    ledger: dict[str, Any] = {
        "source_case": str(source), "workspace": str(workspace), "acceptance": acceptance,
        "max_attempts": max_attempts, "source_sha256_before": source_before,
        "source_sha256_after": None, "active_case": str(active), "attempts_used": 0,
        "heal_outcome": "NOT_DELIVERABLE", "status": "NOT_DELIVERABLE", "events": [],
    }
    current_reconcile = reconcile
    best_reconcile = reconcile
    current_best: dict[str, Any] | None = None
    current_diagnosis: dict[str, Any] | None = None
    try:
        _assert_bkp_isolation(archive_store)
        baseline = _run_runner(runner, root / "runs" / "attempt_0", active,
                               allow_run=True, acceptance=acceptance, reconcile=current_reconcile,
                               timeout=timeout, targets=targets)
        (root / "runs" / "attempt_0").mkdir(parents=True, exist_ok=True)
        _assert_bkp_isolation(archive_store)
        if not isinstance(baseline, Mapping):
            raise RuntimeError("runner returned a non-object summary")
        current_best = dict(baseline)
        current_diagnosis = _diagnose(current_best)
        ledger["events"].append({"attempt": 0, "decision": "BASELINE_PASS" if _pass(current_best) else "BASELINE_FAILED",
                                 "residual_score": current_diagnosis["residual_score"],
                                 "diagnosis": current_diagnosis, "run_summary": current_best})
        if _pass(current_best):
            result = {"status": "PASS", "delivery_complete": True, "heal_outcome": "NO_HEAL_NEEDED",
                      "attempts_used": 0, "run_summary": current_best, "diagnosis": current_diagnosis}
            ledger.update({"status": "PASS", "heal_outcome": "NO_HEAL_NEEDED"})
            return result
        for attempt in range(1, max_attempts + 1):
            ledger["attempts_used"] = attempt
            loaded_snapshot = snapshot_reader(conn, active) if snapshot_reader else None
            effective_snapshot = {"reconcile": current_reconcile, **(loaded_snapshot or {})}
            plan = plan_repairs(current_diagnosis, case_snapshot=effective_snapshot, spec=spec, attempted_keys=attempted)
            if not plan.get("healable"):
                outcome = "EXHAUSTED" if plan.get("stop_reason") == "NO_NEW_STRATEGY" else "STOPPED_NON_HEALABLE"
                ledger.update({"status": "NOT_DELIVERABLE", "heal_outcome": outcome})
                ledger["events"].append({"attempt": attempt, "decision": outcome, "residual_score": current_diagnosis["residual_score"], "plan": plan})
                return {"status": current_best.get("status", "NOT_DELIVERABLE"), "delivery_complete": False,
                        "heal_outcome": outcome, "attempts_used": attempt - 1, "run_summary": current_best,
                        "diagnosis": current_diagnosis, "repair_plan": plan}
            checkpoint_active = active
            checkpoint = active_store / f"attempt_{attempt}_checkpoint{active.suffix.lower()}"
            shutil.copy2(active, checkpoint)
            checkpoint_sha = _sha256(checkpoint)
            candidate_active = active
            event: dict[str, Any] = {"attempt": attempt, "checkpoint": str(checkpoint),
                                     "checkpoint_sha256": checkpoint_sha, "plan": plan}
            ledger["events"].append(event)
            try:
                if plan["action_kind"] == "ENABLE_RECONCILE":
                    current_reconcile = True
                    patch_result = {"status": "BUILT", "work_copy": str(active)}
                else:
                    assert_patch_integrity(plan["patch"], original_acceptance=acceptance)
                    patch_result = patch_applier(conn, active, plan["patch"], root / "patches" / f"attempt_{attempt}")
                work_copy = Path(str(patch_result["work_copy"])).resolve()
                if not work_copy.is_file():
                    raise RuntimeError("patch applier did not return an existing work_copy")
                work_suffix = work_copy.suffix.lower()
                if work_suffix not in _CASE_SUFFIXES:
                    raise RuntimeError(f"patch applier returned unsupported case suffix: {work_suffix}")
                candidate_active = active_store / f"active_case{work_suffix}"
                if work_copy.resolve() != candidate_active.resolve():
                    shutil.copy2(work_copy, candidate_active)
                active = candidate_active
                ledger["active_case"] = str(active)
                if _sha256(source) != source_before:
                    raise RuntimeError("source case SHA-256 changed during self-healing")
                _assert_bkp_isolation(archive_store)
                candidate = _run_runner(runner, root / "runs" / f"attempt_{attempt}", active,
                                        allow_run=True, acceptance=acceptance, reconcile=current_reconcile,
                                        timeout=timeout, targets=targets)
                _assert_bkp_isolation(archive_store)
                if not isinstance(candidate, Mapping):
                    raise RuntimeError("runner returned a non-object summary")
                candidate = dict(candidate)
            except Exception as exc:
                candidate = {"status": "NOT_DELIVERABLE", "delivery_complete": False,
                             "severe_errors": 1, "errors": 1, "diagnostics": [str(exc)],
                             "history": {"last_iteration_err_tol": 1e100}}
                patch_result = {"status": "FAILED", "error": str(exc)}
            candidate_diagnosis = _diagnose(candidate)
            new_residual = candidate_diagnosis["residual_score"]
            event.update({"patch_result": patch_result, "run_summary": candidate, "diagnosis": candidate_diagnosis,
                          "residual_score": new_residual})
            attempted.add(str(plan["strategy_key"]))
            if _pass(candidate):
                deliverable = _deliverable_source(candidate, active)
                suffix = ".apwz" if deliverable.suffix.lower() != active.suffix.lower() else deliverable.suffix.lower()
                destination = root / f"healed_deliverable{suffix}"
                shutil.copy2(deliverable, destination)
                event["decision"] = "ACCEPTED_PASS"
                event["deliverable"] = str(destination)
                ledger.update({"status": "PASS", "heal_outcome": "HEALED"})
                return {"status": "PASS", "delivery_complete": True, "heal_outcome": "HEALED",
                        "attempts_used": attempt, "run_summary": candidate, "diagnosis": candidate_diagnosis,
                        "deliverable": str(destination), "deliverable_path": str(destination),
                        "heal_ledger": str(root / "heal_ledger.json")}
            if new_residual >= current_diagnosis["residual_score"]:
                _copy_verified(checkpoint, checkpoint_active, checkpoint_sha)
                if active != checkpoint_active and active.exists():
                    active.unlink()
                active = checkpoint_active
                current_reconcile = best_reconcile
                ledger["active_case"] = str(active)
                event["decision"] = "ROLLED_BACK"
                event["active_sha256_after"] = _sha256(active)
                continue
            shutil.copy2(active, active_store / f"attempt_{attempt}_improved{active.suffix.lower()}")
            current_best, current_diagnosis = candidate, candidate_diagnosis
            best_reconcile = current_reconcile
            event["decision"] = "KEPT_IMPROVED"
        ledger.update({"status": "NOT_DELIVERABLE", "heal_outcome": "EXHAUSTED"})
        return {"status": current_best.get("status", "NOT_DELIVERABLE"), "delivery_complete": False,
                "heal_outcome": "EXHAUSTED", "attempts_used": max_attempts,
                "run_summary": current_best, "diagnosis": current_diagnosis,
                "heal_ledger": str(root / "heal_ledger.json")}
    finally:
        _assert_bkp_isolation(archive_store)
        source_after = _sha256(source)
        ledger["source_sha256_after"] = source_after
        ledger["source_hash_unchanged"] = source_after == source_before
        if source_after != source_before:
            ledger.update({"status": "NOT_DELIVERABLE", "heal_outcome": "SOURCE_INTEGRITY_FAILURE"})
        _write_ledger(root, ledger)
        if source_after != source_before:
            raise RuntimeError("source case SHA-256 changed; self-healing refused delivery")


def _default_runner(*args, **kwargs):
    from run_case_and_verify import run_case
    return run_case(*args, **kwargs)


def _default_patch_applier(conn, case_path, patch, workspace):
    from flowsheet_patch import apply_patch
    if conn is not None:
        return apply_patch(conn, case_path, patch, workspace)
    from aspen_connection import AspenConnection
    with AspenConnection() as owned_conn:
        return apply_patch(owned_conn, case_path, patch, workspace)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--case", required=True, type=Path)
    parser.add_argument("--allow-run", action="store_true")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--acceptance", choices=("strict-zero", "documented-transient"), default="strict-zero")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--targets", type=Path, help="JSON target declarations")
    parser.add_argument("--spec", type=Path, help="JSON process specification")
    args = parser.parse_args(argv)
    try:
        targets = json.loads(args.targets.read_text(encoding="utf-8")) if args.targets else None
        spec = json.loads(args.spec.read_text(encoding="utf-8")) if args.spec else None
        result = run_with_self_heal(args.workspace, args.case, allow_run=args.allow_run,
                                    max_attempts=args.max_attempts, acceptance=args.acceptance,
                                    reconcile=args.reconcile, timeout=args.timeout, targets=targets, spec=spec)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("status") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
