from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from run_evidence import decode_history, summarize_history, write_run_summary  # noqa: E402
import run_evidence  # noqa: E402


class HistoryDecodingTests(unittest.TestCase):
    def test_decodes_utf8_without_bom(self) -> None:
        text, encoding = decode_history("运行完成\n".encode("utf-8"))

        self.assertEqual(text, "运行完成\n")
        self.assertEqual(encoding, "utf-8")

    def test_decodes_utf16_with_bom(self) -> None:
        data = "RUN COMPLETED NORMALLY\n".encode("utf-16")

        text, encoding = decode_history(data)

        self.assertEqual(text, "RUN COMPLETED NORMALLY\n")
        self.assertEqual(encoding, "utf-16")

    def test_decodes_latin1_when_utf8_is_not_valid(self) -> None:
        data = "RUN COMPLETED: café\n".encode("latin1")

        text, encoding = decode_history(data)

        self.assertEqual(text, "RUN COMPLETED: café\n")
        self.assertEqual(encoding, "latin1")


class HistorySummaryTests(unittest.TestCase):
    def test_counts_each_real_diagnostic_occurrence_and_ignores_spec_error(self) -> None:
        history = (
            "*** SEVERE ERROR WHILE EXECUTING BLOCK: FLASH\n"
            "*** SEVERE ERROR WHILE EXECUTING BLOCK: FLASH\n"
            "SPEC ERROR = a specification message, not a run error\n"
            "*   WARNING WHILE EXECUTING BLOCK: FLASH\n"
            "*   WARNING WHILE EXECUTING BLOCK: FLASH\n"
            "TEMPERATURE CROSSOVER DETECTED\n"
            "TEMPERATURE CROSSOVER DETECTED\n"
        )

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.his"
            path.write_text(history, encoding="utf-8")

            result = summarize_history(path)

        self.assertEqual(result["status"], "REPORT_MESSAGES_FOUND")
        self.assertEqual(result["encoding"], "utf-8")
        self.assertEqual(result["errors"], 2)
        self.assertEqual(result["warnings"], 2)
        self.assertEqual(result["crossover"], 2)
        self.assertEqual(len(result["error_lines"]), 2)
        self.assertEqual(len(result["warning_lines"]), 2)
        self.assertNotIn("SPEC ERROR", "\n".join(result["error_lines"]))

    def test_recognizes_required_error_header_variants(self) -> None:
        history = (
            "SEVERE ERROR in block A\n"
            "EXECUTION ERROR in block B\n"
            "TERMINAL ERROR in block C\n"
            "ERROR WHILE EXECUTING block D\n"
            "ERRORS WHILE GENERATING block E\n"
            "**  ERROR WHILE IN SEQUENCE MONITOR (BALMAS.1)\n"
        )

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.his"
            path.write_text(history, encoding="utf-8")
            result = summarize_history(path)

        self.assertEqual(result["errors"], 6)
        self.assertEqual(len(result["error_lines"]), 6)

    def test_counts_input_check_and_translation_errors(self) -> None:
        history = (
            "**  ERROR WHILE CHECKING INPUT SPECIFICATIONS\n"
            "ERRORS IN INPUT TRANSLATION, PLEASE CHECK HISTORY FILE\n"
        )

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "input_error.his"
            path.write_text(history, encoding="utf-8")
            result = summarize_history(path)

        self.assertEqual(result["errors"], 2)
        self.assertEqual(len(result["error_lines"]), 2)

    def test_zero_summary_rows_are_not_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "clean.his"
            path.write_text("WARNINGS 0 0 0\nERRORS 0 0 0\n", encoding="utf-8")
            result = summarize_history(path)

        self.assertEqual(result["status"], "NO_ERROR_WARNING_LINES_FOUND")
        self.assertEqual(result["warnings"], 0)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["summary_counts"], {"warnings": [0, 0, 0], "errors": [0, 0, 0]})

    def test_nonzero_summary_rows_block_clean_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.his"
            path.write_text("WARNINGS 0 2 0\nERRORS 0 0 1\n", encoding="utf-8")
            result = summarize_history(path)

        self.assertEqual(result["status"], "REPORT_MESSAGES_FOUND")
        self.assertEqual(result["warnings"], 2)
        self.assertEqual(result["errors"], 1)

    def test_bom_only_and_whitespace_history_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "empty.his"
            path.write_bytes(b"\xef\xbb\xbf \r\n\t")
            result = summarize_history(path)

        self.assertEqual(result["status"], "EMPTY_HIS")
        self.assertEqual(result["summary_counts"], {})

    def test_empty_history_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "empty.his"
            path.write_bytes(b"")

            result = summarize_history(path)

        self.assertEqual(result["status"], "EMPTY_HIS")
        self.assertIsNone(result["encoding"])
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["warnings"], 0)
        self.assertEqual(result["crossover"], 0)
        self.assertEqual(result["error_lines"], [])
        self.assertEqual(result["warning_lines"], [])

    def test_missing_history_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result = summarize_history(Path(temp).resolve() / "missing.his")

        self.assertEqual(result["status"], "NO_HIS_FOUND")
        self.assertIsNone(result["encoding"])
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["warnings"], 0)
        self.assertEqual(result["crossover"], 0)
        self.assertEqual(result["error_lines"], [])
        self.assertEqual(result["warning_lines"], [])

    def test_clean_history_has_zero_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "clean.his"
            path.write_text("RUN COMPLETED NORMALLY\n", encoding="utf-8")

            result = summarize_history(path)

        self.assertEqual(result["status"], "NO_ERROR_WARNING_LINES_FOUND")
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["warnings"], 0)
        self.assertEqual(result["crossover"], 0)


class HistoryAcceptanceTests(unittest.TestCase):
    def _assess(self, text):
        assess = getattr(run_evidence, "assess_history", None)
        self.assertTrue(callable(assess), "formal history acceptance helper is missing")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.his"
            path.write_text(text, encoding="utf-8")
            return assess(path)

    def test_normal_completion_is_mandatory(self):
        result = self._assess("NO ERRORS OR WARNINGS GENERATED\n")

        self.assertFalse(result["passed"])
        self.assertFalse(result["normal_completion"])
        self.assertEqual(result["status"], "NO_NORMAL_COMPLETION_EVIDENCE")

    def test_run_saved_is_a_normal_completion_signature(self):
        result = self._assess("RESULTS GENERATED\nRUN SAVED\nNO ERRORS OR WARNINGS GENERATED\n")

        self.assertTrue(result["normal_completion"])
        self.assertTrue(result["converged"])
        self.assertTrue(result["passed"])

    def test_convergence_context_requires_positive_final_evidence(self):
        result = self._assess(
            "RUN COMPLETED NORMALLY\n"
            "CONVERGENCE BLOCK $OLVER01 METHOD: WEGSTEIN\n"
        )

        self.assertFalse(result["passed"])
        self.assertFalse(result["converged"])
        self.assertEqual(result["status"], "NO_CONVERGENCE_EVIDENCE")

    def test_unresolved_loop_not_converged_blocks_delivery(self):
        result = self._assess(
            "LOOP $OLVER01 ITER 4: 1 VARS NOT CONVERGED, MAX ERR/TOL 10.0\n"
            "RUN COMPLETED NORMALLY\n"
        )

        self.assertFalse(result["passed"])
        self.assertGreater(result["convergence_failures"], 0)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "unresolved.his"
            path.write_text(
                "LOOP $OLVER01 ITER 4: 1 VARS NOT CONVERGED\nRUN COMPLETED NORMALLY\n",
                encoding="utf-8",
            )
            self.assertEqual(summarize_history(path)["status"], "REPORT_MESSAGES_FOUND")

    def test_transient_iteration_can_be_followed_by_final_convergence(self):
        result = self._assess(
            "LOOP $OLVER01 ITER 1: 1 VARS NOT CONVERGED, MAX ERR/TOL 10.0\n"
            "LOOP $OLVER01 ITER 2: *** CONVERGED ***, MAX ERR/TOL 0.01\n"
            "RUN COMPLETED NORMALLY\n"
        )

        self.assertTrue(result["passed"])
        self.assertEqual(result["convergence_failures"], 0)
        self.assertEqual(len(result["transient_convergence_lines"]), 1)

    def test_tear_design_spec_and_hard_convergence_failures_block(self):
        for line in (
            "TEAR STREAM S1 NOT CONVERGED",
            "DESIGN-SPEC DS1 FAILED TO CONVERGE",
            "SPEC FUNCTION NOT CHANGING, POSSIBLY HAS A FLAT RESPONSE",
            "DESIGN-SPEC FUNCTION NOT CHANGING, POSSIBLY HAS A FLAT RESPONSE",
            "FLASH CALCULATIONS FAILED TO CONVERGE IN 25 ITERATIONS",
            "RADFRAC NOT CONVERGED IN 25 OUTSIDE LOOP ITERATIONS",
        ):
            with self.subTest(line=line):
                result = self._assess(line + "\nRUN COMPLETED NORMALLY\n")
                self.assertFalse(result["passed"])
                self.assertGreater(result["convergence_failures"], 0)


V15_HEATER_HISTORY = (
    "Calculations begin                              time     0.00\n"
    "      UOS BLOCK H1 MODEL: HEATER                TIME = 0.01\n"
    "      GENERATING RESULTS FOR UOS BLOCK H1       MODEL: HEATER                     TIME =      0.01\n"
)
V15_ENGINE_COMPLETED = {"status": "COMPLETED", "run_status": {"uosstat": 0}}


class V15CompletionEvidenceTests(unittest.TestCase):
    def _assess(self, text, execution=None):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "v15-heater.his"
            path.write_text(text, encoding="utf-8")
            return run_evidence.assess_history(path, execution=execution)

    def test_results_generated_with_completed_zero_uosstat_can_pass(self):
        result = self._assess(V15_HEATER_HISTORY, V15_ENGINE_COMPLETED)

        self.assertTrue(result["results_generated"])
        self.assertFalse(result["normal_completion_text"])
        self.assertTrue(result["normal_completion"])
        self.assertEqual(result["completion_basis"], "RESULTS_GENERATED_WITH_ENGINE")
        self.assertTrue(result["passed"])

    def test_results_generated_without_engine_evidence_cannot_pass(self):
        cases = (
            None,
            {},
            {"status": "RUNNING", "run_status": {"uosstat": 0}},
            {"status": "COMPLETED", "run_status": {}},
            {"status": "COMPLETED", "run_status": {"uosstat": None}},
        )
        for execution in cases:
            with self.subTest(execution=execution):
                result = self._assess(V15_HEATER_HISTORY, execution)
                self.assertTrue(result["results_generated"])
                self.assertFalse(result["normal_completion"])
                self.assertIsNone(result["completion_basis"])
                self.assertFalse(result["passed"])

    def test_results_generated_rejects_nonzero_uosstat(self):
        result = self._assess(
            V15_HEATER_HISTORY,
            {"status": "COMPLETED", "run_status": {"uosstat": 1}},
        )
        self.assertFalse(result["normal_completion"])
        self.assertFalse(result["passed"])

    def test_truncated_results_generation_is_not_completion(self):
        for fragment in (
            "GENERATING RESULTS\n",
            "GENERATING RESULTS FOR UOS\n",
            "GENERATING RESULTS FOR UOS BLOCK H1 MOD\n",
        ):
            with self.subTest(fragment=fragment):
                result = self._assess(fragment, V15_ENGINE_COMPLETED)
                self.assertFalse(result["results_generated"])
                self.assertFalse(result["normal_completion"])
                self.assertFalse(result["passed"])

    def test_results_generated_never_overrides_diagnostics(self):
        cases = (
            ("warnings", "*   WARNING IN INITIAL ENTHALPY CALCULATION"),
            ("errors", "*** SEVERE ERROR WHILE EXECUTING BLOCK H1"),
            ("crossover", "TEMPERATURE CROSSOVER DETECTED"),
            ("convergence_failures", "LOOP $OLVER01 ITER 4: 1 VARS NOT CONVERGED"),
        )
        for key, diagnostic in cases:
            with self.subTest(key=key):
                result = self._assess(
                    diagnostic + "\n" + V15_HEATER_HISTORY,
                    V15_ENGINE_COMPLETED,
                )
                self.assertGreater(result[key], 0)
                self.assertFalse(result["passed"])

    def test_explicit_normal_completion_text_still_needs_no_engine(self):
        result = self._assess("RUN COMPLETED NORMALLY\n")

        self.assertTrue(result["normal_completion_text"])
        self.assertTrue(result["normal_completion"])
        self.assertEqual(result["completion_basis"], "NORMAL_COMPLETION_TEXT")
        self.assertTrue(result["passed"])


V15_RSTOIC_FLASH_HISTORY = (
    "Calculations begin                              time     0.00\n"
    "      UOS BLOCK R1 MODEL: RSTOIC                TIME = 0.01\n"
    "      UOS BLOCK F1 MODEL: FLASH2                TIME = 0.02\n"
)


class V15BlockExecutionEvidenceTests(unittest.TestCase):
    def _assess(self, text, execution=None):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "v15-rstoic-flash.his"
            path.write_text(text, encoding="utf-8")
            return run_evidence.assess_history(path, execution=execution)

    def test_complete_block_execution_with_engine_can_pass(self):
        result = self._assess(V15_RSTOIC_FLASH_HISTORY, V15_ENGINE_COMPLETED)

        self.assertTrue(result["block_execution"])
        self.assertEqual(len(result["block_execution_lines"]), 2)
        self.assertFalse(result["results_generated"])
        self.assertTrue(result["normal_completion"])
        self.assertEqual(result["completion_basis"], "BLOCKS_COMPLETED_WITH_ENGINE")
        self.assertTrue(result["passed"])

    def test_block_execution_requires_current_engine_evidence(self):
        cases = (
            None,
            {"status": "RUNNING", "run_status": {"uosstat": 0}},
            {"status": "COMPLETED", "run_status": {"uosstat": 1}},
            {"status": "COMPLETED", "run_status": {"uosstat": None}},
        )
        for execution in cases:
            with self.subTest(execution=execution):
                result = self._assess(V15_RSTOIC_FLASH_HISTORY, execution)
                self.assertTrue(result["block_execution"])
                self.assertFalse(result["normal_completion"])
                self.assertIsNone(result["completion_basis"])
                self.assertFalse(result["passed"])

    def test_missing_or_truncated_block_execution_is_not_completion(self):
        for text in (
            "Calculations begin\n",
            "UOS BLOCK R1 MODEL: RSTOIC\n",
            "UOS BLOCK R1 MODEL: RSTOIC TIME=\n",
            "UOS BLOCK R1\n",
        ):
            with self.subTest(text=text):
                result = self._assess(text, V15_ENGINE_COMPLETED)
                self.assertFalse(result["block_execution"])
                self.assertFalse(result["normal_completion"])
                self.assertFalse(result["passed"])

    def test_block_execution_never_overrides_diagnostics(self):
        cases = (
            ("warnings", "*   WARNING IN INITIAL ENTHALPY CALCULATION"),
            ("errors", "*** SEVERE ERROR WHILE EXECUTING BLOCK R1"),
            ("convergence_failures", "LOOP $OLVER01 ITER 4: 1 VARS NOT CONVERGED"),
        )
        for key, diagnostic in cases:
            with self.subTest(key=key):
                result = self._assess(
                    diagnostic + "\n" + V15_RSTOIC_FLASH_HISTORY,
                    V15_ENGINE_COMPLETED,
                )
                self.assertGreater(result[key], 0)
                self.assertFalse(result["passed"])

    def test_heater_results_generated_keeps_priority_over_block_execution(self):
        result = self._assess(V15_HEATER_HISTORY, V15_ENGINE_COMPLETED)

        self.assertTrue(result["block_execution"])
        self.assertTrue(result["results_generated"])
        self.assertEqual(result["completion_basis"], "RESULTS_GENERATED_WITH_ENGINE")
        self.assertTrue(result["passed"])


DESIGN_SPEC_REPORT_HEADER = (
    "CONVERGENCE STATUS SUMMARY\n"
    "  DESIGN-SPEC SUMMARY\n"
    "  DESIGN                                                            CONV\n"
    "  SPEC      ERROR        TOLERANCE    ERR/TOL      VARIABLE   STAT  BLOCK\n"
    "  ------    -----        ---------    -------      --------   ----  -----\n"
)


def design_spec_report(error="0.0000", marker="#", spec_id="DS1"):
    return DESIGN_SPEC_REPORT_HEADER + (
        f"{spec_id}        {error}      0.10000E-03   0.0000       350.00"
        f"     {marker}    $OLVER01\n"
    )


class DesignSpecReportParserTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(run_evidence, "parse_design_spec_report", None)))

    def _parse(self, text):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.rep"
            path.write_text(text, encoding="utf-8")
            return run_evidence.parse_design_spec_report(path)

    def test_example_row_reads_error_and_convergence(self):
        result = self._parse(design_spec_report())

        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["design_specs"]["ds1"]["error"], 0.0)
        self.assertTrue(result["design_specs"]["ds1"]["converged"])
        self.assertEqual(result["design_specs"]["ds1"]["marker"], "#")

    def test_fortran_d_exponent_is_supported(self):
        result = self._parse(design_spec_report(error="0.10000D-03"))

        self.assertEqual(result["status"], "OK")
        self.assertAlmostEqual(result["design_specs"]["ds1"]["error"], 0.0001)

    def test_nonconvergence_marker_is_preserved(self):
        result = self._parse(design_spec_report(marker="*"))

        self.assertEqual(result["status"], "OK")
        self.assertFalse(result["design_specs"]["ds1"]["converged"])
        self.assertEqual(result["design_specs"]["ds1"]["marker"], "*")

    def test_missing_summary_and_non_finite_numbers_are_explicit(self):
        missing = self._parse("not a design spec report\n")
        self.assertEqual(missing["status"], "SUMMARY_NOT_FOUND")
        for value in ("NaN", "Infinity", "1.0D999"):
            with self.subTest(value=value):
                result = self._parse(design_spec_report(error=value))
                self.assertEqual(result["status"], "PARSE_ERRORS")
                self.assertTrue(result["errors"])


HEATX_REPORT = """BLOCK: HX1      MODEL: HEATX
  LOG-MEAN TEMPERATURE DIFFERENCE:
    LMTD CORRECTION FACTOR                                  1.0000
    LMTD (CORRECTED)               K                       60.2617
                       ***  ZONE RESULTS  ***
  TEMPERATURE LEAVING EACH ZONE:
                                    HOT
        -------------------------------------------------------------
 HOT IN  |             VAP             |             COND            | HOT OUT
 ------> |                             |                             |------>
  400.0  |                        370.0|                             |  368.5
         |                             |                             |
 COLDOUT |             LIQ             |             LIQ             | COLDIN
 <------ |                             |                             |<------
  338.6  |                        313.0|                             |  300.0
         |                             |                             |
        -------------------------------------------------------------
                                    COLD
BLOCK: OTHER    MODEL: HEATER
  LMTD (CORRECTED)               K                       99.0000
"""


class HeatXReportParserTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(run_evidence, "parse_heatx_report", None)))

    def _parse(self, text):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run.rep"
            path.write_text(text, encoding="utf-8")
            return run_evidence.parse_heatx_report(path)

    def test_v15_fixture_reads_native_lmtd_and_internal_zone_minimum(self):
        result = self._parse(HEATX_REPORT)

        self.assertEqual(result["status"], "OK")
        block = result["blocks"]["hx1"]
        self.assertEqual(block["lmtd"]["value"], 60.2617)
        self.assertEqual(block["lmtd"]["unit"], "K")
        self.assertEqual(block["min_tapproach"]["value"], 57.0)
        self.assertEqual(block["min_tapproach"]["unit"], "K")
        profile = block["zone_profile"]
        self.assertEqual(profile["hot_temperatures"], [400.0, 370.0, 368.5])
        self.assertEqual(profile["cold_temperatures"], [338.6, 313.0, 300.0])
        for actual, expected in zip(profile["approaches"], [61.4, 57.0, 68.5]):
            self.assertAlmostEqual(actual, expected)

    def test_missing_empty_and_wrong_block_reports_are_explicit(self):
        self.assertEqual(run_evidence.parse_heatx_report(None)["status"], "NO_REPORT")
        with tempfile.TemporaryDirectory() as temp:
            empty = Path(temp).resolve() / "empty.rep"
            empty.write_bytes(b"")
            self.assertEqual(run_evidence.parse_heatx_report(empty)["status"], "EMPTY_REPORT")
        wrong = self._parse("BLOCK: H1 MODEL: HEATER\n  LMTD (CORRECTED) K 60.2617\n")
        self.assertEqual(wrong["status"], "HEATX_NOT_FOUND")
        self.assertEqual(wrong["blocks"], {})

    def test_bad_numbers_and_incomplete_zone_profiles_are_parse_errors(self):
        bad_lmtd = self._parse(HEATX_REPORT.replace("60.2617", "NaN", 1))
        self.assertEqual(bad_lmtd["status"], "PARSE_ERRORS")
        self.assertTrue(bad_lmtd["errors"])

        for old, new in (("370.0", "******"), ("370.0|", "|")):
            with self.subTest(old=old, new=new):
                result = self._parse(HEATX_REPORT.replace(old, new, 1))
                self.assertEqual(result["status"], "PARSE_ERRORS")
                self.assertTrue(result["errors"])

    def test_nonpositive_zone_approach_preserves_profile_as_parse_error(self):
        for cold_out, expected in (("400.0", 0.0), ("401.0", -1.0)):
            with self.subTest(cold_out=cold_out):
                result = self._parse(HEATX_REPORT.replace("338.6", cold_out, 1))

                self.assertEqual(result["status"], "PARSE_ERRORS")
                self.assertTrue(result["errors"])
                block = result["blocks"]["hx1"]
                self.assertEqual(block["status"], "PARSE_ERRORS")
                self.assertTrue(block["errors"])
                self.assertIsNotNone(block["zone_profile"])
                self.assertEqual(block["zone_profile"]["approaches"][0], expected)
                self.assertEqual(block["min_tapproach"]["value"], expected)


class HeatXDerivedMetricTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(run_evidence, "heatx_derived_metrics", None)))

    def test_countercurrent_example_and_equal_differences(self):
        result = run_evidence.heatx_derived_metrics(
            hot_in=400.0,
            hot_out=350.0,
            cold_in=281.46,
            cold_out=338.64,
        )
        self.assertAlmostEqual(result["dT1"], 61.36)
        self.assertAlmostEqual(result["dT2"], 68.54)
        self.assertAlmostEqual(result["MIN_TAPP"], 61.36)
        self.assertAlmostEqual(result["LMTD"], 64.88380232583842)

        equal = run_evidence.heatx_derived_metrics(
            hot_in=400.0,
            hot_out=350.0,
            cold_in=300.0,
            cold_out=350.0,
        )
        self.assertEqual(equal["dT1"], 50.0)
        self.assertEqual(equal["dT2"], 50.0)
        self.assertEqual(equal["LMTD"], 50.0)
        self.assertEqual(equal["MIN_TAPP"], 50.0)

    def test_nonpositive_or_nonfinite_inputs_are_rejected(self):
        valid = {
            "hot_in": 400.0,
            "hot_out": 350.0,
            "cold_in": 281.46,
            "cold_out": 338.64,
        }
        cases = (
            {"cold_out": 400.0},
            {"cold_out": 500.0},
            {"cold_in": 350.0},
            {"cold_in": 400.0},
            {"hot_in": float("nan")},
            {"hot_out": float("inf")},
            {"cold_in": float("-inf")},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                values = dict(valid) | changes
                with self.assertRaises(ValueError):
                    run_evidence.heatx_derived_metrics(**values)


RADFRAC_BLOCK_EXECUTION = "      UOS BLOCK C1 MODEL: RADFRAC            TIME = 0.03\n"


def radfrac_iteration_history(last_error="0.41990", include_results=True):
    text = RADFRAC_BLOCK_EXECUTION + (
        "Convergence iterations:\n"
        "  OL ML IL Err/Tol\n"
        "   1 1 3 4.6708\n"
        "   2 8 37 11.777\n"
        "   3 4 12 4.4401\n"
        f"   4 3 8 {last_error}\n"
    )
    if include_results:
        text += "RESULTS FOR MANIPULATED VARIABLES:\n"
    return text


class RadFracIterationEvidenceTests(unittest.TestCase):
    def _assess(self, text, execution=V15_ENGINE_COMPLETED):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "radfrac.his"
            path.write_text(text, encoding="utf-8")
            return run_evidence.assess_history(path, execution=execution)

    def test_last_iteration_error_and_final_results_are_positive_evidence(self):
        for last_error in ("0.41990", "4.1990D-01", "0.10000E+01"):
            with self.subTest(last_error=last_error):
                result = self._assess(radfrac_iteration_history(last_error))
                self.assertTrue(result["results_for_manipulated_variables"])
                self.assertLessEqual(abs(result["last_iteration_err_tol"]), 1.0)
                self.assertEqual(
                    result["convergence_basis"], "CONVERGENCE_ITERATIONS_FINAL"
                )
                self.assertEqual(result["convergence_failures"], 0)
                self.assertTrue(result["converged"])
                self.assertTrue(result["passed"])

    def test_last_iteration_error_above_one_fails(self):
        result = self._assess(radfrac_iteration_history("11.777"))

        self.assertFalse(result["passed"])
        self.assertIsNone(result["convergence_basis"])
        self.assertGreater(result["convergence_failures"], 0)

    def test_iteration_table_without_final_results_fails(self):
        result = self._assess("DESIGN-SPEC DS1\n" + radfrac_iteration_history(include_results=False))

        self.assertFalse(result["results_for_manipulated_variables"])
        self.assertFalse(result["passed"])
        self.assertIsNone(result["convergence_basis"])

    def test_missing_last_iteration_error_does_not_reuse_previous_row(self):
        text = RADFRAC_BLOCK_EXECUTION + (
            "Convergence iterations:\n"
            "  OL ML IL Err/Tol\n"
            "   1 1 3 0.50000\n"
            "   4 3 8\n"
            "RESULTS FOR MANIPULATED VARIABLES:\n"
        )
        result = self._assess(text)

        self.assertFalse(result["passed"])
        self.assertTrue(result["iteration_parse_errors"])
        self.assertIsNone(result["convergence_basis"])

    def test_nonfinite_iteration_error_fails(self):
        for value in ("NaN", "Infinity", "1.0D999"):
            with self.subTest(value=value):
                result = self._assess(radfrac_iteration_history(value))
                self.assertFalse(result["passed"])
                self.assertIsNone(result["convergence_basis"])
                self.assertTrue(result["iteration_parse_errors"])

    def test_valid_iterations_never_override_diagnostics(self):
        cases = (
            ("warnings", "*   WARNING IN INITIAL ENTHALPY CALCULATION"),
            ("errors", "*** SEVERE ERROR WHILE EXECUTING BLOCK C1"),
            ("convergence_failures", "RADFRAC NOT CONVERGED IN 25 OUTSIDE LOOP ITERATIONS"),
        )
        for key, diagnostic in cases:
            with self.subTest(key=key):
                result = self._assess(diagnostic + "\n" + radfrac_iteration_history())
                self.assertGreater(result[key], 0)
                self.assertFalse(result["passed"])


class RateSepIterationEvidenceTests(unittest.TestCase):
    def _assess(self, text, execution=V15_ENGINE_COMPLETED):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "ratesep.his"
            path.write_text(text, encoding="utf-8")
            return run_evidence.assess_history(path, execution=execution)

    def test_outer_and_ratesep_tables_do_not_require_design_spec_results(self):
        result = self._assess(
            RADFRAC_BLOCK_EXECUTION
            + "Convergence iterations:\n OL ML IL Err/Tol\n 1 1 1 0.9434\n"
            + "RateSep convergence iterations: ABSORBER\n"
            + " Iter Err/Tol\n 0 634.01\n 7 0.00015865\n"
        )

        self.assertTrue(result["passed"])
        self.assertEqual(result["convergence_basis"], "CONVERGENCE_ITERATIONS_FINAL")
        self.assertAlmostEqual(result["last_iteration_err_tol"], 0.00015865)

    def test_failure_in_any_iteration_table_blocks_acceptance(self):
        result = self._assess(
            RADFRAC_BLOCK_EXECUTION
            + "Convergence iterations:\n OL ML IL Err/Tol\n 1 1 1 0.9434\n"
            + "RateSep convergence iterations: ABSORBER\n"
            + " Iter Err/Tol\n 0 634.01\n 7 2.0\n"
        )

        self.assertFalse(result["passed"])
        self.assertTrue(any("2.0" in line for line in result["convergence_lines"]))

    def test_homotopy_segments_share_a_header_and_use_the_final_residual(self):
        result = self._assess(
            RADFRAC_BLOCK_EXECUTION
            + "Convergence iterations:\n OL ML IL Err/Tol\n 57 2 2 0.99758\n"
            + "RateSep convergence iterations: STRIPPER\n Iter Err/Tol\n"
            + " HOMOTOPY PARAMETER = 3.0000\n 0 3239.8\n 17 0.68423E-02\n"
            + " HOMOTOPY PARAMETER = 1.0000\n 0 1189.3\n 14 0.11461E-02\n"
        )

        self.assertTrue(result["passed"])
        self.assertAlmostEqual(result["last_iteration_err_tol"], 0.0011461)
        self.assertEqual(result["iteration_tables"][-1]["homotopy_parameters"], ["HOMOTOPY PARAMETER = 3.0000", "HOMOTOPY PARAMETER = 1.0000"])

    def test_unrelated_numeric_report_lines_after_table_do_not_block(self):
        result = self._assess(
            RADFRAC_BLOCK_EXECUTION
            + "Convergence iterations:\n OL ML IL Err/Tol\n 1 1 1 0.9434\n"
            + "RESULTS FOR MANIPULATED VARIABLES:\nREPORT SECTION\n1 2\n"
        )

        self.assertTrue(result["passed"])
        self.assertFalse(result["iteration_parse_errors"])


class RunSummaryWriterTests(unittest.TestCase):
    def test_writes_stable_utf8_json(self) -> None:
        payload = {"status": "NO_ERROR_WARNING_LINES_FOUND", "label": "运行完成"}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "run_summary.json"
            write_run_summary(path, payload)

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)
            self.assertTrue(path.read_bytes().endswith(b"\n"))
            self.assertEqual(list(json.loads(path.read_text(encoding="utf-8"))), sorted(payload))

    def test_non_finite_numbers_are_not_written_as_non_standard_json(self) -> None:
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(ValueError):
                    write_run_summary(Path(temp).resolve() / "summary.json", {"value": value})


if __name__ == "__main__":
    unittest.main()
