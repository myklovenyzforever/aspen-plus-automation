"""Decode and summarize current-run Aspen Plus history and report evidence.

History files are decoded once.  Without a BOM the deterministic priority is
UTF-8, then GB18030, then Latin-1; bytes valid in more than one codec cannot
be identified reliably from the file alone. HeatX report targets use native
corrected LMTD and aligned zone profiles, not endpoint-only approximations.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any


_BOM_ENCODINGS: tuple[tuple[bytes, str, str], ...] = (
    (b"\x00\x00\xfe\xff", "utf-32", "utf-32"),
    (b"\xff\xfe\x00\x00", "utf-32", "utf-32"),
    (b"\xef\xbb\xbf", "utf-8-sig", "utf-8"),
    (b"\xfe\xff", "utf-16", "utf-16"),
    (b"\xff\xfe", "utf-16", "utf-16"),
)

_ERROR_RE = re.compile(
    r"^\s*(?:\*+\s*)?(?:"
    r"SEVERE\s+ERROR\b|"
    r"EXECUTION\s+ERROR\b|"
    r"TERMINAL\s+ERROR\b|"
    r"ERRORS?\s+WHILE\s+CHECKING\b|"
    r"ERRORS?\s+WHILE\s+EXECUTING\b|"
    r"ERRORS?\s+WHILE\s+GENERATING\b|"
    r"ERRORS?\s+IN\s+INPUT\s+TRANSLATION\b|"
    r"ERRORS?\s+WHILE\s+IN\s+SEQUENCE\s+MONITOR\b"
    r")",
    re.IGNORECASE,
)
_WARNING_RE = re.compile(r"^\s*(?:\*+\s*)?WARNING\b", re.IGNORECASE)
_CROSSOVER_RE = re.compile(r"TEMPERATURE\s+CROSSOVER\s+DETECTED", re.IGNORECASE)
_SPEC_ERROR_RE = re.compile(r"^\s*SPEC\s+ERROR\b", re.IGNORECASE)
_SUMMARY_RE = re.compile(
    r"^\s*(?P<label>SEVERE\s+ERRORS?|ERRORS?|WARNINGS?)\s+"
    r"(?P<counts>\d+(?:\s+\d+){0,5})\s*$",
    re.IGNORECASE,
)
_NORMAL_COMPLETION_RE = re.compile(
    r"\b(?:RUN|SIMULATION|EXECUTION)\s+COMPLETED\s+NORMALLY\b|"
    r"\bCALCULATIONS\s+WERE\s+COMPLETED\s+NORMALLY\b|"
    r"^\s*RUN\s+SAVED\s*$",
    re.IGNORECASE,
)
_RESULTS_GENERATED_RE = re.compile(
    r"^\s*GENERATING\s+RESULTS\s+FOR\s+UOS\s+BLOCK\s+\S+\s+MODEL:\s*\S+"
    r"(?:\s+TIME\s*=\s*\S+)?\s*$",
    re.IGNORECASE,
)
_BLOCK_EXECUTION_RE = re.compile(
    r"^\s*UOS\s+BLOCK\s+\S+\s+MODEL:\s*\S+(?:\s+.*?)?\s+TIME\s*=\s*\S+\s*$",
    re.IGNORECASE,
)
_CONVERGENCE_CONTEXT_RE = re.compile(
    r"\bCONVERGENCE\b|\bCONVERGED\b|\bLOOP\s+\S+\s+ITER\b|"
    r"\bTEAR\b|\bDESIGN[- ]SPEC\b|\bSPEC\s+FUNCTION\s+NOT\s+CHANGING\b",
    re.IGNORECASE,
)
_LOOP_RE = re.compile(
    r"\bLOOP\s+(?P<name>\S+)\s+ITER\s+\d+\s*:(?P<state>.*)$",
    re.IGNORECASE,
)
_POSITIVE_CONVERGENCE_RE = re.compile(
    r"\*\*\*\s*CONVERGED\s*\*\*\*|"
    r"\bSTATUS\s*:\s*CONVERGED\b|"
    r"\bALL\s+CONVERGENCE\s+BLOCKS\s+WERE\s+COMPLETED\s+NORMALLY\b",
    re.IGNORECASE,
)
_HARD_CONVERGENCE_FAILURE_RE = re.compile(
    r"\bFAILED\s+TO\s+CONVERGE\b|"
    r"\bDID\s+NOT\s+CONVERGE\b|"
    r"\bCONVERGENCE\b[^\r\n]*\bFAILED\b|"
    r"\bSPEC\s+FUNCTION\s+NOT\s+CHANGING\b|"
    r"\bDESIGN[- ]SPEC\b[^\r\n]*\b(?:FAILED|NOT\s+CONVERGED|NOT\s+SATISFIED|UNRESOLVED)\b|"
    r"\bTEAR\b[^\r\n]*\b(?:FAILED|NOT\s+CONVERGED|UNRESOLVED)\b",
    re.IGNORECASE,
)
_NOT_CONVERGED_RE = re.compile(r"\bNOT\s+CONVERGED\b", re.IGNORECASE)
_CONVERGENCE_ITERATIONS_START_RE = re.compile(
    r"^\s*(?P<label>(?:RateSep\s+)?CONVERGENCE\s+ITERATIONS\s*:.*)$", re.IGNORECASE
)
_CONVERGENCE_ITERATION_ROW_RE = re.compile(
    r"^\s*(?P<indices>\d+(?:\s+\d+){0,2})\s+(?P<err_tol>\S+)\s*$"
)
_MANIPULATED_RESULTS_RE = re.compile(
    r"^\s*RESULTS\s+FOR\s+MANIPULATED\s+VARIABLES\s*:", re.IGNORECASE
)
_DESIGN_SPEC_DECLARATION_RE = re.compile(r"^\s*DESIGN-SPEC\s+\S+", re.IGNORECASE)

_BASE_KEYS = (
    "status",
    "encoding",
    "errors",
    "warnings",
    "crossover",
    "error_lines",
    "warning_lines",
    "summary_counts",
)


def decode_history(data: bytes) -> tuple[str, str]:
    """Decode history bytes once using deterministic encoding selection."""
    for marker, codec, name in _BOM_ENCODINGS:
        if data.startswith(marker):
            return data.decode(codec), name

    for codec in ("utf-8", "gb18030", "latin1"):
        try:
            return data.decode(codec), codec
        except UnicodeDecodeError:
            continue
    raise AssertionError("latin1 must always decode bytes")


def _empty_summary(status: str) -> dict[str, Any]:
    return {
        "status": status,
        "encoding": None,
        "errors": 0,
        "warnings": 0,
        "crossover": 0,
        "error_lines": [],
        "warning_lines": [],
        "summary_counts": {},
    }


def _empty_assessment(status: str) -> dict[str, Any]:
    result = _empty_summary(status)
    result.update(
        {
            "normal_completion": False,
            "normal_completion_text": False,
            "results_generated": False,
            "block_execution": False,
            "completion_basis": None,
            "completion_lines": [],
            "results_generated_lines": [],
            "block_execution_lines": [],
            "convergence_required": False,
            "converged": False,
            "convergence_basis": None,
            "convergence_failures": 0,
            "convergence_lines": [],
            "last_iteration_err_tol": None,
            "results_for_manipulated_variables": False,
            "iteration_parse_errors": [],
            "iteration_tables": [],
            "transient_convergence_lines": [],
            "passed": False,
        }
    )
    return result


def _parse_iteration_tables(lines: list[str]) -> dict[str, Any]:
    tables = []
    current = None
    for line in lines:
        header = _CONVERGENCE_ITERATIONS_START_RE.match(line)
        if header:
            current = {
                "label": header.group("label").strip(),
                "row_kind": None,
                "last_err_tol": None,
                "last_row": None,
                "parse_errors": [],
                "homotopy_parameters": [],
            }
            tables.append(current)
            continue
        if current is None:
            continue
        if re.match(r"^\s*OL\s+ML\s+IL\s+ERR/TOL\b", line, re.IGNORECASE):
            current["row_kind"] = 3
            continue
        if re.match(r"^\s*Iter\s+Err/Tol\b", line, re.IGNORECASE):
            current["row_kind"] = 1
            continue
        if re.match(r"^\s*HOMOTOPY\s+PARAMETER\s*=", line, re.IGNORECASE):
            current["homotopy_parameters"].append(line.strip())
            continue
        row = _CONVERGENCE_ITERATION_ROW_RE.match(line)
        if row:
            indices = row.group("indices").split()
            expected = current["row_kind"]
            if (expected is not None and len(indices) != expected) or (
                expected is None and len(indices) not in {1, 3}
            ):
                current["parse_errors"].append(f"MISSING_ERR_TOL: line={line.strip()}")
                continue
            token = row.group("err_tol")
            try:
                value = _fortran_float(token)
            except (ValueError, OverflowError) as exc:
                current["parse_errors"].append(f"{token}: {exc}; line={line.strip()}")
            else:
                current["last_err_tol"] = value
                current["last_row"] = line.strip()
            continue
        if re.match(r"^\s*\d+(?:\s+\d+){0,2}\s*$", line):
            current["parse_errors"].append(f"MISSING_ERR_TOL: line={line.strip()}")
        else:
            current = None

    failures = []
    last_err_tol = None
    for table in tables:
        failures.extend(table["parse_errors"])
        value = table["last_err_tol"]
        if value is None:
            failures.append("CONVERGENCE_ITERATIONS_FINAL_MISSING")
            continue
        last_err_tol = value
        if abs(value) > 1.0:
            failures.append(f"CONVERGENCE_ITERATIONS_FINAL_ERR_TOL={value}")
    return {
        "found": bool(tables),
        "failures": failures,
        "last_err_tol": last_err_tol,
        "tables": tables,
    }


def iteration_error_table(path: Path) -> dict[str, float]:
    path = Path(path)
    if not path.is_file():
        return {}
    text, _encoding = decode_history(path.read_bytes())
    lines = [line for line in text.splitlines() if line.strip()]
    parsed = _parse_iteration_tables(lines)
    return {
        f"{table['label']} #{index}": table["last_err_tol"]
        for index, table in enumerate(parsed["tables"], start=1)
        if table["last_err_tol"] is not None
    }


def _parse_history(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        return _empty_assessment("NO_HIS_FOUND")

    data = path.read_bytes()
    if not data:
        return _empty_assessment("EMPTY_HIS")

    text, encoding = decode_history(data)
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return _empty_assessment("EMPTY_HIS")

    result = _empty_assessment("NO_ERROR_WARNING_LINES_FOUND")
    result["encoding"] = encoding
    summary_counts: dict[str, list[int]] = {}
    loop_states: dict[str, tuple[int, str, str]] = {}
    loop_not_converged: dict[str, list[str]] = {}
    hard_failures: list[str] = []
    positive_convergence: list[str] = []
    convergence_required = False
    iteration_table_found = False
    design_spec_required = False

    for index, line in enumerate(lines):
        summary_match = _SUMMARY_RE.match(line)
        if summary_match:
            label = summary_match.group("label").lower().replace(" ", "_")
            if label.startswith("severe_error"):
                key = "severe_errors"
            elif label.startswith("error"):
                key = "errors"
            else:
                key = "warnings"
            summary_counts[key] = [int(value) for value in summary_match.group("counts").split()]
            continue
        if not _SPEC_ERROR_RE.search(line) and _ERROR_RE.search(line):
            result["error_lines"].append(line.strip())
        if _WARNING_RE.search(line):
            result["warning_lines"].append(line.strip())
        if _CROSSOVER_RE.search(line):
            result["crossover"] += 1
        if _NORMAL_COMPLETION_RE.search(line):
            result["normal_completion"] = True
            result["normal_completion_text"] = True
            result["completion_lines"].append(line.strip())
        if _RESULTS_GENERATED_RE.search(line):
            result["results_generated"] = True
            result["results_generated_lines"].append(line.strip())
        if _BLOCK_EXECUTION_RE.search(line):
            result["block_execution"] = True
            result["block_execution_lines"].append(line.strip())
        if _CONVERGENCE_CONTEXT_RE.search(line):
            convergence_required = True
        if _CONVERGENCE_ITERATIONS_START_RE.search(line):
            iteration_table_found = True
        if _MANIPULATED_RESULTS_RE.search(line) and iteration_table_found:
            result["results_for_manipulated_variables"] = True
        if _DESIGN_SPEC_DECLARATION_RE.match(line):
            design_spec_required = True

        loop_match = _LOOP_RE.search(line)
        if loop_match:
            name = loop_match.group("name").upper()
            state = loop_match.group("state")
            if _NOT_CONVERGED_RE.search(state):
                loop_states[name] = (index, "NOT_CONVERGED", line.strip())
                loop_not_converged.setdefault(name, []).append(line.strip())
            elif _POSITIVE_CONVERGENCE_RE.search(state):
                loop_states[name] = (index, "CONVERGED", line.strip())
                positive_convergence.append(line.strip())
            continue

        if _HARD_CONVERGENCE_FAILURE_RE.search(line) or _NOT_CONVERGED_RE.search(line):
            hard_failures.append(line.strip())
        elif _POSITIVE_CONVERGENCE_RE.search(line):
            positive_convergence.append(line.strip())

    result["summary_counts"] = summary_counts
    result["errors"] = len(result["error_lines"]) + sum(summary_counts.get("errors", [])) + sum(
        summary_counts.get("severe_errors", [])
    )
    result["warnings"] = len(result["warning_lines"]) + sum(summary_counts.get("warnings", []))
    result["crossover"] = int(result["crossover"])

    unresolved = []
    for name, (_index, state, line) in loop_states.items():
        if state == "CONVERGED":
            result["transient_convergence_lines"].extend(loop_not_converged.get(name, []))
        else:
            unresolved.append(line)

    iteration = _parse_iteration_tables(lines)
    result["last_iteration_err_tol"] = iteration["last_err_tol"]
    result["iteration_tables"] = iteration["tables"]
    result["iteration_parse_errors"] = [
        error for table in iteration["tables"] for error in table["parse_errors"]
    ]
    iteration_failures = list(iteration["failures"])
    if iteration["found"]:
        if iteration_failures:
            pass
        elif design_spec_required and not result["results_for_manipulated_variables"]:
            iteration_failures.append("CONVERGENCE_ITERATIONS_FINAL_RESULTS_MISSING")
        else:
            result["convergence_basis"] = "CONVERGENCE_ITERATIONS_FINAL"
            positive_convergence.append("CONVERGENCE_ITERATIONS_FINAL")
    convergence_lines = hard_failures + unresolved + iteration_failures
    result["convergence_required"] = convergence_required
    result["convergence_failures"] = len(convergence_lines)
    result["convergence_lines"] = convergence_lines
    result["converged"] = not convergence_lines and (
        bool(positive_convergence) or not convergence_required
    )
    result["positive_convergence_lines"] = positive_convergence
    if result["errors"] or result["warnings"] or result["crossover"] or convergence_lines:
        result["status"] = "REPORT_MESSAGES_FOUND"
    return result


def summarize_history(path: Path) -> dict[str, Any]:
    """Return the compatible diagnostic summary for one history file."""
    parsed = _parse_history(Path(path))
    return {key: parsed[key] for key in _BASE_KEYS}


def assess_history(
    path: Path,
    *,
    execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assess completion and convergence using optional current-run evidence."""
    result = _parse_history(Path(path))
    if result["status"] in {"NO_HIS_FOUND", "EMPTY_HIS"}:
        return result

    engine_completed = False
    if isinstance(execution, dict) and execution.get("status") == "COMPLETED":
        run_status = execution.get("run_status")
        if isinstance(run_status, dict):
            uosstat = run_status.get("uosstat")
            engine_completed = uosstat == 0 and not isinstance(uosstat, bool)

    if result["normal_completion_text"]:
        result["normal_completion"] = True
        result["completion_basis"] = "NORMAL_COMPLETION_TEXT"
    elif result["results_generated"] and engine_completed:
        result["normal_completion"] = True
        result["completion_basis"] = "RESULTS_GENERATED_WITH_ENGINE"
    elif result["block_execution"] and engine_completed:
        result["normal_completion"] = True
        result["completion_basis"] = "BLOCKS_COMPLETED_WITH_ENGINE"
    else:
        result["normal_completion"] = False
        result["completion_basis"] = None

    if result["convergence_failures"]:
        result["status"] = "REPORT_MESSAGES_FOUND"
    elif result["status"] == "NO_ERROR_WARNING_LINES_FOUND":
        if not result["normal_completion"]:
            result["status"] = "NO_NORMAL_COMPLETION_EVIDENCE"
        elif not result["converged"]:
            result["status"] = "NO_CONVERGENCE_EVIDENCE"
    result["passed"] = bool(
        result["normal_completion"]
        and result["converged"]
        and not result["errors"]
        and not result["warnings"]
        and not result["crossover"]
        and not result["convergence_failures"]
    )
    return result


def heatx_derived_metrics(
    *,
    hot_in: Any,
    hot_out: Any,
    cold_in: Any,
    cold_out: Any,
) -> dict[str, float]:
    """Calculate endpoint-only countercurrent LMTD and approach approximations.

    These values are not native Aspen corrected LMTD or the internal zone
    minimum approach; use ``parse_heatx_report`` for those report metrics.
    """

    def finite(value: Any, label: str) -> float:
        if isinstance(value, bool):
            raise ValueError(f"{label} must be finite")
        try:
            converted = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{label} must be finite") from exc
        if not math.isfinite(converted):
            raise ValueError(f"{label} must be finite")
        return converted

    hot_in_value = finite(hot_in, "hot_in")
    hot_out_value = finite(hot_out, "hot_out")
    cold_in_value = finite(cold_in, "cold_in")
    cold_out_value = finite(cold_out, "cold_out")
    d_t1 = hot_in_value - cold_out_value
    d_t2 = hot_out_value - cold_in_value
    if d_t1 <= 0 or d_t2 <= 0:
        raise ValueError(
            f"countercurrent temperature approaches must be positive: {d_t1}, {d_t2}"
        )
    if math.isclose(d_t1, d_t2, rel_tol=1e-12, abs_tol=1e-12):
        lmtd = (d_t1 + d_t2) / 2.0
    else:
        lmtd = (d_t1 - d_t2) / math.log(d_t1 / d_t2)
    if not math.isfinite(lmtd):
        raise ValueError("LMTD is not finite")
    return {
        "dT1": d_t1,
        "dT2": d_t2,
        "MIN_TAPP": min(d_t1, d_t2),
        "LMTD": lmtd,
    }


_DESIGN_SPEC_ROW_RE = re.compile(
    r"^\s*(?P<id>\S+)\s+(?P<error>\S+)\s+(?P<tolerance>\S+)\s+"
    r"(?P<err_tol>\S+)\s+(?P<variable>\S+)\s+(?P<marker>\S+)\s+(?P<solver>\S+)\s*$"
)
_DESIGN_SPEC_SECTION_END_RE = re.compile(
    r"^\s*(?:TEAR\s+STREAM\s+SUMMARY|DESIGN-SPEC\s*:|CONVERGENCE\s+BLOCK\s*:)",
    re.IGNORECASE,
)


def _fortran_float(token: str) -> float:
    value = float(token.replace("D", "E").replace("d", "e"))
    if not math.isfinite(value):
        raise ValueError(f"non-finite report number: {token}")
    return value


_HEATX_BLOCK_RE = re.compile(
    r"^\s*BLOCK:\s+(?P<id>\S+)\s+MODEL:\s+(?P<model>\S+)(?:\s+\(CONTINUED\))?\s*$",
    re.IGNORECASE,
)
_HEATX_LMTD_RE = re.compile(
    r"^\s*LMTD\s*\(CORRECTED\)\s+(?P<unit>\S+)\s+(?P<value>\S+)\s*$",
    re.IGNORECASE,
)
_HEATX_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)"
    r"(?:[DdEe][-+]?\d+)?(?![A-Za-z0-9_.])"
)
_HEATX_HOT_LABEL_RE = re.compile(r"\bHOT\s+IN\b.*\bHOT\s+OUT\b", re.IGNORECASE)
_HEATX_COLD_LABEL_RE = re.compile(r"\bCOLD\s*OUT\b.*\bCOLD\s*IN\b", re.IGNORECASE)


def _heatx_error(result: dict[str, Any], block: dict[str, Any], message: str) -> None:
    detail = f"{block['id']}: {message}"
    block["errors"].append(detail)
    result["errors"].append(detail)


def _heatx_number_row(line: str) -> list[float] | None:
    matches = list(_HEATX_NUMBER_RE.finditer(line))
    if not matches or _HEATX_NUMBER_RE.sub("", line).strip(" |\t\r\n"):
        return None
    return [_fortran_float(match.group(0).replace(",", "")) for match in matches]


def _finish_heatx_zone(
    result: dict[str, Any],
    block: dict[str, Any],
    zone: dict[str, Any] | None,
) -> None:
    if zone is None:
        return
    hot = zone.get("hot")
    cold = zone.get("cold")
    if not hot or not cold:
        _heatx_error(result, block, "zone temperature profile is incomplete")
        return
    if len(hot) != len(cold) or len(hot) < 2:
        _heatx_error(result, block, "zone hot/cold temperature counts do not match")
        return
    if (
        len(hot) != zone.get("hot_bars")
        or len(cold) != zone.get("cold_bars")
        or zone.get("hot_bars") != zone.get("hot_label_bars")
        or zone.get("cold_bars") != zone.get("cold_label_bars")
    ):
        _heatx_error(result, block, "zone temperature cells are missing or misaligned")
        return
    approaches = [hot_value - cold_value for hot_value, cold_value in zip(hot, cold)]
    block["zone_profile"] = {
        "hot_temperatures": hot,
        "cold_temperatures": cold,
        "approaches": approaches,
        "alignment": "report_columns",
        "cold_display_direction": "COLDOUT_TO_COLDIN",
    }
    min_approach = min(approaches)
    block["min_tapproach"] = {"value": min_approach, "unit": None}
    if min_approach <= 0:
        _heatx_error(result, block, "internal zone minimum approach must be positive")


def parse_heatx_report(path: str | Path | None) -> dict[str, Any]:
    """Parse native HeatX LMTD and aligned zone approaches from one current report."""
    result: dict[str, Any] = {
        "status": "NO_REPORT",
        "path": str(path) if path is not None else None,
        "blocks": {},
        "errors": [],
    }
    if path is None:
        return result
    path = Path(path)
    if not path.is_file():
        return result
    data = path.read_bytes()
    if not data:
        result["status"] = "EMPTY_REPORT"
        return result
    text, encoding = decode_history(data)
    result["encoding"] = encoding
    if not text.strip():
        result["status"] = "EMPTY_REPORT"
        return result

    current = None
    zone = None
    for line in text.splitlines():
        block_match = _HEATX_BLOCK_RE.match(line)
        if block_match:
            if current is not None:
                _finish_heatx_zone(result, current, zone)
            zone = None
            current = None
            if block_match.group("model").upper() == "HEATX":
                block_id = block_match.group("id")
                key = block_id.casefold()
                current = result["blocks"].setdefault(
                    key,
                    {
                        "id": block_id,
                        "lmtd": None,
                        "min_tapproach": None,
                        "zone_profile": None,
                        "errors": [],
                    },
                )
            continue
        if current is None:
            continue

        lmtd_match = _HEATX_LMTD_RE.match(line)
        if lmtd_match:
            if current["lmtd"] is not None:
                _heatx_error(result, current, "duplicate native corrected LMTD")
                continue
            try:
                value = _fortran_float(lmtd_match.group("value").replace(",", ""))
            except (ValueError, OverflowError) as exc:
                _heatx_error(result, current, f"invalid native corrected LMTD: {exc}")
                continue
            current["lmtd"] = {
                "value": value,
                "unit": lmtd_match.group("unit"),
                "line": line.strip(),
            }
            continue

        upper = line.strip().upper()
        if "TEMPERATURE LEAVING EACH ZONE" in upper:
            if zone is not None or current["zone_profile"] is not None:
                _heatx_error(result, current, "duplicate zone temperature profile")
                zone = None
            else:
                zone = {"stage": "hot_label"}
            continue
        if zone is None:
            continue
        if "ZONE HEAT TRANSFER AND AREA" in upper:
            _finish_heatx_zone(result, current, zone)
            zone = None
            continue

        stage = zone["stage"]
        try:
            values = _heatx_number_row(line)
        except (ValueError, OverflowError) as exc:
            _heatx_error(result, current, f"invalid zone temperature: {exc}")
            zone = None
            continue
        if stage == "hot_label":
            if _HEATX_HOT_LABEL_RE.search(line):
                zone["hot_label_bars"] = line.count("|")
                zone["stage"] = "hot_values"
        elif stage == "hot_values":
            if _HEATX_COLD_LABEL_RE.search(line):
                _heatx_error(result, current, "zone hot temperature row is missing")
                zone = None
            elif values is not None:
                zone["hot"] = values
                zone["hot_bars"] = line.count("|")
                zone["stage"] = "cold_label"
        elif stage == "cold_label":
            if _HEATX_COLD_LABEL_RE.search(line):
                zone["cold_label_bars"] = line.count("|")
                zone["stage"] = "cold_values"
        elif stage == "cold_values" and values is not None:
            zone["cold"] = values
            zone["cold_bars"] = line.count("|")
            _finish_heatx_zone(result, current, zone)
            zone = None

    if current is not None:
        _finish_heatx_zone(result, current, zone)
    for block in result["blocks"].values():
        if block["lmtd"] is None:
            _heatx_error(result, block, "native corrected LMTD is missing")
        elif block["lmtd"]["value"] <= 0:
            _heatx_error(result, block, "native corrected LMTD must be positive")
        if block["min_tapproach"] is None:
            _heatx_error(result, block, "internal zone minimum approach is missing")
        elif block["lmtd"] is not None:
            block["min_tapproach"]["unit"] = block["lmtd"]["unit"]
        block["status"] = "PARSE_ERRORS" if block["errors"] else "OK"

    if not result["blocks"]:
        result["status"] = "HEATX_NOT_FOUND"
    elif result["errors"]:
        result["status"] = "PARSE_ERRORS"
    else:
        result["status"] = "OK"
    return result


def parse_design_spec_report(path: str | Path | None) -> dict[str, Any]:
    """Parse DESIGN-SPEC SUMMARY rows from one current exported report."""
    result: dict[str, Any] = {
        "status": "NO_REPORT",
        "path": str(path) if path is not None else None,
        "design_specs": {},
        "errors": [],
    }
    if path is None:
        return result
    path = Path(path)
    if not path.is_file():
        return result
    data = path.read_bytes()
    if not data:
        result["status"] = "EMPTY_REPORT"
        return result
    text, encoding = decode_history(data)
    result["encoding"] = encoding
    if not text.strip():
        result["status"] = "EMPTY_REPORT"
        return result

    in_summary = False
    summary_found = False
    for line in text.splitlines():
        upper = line.strip().upper()
        if "DESIGN-SPEC SUMMARY" in upper:
            in_summary = True
            summary_found = True
            continue
        if not in_summary:
            continue
        if _DESIGN_SPEC_SECTION_END_RE.search(line):
            in_summary = False
            continue
        match = _DESIGN_SPEC_ROW_RE.match(line)
        if match is None:
            continue
        fields = match.groupdict()
        if fields["id"].upper() == "SPEC" or not any(
            char.isalnum() for char in fields["id"]
        ):
            continue
        try:
            error = _fortran_float(fields["error"])
            tolerance = _fortran_float(fields["tolerance"])
            err_tol = _fortran_float(fields["err_tol"])
            variable = _fortran_float(fields["variable"])
        except (ValueError, OverflowError) as exc:
            result["errors"].append(f"{fields['id']}: {exc}; line={line.strip()}")
            continue
        key = fields["id"].casefold()
        if key in result["design_specs"]:
            result["errors"].append(f"duplicate design-spec id: {fields['id']}")
            continue
        result["design_specs"][key] = {
            "id": fields["id"],
            "error": error,
            "tolerance": tolerance,
            "err_tol": err_tol,
            "variable": variable,
            "marker": fields["marker"],
            "solver": fields["solver"],
            "converged": fields["marker"] == "#",
            "line": line.strip(),
        }
    if result["errors"]:
        result["status"] = "PARSE_ERRORS"
    elif not summary_found:
        result["status"] = "SUMMARY_NOT_FOUND"
    else:
        result["status"] = "OK"
    return result


def write_run_summary(path: Path, payload: dict[str, Any]) -> None:
    """Write deterministic, standards-compliant UTF-8 JSON."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )
