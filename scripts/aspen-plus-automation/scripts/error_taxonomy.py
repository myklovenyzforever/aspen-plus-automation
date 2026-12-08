"""Deterministic, offline classification of Aspen Plus failure evidence."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from run_evidence import decode_history  # noqa: E402

ERROR_CODES = (
    "INP_TRANSLATION_ERROR", "INPUT_INCOMPLETE", "MISSING_PARAMETERS_BINARY",
    "TEAR_MAXIT_CONTRACTING", "TEAR_OSCILLATION_WEGSTEIN", "TEAR_DIVERGING",
    "MASS_BALANCE_UNCLOSED_PURGE", "RADFRAC_MAXOL_CONTRACTING",
    "RADFRAC_OSCILLATION_OR_DAMPING", "RADFRAC_DRY_STAGE_OR_FLOOD",
    "RADFRAC_NONIDEAL_ALGORITHM", "DESIGN_SPEC_BRACKET_HIT",
    "DESIGN_SPEC_FLAT_JACOBIAN", "DESIGN_SPEC_MAXIT",
    "HEATX_TEMPERATURE_CROSSOVER", "FLASH_PHASE_OR_EOS_MISMATCH",
    "PROPERTY_T_P_OUT_OF_RANGE", "REACTOR_RUNAWAY_OR_INTEGRATION",
    "GIBBS_EQUIL_NO_SOLUTION", "WORKER_TIMEOUT_OR_CRASH", "COLD_REOPEN_DRIFT",
    "TARGET_NOT_MET",
)
GROUPS = {
    "INPUT_TRANSLATION": ERROR_CODES[:3],
    "TEAR_CONVERGENCE": ERROR_CODES[3:7],
    "RADFRAC_CONVERGENCE": ERROR_CODES[7:11],
    "DESIGN_SPEC_FAILURE": ERROR_CODES[11:14],
    "HEAT_EXCHANGE_AND_THERMO": ERROR_CODES[14:17],
    "REACTOR_RUNTIME_TARGET": ERROR_CODES[17:],
}
HEALABLE_CODES = frozenset({
    "TEAR_MAXIT_CONTRACTING", "TEAR_OSCILLATION_WEGSTEIN", "TEAR_DIVERGING",
    "RADFRAC_MAXOL_CONTRACTING", "RADFRAC_OSCILLATION_OR_DAMPING",
    "DESIGN_SPEC_BRACKET_HIT", "FLASH_PHASE_OR_EOS_MISMATCH",
    "COLD_REOPEN_DRIFT",
})
_PRIORITY = {code: index for index, code in enumerate(ERROR_CODES)}
_CUBIC_METHODS = frozenset({"PR", "SRK", "PENG-ROBINSON", "RKSOAVE", "RK-SOAVE", "PRSV"})
_MAXIT_RE = re.compile(
    r"\b(?:MAX(?:IMUM)?\s*(?:ITERATIONS?|OL)|MAXIT|MAXOL)\b[^\r\n]{0,60}"
    r"(?:REACHED|EXCEEDED|ATTAINED|HIT)|\b(?:REACHED|EXCEEDED|ATTAINED|HIT)\b"
    r"[^\r\n]{0,60}\b(?:MAX(?:IMUM)?\s*(?:ITERATIONS?|OL)|MAXIT|MAXOL)\b",
    re.IGNORECASE,
)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _count(value: Any) -> int:
    number = _number(value)
    return max(0, int(number)) if number is not None else 0


def _iteration_values(text: str) -> list[float]:
    values: list[float] = []
    in_table = False
    for line in text.splitlines():
        if re.search(r"CONVERGENCE\s+ITERATIONS|Err\s*/\s*Tol", line, re.IGNORECASE):
            in_table = True
            continue
        if not in_table:
            continue
        row = re.match(r"^\s*\d+(?:\s+\d+){0,2}\s+([-+]?(?:\d+\.?\d*|\.\d+)(?:[DdEe][-+]?\d+)?)\s*$", line)
        if row:
            value = _number(row.group(1).replace("D", "E").replace("d", "e"))
            if value is not None:
                values.append(value)
        elif line.strip() and not re.match(r"^\s*(?:OL|Iter|HOMOTOPY)\b", line, re.IGNORECASE):
            in_table = False
    return values


def classify_trend(values: list[float]) -> str:
    """Classify a residual sequence without hiding oscillation or divergence."""
    clean = [abs(value) for value in values if math.isfinite(value)]
    if len(clean) < 3:
        return "FLAT" if clean else "NONE"
    deltas = [right - left for left, right in zip(clean, clean[1:])]
    signs = [1 if delta > 1e-12 else -1 if delta < -1e-12 else 0 for delta in deltas]
    nonzero = [sign for sign in signs if sign]
    changes = sum(left != right for left, right in zip(nonzero, nonzero[1:]))
    scale = max(1.0, clean[0])
    if changes >= 2:
        return "OSCILLATING"
    if clean[-1] > max(2.0, clean[0] * 2.0) or clean[-1] > scale * 1e6:
        return "DIVERGING"
    envelope = max(clean) - min(clean)
    if clean[-1] <= clean[0] and envelope > max(1e-12, clean[0] * 0.05):
        return "CONTRACTING"
    if clean[-1] <= clean[0] * 1.05 and changes <= 1:
        return "CONTRACTING" if envelope > max(1e-12, clean[0] * 0.05) else "FLAT"
    return "DIVERGING" if clean[-1] > clean[0] * 1.05 else "FLAT"


def _last_err_tol(run_summary: Mapping[str, Any] | None, history_text: str | None) -> float | None:
    if run_summary:
        history = run_summary.get("history")
        candidates = [run_summary.get("last_iteration_err_tol")]
        if isinstance(history, Mapping):
            candidates.insert(0, history.get("last_iteration_err_tol"))
        for candidate in candidates:
            value = _number(candidate)
            if value is not None:
                return abs(value)
    values = _iteration_values(history_text or "")
    return abs(values[-1]) if values else None


def compute_residual_score(
    *, run_summary: Mapping[str, Any] | None = None,
    history_text: str | None = None, report_text: str | None = None,
) -> float:
    """Return a finite non-negative score; only complete strict passes score zero."""
    summary = run_summary or {}
    history = summary.get("history") if isinstance(summary.get("history"), Mapping) else summary
    if summary.get("status") == "PASS" and summary.get("delivery_complete") is True:
        return 0.0
    evidence_text = "\n".join(part for part in (history_text, report_text) if part)
    severe_value = summary.get("severe_errors", history.get("severe_errors"))
    errors_value = summary.get("errors", history.get("errors"))
    not_converged_value = summary.get("not_converged", history.get("not_converged"))
    crossover_value = summary.get("crossover", history.get("crossover"))
    severe = _count(severe_value) if severe_value is not None else len(re.findall(r"^\s*\*+\s*SEVERE\s+ERROR\b", evidence_text, re.I | re.M))
    errors = _count(errors_value) if errors_value is not None else len(re.findall(r"^\s*\*+\s*(?:ERROR|EXECUTION\s+ERROR|TERMINAL\s+ERROR|ERRORS?\s+WHILE\s+(?:CHECKING|EXECUTING|GENERATING))\b", evidence_text, re.I | re.M))
    not_converged = _count(not_converged_value) if not_converged_value is not None else len(re.findall(r"\bNOT\s+CONVERGED\b|\bFAILED\s+TO\s+CONVERGE\b", evidence_text, re.I))
    crossover = _count(crossover_value) if crossover_value is not None else len(re.findall(r"TEMPERATURE\s+CROSSOVER|NEGATIVE\s+LMTD", evidence_text, re.I))
    residual = _last_err_tol(summary, history_text)
    if residual is None:
        residual = 1.0
    score = 1.0 + 100.0 * severe + 10.0 * errors + 25.0 * not_converged + 40.0 * crossover
    score += math.log1p(min(residual, 1e300))
    if summary.get("delivery_complete") is not True:
        score += 5.0
    if summary.get("status") not in {"PASS", "BUILT"}:
        score += 1.0
    return float(min(max(score, 0.0), 1e300))


_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("INP_TRANSLATION_ERROR", "INPUT_TRANSLATION", re.compile(r"ERRORS?\s+IN\s+INPUT\s+TRANSLATION|INPUT\s+TRANSLATION\s+ERROR|CANNOT\s+TRANSLATE\s+INPUT", re.I)),
    ("INPUT_INCOMPLETE", "INPUT_TRANSLATION", re.compile(r"INPUT\s+(?:FILE\s+)?INCOMPLETE|REQUIRED\s+INPUT\s+(?:IS\s+)?MISSING|MISSING\s+REQUIRED\s+INPUT|NO\s+COMPONENTS\s+(?:WERE\s+)?SPECIFIED", re.I)),
    ("MISSING_PARAMETERS_BINARY", "INPUT_TRANSLATION", re.compile(r"MISSING\s+(?:BINARY\s+)?(?:INTERACTION\s+)?PARAMETERS?|BINARY\s+INTERACTION\s+PARAMETERS?\s+(?:ARE\s+)?MISSING|PARAMETERS?\s+(?:ARE\s+)?MISSING\s+FOR", re.I)),
    ("TEAR_MAXIT_CONTRACTING", "TEAR_CONVERGENCE", re.compile(r"\bTEAR\b[^\r\n]*(?:MAXIT|MAX(?:IMUM)?\s+ITERATIONS?)|MAXIT[^\r\n]*\bTEAR\b", re.I)),
    ("TEAR_OSCILLATION_WEGSTEIN", "TEAR_CONVERGENCE", re.compile(r"\bTEAR\b[^\r\n]*(?:OSCILLAT|WEGSTEIN|STAGNAT|PLATEAU)|WEGSTEIN[^\r\n]*(?:FAILED|NOT\s+CONVERGED)", re.I)),
    ("TEAR_DIVERGING", "TEAR_CONVERGENCE", re.compile(r"\bTEAR\b[^\r\n]*(?:DIVERG|RESIDUAL\s+INCREAS)|DIVERG[^\r\n]*\bTEAR\b", re.I)),
    ("MASS_BALANCE_UNCLOSED_PURGE", "TEAR_CONVERGENCE", re.compile(r"MASS\s+BALANCE[^\r\n]*(?:NOT\s+CLOSED|UNCLOSED|ERROR)|INERT[^\r\n]*(?:ACCUMULAT|BUILDUP)|PURGE[^\r\n]*(?:INSUFFICIENT|ACCUMULAT)", re.I)),
    ("RADFRAC_MAXOL_CONTRACTING", "RADFRAC_CONVERGENCE", re.compile(r"\bMAXOL\b[^\r\n]*(?:REACHED|EXCEEDED|FAILED)|\bRADFRAC\b[^\r\n]*\bMAXOL\b", re.I)),
    ("RADFRAC_OSCILLATION_OR_DAMPING", "RADFRAC_CONVERGENCE", re.compile(r"\bRADFRAC\b[^\r\n]*(?:OSCILLAT|DAMPING|STAGNAT)|(?:OSCILLAT|DAMPING)[^\r\n]*\b(?:COLUMN|RADFRAC)\b", re.I)),
    ("RADFRAC_DRY_STAGE_OR_FLOOD", "RADFRAC_CONVERGENCE", re.compile(r"ZERO\s+LIQUID\s+FLOW|ZERO\s+VAPOR\s+FLOW|DRY\s+STAGE|FLOOD(?:ING|ED)?", re.I)),
    ("RADFRAC_NONIDEAL_ALGORITHM", "RADFRAC_CONVERGENCE", re.compile(r"\bSTANDARD\b[^\r\n]*(?:NONIDEAL|NOT\s+CONVERG)|NONIDEAL[^\r\n]*\bSTANDARD\b", re.I)),
    ("DESIGN_SPEC_BRACKET_HIT", "DESIGN_SPEC_FAILURE", re.compile(r"MANIPULATED\s+VARIABLE[^\r\n]*(?:BOUND|LIMIT)|(?:UPPER|LOWER)\s+BOUND[^\r\n]*(?:REACHED|HIT)|ENDPOINTS?\s+(?:HAVE\s+)?(?:THE\s+)?SAME\s+SIGN|BRACKET", re.I)),
    ("DESIGN_SPEC_FLAT_JACOBIAN", "DESIGN_SPEC_FAILURE", re.compile(r"SPEC\s+FUNCTION\s+NOT\s+CHANGING|ZERO\s+(?:JACOBIAN|DERIVATIVE)", re.I)),
    ("DESIGN_SPEC_MAXIT", "DESIGN_SPEC_FAILURE", re.compile(r"DESIGN[- ]SPEC[^\r\n]*(?:MAXIT|MAX(?:IMUM)?\s+ITERATIONS?)|MAXIT[^\r\n]*DESIGN[- ]SPEC", re.I)),
    ("HEATX_TEMPERATURE_CROSSOVER", "HEAT_EXCHANGE_AND_THERMO", re.compile(r"TEMPERATURE\s+CROSSOVER|NEGATIVE\s+LMTD", re.I)),
    ("FLASH_PHASE_OR_EOS_MISMATCH", "HEAT_EXCHANGE_AND_THERMO", re.compile(r"(?:FLASH3|DECANTER)[^\r\n]*(?:THREE\s+PHASE|VAPOR.LIQUID.LIQUID|LLE|EOS|PR\b|SRK\b)|(?:EOS|CUBIC)[^\r\n]*(?:FLASH3|DECANTER)", re.I)),
    ("PROPERTY_T_P_OUT_OF_RANGE", "HEAT_EXCHANGE_AND_THERMO", re.compile(r"(?:TEMPERATURE|PRESSURE)[^\r\n]*(?:OUT\s+OF\s+RANGE|OUTSIDE\s+(?:THE\s+)?RANGE)|PROPERTY[^\r\n]*OUT\s+OF\s+RANGE", re.I)),
    ("REACTOR_RUNAWAY_OR_INTEGRATION", "REACTOR_RUNTIME_TARGET", re.compile(r"REACTOR[^\r\n]*(?:RUNAWAY|INTEGRATION\s+FAIL)|INTEGRATION[^\r\n]*FAIL|RUNAWAY", re.I)),
    ("GIBBS_EQUIL_NO_SOLUTION", "REACTOR_RUNTIME_TARGET", re.compile(r"\bGIBBS\b[^\r\n]*(?:NO\s+SOLUTION|FAILED|NOT\s+CONVERG)|NO\s+SOLUTION[^\r\n]*EQUIL", re.I)),
    ("WORKER_TIMEOUT_OR_CRASH", "REACTOR_RUNTIME_TARGET", re.compile(r"WORKER[^\r\n]*(?:TIMEOUT|TIMED\s+OUT|CRASH)|(?:TIMEOUT|TIMED\s+OUT|CRASH)[^\r\n]*WORKER|ASPEN[^\r\n]*CRASH", re.I)),
)


def _text_parts(run_summary: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    summary = dict(run_summary or {})
    chunks: list[str] = []
    for key in ("diagnostics", "error_lines", "convergence_lines"):
        value = summary.get(key)
        if isinstance(value, (list, tuple)):
            chunks.extend(str(item) for item in value)
    history = summary.get("history")
    if isinstance(history, Mapping):
        summary.setdefault("errors", history.get("errors"))
        summary.setdefault("crossover", history.get("crossover"))
        for key in ("error_lines", "convergence_lines"):
            chunks.extend(str(item) for item in history.get(key, []) or [])
    chunks.extend(str(summary[key]) for key in ("diagnostics", "error", "message") if summary.get(key))
    return "\n".join(chunks), summary


def _affected_ids(text: str, code: str) -> list[str]:
    patterns = [r"\bLOOP\s+([A-Za-z0-9_.-]+)", r"\b(?:UOS\s+)?BLOCK\s+([A-Za-z0-9_.-]+)",
                r"\bDESIGN[- ]SPEC\s+(?:ID\s*[:=]\s*)?([A-Za-z0-9_.-]+)"]
    if code.startswith("RADFRAC"):
        patterns.insert(0, r"\b(?:COLUMN|TOWER)\s+([A-Za-z0-9_.-]+)")
    found: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            value = match.group(1)
            if value not in found:
                found.append(value)
    return found


def diagnose_failure(
    *, run_summary: Mapping[str, Any] | None = None,
    history_text: str | None = None, report_text: str | None = None,
) -> dict[str, Any]:
    """Classify all deterministic evidence, returning the highest-priority finding."""
    summary_text, summary = _text_parts(run_summary)
    history_text = history_text or ""
    report_text = report_text or ""
    evidence = "\n".join(part for part in (summary_text, history_text, report_text) if part)
    upper = evidence.upper()
    values = _iteration_values(history_text)
    trend = classify_trend(values)
    if trend == "NONE" and re.search(r"RESIDUALS?\s+(?:ARE\s+)?CONTRACTING|MONOTONIC(?:ALLY)?\s+DECREAS|ENVELOPE\s+(?:IS\s+)?SHRINK", evidence, re.I):
        trend = "CONTRACTING"
    findings: list[dict[str, Any]] = []
    for code, group, pattern in _PATTERNS:
        match = pattern.search(evidence)
        if not match:
            continue
        if code == "TEAR_MAXIT_CONTRACTING" and not (_MAXIT_RE.search(evidence) and trend == "CONTRACTING"):
            continue
        if code == "RADFRAC_MAXOL_CONTRACTING" and not (_MAXIT_RE.search(evidence) and trend == "CONTRACTING"):
            continue
        if code == "TEAR_DIVERGING" and "DIVERG" not in upper and not ("TEAR" in upper and trend == "DIVERGING"):
            continue
        findings.append({
            "code": code, "group": group, "message": match.group(0).strip(),
            "affected_ids": _affected_ids(evidence, code),
        })
    cold = summary.get("cold_reopen")
    cold_failed = isinstance(cold, Mapping) and cold.get("status") not in {None, "PASS"}
    targets = summary.get("targets")
    targets_failed = isinstance(targets, Mapping) and targets.get("status") not in {None, "PASS"}
    target_list = targets.get("targets") if isinstance(targets, Mapping) else targets
    if isinstance(target_list, list):
        targets_failed = targets_failed or any(isinstance(item, Mapping) and item.get("status") not in {None, "PASS"} for item in target_list)
    if cold_failed and not findings:
        findings.append({"code": "COLD_REOPEN_DRIFT", "group": "REACTOR_RUNTIME_TARGET",
                         "message": f"cold reopen status: {cold.get('status')}", "affected_ids": []})
    if targets_failed and not findings:
        findings.append({"code": "TARGET_NOT_MET", "group": "REACTOR_RUNTIME_TARGET",
                         "message": "business target acceptance failed", "affected_ids": []})
    findings.sort(key=lambda item: _PRIORITY[item["code"]])
    primary = findings[0] if findings else None
    affected = list(dict.fromkeys(value for item in findings for value in item["affected_ids"]))
    flash_candidates: list[dict[str, Any]] = []
    current_block = None
    current_model = None
    inherited = None
    for line in evidence.splitlines():
        block = re.search(r"\b(?:UOS\s+)?BLOCK\s+([A-Za-z0-9_.-]+)\s+MODEL:\s*(\S+)", line, re.I)
        if block:
            current_block, current_model = block.group(1), block.group(2).upper()
        method = re.search(r"\b(PR|SRK|PENG-ROBINSON|RKSOAVE|RK-SOAVE|PRSV|NRTL|ELECNRTL)\b", line, re.I)
        if method:
            inherited = method.group(1).upper()
        if current_model in {"FLASH3", "DECANTER"} and inherited in _CUBIC_METHODS and current_block:
            candidate = {"block": current_block, "model": current_model, "property_method": inherited}
            if candidate not in flash_candidates:
                flash_candidates.append(candidate)
    healable = bool(primary and primary["code"] in HEALABLE_CODES)
    if primary and primary["code"] == "COLD_REOPEN_DRIFT":
        healable = bool(summary.get("tear_loops") or summary.get("recycles") or affected)
    return {
        "primary_code": primary["code"] if primary else None,
        "findings": findings, "affected_ids": affected,
        "trend": trend, "healable": healable,
        "residual_score": compute_residual_score(run_summary=run_summary, history_text=history_text, report_text=report_text),
        "reconcile": bool(primary and primary["code"] == "COLD_REOPEN_DRIFT"),
        "flash_candidates": flash_candidates,
        "last_iteration_err_tol": _last_err_tol(summary, history_text),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="workspace containing run_summary.json/history/report")
    parser.add_argument("--his", type=Path, help="history file (read only)")
    parser.add_argument("--rep", type=Path, help="report file (read only)")
    parser.add_argument("--summary", type=Path, help="run summary JSON (read only)")
    args = parser.parse_args(argv)
    try:
        summary_path = args.summary or (args.workspace / "run_summary.json" if args.workspace else None)
        history_path = args.his or (args.workspace / "latest_run.his" if args.workspace else None)
        report_path = args.rep or (args.workspace / "run.rep" if args.workspace else None)
        summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path and summary_path.is_file() else None
        history_text = decode_history(history_path.read_bytes())[0] if history_path and history_path.is_file() else None
        report_text = report_path.read_text(encoding="utf-8", errors="replace") if report_path and report_path.is_file() else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(diagnose_failure(run_summary=summary, history_text=history_text, report_text=report_text), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
