"""Build the styrene reactor + flash + distillation flowsheet in Aspen Plus."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from run_case_and_verify import run_case  # noqa: E402


INPUT_TEXT = """TITLE 'Ethylbenzene Dehydrogenation with Styrene Distillation'

IN-UNITS SI TEMP=C PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR' ENTHALPY-FLO='WATT'
OUT-UNITS SI TEMP=C PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR' ENTHALPY-FLO='WATT'

DEF-STREAMS CONVEN ALL

COMPONENTS
    EB ETHYLBENZENE /
    STY STYRENE /
    H2 HYDROGEN

PROPERTIES PENG-ROB

FLOWSHEET
    BLOCK R1 IN=FEED OUT=RXOUT
    BLOCK FL1 IN=RXOUT OUT=VAP LIQ
    BLOCK C1 IN=LIQ OUT=EB-VAP STY-PROD

STREAM FEED
    SUBSTREAM MIXED TEMP=650.0 PRES=0.4 MOLE-FLOW=100.0
    MOLE-FRAC EB 1.0

BLOCK R1 RSTOIC
    PARAM TEMP=650.0 PRES=0.4
    STOIC 1 MIXED EB -1.0 / STY 1.0 / H2 1.0
    CONV 1 MIXED EB 0.65

BLOCK FL1 FLASH2
    PARAM TEMP=40.0 PRES=0.4

BLOCK C1 RADFRAC
    PARAM NSTAGE=60 ALGORITHM=STANDARD MAXOL=100
    COL-CONFIG CONDENSER=PARTIAL-V
    FEEDS LIQ 30
    PRODUCTS EB-VAP 1 V / STY-PROD 60 L
    P-SPEC 1 0.4
    COL-SPECS MOLE-B=62.0 MOLE-RR=15.0
    SPEC 1 MOLE-FRAC 0.999 COMPS=STY STREAMS=STY-PROD
    VARY 1 MOLE-B 60.0 63.0
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path, help="task workspace for generated outputs")
    args = parser.parse_args(argv)
    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        parser.error(f"workspace does not exist or is not a directory: {workspace}")
    inp = workspace / "styrene_column.inp"
    inp.write_text(INPUT_TEXT, encoding="utf-8")
    summary = run_case(workspace, inp, allow_run=True)
    print(summary)
    return 0 if summary.get("status") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
