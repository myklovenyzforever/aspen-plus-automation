from __future__ import annotations

import contextlib
import io
from pathlib import Path
import sys
import tempfile
from textwrap import dedent
import unittest


SKILL = Path(__file__).resolve().parents[1] / "aspen-plus-automation"
sys.path.insert(0, str(SKILL / "scripts"))

from inp_lint import lint_inp_file, lint_inp_text, main  # noqa: E402


class InpLintTests(unittest.TestCase):
    def assert_issues(self, text: str, *expected: tuple[str, int]) -> None:
        result = lint_inp_text(dedent(text).lstrip("\n"))
        self.assertEqual([(item.code, item.line) for item in result], list(expected), result)

    def test_inp001_bare_mixed_flow_in_each_unit_system(self):
        for units, flow in (("SI", "MOLE-FLOW"), ("ENG", "MASS-FLOW"), ("MET", "MOLE-FLOW")):
            with self.subTest(units=units):
                self.assert_issues(f"""
                    IN-UNITS {units} TEMP=K & ; continued units
                      PRES=BAR ; MOLE-FLOW=KMOL/HR is only a comment
                    STREAM FEED
                      SUBSTREAM MIXED TEMP=300 & ; continued feed
                      ; comment inside the continuation
                      {flow} = +.5d+2
                    """, ("INP001", 4))

    def test_inp001_accepts_overrides_inline_units_and_other_substreams(self):
        self.assert_issues("""
            IN-UNITS SI PRES=BAR & ; leading units
              MOLE-FLOW='KMOL/HR'
            STREAM FEED
              SUBSTREAM MIXED MOLE-FLOW=3
            """)
        self.assert_issues("""
            IN-UNITS ENG MASS-FLOW='LB/HR'
            STREAM FEED
              SUBSTREAM MIXED MASS-FLOW=3
            """)
        self.assert_issues("""
            IN-UNITS MET
            STREAM FEED
              SUBSTREAM MIXED MOLE-FLOW=3 <kmol/hr> MASS-FLOW=1.2 <kg/hr>
              SUBSTREAM CISOLID MASS-FLOW=9
            BLOCK MIX-1 MIXER
              PARAM MOLE-FLOW=5
            """)
        self.assert_issues("STREAM FEED\n    SUBSTREAM MIXED MOLE-FLOW=3")

    def test_inp002_fsplit_only_rejects_frac_in_param(self):
        self.assert_issues("""
            BLOCK SP FSPLIT
              PARAM &
                FRAC = .2
            BLOCK OTHER HEATER
              PARAM FRAC=1
            """, ("INP002", 2))
        self.assert_issues("""
            BLOCK SPLIT FSPLIT
              FRAC P1 .2 ; PARAM FRAC=0 ignored
              MOLE-FLOW P2 4
            """)

    def test_inp003_property_section_ids_are_scoped_to_properties(self):
        self.assert_issues("""
            properties Peng-Rob &
              PR / UniQuac UN
            """, ("INP003", 1), ("INP003", 1))
        self.assert_issues("""
            PROPERTIES PENG-ROB / UNIQUAC ; PR and UN are not tokens here
            TITLE 'PROPERTIES PENG-ROB PR; UNIQUAC UN'
            """)
        self.assert_issues("BLOCK F FLASH3\n  PROPERTIES UNIQUAC UN", ("INP003", 2))

    def test_inp004_rejects_bare_or_unknown_pressure_drop_units_under_si(self):
        self.assert_issues("""
            IN-UNITS SI PRES=BAR ; PDROP=bar
            BLOCK T RADFRAC
              COL-SPECS DP-STAGE=5e-4 &
                DP-COL=.1 <kg/hr>
            """, ("INP004", 3), ("INP004", 3))

    def test_inp004_accepts_pressure_units_pdrop_and_other_unit_systems(self):
        for tag in ("bar", "kPa", "MPa", "PSI", "atm"):
            with self.subTest(tag=tag):
                self.assert_issues(f"IN-UNITS SI\nBLOCK T RADFRAC\n  COL-SPECS DP-STAGE=.1 <{tag}>")
        self.assert_issues("IN-UNITS SI &\n PDROP=bar\nBLOCK T RADFRAC\n  COL-SPECS DP-COL=1.0")
        self.assert_issues("IN-UNITS MET\nBLOCK T RADFRAC\n  COL-SPECS DP-STAGE=0")

    def test_inp005_allows_top_level_and_convergence_tears(self):
        self.assert_issues("""
            CONV-OPTIONS
              PARAM TEAR-METHOD=BROYDEN
              TEAR BAD & ; malformed placement
                 BAD2
            TEAR TOPLEVEL
            CONVERGENCE CV BROYDEN
              TEAR CONVERGED
            """, ("INP005", 3))
        self.assert_issues("CONV-OPTIONS &\n TEAR BAD", ("INP005", 1))
        self.assert_issues("CONV-OPTIONS\n  PARAM TEAR-METHOD=BROYDEN\n\nTEAR TOP")

    def test_inp006_none_condenser_requires_a_stage_one_feed(self):
        for feeds in ("", "  FEEDS FEED 11 / REF 10 ON-STAGE", "  FEEDS FEED 2 ; / REF 1"):
            with self.subTest(feeds=feeds):
                self.assert_issues(f"BLOCK T RADFRAC\n  COL-CONFIG CONDENSER=NONE\n{feeds}", ("INP006", 1))
        self.assert_issues("BLOCK T RADFRAC\n  COL-CONFIG CONDENSER=TOTAL\n  FEEDS F 2")
        self.assert_issues("BLOCK T RADFRAC\n  COL-CONFIG CONDENSER = NONE\n  FEEDS F 2 / &\n    REF 1 ON-STAGE")

    def test_inp007_requires_an_initial_guess_for_each_varied_column_variable(self):
        self.assert_issues("""
            BLOCK T RADFRAC
              COL-SPECS MOLE-D=8
              SPEC 3 MOLE-B 5
              VARY 1 MOLE-B 1 3
              VARY 2 MOLE-D 5 9
              VARY 3 MOLE-RR .3 .8
            """, ("INP007", 4), ("INP007", 6))
        self.assert_issues("""
            BLOCK T RADFRAC
              VARY 1 MOLE-B 1 9
              VARY 2 MOLE-D 1 9
              VARY 3 MOLE-RR 1 9
              COL-SPECS MOLE-B=0 MOLE-D=2 &
                MOLE-RR = 4
            DESIGN-SPEC GLOBAL
              VARY 1 MOLE-D 1 9
            """)

    def test_inp008_checks_explicit_rplug_tube_counts(self):
        for value in (-3, 0, 1):
            with self.subTest(value=value):
                self.assert_issues(f"BLOCK REACT RPLUG\n  PARAM NTUBE = {value}", ("INP008", 2))
        self.assert_issues("""
            BLOCK R1 RPLUG
              PARAM NTUBE=2
            BLOCK R2 RPLUG
              PARAM DIAM=1
            BLOCK R3 RCSTR
              PARAM NTUBE=1
            """)

    def test_inp009_calculator_needs_short_id_and_all_statements(self):
        skeleton = "DATABANKS 'APV150 PURE40'\nSOLVE\n"
        sentences = ("  DEFINE A MOLE-FLOW", "  READ-VARS A", "  WRITE-VARS B")
        valid = "\n".join((*sentences[:1], "F     B=4080-A", *sentences[1:]))
        self.assert_issues(f"{skeleton}CALCULATOR ABCDEFGH\n{valid}")
        self.assert_issues(f"{skeleton}CALCULATOR ABCDEFGHI\n{valid}", ("INP009", 3))
        for removed in sentences:
            with self.subTest(removed=removed):
                remaining = "\n".join(line for line in sentences if line != removed)
                self.assert_issues(f"{skeleton}CALCULATOR C1\n{remaining}\n  ; {removed}", ("INP009", 3))
        self.assert_issues(skeleton + "CALCULATOR FIRST\n  DEFINE A\nCALCULATOR SECOND\n" + valid, ("INP009", 3))

    def test_inp010_rejects_three_state_variables_in_a_mixed_substream(self):
        self.assert_issues("""
            STREAM FEED
              SUBSTREAM MIXED Temp=300 <K> & ; continued state
                Pres=1.5 <bar> vfrac=.2
            """, ("INP010", 2))
        self.assert_issues("""
            STREAM FEED
              SUBSTREAM MIXED TEMP=300 PRES=1
              SUBSTREAM MIXED VFRAC=0
            """, ("INP010", 3))

    def test_inp010_accepts_two_variables_and_scopes_specs_to_the_mixed_substream(self):
        for state in ("TEMP=300 PRES=1", "PRES=1 VFRAC=0", "TEMP=300 VFRAC=0"):
            with self.subTest(state=state):
                self.assert_issues(f"STREAM FEED\n  SUBSTREAM MIXED {state}")
        self.assert_issues("""
            STREAM IN1
              SUBSTREAM MIXED TEMP=300 PRES=1 ; VFRAC=0
              SUBSTREAM CISOLID TEMP=300 PRES=1 VFRAC=0
            STREAM IN2
              SUBSTREAM MIXED VFRAC=0
            """)

    def test_inp011_rejects_a_fortran_sentence_and_accepts_column_one_f(self):
        for sentence in ("  FORTRAN B=1", "FORTRAN B=1"):
            with self.subTest(sentence=sentence):
                self.assert_issues(
                    "DATABANKS 'APV150 PURE40'\nSOLVE\nCALCULATOR C1\n  DEFINE B\n"
                    f"{sentence}\n  READ-VARS A\n  WRITE-VARS B", ("INP011", 5),
                )
        self.assert_issues("""
            DATABANKS 'APV150 PURE40'
            CALCULATOR C1
              DEFINE B
            F     B=1
              READ-VARS A
              WRITE-VARS B ; FORTRAN is a comment
            SOLVE
            """)

    def test_inp011_requires_both_skeleton_paragraphs_at_top_level(self):
        calculator = "CALCULATOR C1\n  DEFINE B\nF     B=1\n  READ-VARS A\n  WRITE-VARS B\n"
        self.assert_issues(calculator, ("INP011", 1))
        self.assert_issues("DATABANKS 'APV150 PURE40'\n" + calculator, ("INP011", 2))
        self.assert_issues("SOLVE\n" + calculator, ("INP011", 2))
        self.assert_issues(calculator + "  DATABANKS 'APV150 PURE40'\n  SOLVE", ("INP011", 1))
        self.assert_issues("TITLE 'Bare deck without calculators'")

    def test_inp015_requires_v15_calculator_section_order(self):
        valid = (
            "DATABANKS 'APV150 ASPENPCD'\nCOMPONENTS\n    WATER WATER\n"
            "PROPERTIES PENG-ROB\nSOLVE\n    RUN-MODE MODE=SIM\nFLOWSHEET\n"
        )
        self.assertEqual(lint_inp_text(valid), [])
        misplaced = valid.replace("SOLVE\n    RUN-MODE MODE=SIM\nFLOWSHEET", "FLOWSHEET\nSOLVE\n    RUN-MODE MODE=SIM")
        issues = lint_inp_text(misplaced)
        self.assertTrue(any(issue.code == "INP015" for issue in issues))

    def test_inp012_requires_henry_components_in_the_header(self):
        for header in ("HENRY-COMPS", "HENRY-COMPS HC1", "HENRY-COMPS HC1 /", "HENRY-COMPS HC1 COMPS=CO2"):
            with self.subTest(header=header):
                self.assert_issues(header, ("INP012", 1))
        self.assert_issues("HENRY-COMPS HC1 CO2\n  COMPS H2", ("INP012", 2))
        self.assert_issues("HENRY-COMPS HC1 CO2 &\n  H2 CH4")

    def test_inp012_requires_ampersand_before_an_indented_secondary_method(self):
        for method in ("UNIQUAC", "NRTL", "PENG-ROB", "UNIFAC", "SRK"):
            with self.subTest(method=method):
                self.assert_issues(f"PROPERTIES NRTL / ; missing continuation\n  {method}", ("INP012", 1))
                self.assert_issues(f"PROPERTIES NRTL / & ; valid continuation\n  {method}")
        self.assert_issues("PROPERTIES NRTL / UNIQUAC")
        self.assert_issues("PROPERTIES NRTL ; /\n  PENG-ROB")
        self.assert_issues("PROPERTIES PENG-ROB &\n  FREE-WATER=STEAM-TA /\n  NRTL", ("INP012", 2))

    def test_inp013_bare_radfrac_rejects_all_operating_specs(self):
        for key in ("MOLE-D", "MOLE-B", "MASS-D", "MASS-B", "MOLE-RR", "MASS-RR", "MOLE-BR", "MASS-BR", "Q1", "QN"):
            with self.subTest(key=key):
                self.assert_issues(f"""
                    BLOCK T RADFRAC
                      COL-CONFIG CONDENSER=NONE &
                        REBOILER=none
                      FEEDS REF 1 ON-STAGE
                      COL-SPECS DP-STAGE=.001 <bar> &
                        {key} = 0
                    """, ("INP013", 5))

    def test_inp013_accepts_pressure_specs_and_columns_with_operating_dofs(self):
        self.assert_issues("""
            BLOCK T RADFRAC
              COL-CONFIG CONDENSER=NONE REBOILER=NONE
              FEEDS REF 1
              COL-SPECS DP-STAGE=.001 <bar> DP-COL=.1 <bar>
            BLOCK T2 RADFRAC
              COL-CONFIG CONDENSER=NONE REBOILER=KETTLE
              FEEDS F 1
              COL-SPECS MOLE-B=6
            BLOCK T3 RADFRAC
              COL-CONFIG CONDENSER=TOTAL REBOILER=NONE
              COL-SPECS MOLE-D=4
            """)

    def test_inp014_flags_flash3_inheriting_a_bare_cubic_method(self):
        for method in ("PENG-ROB", "RK-SOAVE", "SRK"):
            with self.subTest(method=method):
                self.assert_issues(f"PROPERTIES {method}\nBLOCK WET FLASH3\n  PARAM TEMP=40", ("INP014", 2))
        self.assert_issues("PROPERTIES PENG-ROB\nBLOCK WET FLASH2")
        self.assert_issues("PROPERTIES PENG-ROB FREE-WATER=STEAM-TA\nBLOCK WET FLASH3")
        self.assert_issues("PROPERTIES NRTL / PENG-ROB\nBLOCK WET FLASH3")
        self.assert_issues("TITLE 'PROPERTIES PENG-ROB'\nBLOCK WET FLASH3")

    def test_inp014_cubic_primary_with_secondary_activity_method_still_needs_override(self):
        self.assert_issues("""
            PROPERTIES PENG-ROB FREE-WATER=STEAM-TA / &
              UNIQUAC HENRY-COMPS=HC1
            BLOCK WET FLASH3
              PROPERTIES SRK
            """, ("INP014", 3))
        self.assert_issues("""
            PROPERTIES PENG-ROB
              PROPERTIES PENG-ROB FREE-WATER=STEAM-TA / &
                UNIQUAC HENRY-COMPS=HC1
            BLOCK WET1 FLASH3
              PROPERTIES UNIQUAC FREE-WATER=STEAM-TA
            BLOCK WET2 FLASH3
              PARAM TEMP=40
            """, ("INP014", 6))

    def test_inp014_accepts_block_local_activity_overrides(self):
        for method in ("UNIQUAC", "NRTL", "UNIFAC"):
            with self.subTest(method=method):
                self.assert_issues(f"PROPERTIES SRK / NRTL\nBLOCK WET FLASH3\n  PROPERTIES {method}")

    def test_all_bundled_inputs_are_clean(self):
        root = SKILL.parents[1]
        assets = (SKILL / "assets", root / "assets/rplug_golden")
        files = sorted(
            path for directory in assets for path in directory.rglob("*")
            if path.suffix.lower() == ".inp" and path.is_file()
        )
        self.assertGreaterEqual(len(files), 4)
        for path in files:
            with self.subTest(path=path.relative_to(root)):
                self.assertEqual(lint_inp_file(path), [])

    def test_cli_defaults_to_bundled_assets(self):
        self.assertEqual(main([]), 0)

    def test_cli_recurses_and_reports_source_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "nested" / "bad.INP"
            path.parent.mkdir()
            path.write_text("; comment\nBLOCK R RPLUG\n    PARAM NTUBE=0", encoding="utf-8-sig")
            (root / "ignore.txt").write_text("CALCULATOR TOOLONGID", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main([str(root)]), 1)
            self.assertIn(f"{path}:3: INP008:", output.getvalue())
            path.write_text("BLOCK R RPLUG\n    PARAM NTUBE=2", encoding="utf-16")
            self.assertEqual(main([str(root), str(path)]), 0)


if __name__ == "__main__":
    unittest.main()
