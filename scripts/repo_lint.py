"""Check the repository's Aspen, benchmark, delivery, and submission boundaries."""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tokenize
from typing import Iterator
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
SKILL = Path("scripts/aspen-plus-automation")
CONNECTION = SKILL / "scripts/aspen_connection.py"
TASK_ROOT = Path("tasks")
BENCHMARK_TASK = TASK_ROOT / "benchmark"
BENCHMARK_CASES = BENCHMARK_TASK / "cases"
BENCHMARK_HASHES = Path("scripts/config/benchmark_hashes.json")
SUBMISSION_FLOWSHEETS = TASK_ROOT / "deliverables" / "flowsheets"
_DISPATCH_NAMES = {"Dispatch", "DispatchEx", "EnsureDispatch", "CreateObject"}
_PROGID = r"(?i:Apwn\.Document(?:\.[0-9]+)*)"
_TEXT_DISPATCH = re.compile(
    rf"\b(?:{'|'.join(sorted(_DISPATCH_NAMES))})\s*\(\s*(?:\w+\s*=\s*)?(['\"]){_PROGID}\1"
)
DEFAULT_CONTRACT = {
    "task_root": TASK_ROOT.as_posix(),
    "excluded_dirs": [],
    "benchmark_task_glob": "benchmark",
    "benchmark_cases_subdir": "cases",
    "benchmark_manifest": "",
    "submission_task_glob": "deliverables",
    "submission_flowsheets_subdir": "flowsheets",
    "expected_routes": [],
    "phase6_real_fixtures": {},
}


def load_contract(root: str | Path) -> dict:
    project = Path(root)
    contract = dict(DEFAULT_CONTRACT)
    path = project / "scripts" / "config" / "repo_lint.json"
    if path.is_file():
        supplied = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(supplied, dict):
            raise ValueError("repository lint contract must be an object")
        contract.update(supplied)
    return contract


def _task_path(root: Path, contract: dict, glob_key: str) -> Path:
    task_root = root / str(contract["task_root"])
    default = str(contract[glob_key])
    candidate = task_root / default
    if candidate.exists() or not task_root.is_dir():
        return candidate
    matches = sorted(task_root.glob(default))
    return matches[0] if matches else candidate
_SUBMISSION_NAMES = ("manuscript*.docx", "supplementary*.docx", "cover*letter*.docx")
_AI_DECLARATION = re.compile(
    r"\b(?:declaration\s+of\s+generative\s+ai|ai\s*[-‑–]\s*assisted\s+technologies)\b", re.IGNORECASE,
)
_REFERENCE_LINK = re.compile(r"\]\(\s*(?:<(references/[^>\r\n]+)>|(references/[^\s)]+))")

sys.path.insert(0, str(ROOT / SKILL / "scripts"))
from inp_lint import lint_inp_file  # noqa: E402


@dataclass(frozen=True)
class RepoLintIssue:
    code: str
    path: str
    message: str
    line: int | None = None


def _files_by_directory(
    start: Path, *, exclude: frozenset[str] = frozenset(), skip: Path | None = None,
) -> Iterator[tuple[Path, list[Path]]]:
    for directory, children, files in os.walk(start, followlinks=False):
        parent = Path(directory)
        children[:] = sorted(name for name in children if name.casefold() not in exclude and parent / name != skip)
        yield parent, [parent / name for name in sorted(files)]


def _literal_string(node: ast.AST, names: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal_string(node.left, names), _literal_string(node.right, names)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts = [_literal_string(part, names) for part in node.values]
        if all(part is not None for part in parts):
            return "".join(part for part in parts if part is not None)
    return None


def _dispatch_lines(text: str, filename: str) -> Iterator[int]:
    try:
        tree = ast.parse(text, filename=filename)
    except SyntaxError:
        # Keep literal calls detectable in a file with unrelated syntax errors.
        for match in _TEXT_DISPATCH.finditer(text):
            start = text.rfind("\n", 0, match.start()) + 1
            if "#" not in text[start:match.start()]:
                yield text.count("\n", 0, match.start()) + 1
        return

    aliases = set(_DISPATCH_NAMES)
    assignments: dict[str, set[str | None]] = {}
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            aliases.update(alias.asname for alias in node.names if alias.asname and alias.name in _DISPATCH_NAMES)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault(target.id, set()).add(_literal_string(node.value, {}))
        elif isinstance(node, ast.Call):
            calls.append(node)

    literals = {name: next(iter(values)) for name, values in assignments.items() if len(values) == 1}
    names = {name: value for name, value in literals.items() if value is not None}
    for call in calls:
        func = call.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name not in aliases:
            continue
        if call.args:
            target = _literal_string(call.args[0], names)
        else:
            target = next((
                _literal_string(keyword.value, names) for keyword in call.keywords
                if keyword.arg in {"dispatch", "progid", "clsid", "clsid_or_progid"}
            ), None)
        if target and re.fullmatch(_PROGID, target):
            yield call.lineno


def _check_dispatch(root: Path) -> Iterator[RepoLintIssue]:
    contract = load_contract(root)
    excluded = frozenset({*contract["excluded_dirs"], "dist", "__pycache__"})
    for base in (root / "scripts", root / str(contract["task_root"])):
        for _, files in _files_by_directory(base, exclude=excluded, skip=root / "scripts/tests"):
            for path in files:
                relative = path.relative_to(root)
                if path.suffix.lower() != ".py" or relative == CONNECTION:
                    continue
                try:
                    with tokenize.open(path) as stream:
                        text = stream.read()
                except (OSError, SyntaxError, UnicodeError) as exc:
                    yield RepoLintIssue("REPO001", relative.as_posix(), f"could not inspect Python source: {exc}")
                    continue
                for line in sorted(set(_dispatch_lines(text, relative.as_posix()))):
                    yield RepoLintIssue("REPO001", relative.as_posix(), "open Apwn.Document through aspen_connection.py", line)


def _check_colocation(root: Path) -> Iterator[RepoLintIssue]:
    contract = load_contract(root)
    benchmark = _task_path(root, contract, "benchmark_task_glob")
    for relative in (Path("assets"), SKILL / "assets", benchmark):
        for _, files in _files_by_directory(root / relative):
            backup = next((p for p in files if p.suffix.lower() == ".bkp" and p.is_file()), None)
            if backup is None:
                continue
            for path in files:
                if path.suffix.lower() in {".inp", ".his", ".rep"} and path.is_file():
                    yield RepoLintIssue("REPO002", path.relative_to(root).as_posix(), f"shares a directory with {backup.name}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_benchmark(root: Path) -> Iterator[RepoLintIssue]:
    contract = load_contract(root)
    if not contract.get("benchmark_manifest"):
        return
    task = _task_path(root, contract, "benchmark_task_glob")
    cases = task / str(contract["benchmark_cases_subdir"])
    if not cases.exists():
        return
    if not cases.is_dir():
        yield RepoLintIssue("REPO003", BENCHMARK_CASES.as_posix(), "expected the benchmark directory")
        return
    manifest_path = root / str(contract["benchmark_manifest"])
    try:
        expected = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        yield RepoLintIssue("REPO003", manifest_path.relative_to(root).as_posix(), f"could not read the benchmark manifest: {exc}")
        return
    if not isinstance(expected, dict) or not expected or any(
        not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in expected.values()
    ):
        yield RepoLintIssue("REPO003", manifest_path.relative_to(root).as_posix(), "expected a non-empty path-to-SHA-256 manifest")
        return

    actual = {
        path.relative_to(root).as_posix(): path
        for _, files in _files_by_directory(cases)
        for path in files if path.is_file()
    }
    for relative in sorted(expected.keys() - actual.keys()):
        yield RepoLintIssue("REPO003", relative, "benchmark file is missing")
    for relative in sorted(actual.keys() - expected.keys()):
        yield RepoLintIssue("REPO003", relative, "unexpected benchmark file")
    for relative in sorted(expected.keys() & actual.keys()):
        try:
            digest = _sha256(actual[relative])
        except OSError as exc:
            yield RepoLintIssue("REPO003", relative, f"could not hash benchmark file: {exc}")
            continue
        if digest != expected[relative]:
            yield RepoLintIssue("REPO003", relative, "benchmark SHA-256 mismatch")


def _check_deliveries(root: Path) -> Iterator[RepoLintIssue]:
    contract = load_contract(root)
    task = _task_path(root, contract, "submission_task_glob")
    relative = task / str(contract["submission_flowsheets_subdir"])
    directory = root / relative
    expected_routes = tuple(str(route) for route in contract["expected_routes"])
    if not expected_routes:
        return
    delivery_name = re.compile(
        r"(" + "|".join(re.escape(route) for route in expected_routes) + r")_(PASS|DIAGNOSTIC)_[A-Za-z0-9._-]+\.apwz"
    )
    if not directory.exists():
        return
    if not directory.is_dir():
        yield RepoLintIssue("REPO004", relative.as_posix(), "expected the flowsheet directory")
        return
    routes: set[str] = set()
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        match = delivery_name.fullmatch(path.name)
        if not match:
            yield RepoLintIssue("REPO004", relative, "unexpected file in the final flowsheet directory")
        elif match[1] in routes:
            yield RepoLintIssue("REPO004", relative, f"duplicate final deliverable for {match[1]}")
        else:
            routes.add(match[1])
    directory_name = directory.relative_to(root).as_posix()
    for route in sorted(set(expected_routes) - routes):
        yield RepoLintIssue("REPO004", directory_name, f"missing final deliverable for {route}")


def _local_name(element: ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _document_text(root: ElementTree.Element) -> str:
    paragraphs = [item for item in root.iter() if _local_name(item) == "p"] or [root]
    text: list[str] = []
    for paragraph in paragraphs:
        runs: list[str] = []
        for item in paragraph.iter():
            name = _local_name(item)
            if name == "t":
                runs.append(item.text or "")
            elif name in {"tab", "br", "cr"}:
                runs.append(" ")
        text.append("".join(runs))
    return " ".join(text)


def check_submission_docx(path: Path) -> list[str]:
    """Inspect Word XML parts for line numbering and declaration text."""
    problems: list[str] = []
    try:
        with ZipFile(path) as archive:
            for part in sorted(archive.infolist(), key=lambda item: item.filename):
                name = part.filename
                if not (name.startswith("word/") and name.endswith(".xml")):
                    continue
                try:
                    tree = ElementTree.fromstring(archive.read(part))
                except ElementTree.ParseError as exc:
                    problems.append(f"{name} has invalid XML: {exc}")
                    continue
                if any(_local_name(element) == "lnNumType" for element in tree.iter()):
                    problems.append(f"{name} contains <w:lnNumType> line numbering")
                if _AI_DECLARATION.search(_document_text(tree)):
                    problems.append(f"{name} contains a generative AI or AI-assisted technologies declaration")
    except (OSError, BadZipFile, RuntimeError) as exc:
        problems.append(f"could not read DOCX: {exc}")
    return problems


def _check_submissions(root: Path) -> Iterator[RepoLintIssue]:
    contract = load_contract(root)
    for _, files in _files_by_directory(root, exclude=frozenset({*contract["excluded_dirs"], ".git"})):
        for path in files:
            if any(fnmatchcase(path.name.casefold(), pattern) for pattern in _SUBMISSION_NAMES) and path.is_file():
                for problem in check_submission_docx(path):
                    yield RepoLintIssue("REPO005", path.relative_to(root).as_posix(), problem)


def _check_skill(root: Path) -> Iterator[RepoLintIssue]:
    skill_file = root / SKILL / "SKILL.md"
    if skill_file.is_file():
        try:
            text = skill_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            yield RepoLintIssue("REPO006", (SKILL / "SKILL.md").as_posix(), f"could not read SKILL.md: {exc}")
        else:
            for line, statement in enumerate(text.splitlines(), 1):
                for match in _REFERENCE_LINK.finditer(statement):
                    target = match[1] or match[2]
                    if not (skill_file.parent / unquote(urlsplit(target).path)).is_file():
                        yield RepoLintIssue("REPO006", (SKILL / "SKILL.md").as_posix(), f"missing reference: {target}", line)
    for _, files in _files_by_directory(root / SKILL / "assets"):
        for path in files:
            if path.suffix.lower() != ".inp" or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            try:
                issues = lint_inp_file(path)
            except OSError as exc:
                yield RepoLintIssue("REPO006", relative, f"could not inspect INP: {exc}")
                continue
            for issue in issues:
                yield RepoLintIssue("REPO006", relative, f"{issue.code}: {issue.message}", issue.line)


def lint_repo(root: str | Path) -> list[RepoLintIssue]:
    project = Path(root).resolve()
    checks = (_check_dispatch, _check_colocation, _check_benchmark, _check_deliveries, _check_submissions, _check_skill)
    return sorted(
        (issue for check in checks for issue in check(project)),
        key=lambda issue: (issue.code, issue.path, issue.line or 0, issue.message),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        parser.error(f"not a repository directory: {args.root}")
    issues = lint_repo(args.root)
    if args.as_json:
        print(json.dumps([asdict(issue) for issue in issues], indent=2))
    elif issues:
        for issue in issues:
            location = f"{issue.path}:{issue.line}" if issue.line is not None else issue.path
            print(f"{location}: {issue.code}: {issue.message}")
    else:
        print("Repository lint passed")
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
