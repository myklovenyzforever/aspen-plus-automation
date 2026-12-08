"""Build an Aspen Plus INP from JSON, or run an existing INP case."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from aspen_plus_bridge import run_case_via_formal_cli  # noqa: E402
from flowsheet_builder import build_from_spec  # noqa: E402
from flowsheet_spec import SpecError, load_spec, result_declarations  # noqa: E402
from run_case_and_verify import run_case  # noqa: E402
from run_evidence import write_run_summary  # noqa: E402


def _copy_output(workspace: Path, source_name: str, destination: str, option: str) -> None:
    target = Path(destination).resolve()
    if workspace not in target.parents:
        parser_error = ValueError(f"{option} must be inside --workspace")
        raise parser_error
    source = workspace / source_name
    if source.is_file():
        shutil.copy2(source, target)


def _self_heal_contract(spec):
    comparators = {
        "=": "==", "==": "==", "EQ": "==", "!=": "!=", "NE": "!=",
        "<": "<", "LT": "<", "<=": "<=", "LE": "<=",
        ">": ">", "GT": ">", ">=": ">=", "GE": ">=",
    }
    targets = []
    for declaration in result_declarations(spec):
        target = dict(declaration)
        target["comparator"] = comparators[declaration["comparator"].strip().upper()]
        targets.append(target)
    reconcile = False
    if spec.get("recycle"):
        reconcile = bool(spec["recycle"].get("reconcile", False))
    elif spec.get("recycles"):
        reconcile = any(bool(item.get("reconcile", False)) for item in spec["recycles"])
    return targets, reconcile


def _replace_with_healed_summary(previous, healed):
    run_summary = healed.get("run_summary")
    if healed.get("status") != "PASS" or not isinstance(run_summary, dict):
        return previous
    replacement = dict(run_summary)
    for key in ("input_path", "advisory_path", "advisory_warning_count", "builder"):
        if key in previous:
            replacement[key] = previous[key]
    if isinstance(replacement.get("builder"), dict):
        replacement["builder"] = dict(replacement["builder"])
        replacement["builder"]["delivery_verified"] = True
    replacement["self_heal"] = {
        key: healed.get(key) for key in ("status", "heal_outcome", "attempts_used", "heal_ledger", "deliverable")
    }
    return replacement


def _publish_healed_outputs(workspace: Path, summary, healed) -> None:
    if healed.get("status") != "PASS":
        return
    run_summary = healed.get("run_summary")
    artifacts = run_summary.get("artifacts", {}) if isinstance(run_summary, dict) else {}
    if not isinstance(artifacts, dict):
        artifacts = {}

    def artifact_path(key):
        record = artifacts.get(key)
        return Path(str(record.get("path", ""))) if isinstance(record, dict) else None

    result = artifact_path("result_case")
    deliverable = healed.get("deliverable_path") or healed.get("deliverable")
    if deliverable:
        candidate = Path(str(deliverable))
        if candidate.suffix.lower() == ".apwz" and candidate.is_file():
            result = candidate
    copies = {
        "result.apwz": result,
        "run.rep": artifact_path("report"),
        "latest_run.his": artifact_path("history"),
        "readback.json": artifact_path("readback"),
        "input_snapshot.json": artifact_path("input_snapshot"),
    }
    for name, source in copies.items():
        if source is not None and source.is_file():
            shutil.copy2(source, workspace / name)
    write_run_summary(workspace / "run_summary.json", summary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--inp", metavar="PATH", help="existing Aspen Plus input file")
    inputs.add_argument("--spec", metavar="PATH", help="JSON process specification")
    parser.add_argument("--workspace", required=True, metavar="PATH", help="task workspace for generated outputs")
    parser.add_argument("--output-inp", metavar="PATH", help="generated INP path inside --workspace; default: build.inp")
    parser.add_argument("--allow-run", action="store_true", help="run a --spec build through the supervised trusted case runner")
    parser.add_argument("--timeout", type=int, help="run timeout in seconds")
    parser.add_argument("--hard-timeout", type=float, help="independent formal-run worker deadline in seconds")
    parser.add_argument("--stop-grace", type=float, default=0.5)
    parser.add_argument("--run-id")
    parser.add_argument("--self-heal", action="store_true", help="enable bounded transactional self-healing after a failed run")
    parser.add_argument("--max-heal-attempts", type=int, default=3, help="maximum repair attempts (1..3; default: 3)")
    parser.add_argument("--save", metavar="PATH", help="save .apwz copy")
    parser.add_argument("--report", metavar="PATH", help="export .rep report")
    parser.add_argument("--tea-lca", nargs="?", const="", metavar="CONFIG_JSON",
                        help="after PASS, generate tea_lca/ XLSX, Markdown and JSON; optional config JSON")
    parser.add_argument("--tea-config", metavar="CONFIG_JSON", help="TEA/LCA config JSON alias for --tea-lca")
    parser.add_argument("--tea-preset", metavar="PRESET", help="TEA/LCA economic preset alias")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        parser.error(f"workspace does not exist or is not a directory: {workspace}")
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.inp and args.output_inp:
        parser.error("--output-inp requires --spec")
    if args.spec and not args.allow_run and (args.save or args.report):
        parser.error("--save/--report require --allow-run with --spec")
    if args.self_heal and not args.allow_run:
        parser.error("--self-heal requires --allow-run")
    if not 1 <= args.max_heal_attempts <= 3:
        parser.error("--max-heal-attempts must be from 1 to 3")

    def supervised_runner(*run_args, **run_kwargs):
        run_kwargs.update({
            "hard_timeout": args.hard_timeout,
            "stop_grace": args.stop_grace,
            "run_id": None if args.self_heal else args.run_id,
        })
        return run_case_via_formal_cli(*run_args, **run_kwargs)

    try:
        if args.spec:
            spec = load_spec(args.spec)
            kwargs = {"timeout": args.timeout} if args.timeout is not None else {}
            if args.allow_run:
                kwargs["runner"] = supervised_runner
            summary = build_from_spec(
                spec,
                workspace,
                allow_run=args.allow_run,
                output_inp=args.output_inp or "build.inp",
                **kwargs,
            )
        else:
            source = Path(args.inp).resolve()
            kwargs = {"timeout": args.timeout} if args.timeout is not None else {}
            summary = supervised_runner(workspace, source, allow_run=True, **kwargs)
        if args.self_heal and summary.get("status") != "PASS":
            from self_heal import run_with_self_heal
            built_case = Path(summary["input_path"]) if args.spec else source
            heal_targets, heal_reconcile = _self_heal_contract(spec) if args.spec else (summary.get("targets"), False)
            healed = run_with_self_heal(
                workspace, built_case, allow_run=True, max_attempts=args.max_heal_attempts,
                acceptance="strict-zero", reconcile=heal_reconcile,
                timeout=args.timeout if args.timeout is not None else 180,
                targets=heal_targets, spec=spec if args.spec else None,
                runner=supervised_runner,
            )
            summary = _replace_with_healed_summary(summary, healed)
            summary["self_heal"] = {
                key: healed.get(key) for key in ("status", "heal_outcome", "attempts_used", "heal_ledger", "deliverable")
            }
            if healed.get("status") == "PASS":
                _publish_healed_outputs(workspace, summary, healed)
        tea_requested = args.tea_lca is not None or args.tea_config is not None or args.tea_preset is not None
        if tea_requested and summary.get("status") == "PASS" and (workspace / "run.rep").is_file():
            from deliver_tea_lca import deliver_tea_lca
            tea_config = args.tea_config or (args.tea_lca or None)
            summary["tea_lca"] = deliver_tea_lca(
                workspace=workspace,
                inp=Path(summary["input_path"]) if summary.get("input_path") else None,
                config=tea_config,
                preset=args.tea_preset,
                output_dir=workspace / "tea_lca",
            )
            write_run_summary(workspace / "run_summary.json", summary)
        if args.save:
            _copy_output(workspace, "result.apwz", args.save, "--save")
        if args.report:
            _copy_output(workspace, "run.rep", args.report, "--report")
    except (SpecError, OSError, ValueError) as exc:
        parser.error(str(exc))
    print(summary)
    formal_returncode = summary.get(
        "formal_cli_returncode", summary.get("worker_returncode")
    )
    if isinstance(formal_returncode, int) and not isinstance(formal_returncode, bool) and formal_returncode != 0:
        return formal_returncode
    return 0 if summary.get("status") in {"PASS", "BUILT"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
