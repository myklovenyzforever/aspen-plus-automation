"""Plan bounded, integrity-checked repairs using deterministic ChemKB rules."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Collection, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


class RepairIntegrityError(ValueError):
    """A proposed repair violates the strict-zero anti-cheating contract."""


def _path_key(value: str) -> str:
    normalized = str(value).strip().replace("/", "\\")
    return re.sub(r"\\+", lambda _: "\\", normalized).casefold()


def assert_patch_integrity(patch: Mapping[str, Any], *, original_acceptance: str = "strict-zero") -> None:
    """Reject acceptance, target, tolerance, feed, and business-target tampering."""
    if original_acceptance != "strict-zero" or patch.get("acceptance", "strict-zero") != "strict-zero":
        raise RepairIntegrityError("self-healing must never downgrade strict-zero acceptance")
    if "targets" in patch:
        raise RepairIntegrityError("self-healing patches must not add or alter business targets")
    operations = patch.get("operations")
    if not isinstance(operations, list):
        raise RepairIntegrityError("repair operations must be a list")
    for operation in operations:
        if not isinstance(operation, Mapping):
            raise RepairIntegrityError("repair operation must be an object")
        op = str(operation.get("op", "")).casefold()
        if op == "upsert_design_spec":
            forbidden = {"target", "tolerance"}.intersection(operation)
            if forbidden:
                raise RepairIntegrityError(f"Design-Spec target/tolerance are immutable: {sorted(forbidden)}")
        if op == "update_tear" and "tolerance" in operation:
            tolerance = operation["tolerance"]
            if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or not math.isfinite(tolerance) or tolerance > 1e-4:
                raise RepairIntegrityError("Tear tolerance may not be relaxed above 1e-4")
        if op == "set":
            path = _path_key(str(operation.get("path", "")))
            if path.startswith("\\data\\streams\\"):
                raise RepairIntegrityError("self-healing patches must not modify feed/stream conditions")
            if re.search(r"\\design-spec\\[^\\]+\\input\\(?:expr2|tol)(?:\\|$)", path):
                raise RepairIntegrityError("raw Design-Spec EXPR2/TOL writes are forbidden")
            if re.search(r"\\convergence\\(?:conv-options|convergence\\[^\\]+|[^\\]+)\\(?:input\\)?tol(?:\\|$)", path):
                raise RepairIntegrityError("raw Convergence TOL writes are forbidden")
        if op in {"add_stream", "remove_stream", "disconnect", "connect"}:
            raise RepairIntegrityError("self-healing patches must not change stream topology or feed")


def _patch_id(strategy_key: str, operation: Mapping[str, Any]) -> str:
    payload = json.dumps(operation, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "-", strategy_key).strip("-")[:48]
    return f"heal-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]}-{safe_key}"


def _patch(operation: Mapping[str, Any], strategy_key: str) -> dict[str, Any]:
    patch = {"patch_id": _patch_id(strategy_key, operation), "acceptance": "strict-zero",
             "operations": [dict(operation)], "metrics": []}
    from flowsheet_patch import validate_patch
    errors = validate_patch(patch)
    if errors:
        raise RepairIntegrityError("generated repair is invalid: " + "; ".join(errors))
    return patch


def _kb_rules(kb: Any, code: str, context: str) -> list[dict[str, Any]]:
    engine = kb
    if engine is None:
        try:
            from chem_kb import ChemKB
            engine = ChemKB()
        except Exception:
            return []
    try:
        matches = engine.search_rules(query=f"{code.replace('_', ' ')} {context}".strip(), top_k=3)
    except Exception:
        return []
    summaries: list[dict[str, Any]] = []
    for match in matches or []:
        if not isinstance(match, Mapping):
            continue
        summaries.append({
            "id": match.get("id", match.get("rule_id", "")),
            "title": match.get("title", match.get("name", "")),
            "summary": match.get("summary", match.get("snippet", match.get("content", ""))),
            "source_path": match.get("source_path", match.get("relative_path", "")),
        })
    return summaries[:3]


def _design_specs(case_snapshot: Mapping[str, Any] | None, spec: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for source in (case_snapshot or {}, spec or {}):
        value = source.get("design_specs", source.get("design_specifications", []))
        if isinstance(value, Mapping):
            result.extend({"id": key, **(item if isinstance(item, Mapping) else {})} for key, item in value.items())
        elif isinstance(value, list):
            result.extend(item for item in value if isinstance(item, Mapping))
    return result


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _flash_target(diagnosis: Mapping[str, Any], case_snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    candidates = diagnosis.get("flash_candidates")
    if isinstance(candidates, list):
        for item in candidates:
            if isinstance(item, Mapping) and item.get("block"):
                return dict(item)
    snapshot = case_snapshot or {}
    blocks = snapshot.get("blocks", [])
    if isinstance(blocks, Mapping):
        blocks = [{"id": key, **(value if isinstance(value, Mapping) else {})} for key, value in blocks.items()]
    global_method = str(snapshot.get("property_method", "")).upper()
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        model = str(block.get("type", block.get("model", ""))).upper()
        method = str(block.get("property_method", global_method)).upper()
        if model in {"FLASH3", "DECANTER"} and method in {"PR", "SRK", "PENG-ROBINSON", "RKSOAVE", "RK-SOAVE", "PRSV"}:
            return {"block": block.get("id"), "model": model, "property_method": method}
    return None


def plan_repairs(
    diagnosis: Mapping[str, Any], *, case_snapshot: Mapping[str, Any] | None = None,
    spec: Mapping[str, Any] | None = None, attempted_keys: Collection[str] = (), kb: Any | None = None,
) -> dict[str, Any]:
    """Return at most one deterministic repair or a manual root-cause recommendation."""
    code = str(diagnosis.get("primary_code") or "")
    context = " ".join(str(value) for value in diagnosis.get("affected_ids", []) or [])
    plan: dict[str, Any] = {
        "primary_code": code or None, "healable": False, "strategy_key": None,
        "action_kind": "MANUAL", "patch": None, "kb_rules": _kb_rules(kb, code, context),
        "manual_recommendation": None, "stop_reason": "NON_HEALABLE",
    }
    attempted = {str(value) for value in attempted_keys}
    affected = [str(value) for value in diagnosis.get("affected_ids", []) or []]
    operation: dict[str, Any] | None = None
    action_kind = "APPLY_PATCH"
    target = affected[0] if affected else None
    if code == "TEAR_MAXIT_CONTRACTING":
        operation = {"op": "update_tear", "max_iterations": 200}
    elif code == "TEAR_OSCILLATION_WEGSTEIN":
        operation = {"op": "update_tear", "method": "BROYDEN", "max_iterations": 150}
    elif code in {"RADFRAC_MAXOL_CONTRACTING", "RADFRAC_OSCILLATION_OR_DAMPING"}:
        if target:
            specs = {"MAXOL": 200, "DAMPING": "MEDIUM"} if code.endswith("CONTRACTING") else {"MAXOL": 200, "DAMPING": "SEVERE"}
            operation = {"op": "update_column_spec", "block": target, "specs": specs}
    elif code == "DESIGN_SPEC_BRACKET_HIT":
        selected = next((item for item in _design_specs(case_snapshot, spec) if str(item.get("id")) in affected), None)
        if selected is None and len(_design_specs(case_snapshot, spec)) == 1:
            selected = _design_specs(case_snapshot, spec)[0]
        lower, upper = selected.get("lower") if selected else None, selected.get("upper") if selected else None
        if selected and _finite(lower) and _finite(upper) and lower < upper:
            new_lower = lower * 0.5 if lower > 0 else lower * 1.5
            new_upper = upper * 1.5 if upper > 0 else upper * 0.5
            if new_lower < new_upper:
                operation = {"op": "upsert_design_spec", "id": str(selected["id"]), "lower": new_lower, "upper": new_upper}
    elif code == "FLASH_PHASE_OR_EOS_MISMATCH":
        flash = _flash_target(diagnosis, case_snapshot)
        if flash:
            operation = {"op": "set_block_property_method", "block": str(flash["block"]), "property_method": "NRTL"}
    elif code == "COLD_REOPEN_DRIFT":
        snapshot = case_snapshot or {}
        spec_loops = bool((spec or {}).get("recycle") or (spec or {}).get("recycles"))
        loops = bool(
            spec_loops or snapshot.get("tear_loops") or snapshot.get("recycles") or snapshot.get("recycle")
            or diagnosis.get("tear_loops") or diagnosis.get("recycles") or diagnosis.get("tear")
            or diagnosis.get("loops") or diagnosis.get("reconcile")
        )
        if loops and snapshot.get("reconcile") is False:
            operation = None
            action_kind = "ENABLE_RECONCILE"
            plan.update({"healable": True, "strategy_key": "COLD_REOPEN_DRIFT:ENABLE_RECONCILE",
                         "action_kind": action_kind, "reconcile": True})
    if operation is not None:
        strategy_key = f"{code}:{operation.get('convergence_id') or operation.get('block') or operation.get('id') or 'GLOBAL'}"
        if strategy_key not in attempted:
            patch = _patch(operation, strategy_key)
            assert_patch_integrity(patch)
            plan.update({"healable": True, "strategy_key": strategy_key, "action_kind": action_kind, "patch": patch})
            return plan
        plan["stop_reason"] = "NO_NEW_STRATEGY"
    if plan["strategy_key"] and plan["strategy_key"] in attempted:
        plan.update({"healable": False, "strategy_key": None, "action_kind": "MANUAL", "stop_reason": "NO_NEW_STRATEGY"})
    if not plan["healable"]:
        plan["manual_recommendation"] = {
            "TEAR_MAXIT_CONTRACTING": "Verify loop causality and initial estimates before increasing iteration cap.",
            "DESIGN_SPEC_BRACKET_HIT": "Provide current Design-Spec lower/upper bounds; do not alter target or tolerance.",
            "FLASH_PHASE_OR_EOS_MISMATCH": "Confirm a FLASH3/DECANTER inherits a cubic EOS before selecting an activity-coefficient method.",
            "COLD_REOPEN_DRIFT": "Enable Reconcile only for a case with a tear loop; otherwise investigate saved-state drift.",
            "TARGET_NOT_MET": "Business target failed; review process design and assumptions, never rewrite the target or relax tolerance.",
            "DESIGN_SPEC_FLAT_JACOBIAN": "Spec function has zero sensitivity; repair the controlled/manipulated variable relationship.",
            "INP_TRANSLATION_ERROR": "Correct the source input translation error; numerical retries are unsafe and stopped.",
        }.get(code, f"Manual engineering review required for {code or 'unclassified failure'}; no safe automatic repair is authorized.")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnosis", required=True, type=Path, help="diagnosis JSON")
    parser.add_argument("--snapshot", type=Path, help="optional case snapshot JSON")
    parser.add_argument("--spec", type=Path, help="optional process spec JSON")
    parser.add_argument("--attempted", nargs="*", default=[])
    parser.add_argument("--no-kb", action="store_true")
    args = parser.parse_args(argv)
    try:
        diagnosis = json.loads(args.diagnosis.read_text(encoding="utf-8"))
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8")) if args.snapshot else None
        spec = json.loads(args.spec.read_text(encoding="utf-8")) if args.spec else None
        plan = plan_repairs(diagnosis, case_snapshot=snapshot, spec=spec, attempted_keys=args.attempted,
                            kb=False if args.no_kb else None)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
