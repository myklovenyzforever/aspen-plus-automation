"""Manual V15 integration driver for builder cases.

Runs one named case through the public offline builder and the formal supervised
run_case_and_verify CLI. Artifacts stay in a fresh temporary directory.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(ROOT))

from flowsheet_builder import build_from_spec, build_plan  # noqa: E402
from scripts.tests import test_flowsheet_builder as fixtures  # noqa: E402


def _rename_keys(value, mapping):
    if isinstance(value, dict):
        return {
            mapping.get(key, key): _rename_keys(item, mapping)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_rename_keys(item, mapping) for item in value]
    return mapping.get(value, value)


def _hydrocarbon(spec):
    mapping = {"WATER": "TOLUENE", "ETHANOL": "BENZENE"}
    spec = _rename_keys(spec, mapping)
    spec["components"] = [mapping.get(item, item) for item in spec["components"]]
    spec["property_method"] = "PENG-ROB"
    return spec


def get_spec(name: str):
    if name == "heater":
        return _hydrocarbon(fixtures.heater_spec())
    if name == "design-spec":
        return _hydrocarbon(fixtures.design_spec_case())
    if name == "recycle":
        return _hydrocarbon(fixtures.recycle_case())
    if name == "heatx":
        spec = _hydrocarbon(fixtures.heatx_case())
        spec["streams"][0]["temperature"] = {"value": 400, "unit": "K"}
        outputs = spec["blocks"][0]["outputs"]
        outputs["LMTD"] = fixtures.acceptance("report:heatx:HX1:lmtd", "K", "==", 60.2617)
        outputs["MIN_TAPP"] = fixtures.acceptance("report:heatx:HX1:min-tapproach", "K", "==", 57.0)
        for key in ("LMTD", "MIN_TAPP"):
            outputs[key]["tolerance"] = 0.0001
        return spec
    if name == "radfrac":
        spec = _hydrocarbon(fixtures.radfrac_case())
        spec["streams"][0]["pressure"] = {"value": 1.5, "unit": "bar"}
        parameters = spec["blocks"][0]["parameters"]
        parameters["COL-SPECS"]["MOLE-B"] = 5
        parameters["COL-SPECS"]["MOLE-RR"] = 3
        parameters["CONDENSER"] = "TOTAL"
        parameters["PRODUCTS"][0]["phase"] = "L"
        parameters["VARIES"] = [{"id": 1, "variable": "MOLE-B", "lower": 1, "upper": 10}]
        spec["results"] = [{
            "path": r"\Data\Streams\DIST\Output\MOLEFRAC\MIXED\BENZENE",
            "unit": "-",
            "comparator": ">=",
            "value": 0.99,
            "tolerance": 0.0001,
            "required": True,
        }]
        return spec
    if name in {"rplug", "lhhw"}:
        spec = fixtures.powerlaw_rplug_case() if name == "rplug" else fixtures.lhhw_case()
        spec = _rename_keys(spec, {"CH3OH": "MEOH"})
        spec["components"] = ["MEOH" if item == "CH3OH" else item for item in spec["components"]]
        spec["reactions"][0]["id"] = "R-2"
        spec["blocks"][0]["parameters"]["REACTION_SET"] = "R-2"
        return spec
    if name == "rcstr":
        mapping = {
            "C2H5OH": "ETHANOL",
            "CH3COOH": "ACETIC-ACID",
            "C4H8O2": "ETHYL-ACETATE",
            "H2O": "WATER",
        }
        spec = _rename_keys(fixtures.rcstr_case(), mapping)
        spec["components"] = [
            mapping.get(item, item) if isinstance(item, str) else item
            for item in spec["components"]
        ]
        spec["property_method"] = "IDEAL"
        spec["reactions"][0]["reactions"][0]["pre_exponential"] = 2.479e-7
        spec["results"] = [{
            "path": r"\Data\Streams\PRODUCT\Output\MOLEFLOW\MIXED\ETHYL-AC",
            "unit": "kmol/hr",
            "comparator": ">",
            "value": 0.0,
            "tolerance": 0.0,
            "required": True,
        }]
        return spec
    if name == "rstoic-flash":
        return fixtures.rstoic_flash_spec()
    raise ValueError(f"unknown case: {name}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("case", choices=("heater", "rstoic-flash", "design-spec", "recycle", "heatx", "radfrac", "rplug", "rcstr", "lhhw"))
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--keep", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    spec = copy.deepcopy(get_spec(args.case))
    workspace = Path(tempfile.mkdtemp(prefix=f"aspen-v15-{args.case}-"))
    spec_path = workspace / "process_spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    built = build_from_spec(spec, workspace, allow_run=False)
    case_path = Path(built["input_path"])
    plan = build_plan(spec)
    requested = next((op.get("requested", []) for op in plan if op["op"] == "read_results"), [])
    targets_path = workspace / "targets.json"
    targets_path.write_text(json.dumps(requested, ensure_ascii=False, indent=2), encoding="utf-8")

    command = [
        sys.executable,
        str(SCRIPT_DIR / "run_case_and_verify.py"),
        "--workspace", str(workspace),
        "--case", str(case_path),
        "--allow-run",
        "--acceptance", "strict-zero",
        "--timeout", str(args.timeout),
        "--targets", str(targets_path),
    ]
    if (spec.get("recycle") or {}).get("reconcile"):
        command.append("--reconcile")
    print(f"workspace: {workspace}", flush=True)
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=900)
    (workspace / "cli.stdout").write_bytes(completed.stdout)
    (workspace / "cli.stderr").write_bytes(completed.stderr)
    summary_path = workspace / "run_summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        report = {
            "status": summary.get("status"),
            "run_id": summary.get("run_id"),
            "history_status": (summary.get("history") or {}).get("status"),
            "errors": (summary.get("history") or {}).get("errors"),
            "warnings": (summary.get("history") or {}).get("warnings"),
            "cold_status": (summary.get("cold_reopen") or {}).get("status"),
            "targets": summary.get("targets"),
            "diagnostics": summary.get("diagnostics"),
            "returncode": completed.returncode,
        }
    else:
        report = {"status": "NO_SUMMARY", "returncode": completed.returncode}
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
