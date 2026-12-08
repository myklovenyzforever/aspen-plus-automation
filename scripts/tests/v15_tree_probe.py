"""One-off probe: discover V15 tree enumeration and FEED input leaf naming."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = Path(__file__).resolve().parents[1] / "aspen-plus-automation" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(PROJECT_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from aspen_connection import AspenConnection  # noqa: E402
from repo_lint import load_contract  # noqa: E402


def dump(node, depth: int, max_depth: int, out: list[str]):
    if depth > max_depth:
        return
    try:
        elements = node.Elements
        count = elements.Count
    except Exception as exc:
        out.append(f"{'  ' * depth}<Elements 不可用: {exc}>")
        return
    out.append(f"{'  ' * depth}[Count={count}]")
    for i in range(count):
        try:
            child = elements.Item(i)
        except Exception as exc:
            out.append(f"{'  ' * depth}  Item({i}) 异常: {exc}")
            continue
        if child is None:
            out.append(f"{'  ' * depth}  Item({i}) = None")
            continue
        try:
            name = child.Name
        except Exception as exc:
            name = f"<Name异常 {exc}>"
        try:
            value = child.Value
        except Exception:
            value = "<无Value>"
        try:
            unit = child.UnitString
        except Exception:
            unit = ""
        out.append(f"{'  ' * depth}  [{i}] {name} = {str(value)[:60]} {unit}")
        dump(child, depth + 1, max_depth, out)


def validate_output_path(
    output: str | Path,
    case: str | Path,
    *,
    force_output: bool = False,
) -> Path:
    resolved = Path(output).expanduser().resolve()
    input_case = Path(case).expanduser().resolve()
    if resolved == input_case:
        raise ValueError("refusing to overwrite the input case with probe output")
    if resolved.parent == input_case.parent:
        raise ValueError("refusing to write probe output in the input case directory")

    contract = load_contract(PROJECT_ROOT)
    task_root = PROJECT_ROOT / str(contract["task_root"])
    benchmark = task_root / str(contract["benchmark_task_glob"])
    if not benchmark.exists():
        matches = sorted(task_root.glob(str(contract["benchmark_task_glob"])))
        benchmark = matches[0] if matches else benchmark
    protected_roots = tuple(
        (PROJECT_ROOT / str(relative)).resolve()
        for relative in (*contract["excluded_dirs"], benchmark.relative_to(PROJECT_ROOT))
    )
    for protected in protected_roots:
        if resolved.is_relative_to(protected):
            raise ValueError(f"refusing to write probe output in protected tree: {protected}")

    if resolved.suffix.casefold() == ".bkp":
        raise ValueError("refusing to write a probe output with .bkp suffix")
    for parent in (resolved.parent, *resolved.parent.parents):
        if parent.is_dir() and any(
            path.is_file() and path.suffix.casefold() == ".bkp"
            for path in parent.iterdir()
        ):
            raise ValueError(f"refusing to write probe output in directory tree containing .bkp: {parent}")
    if resolved.exists() and not force_output:
        raise ValueError(f"probe output already exists: {resolved}")
    return resolved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inp", required=True, type=Path, help="case INP to inspect")
    parser.add_argument("--output", type=Path, help="explicit output text file")
    parser.add_argument(
        "--force-output",
        action="store_true",
        help="allow overwriting an existing output file; input collisions remain forbidden",
    )
    args = parser.parse_args(argv)
    case = args.inp.expanduser().resolve()
    if not case.is_file():
        parser.error(f"case does not exist: {case}")
    try:
        if args.output is None:
            output = Path(tempfile.mkdtemp(prefix="aspen-v15-probe-")) / "probe.txt"
        else:
            output = args.output
        output = validate_output_path(
            output,
            case,
            force_output=args.force_output,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    out: list[str] = []
    failed = False
    try:
        with AspenConnection() as connection:
            connection.open(case, init_visible=True)
            app = connection.app
            out.append("== InitFromFile2 OK ==")

            out.append("\n== \\Data\\Streams 0-based 枚举 ==")
            dump(app.Tree.FindNode(r"\Data\Streams"), 0, 0, out)

            out.append("\n== 1-based 对照 (Item(1), Item(2)) ==")
            elements = app.Tree.FindNode(r"\Data\Streams").Elements
            for i in (1, 2):
                try:
                    item = elements.Item(i)
                    out.append(f"Item({i}) -> {None if item is None else item.Name}")
                except Exception as exc:
                    out.append(f"Item({i}) 异常: {exc}")

            out.append("\n== 按名称 Item('FEED') ==")
            try:
                item = elements.Item("FEED")
                out.append(f"Item('FEED') -> {None if item is None else item.Name}")
            except Exception as exc:
                out.append(f"Item('FEED') 异常: {exc}")

            out.append("\n== \\Data\\Streams\\FEED\\Input 递归 (深度3) ==")
            dump(app.Tree.FindNode(r"\Data\Streams\FEED\Input"), 0, 3, out)

            out.append("\n== \\Data\\Blocks\\HEATER\\Input 递归 (深度2) ==")
            dump(app.Tree.FindNode(r"\Data\Blocks\HEATER\Input"), 0, 2, out)
    except Exception as exc:
        failed = True
        out.append(f"顶层异常: {type(exc).__name__}: {exc}")
    text = "\n".join(out)
    print(text)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        mode = "w" if args.force_output else "x"
        with output.open(mode, encoding="utf-8") as stream:
            stream.write(text)
    except OSError as exc:
        print(f"ERROR: could not write probe output: {exc}", file=sys.stderr)
        return 1
    print(f"Output: {output}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
