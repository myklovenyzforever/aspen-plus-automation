"""Check Aspen Plus input files for known translation and modeling pitfalls."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from itertools import groupby, pairwise
from pathlib import Path
import re
import sys
from typing import Iterator

from block_registry import ACTIVITY_METHODS as _ACTIVITY_METHODS, CUBIC_METHODS as _CUBIC_METHODS


@dataclass(frozen=True)
class InpLintIssue:
    code: str
    line: int
    message: str


@dataclass(frozen=True)
class _Line:
    number: int
    indent: int
    tokens: tuple[str, ...]


_TOKEN = re.compile(r'''"(?:[^"]|"")*"|'(?:[^']|'')*'|;.*|<[^<>]+>|[=/&]|[^\s=/&<>;'\"]+''')
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[ED][+-]?[0-9]+)?")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_FLOW_KEYS = {"MOLE-FLOW", "MASS-FLOW", "STDVOL-FLOW"}
_STREAM_STATE_KEYS = {"TEMP", "PRES", "VFRAC"}
_DROP_KEYS = {"DP-STAGE", "DP-COL"}
_PRESSURE_UNITS = {"BAR", "KPA", "MPA", "PSI", "ATM"}
_VARY_KEYS = {
    "MOLE-B", "MOLE-D", "MASS-D", "MASS-B", "MOLE-RR", "MASS-RR",
    "MOLE-BR", "MASS-BR", "D:F", "B:F", "Q1", "QN",
}
_COLUMN_OPERATING_SPECS = _VARY_KEYS
_CALCULATOR_SENTENCES = {"DEFINE", "READ-VARS", "WRITE-VARS"}
_CALCULATOR_SKELETON = {"DATABANKS", "SOLVE"}
_SECONDARY_METHODS = _ACTIVITY_METHODS | {"PENG-ROB", "SRK"}
# DATABANKS, SOLVE, HENRY-COMPS and PROPERTIES keep their indentation scope.
_PARAGRAPH_HEADERS = {
    "BLOCK", "CALCULATOR", "COMPONENTS", "CONV-OPTIONS", "CONVERGENCE",
    "CHEMISTRY", "DEF-STREAMS", "DESIGN-SPEC", "EO-CONV-OPTI", "FLOWSHEET", "HENRY-COMPS",
    "IN-UNITS", "OUT-UNITS", "PROP-SOURCES", "STREAM", "TITLE", "PSEUDOS", "ASSAY", "BLEND",
    "REACTIONS",
}
# These sentences can occur at the paragraph's indentation, especially F records
# (embedded Fortran). TEAR at the header indentation starts its own paragraph.
_UNINDENTED_SENTENCES = {
    "BROYDEN", "CHEMISTRY", "COLD-SIDE", "COL-CONFIG", "COL-SPECS", "COMPS", "COOLER",
    "EXECUTE", "F", "FEEDS", "FLASH", "FORTRAN", "FRAC", "HOT-SIDE", "L2-COMPS",
    "MASS-FLOW", "MASS-FRAC", "MOLE-FLOW", "MOLE-FRAC", "PARAM", "PENG-ROB",
    "P-SPEC", "PRODUCTS", "REACTIONS", "SPEC", "STOIC", "SUBSTREAM",
    "UNIQUAC", "VARY", "WEGSTEIN", "HOLD-UP", "REAC-STAGES", "ASSAY-DATA",
    "DIST-CURVE", "GRAV-CURVE", "LIGHT-ENDS", "CUT-RANGES", "ASSAYS", "PC-CALC", "PC-DEF",
    "FURNACE", "PUMPAROUND", "STRIPPER", "DSPEC", "PSEUDO-STREA", "CONNECT-STRE",
    *_CALCULATOR_SENTENCES,
}


def _physical_lines(text: str) -> Iterator[_Line]:
    for number, raw in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        stripped = raw.lstrip()
        tokens = _TOKEN.findall(stripped.upper())
        if tokens and tokens[-1].startswith(";"):
            tokens.pop()
        if tokens:
            padding = raw[:len(raw) - len(stripped)]
            yield _Line(number, len(padding.expandtabs()), tuple(tokens))


def _logical_lines(lines: list[_Line]) -> Iterator[_Line]:
    pending: list[str] = []
    start = indent = 0
    for line in lines:
        if not pending:
            start = line.number
            indent = line.indent
        continued = line.tokens[-1] == "&"
        pending.extend(line.tokens[:-1] if continued else line.tokens)
        if not continued:
            yield _Line(start, indent, tuple(pending))
            pending.clear()
    if pending:
        yield _Line(start, indent, tuple(pending))


def _paragraphs(lines: list[_Line]) -> Iterator[list[_Line]]:
    paragraph: list[_Line] = []
    for line in lines:
        keyword = line.tokens[0]
        if paragraph and (
            (keyword in _PARAGRAPH_HEADERS and (keyword != "REACTIONS" or line.indent == 0))
            or (line.indent <= paragraph[0].indent and keyword not in _UNINDENTED_SENTENCES)
        ):
            yield paragraph
            paragraph = []
        paragraph.append(line)
    if paragraph:
        yield paragraph


def _sentences(paragraph: list[_Line], header_fields: int) -> Iterator[_Line]:
    header = paragraph[0]
    if len(header.tokens) > header_fields:
        yield _Line(header.number, header.indent, header.tokens[header_fields:])
    yield from paragraph[1:]


def _assignments(line: _Line) -> Iterator[tuple[str, str, str]]:
    tokens = line.tokens
    for index in range(1, len(tokens) - 1):
        if tokens[index] == "=":
            tag = tokens[index + 2] if index + 2 < len(tokens) else ""
            unit = tag[1:-1].strip() if tag.startswith("<") else ""
            yield tokens[index - 1], tokens[index + 1], unit


def _lint_stream(paragraph: list[_Line], check_flow_units: bool) -> Iterator[InpLintIssue]:
    state_fields: dict[str, int] = {}
    for line in _sentences(paragraph, 2):
        if line.tokens[:2] != ("SUBSTREAM", "MIXED"):
            continue
        for key, value, tag in _assignments(line):
            if key in _STREAM_STATE_KEYS:
                state_fields.setdefault(key, line.number)
            if check_flow_units and key in _FLOW_KEYS and _NUMBER.fullmatch(value) and not tag:
                yield InpLintIssue("INP001", line.number, f"{key} needs a flow override or an inline unit")
    if _STREAM_STATE_KEYS <= state_fields.keys():
        yield InpLintIssue(
            "INP010", max(state_fields.values()),
            "SUBSTREAM MIXED can specify at most two of TEMP, PRES, and VFRAC",
        )


def _has_stage_one_feed(line: _Line) -> bool:
    for separator, tokens in groupby(line.tokens[1:], key=lambda token: token == "/"):
        record = tuple(tokens)
        if not separator and len(record) >= 2:
            stage = record[1]
            if _INTEGER.fullmatch(stage) and int(stage) == 1:
                return True
    return False


def _lint_radfrac(header: _Line, sentences: list[_Line]) -> Iterator[InpLintIssue]:
    disabled = {
        key
        for line in sentences for key, value, _ in _assignments(line)
        if key in {"CONDENSER", "REBOILER"} and value == "NONE"
    }
    if "CONDENSER" in disabled and not any(line.tokens[0] == "FEEDS" and _has_stage_one_feed(line) for line in sentences):
        yield InpLintIssue(
            "INP006", header.number,
            f"RADFRAC {header.tokens[1]} with CONDENSER=NONE needs a stage-1 feed",
        )
    guesses: set[str] = set()
    for line in sentences:
        if line.tokens[0] != "COL-SPECS":
            continue
        specs = list(_assignments(line))
        guesses.update(key for key, value, _ in specs if _NUMBER.fullmatch(value))
        forbidden = _COLUMN_OPERATING_SPECS & {key for key, _, _ in specs}
        if disabled == {"CONDENSER", "REBOILER"} and forbidden:
            yield InpLintIssue(
                "INP013", line.number,
                "RADFRAC with CONDENSER=NONE and REBOILER=NONE has no operating degrees of freedom. "
                f"Remove {', '.join(sorted(forbidden))} from COL-SPECS",
            )
    for line in sentences:
        if len(line.tokens) >= 3 and line.tokens[0] == "VARY" and _INTEGER.fullmatch(line.tokens[1]):
            variable = line.tokens[2]
            if variable in _VARY_KEYS and variable not in guesses:
                yield InpLintIssue("INP007", line.number, f"VARY {variable} needs an initial value in COL-SPECS")


def _number(value: str) -> float | None:
    return float(value) if _NUMBER.fullmatch(value) else None


def _pressure_bar(value: str, unit: str) -> float | None:
    number = _number(value)
    if number is None:
        return None
    factors = {"": 1.0, "BAR": 1.0, "KPA": 0.01, "MPA": 10.0, "ATM": 1.01325, "PSI": 0.0689475729}
    factor = factors.get(unit.upper())
    return number * factor if factor is not None else None


def _lint_dstwu(header: _Line, sentences: list[_Line]) -> Iterator[InpLintIssue]:
    values = {key: (value, unit) for line in sentences for key, value, unit in _assignments(line)}
    required = {"LIGHTKEY", "RECOVL", "HEAVYKEY", "RECOVH", "PTOP", "PBOT"}
    missing = sorted(required - set(values))
    if missing:
        yield InpLintIssue("INP016", header.number, f"DSTWU requires {', '.join(missing)}")
    if ("NSTAGE" in values) == ("RR" in values):
        yield InpLintIssue("INP016", header.number, "DSTWU requires exactly one of NSTAGE or RR")
    if "NSTAGE" in values:
        raw_nstage = values["NSTAGE"][0]
        if not _INTEGER.fullmatch(raw_nstage) or int(raw_nstage) < 2:
            yield InpLintIssue("INP016", header.number, "DSTWU NSTAGE must be an integer >= 2")
    if "RR" in values:
        reflux = _number(values["RR"][0])
        if reflux is not None and -1 <= reflux <= 0:
            yield InpLintIssue("INP016", header.number, "DSTWU RR must be > 0 or < -1")
    if "PTOP" in values and "PBOT" in values:
        ptop = _pressure_bar(*values["PTOP"])
        pbot = _pressure_bar(*values["PBOT"])
        if ptop is not None and pbot is not None and ptop > pbot:
            yield InpLintIssue("INP016", header.number, "DSTWU PTOP must not exceed PBOT")
    recover_l = _number(values["RECOVL"][0]) if "RECOVL" in values else None
    recover_h = _number(values["RECOVH"][0]) if "RECOVH" in values else None
    if recover_l is not None and not 0 < recover_l < 1:
        yield InpLintIssue("INP016", header.number, "DSTWU RECOVL must be between 0 and 1")
    if recover_h is not None and (not 0 <= recover_h < 1 or (recover_l is not None and recover_h >= recover_l)):
        yield InpLintIssue("INP016", header.number, "DSTWU RECOVH must satisfy 0 <= RECOVH < RECOVL")


def _lint_distl(header: _Line, sentences: list[_Line]) -> Iterator[InpLintIssue]:
    values = {key: (value, unit) for line in sentences for key, value, unit in _assignments(line)}
    required = {"NSTAGE", "FEED-LOC", "RR", "PTOP", "PBOT", "D:F"}
    missing = sorted(required - set(values))
    if missing:
        yield InpLintIssue("INP017", header.number, f"DISTL requires {', '.join(missing)}")
    if "NSTAGE" in values:
        raw_nstage = values["NSTAGE"][0]
        if not _INTEGER.fullmatch(raw_nstage) or int(raw_nstage) < 3:
            yield InpLintIssue("INP017", header.number, "DISTL NSTAGE must be an integer >= 3")
    if "FEED-LOC" in values and not _INTEGER.fullmatch(values["FEED-LOC"][0]):
        yield InpLintIssue("INP017", header.number, "DISTL FEED-LOC must be an integer")
    nstage = _number(values["NSTAGE"][0]) if "NSTAGE" in values else None
    feed_loc = _number(values["FEED-LOC"][0]) if "FEED-LOC" in values else None
    if feed_loc is not None and nstage is not None and not 1 < feed_loc < nstage:
        yield InpLintIssue("INP017", header.number, "DISTL FEED-LOC must satisfy 1 < FEED-LOC < NSTAGE")
    if "RR" in values:
        reflux = _number(values["RR"][0])
        if reflux is not None and reflux <= 0:
            yield InpLintIssue("INP017", header.number, "DISTL RR must be > 0")
    if "D:F" in values:
        ratio = _number(values["D:F"][0])
        if ratio is not None and not 0 < ratio < 1:
            yield InpLintIssue("INP017", header.number, "DISTL D:F must be between 0 and 1")
    if "PTOP" in values and "PBOT" in values:
        ptop = _pressure_bar(*values["PTOP"])
        pbot = _pressure_bar(*values["PBOT"])
        if ptop is not None and pbot is not None and ptop > pbot:
            yield InpLintIssue("INP017", header.number, "DISTL PTOP must not exceed PBOT")


def _has_furnace_feed(line: _Line) -> bool:
    if line.tokens[0] != "FEEDS":
        return False
    for separator, tokens in groupby(line.tokens[1:], key=lambda token: token == "/"):
        record = tuple(tokens)
        if separator:
            continue
        if any(token == "FURNACE" for token in record[2:]):
            return True
        if any(key in {"FEED-CONVEN", "CONVEN"} and value == "FURNACE" for key, value, _ in _assignments(_Line(line.number, line.indent, ("FEEDS", *record)))):
            return True
    return False


def _lint_petrofrac(header: _Line, sentences: list[_Line]) -> Iterator[InpLintIssue]:
    values = {key: value for line in sentences for key, value, _ in _assignments(line)}
    nstage = _number(values.get("NSTAGE", ""))
    has_furnace = any(line.tokens[0] == "FURNACE" for line in sentences)
    furnace_feed = any(_has_furnace_feed(line) for line in sentences)
    if has_furnace != furnace_feed:
        yield InpLintIssue(
            "INP018", header.number,
            "PETROFRAC FURNACE clause and FURNACE feed convention must be used together",
        )

    def check_stage(stage: str, line: _Line, label: str) -> None:
        number = _number(stage)
        if nstage is not None and number is not None and not 1 <= number <= nstage:
            yield InpLintIssue("INP018", line.number, f"PETROFRAC {label} {stage} is outside 1..NSTAGE")

    for line in sentences:
        keyword = line.tokens[0]
        if keyword in {"FEEDS", "PRODUCTS"}:
            for separator, tokens in groupby(line.tokens[1:], key=lambda token: token == "/"):
                record = tuple(tokens)
                if not separator and len(record) >= 2 and _INTEGER.fullmatch(record[1]):
                    yield from check_stage(record[1], line, keyword)
        elif keyword == "P-SPEC" and len(line.tokens) >= 2:
            yield from check_stage(line.tokens[1], line, "P-SPEC")
        elif keyword == "PUMPAROUND":
            assignments = list(_assignments(line))
            for key, value, _ in assignments:
                if key in {"DRAW", "RETURN", "LDRAW", "VRETURN", "LRETURN", "STAGE"}:
                    yield from check_stage(value, line, key)
            duty = any(key in {"PA-DUTY", "DUTY"} for key, _, _ in assignments)
            temp = any(key in {"PA-TEMP", "TEMP"} for key, _, _ in assignments)
            if duty == temp:
                yield InpLintIssue(
                    "INP018", line.number,
                    "PETROFRAC PUMPAROUND requires exactly one of PA-DUTY/PA-TEMP or DUTY/TEMP",
                )
        elif keyword == "STRIPPER":
            for key, value, _ in _assignments(line):
                if key in {"LDRAW", "VRETURN", "LRETURN"}:
                    yield from check_stage(value, line, key)
        elif keyword == "DSPEC":
            for key, value, _ in _assignments(line):
                if key == "STAGE":
                    yield from check_stage(value, line, "DSPEC STAGE")


def _lint_multifrac(header: _Line, sentences: list[_Line]) -> Iterator[InpLintIssue]:
    forbidden = {"PSEUDO-STREAM", "CONNECT", "CONNECT-STREAM"}
    values = {key: value for line in sentences for key, value, _ in _assignments(line)}
    ncol = _number(values.get("NCOL", ""))
    column_stages: dict[int, float] = {}
    for line in sentences:
        assignments = list(_assignments(line))
        misused = line.tokens[0] if line.tokens[0] in forbidden else next(
            (key for key, _, _ in assignments if key in forbidden), None,
        )
        if misused is not None:
            yield InpLintIssue(
                "INP019", line.number,
                f"MULTIFRAC uses native V15 12-character keywords PSEUDO-STREA and CONNECT-STRE, not {misused}",
            )
        if line.tokens[0] == "COL-SPECS":
            mapping = {key: value for key, value, _ in assignments}
            if "COLSP-COL" in mapping and "COLSP-NSTAGE" in mapping:
                column = _number(mapping["COLSP-COL"])
                stages = _number(mapping["COLSP-NSTAGE"])
                if column is not None and stages is not None and column.is_integer() and stages.is_integer():
                    column_stages[int(column)] = stages

    def check_column(value: str, line: _Line, label: str) -> int | None:
        number = _number(value)
        if ncol is not None and number is not None and not 1 <= number <= ncol:
            yield InpLintIssue("INP019", line.number, f"MULTIFRAC {label} {value} is outside 1..NCOL")
        return int(number) if number is not None and number.is_integer() else None

    def check_stage(value: str, column: int | None, line: _Line, label: str) -> None:
        number = _number(value)
        limit = column_stages.get(column) if column is not None else None
        if limit is not None and number is not None and not 1 <= number <= limit:
            yield InpLintIssue("INP019", line.number, f"MULTIFRAC {label} {value} exceeds COLSP-NSTAGE={limit:g}")

    for line in sentences:
        keyword = line.tokens[0]
        assignments = list(_assignments(line))
        mapping = {key: value for key, value, _ in assignments}
        if keyword == "COL-CONFIG":
            if "CC-COL" in mapping:
                yield from check_column(mapping["CC-COL"], line, "CC-COL")
        elif keyword == "COL-SPECS":
            if "COLSP-COL" in mapping:
                yield from check_column(mapping["COLSP-COL"], line, "COLSP-COL")
        elif keyword in {"FEEDS", "PRODUCTS"}:
            for separator, tokens in groupby(line.tokens[1:], key=lambda token: token == "/"):
                record = tuple(tokens)
                if separator or len(record) < 3:
                    continue
                column = yield from check_column(record[1], line, keyword)
                yield from check_stage(record[2], column, line, keyword)
        elif keyword == "CONNECT-STRE":
            source_value = mapping.get("SOURCE-COL", mapping.get("SC"))
            dest_value = mapping.get("DEST-COL", mapping.get("DC"))
            source_stage = mapping.get("SOURCE-STAGE", mapping.get("SS"))
            dest_stage = mapping.get("DEST-STAGE", mapping.get("DS"))
            source = yield from check_column(source_value, line, "SOURCE-COL") if source_value is not None else None
            dest = yield from check_column(dest_value, line, "DEST-COL") if dest_value is not None else None
            if source_stage is not None:
                yield from check_stage(source_stage, source, line, "SOURCE-STAGE")
            if dest_stage is not None:
                yield from check_stage(dest_stage, dest, line, "DEST-STAGE")
            if "TEMP" in mapping:
                yield InpLintIssue("INP019", line.number, "CONNECT-STRE uses CS-TEMP=, not bare TEMP=")
            if "PHASE" in mapping:
                yield InpLintIssue("INP019", line.number, "CONNECT-STRE uses CS-PHASE=, not bare PHASE=")
        elif keyword == "P-SPEC" and len(line.tokens) >= 3:
            column = yield from check_column(line.tokens[1], line, "P-SPEC column")
            yield from check_stage(line.tokens[2], column, line, "P-SPEC stage")


def _stage_range(line: _Line, first_key: str, second_key: str) -> tuple[int, int] | None:
    if len(line.tokens) >= 3 and _INTEGER.fullmatch(line.tokens[1]) and _INTEGER.fullmatch(line.tokens[2]):
        return int(line.tokens[1]), int(line.tokens[2])
    mapping = {key: value for key, value, _ in _assignments(line)}
    first, second = _number(mapping.get(first_key, "")), _number(mapping.get(second_key, ""))
    if first is not None and second is not None and first.is_integer() and second.is_integer():
        return int(first), int(second)
    return None


def _is_kinetic_reacdist(paragraph: list[_Line]) -> bool:
    for line in _sentences(paragraph, 3):
        if line.tokens[0] == "RATE-CON":
            return True
        if line.tokens[0] == "REAC-DATA":
            assignments = {key: value.strip("\"'") for key, value, _ in _assignments(line)}
            if assignments.get("REACTYPE") == "KINETIC" or {"PRE-EXP", "ACT-ENERGY"} & set(assignments):
                return True
    return False


def _lint_radfrac_reactions(
    header: _Line, sentences: list[_Line], kinetic_sets: set[str],
) -> Iterator[InpLintIssue]:
    if any("HOLDUP" in line.tokens for line in sentences):
        yield InpLintIssue("INP020", header.number, "RADFRAC uses HOLD-UP, not HOLDUP")
    covered: set[int] = set()
    for line in sentences:
        if line.tokens[0] != "HOLD-UP":
            continue
        stages = _stage_range(line, "HOLD-STAGE1", "HOLD-STAGE2")
        if stages is not None:
            covered.update(range(stages[0], stages[1] + 1))
    for line in sentences:
        if line.tokens[0] != "REAC-STAGES":
            continue
        stages = _stage_range(line, "REAC-STAGE1", "REAC-STAGE2")
        mapping = {key: value for key, value, _ in _assignments(line)}
        reaction_id = mapping.get("REACID", line.tokens[3] if len(line.tokens) >= 4 else "").strip("\"'")
        if stages is not None and reaction_id in kinetic_sets:
            missing = sorted(set(range(stages[0], stages[1] + 1)) - covered)
            if missing:
                yield InpLintIssue(
                    "INP020", line.number,
                    f"RADFRAC kinetic REAC-STAGES {reaction_id} lacks HOLD-UP coverage for stages {missing}",
                )


def _lint_pseudos(
    paragraph: list[_Line], declared_pseudos: set[str],
) -> Iterator[InpLintIssue]:
    for line in paragraph[1:]:
        if line.tokens[0] == "PSEUDOS":
            continue
        assignments = list(_assignments(line))
        if line.tokens[0] == "PC-DEF":
            pseudo_id = next((value.strip("\"'") for key, value, _ in assignments if key == "PCID"), "")
        else:
            pseudo_id = line.tokens[0].strip("\"'")
        if not pseudo_id:
            yield InpLintIssue("INP021", line.number, "PSEUDOS PC-DEF requires PCID")
            continue
        if pseudo_id not in declared_pseudos:
            yield InpLintIssue(
                "INP021", line.number,
                f"PSEUDOS entry {pseudo_id} must also be declared in COMPONENTS with type PSEUDO",
            )
        if not any(key == "NBP" for key, _, _ in assignments):
            yield InpLintIssue("INP021", line.number, "PSEUDOS entries require NBP")


def _lint_assay(
    paragraph: list[_Line], declared_assays: set[str], has_components: bool,
) -> Iterator[InpLintIssue]:
    assay_id = paragraph[0].tokens[1].strip("\"'") if len(paragraph[0].tokens) >= 2 else ""
    if has_components and assay_id not in declared_assays:
        yield InpLintIssue(
            "INP021", paragraph[0].number,
            f"ASSAY {assay_id or '<missing>'} must be declared in COMPONENTS with type ASSAY",
        )
    for line in paragraph[1:]:
        if line.tokens[0] != "DIST-CURVE" or len(line.tokens) < 3:
            continue
        numbers = [number for token in line.tokens[2:] if (number := _number(token)) is not None]
        if len(numbers) < 4 or len(numbers) % 2:
            yield InpLintIssue("INP021", line.number, "ASSAY DIST-CURVE requires pct/temp pairs")
            continue
        pairs = list(zip(numbers[::2], numbers[1::2]))
        if any(current[0] <= previous[0] for previous, current in pairwise(pairs)):
            yield InpLintIssue("INP021", line.number, "ASSAY distillation percentages must be strictly increasing")
        if any(current[1] <= previous[1] for previous, current in pairwise(pairs)):
            yield InpLintIssue("INP021", line.number, "ASSAY distillation temperatures must be strictly increasing")


def _lint_blend(
    paragraph: list[_Line], declared_blends: set[str], defined_assays: set[str], has_components: bool,
) -> Iterator[InpLintIssue]:
    blend_id = paragraph[0].tokens[1].strip("\"'") if len(paragraph[0].tokens) >= 2 else ""
    if has_components and blend_id not in declared_blends:
        yield InpLintIssue(
            "INP021", paragraph[0].number,
            f"BLEND {blend_id or '<missing>'} must be declared in COMPONENTS with type BLEND",
        )
    for line in paragraph[1:]:
        if line.tokens[0] != "ASSAYS":
            continue
        for separator, tokens in groupby(line.tokens[1:], key=lambda token: token == "/"):
            record = tuple(tokens)
            if separator or not record:
                continue
            assay_id = record[0].strip("\"'")
            if assay_id not in defined_assays:
                yield InpLintIssue(
                    "INP021", line.number,
                    f"BLEND {blend_id or '<missing>'} ASSAYS references undefined assay {assay_id}",
                )


def _lint_property_section_ids(line: _Line) -> Iterator[InpLintIssue]:
    for method, section in pairwise(line.tokens):
        if (method, section) in {("PENG-ROB", "PR"), ("UNIQUAC", "UN")}:
            yield InpLintIssue("INP003", line.number, f"remove section ID {section} after {method} (SECPO.6)")


def _lint_block(
    paragraph: list[_Line], flash3_cubic_method: str | None, kinetic_sets: set[str],
) -> Iterator[InpLintIssue]:
    header = paragraph[0]
    block_type = header.tokens[2]
    sentences = list(_sentences(paragraph, 3))
    for line in sentences:
        if line.tokens[0] == "PROPERTIES":
            yield from _lint_property_section_ids(line)
    if block_type == "FSPLIT":
        for line in sentences:
            if line.tokens[0] == "PARAM" and "FRAC" in line.tokens[1:]:
                yield InpLintIssue(
                    "INP002", line.number,
                    "FSPLIT needs FRAC <stream> <val> or MOLE-FLOW <stream> <val>",
                )
    elif block_type == "RADFRAC":
        yield from _lint_radfrac(header, sentences)
        yield from _lint_radfrac_reactions(header, sentences, kinetic_sets)
    elif block_type == "DSTWU":
        yield from _lint_dstwu(header, sentences)
    elif block_type == "DISTL":
        yield from _lint_distl(header, sentences)
    elif block_type == "PETROFRAC":
        yield from _lint_petrofrac(header, sentences)
    elif block_type == "MULTIFRAC":
        yield from _lint_multifrac(header, sentences)
    elif block_type == "RPLUG":
        for line in sentences:
            for key, value, _ in _assignments(line):
                if key == "NTUBE" and _INTEGER.fullmatch(value) and int(value) < 2:
                    yield InpLintIssue("INP008", line.number, "RPLUG NTUBE must be at least 2")
    elif block_type in {"FLASH3", "DECANTER"} and flash3_cubic_method and not any(
        len(line.tokens) > 1 and line.tokens[0] == "PROPERTIES" and line.tokens[1] in _ACTIVITY_METHODS
        for line in sentences
    ):
        yield InpLintIssue(
            "INP014", header.number,
            f"{block_type} {header.tokens[1]} inherits {flash3_cubic_method}. "
            "Use a block-level activity-coefficient PROPERTIES override",
        )


def _lint_calculator(paragraph: list[_Line], missing_skeleton: list[str]) -> Iterator[InpLintIssue]:
    header = paragraph[0]
    identifier = header.tokens[1]
    sentences = list(_sentences(paragraph, 2))
    missing = sorted(_CALCULATOR_SENTENCES - {line.tokens[0] for line in sentences})
    problems = []
    if len(identifier.strip("\"'")) > 8:
        problems.append("an ID exceeding 8 characters")
    if missing:
        problems.append(f"missing statements ({', '.join(missing)})")
    if problems:
        yield InpLintIssue("INP009", header.number, f"CALCULATOR {identifier} has {' and '.join(problems)}")
    if missing_skeleton:
        yield InpLintIssue(
            "INP011", header.number,
            f"CALCULATOR {identifier} needs top-level {' and '.join(missing_skeleton)} (V15 translator 2041)",
        )
    for line in sentences:
        if line.tokens[0] == "FORTRAN":
            yield InpLintIssue("INP011", line.number, "Use column-1 F records for CALCULATOR Fortran (V15 translator 2041)")


def _lint_henry_comps(paragraph: list[_Line]) -> Iterator[InpLintIssue]:
    header = paragraph[0]
    if len(header.tokens) < 3 or header.tokens[2] in {"/", "=", "COMPS"}:
        yield InpLintIssue("INP012", header.number, "HENRY-COMPS needs a set ID and at least one component in its header")
    elif "COMPS" in header.tokens[2:]:
        yield InpLintIssue("INP012", header.number, "List components directly in the HENRY-COMPS header")
    else:
        for line in paragraph[1:]:
            if line.tokens[0] == "COMPS":
                yield InpLintIssue("INP012", line.number, "List components directly in the HENRY-COMPS header")


def _lint_property_continuations(lines: list[_Line]) -> Iterator[InpLintIssue]:
    property_header = None
    continued = False
    for line, following in pairwise(lines):
        if not continued:
            property_header = line if line.tokens[0] == "PROPERTIES" else None
        continued = line.tokens[-1] == "&"
        if (
            property_header is not None and line.tokens[-1] == "/"
            and following.indent > property_header.indent and following.tokens[0] in _SECONDARY_METHODS
        ):
            yield InpLintIssue("INP012", line.number, "Add & after / to continue PROPERTIES onto the secondary method")


def _flash3_cubic_method(paragraph: list[_Line]) -> str | None:
    sentences = list(_sentences(paragraph, 1))
    if not sentences or sentences[0].tokens[0] not in _CUBIC_METHODS:
        return None
    has_free_water = any(key == "FREE-WATER" for line in sentences for key, _, _ in _assignments(line))
    has_secondary_activity = any(
        separator == "/" and method in _ACTIVITY_METHODS
        for line in sentences for separator, method in pairwise(line.tokens)
    )
    if not has_free_water or has_secondary_activity:
        return sentences[0].tokens[0]
    return None


def _lint_calculator_section_order(paragraphs: list[list[_Line]]) -> Iterator[InpLintIssue]:
    positions = {
        paragraph[0].tokens[0]: index
        for index, paragraph in enumerate(paragraphs)
        if paragraph and paragraph[0].tokens
    }
    required = ("DATABANKS", "COMPONENTS", "PROPERTIES", "SOLVE", "FLOWSHEET")
    if not all(keyword in positions for keyword in required):
        return
    ordered = [positions[keyword] for keyword in required]
    if ordered != sorted(ordered):
        first = next(index for index in range(1, len(ordered)) if ordered[index] < ordered[index - 1])
        yield InpLintIssue(
            "INP015", paragraphs[positions[required[first]]][0].number,
            "Calculator deck section order must be DATABANKS, COMPONENTS, PROPERTIES, SOLVE, FLOWSHEET",
        )


def lint_inp_text(text: str, *, source: str = "<memory>") -> list[InpLintIssue]:
    """Return issues in source order with their 1-based line numbers."""
    if not isinstance(text, str):
        raise TypeError(f"{source} must be decoded INP text")
    physical = list(_physical_lines(text))
    lines = list(_logical_lines(physical))
    paragraphs = list(_paragraphs(lines))
    headers = {paragraph[0].tokens[0] for paragraph in paragraphs}
    missing_skeleton = sorted(_CALCULATOR_SKELETON - headers)
    properties = next((paragraph for paragraph in paragraphs if paragraph[0].tokens[0] == "PROPERTIES"), None)
    flash3_cubic_method = _flash3_cubic_method(properties) if properties else None
    units = next((line for line in lines if line.tokens[0] == "IN-UNITS"), None)
    unit_system = units.tokens[1] if units and len(units.tokens) > 1 else ""
    overrides = {key for key, _, _ in _assignments(units)} if units else set()
    check_flow_units = unit_system in {"SI", "ENG", "MET"} and not (_FLOW_KEYS & overrides)
    kinetic_sets = {
        paragraph[0].tokens[1].strip("\"'")
        for paragraph in paragraphs
        if len(paragraph[0].tokens) >= 3
        and paragraph[0].tokens[0] == "REACTIONS"
        and paragraph[0].tokens[2] == "REAC-DIST"
        and _is_kinetic_reacdist(paragraph)
    }
    component_paragraphs = [paragraph for paragraph in paragraphs if paragraph[0].tokens[0] == "COMPONENTS"]
    declared_pseudos = {
        line.tokens[0].strip("\"'")
        for paragraph in component_paragraphs
        for line in paragraph[1:]
        if line.tokens and "PSEUDO" in line.tokens
    }
    declared_assays = {
        line.tokens[0].strip("\"'")
        for paragraph in component_paragraphs
        for line in paragraph[1:]
        if line.tokens and "ASSAY" in line.tokens
    }
    declared_blends = {
        line.tokens[0].strip("\"'")
        for paragraph in component_paragraphs
        for line in paragraph[1:]
        if line.tokens and "BLEND" in line.tokens
    }
    defined_assays = {
        paragraph[0].tokens[1].strip("\"'")
        for paragraph in paragraphs
        if paragraph[0].tokens[0] == "ASSAY" and len(paragraph[0].tokens) >= 2
    }
    issues = list(_lint_property_continuations(physical))
    issues.extend(_lint_calculator_section_order(paragraphs))
    if unit_system == "SI" and "PDROP" not in overrides:
        for line in lines:
            for key, value, tag in _assignments(line):
                if key in _DROP_KEYS and _NUMBER.fullmatch(value) and tag not in _PRESSURE_UNITS:
                    issues.append(InpLintIssue("INP004", line.number, f"{key} needs PDROP= or an inline pressure unit"))
    for paragraph in paragraphs:
        header = paragraph[0]
        keyword = header.tokens[0]
        if keyword == "STREAM":
            issues.extend(_lint_stream(paragraph, check_flow_units))
        elif keyword == "BLOCK" and len(header.tokens) >= 3:
            issues.extend(_lint_block(paragraph, flash3_cubic_method, kinetic_sets))
        elif keyword == "PSEUDOS":
            issues.extend(_lint_pseudos(paragraph, declared_pseudos))
        elif keyword == "ASSAY":
            issues.extend(_lint_assay(paragraph, declared_assays, bool(component_paragraphs)))
        elif keyword == "BLEND":
            issues.extend(_lint_blend(paragraph, declared_blends, defined_assays, bool(component_paragraphs)))
        elif keyword == "PROPERTIES":
            for line in _sentences(paragraph, 1):
                issues.extend(_lint_property_section_ids(line))
        elif keyword == "CONV-OPTIONS":
            for line in _sentences(paragraph, 1):
                if line.tokens[0] == "TEAR":
                    issues.append(InpLintIssue("INP005", line.number, "place TEAR at top level or inside CONVERGENCE"))
        elif keyword == "CALCULATOR" and len(header.tokens) >= 2:
            issues.extend(_lint_calculator(paragraph, missing_skeleton))
        elif keyword == "HENRY-COMPS":
            issues.extend(_lint_henry_comps(paragraph))
    return sorted(issues, key=lambda issue: (issue.line, issue.code, issue.message))


def lint_inp_file(path: str | Path) -> list[InpLintIssue]:
    source = Path(path)
    data = source.read_bytes()
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    # Keywords are ASCII in both UTF-8 and legacy Aspen exports.
    return lint_inp_text(data.decode(encoding, errors="replace"), source=str(source))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="*", metavar="file_or_dir")
    args = parser.parse_args(argv)
    paths = args.paths or [Path(__file__).resolve().parents[1] / "assets"]
    failed = False
    for path in paths:
        if path.is_dir():
            files = sorted(p for p in path.rglob("*") if p.suffix.lower() == ".inp" and p.is_file())
        elif path.is_file() and path.suffix.lower() == ".inp":
            files = [path]
        else:
            print(f"{path}: expected an INP file or directory", file=sys.stderr)
            failed = True
            continue
        for file in files:
            try:
                issues = lint_inp_file(file)
            except OSError as exc:
                print(f"{file}: {exc}", file=sys.stderr)
                failed = True
                continue
            for issue in issues:
                print(f"{file}:{issue.line}: {issue.code}: {issue.message}")
                failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
