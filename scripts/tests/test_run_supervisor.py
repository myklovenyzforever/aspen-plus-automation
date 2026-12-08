from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"supervision_test_{name}", SCRIPT_DIR / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = _load("aspen_plus_bridge")
build_from_input = _load("build_from_input")
flowsheet_patch = _load("flowsheet_patch")
import run_case_and_verify as formal_runner


def _heater_spec():
    return {
        "name": "supervised-heater",
        "property_method": "PENG-ROB",
        "components": ["WATER", "ETHANOL"],
        "streams": [
            {
                "id": "FEED",
                "role": "feed",
                "temperature": {"value": 300, "unit": "K"},
                "pressure": {"value": 1, "unit": "bar"},
                "flow": {"value": 10, "unit": "kmol/hr"},
                "composition": {"WATER": 0.5, "ETHANOL": 0.5},
            },
            {"id": "PRODUCT", "role": "product"},
        ],
        "blocks": [{"id": "H1", "type": "HEATER", "parameters": {"TEMP": 350, "PRES": 1}}],
        "connections": [
            {"from": "FEED", "to": "H1:IN"},
            {"from": "H1:OUT", "to": "PRODUCT"},
        ],
        "results": [{
            "path": r"\Data\Streams\PRODUCT\Output\RES_TEMP",
            "unit": "K",
            "comparator": "==",
            "value": 350,
            "tolerance": 0.1,
            "required": True,
        }],
    }


def _worker_summary(spec, returncode=7):
    return {
        "status": "NOT_DELIVERABLE",
        "delivery_complete": False,
        "targets": [dict(spec["results"][0], status="PASS")],
        "readback": {"quantitative": False, "values": {}},
        "cold_reopen": {"status": "NOT_RUN", "comparison": {"status": "NOT_RUN", "mismatches": []}},
        "diagnostics": ["fake worker failure"],
        "worker_returncode": returncode,
        "worker_stderr": '{"error": "fake worker failure"}\n',
    }


class FormalRunnerAdapterTests(unittest.TestCase):
    def setUp(self):
        self.run_supervised = getattr(bridge, "run_case_via_formal_cli", None)
        self.assertTrue(callable(self.run_supervised), "formal supervised runner adapter is missing")

    def _paths(self, root):
        workspace = root / "task with space"
        workspace.mkdir()
        source = root / "源 case.inp"
        source.write_text("TITLE 'offline fake'\n", encoding="utf-8")
        return workspace, source

    def test_timeout_preserves_deadline_pid_cleanup_and_structured_stderr(self):
        supervised = {
            "status": "TIMEOUT",
            "timed_out": True,
            "returncode": -9,
            "stdout": "",
            "stderr": '{"error": "永久阻塞"}\n',
            "cleanup": {
                "ownership_status": "RUN_ID_MATCHED",
                "worker_terminated": True,
                "terminated_aspen_pids": [321],
                "pending_cleanup": False,
            },
        }
        with tempfile.TemporaryDirectory() as temp:
            workspace, source = self._paths(Path(temp).resolve())
            stderr = io.StringIO()
            with (
                mock.patch.object(formal_runner, "supervise_worker", return_value=supervised) as supervise,
                contextlib.redirect_stderr(stderr),
            ):
                summary = self.run_supervised(
                    workspace,
                    source,
                    allow_run=True,
                    timeout=3,
                    hard_timeout=0.15,
                    stop_grace=0.05,
                    run_id="blocked-entry",
                )
            command = supervise.call_args.args[0]
            evidence = workspace / "evidence" / "run-blocked-entry"
            supervision_exists = (evidence / "supervision.json").is_file()
            persisted_status = json.loads(
                (evidence / "run_summary.json").read_text(encoding="utf-8")
            )["status"]

        self.assertIn("--worker", command)
        self.assertIn("--allow-run", command)
        self.assertEqual(supervise.call_args.kwargs["timeout"], 0.15)
        self.assertEqual(supervise.call_args.kwargs["stop_grace"], 0.05)
        self.assertEqual(supervise.call_args.kwargs["run_id"], "blocked-entry")
        self.assertEqual(summary["status"], "TIMEOUT")
        self.assertEqual(summary["worker_returncode"], -9)
        self.assertEqual(summary["formal_cli_returncode"], 1)
        self.assertEqual(summary["worker_stderr"], '{"error": "永久阻塞"}\n')
        self.assertEqual(summary["supervision"]["cleanup"]["terminated_aspen_pids"], [321])
        self.assertTrue(summary["supervision"]["cleanup"]["worker_terminated"])
        self.assertEqual(stderr.getvalue(), '{"error": "永久阻塞"}\n')
        self.assertTrue(supervision_exists)
        self.assertEqual(persisted_status, "TIMEOUT")

    def test_real_blocking_formal_worker_is_killed_without_unowned_pid_cleanup(self):
        import time
        import aspen_connection

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace, source = self._paths(root)
            worker = root / "fake worker.py"
            worker.write_text(
                "import time\nwhile True:\n    time.sleep(60)\n",
                encoding="utf-8",
            )
            started = time.monotonic()
            with (
                mock.patch.object(formal_runner, "__file__", str(worker)),
                mock.patch.object(
                    aspen_connection, "_terminate_pid", create=True
                ) as terminate,
            ):
                summary = self.run_supervised(
                    workspace,
                    source,
                    allow_run=True,
                    hard_timeout=0.15,
                    stop_grace=0.05,
                    run_id="real-blocked-entry",
                )
            elapsed = time.monotonic() - started
            cleanup = summary["supervision"]["cleanup"]
            stop_request = json.loads(
                (workspace / "evidence" / "run-real-blocked-entry" / "stop-request.json")
                .read_text(encoding="utf-8")
            )

            self.assertEqual(summary["status"], "TIMEOUT")
            self.assertEqual(summary["formal_cli_returncode"], 1)
            self.assertLess(elapsed, 5.0)
            self.assertIsInstance(summary["supervision"]["worker_pid"], int)
            self.assertTrue(cleanup["worker_terminated"])
            self.assertEqual(cleanup["ownership_status"], "UNKNOWN")
            self.assertEqual(cleanup["terminated_aspen_pids"], [])
            self.assertTrue(cleanup["pending_cleanup"])
            self.assertEqual(stop_request["run_id"], "real-blocked-entry")
            self.assertFalse(summary["supervision"]["stop_request"]["acknowledged"])
            terminate.assert_not_called()

    def test_real_worker_preserves_gbk_stderr_and_exit_code(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace, source = self._paths(root)
            worker = root / "encoding worker.py"
            worker.write_text(
                "import sys\n"
                "sys.stdout.buffer.write(b'{\"status\": \"NOT_DELIVERABLE\", \"diagnostics\": []}\\n')\n"
                "sys.stderr.buffer.write('{\"error\": \"编码失败\"}\\n'.encode('gbk'))\n"
                "raise SystemExit(7)\n",
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with (
                mock.patch.object(formal_runner, "__file__", str(worker)),
                contextlib.redirect_stderr(stderr),
            ):
                summary = self.run_supervised(
                    workspace,
                    source,
                    allow_run=True,
                    run_id="encoding-exit-entry",
                )

            self.assertEqual(summary["status"], "NOT_DELIVERABLE")
            self.assertEqual(summary["worker_returncode"], 7)
            self.assertEqual(summary["formal_cli_returncode"], 7)
            self.assertEqual(summary["worker_stderr"], '{"error": "编码失败"}\n')
            self.assertEqual(stderr.getvalue(), '{"error": "编码失败"}\n')

    def test_missing_worker_json_is_failure_and_exit_code_is_not_lost(self):
        supervised = {
            "status": "FAILED",
            "returncode": 7,
            "stdout": "",
            "stderr": '{"error": "worker exploded"}\n',
        }
        with tempfile.TemporaryDirectory() as temp:
            workspace, source = self._paths(Path(temp).resolve())
            stderr = io.StringIO()
            with (
                mock.patch.object(formal_runner, "supervise_worker", return_value=supervised),
                contextlib.redirect_stderr(stderr),
            ):
                summary = self.run_supervised(
                    workspace,
                    source,
                    allow_run=True,
                    run_id="failed-entry",
                )

        self.assertEqual(summary["status"], "NOT_DELIVERABLE")
        self.assertFalse(summary["delivery_complete"])
        self.assertEqual(summary["worker_returncode"], 7)
        self.assertEqual(summary["worker_stderr"], '{"error": "worker exploded"}\n')
        self.assertIn("JSON", " ".join(summary["diagnostics"]))
        self.assertEqual(stderr.getvalue(), '{"error": "worker exploded"}\n')

    def test_completed_worker_json_and_stderr_are_preserved(self):
        payload = {
            "status": "PASS",
            "delivery_complete": True,
            "readback": {"quantitative": True, "values": {"duty": 1.0}},
            "targets": [],
            "cold_reopen": {
                "status": "PASS",
                "comparison": {"status": "PASS", "mismatches": []},
            },
            "diagnostics": [],
        }
        supervised = {
            "status": "COMPLETED",
            "returncode": 0,
            "stdout": json.dumps(payload) + "\n",
            "stderr": '{"warning": "documented"}\n',
        }
        with tempfile.TemporaryDirectory() as temp:
            workspace, source = self._paths(Path(temp).resolve())
            stderr = io.StringIO()
            with (
                mock.patch.object(formal_runner, "supervise_worker", return_value=supervised),
                contextlib.redirect_stderr(stderr),
            ):
                summary = self.run_supervised(workspace, source, allow_run=True)

        self.assertEqual(summary["status"], "PASS")
        self.assertTrue(summary["delivery_complete"])
        self.assertEqual(summary["cold_reopen"]["comparison"]["status"], "PASS")
        self.assertEqual(summary["worker_returncode"], 0)
        self.assertEqual(summary["worker_stderr"], '{"warning": "documented"}\n')
        self.assertEqual(stderr.getvalue(), '{"warning": "documented"}\n')


class FormalCliEntryTests(unittest.TestCase):
    def test_build_allow_run_uses_supervised_runner_and_returns_worker_code(self):
        spec = _heater_spec()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            spec_path = root / "process.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            with (
                mock.patch.object(
                    build_from_input,
                    "run_case_via_formal_cli",
                    create=True,
                    return_value=_worker_summary(spec),
                ) as runner,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                returncode = build_from_input.main([
                    "--spec", str(spec_path),
                    "--workspace", str(workspace),
                    "--allow-run",
                    "--hard-timeout", "0.2",
                    "--stop-grace", "0.05",
                    "--run-id", "build-entry",
                ])

        self.assertEqual(returncode, 7)
        self.assertTrue(runner.call_args.kwargs["allow_run"])
        self.assertEqual(runner.call_args.kwargs["hard_timeout"], 0.2)
        self.assertEqual(runner.call_args.kwargs["stop_grace"], 0.05)
        self.assertEqual(runner.call_args.kwargs["run_id"], "build-entry")

    def test_patch_run_uses_supervised_runner_after_patch_and_returns_worker_code(self):
        spec = _heater_spec()
        patch = {
            "patch_id": "patch-entry",
            "operations": [{"op": "set", "path": r"\Data\Blocks\B1\Input\TEMP", "value": 50.0}],
            "run": {"allow_run": True},
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "task"
            workspace.mkdir()
            source = root / "source.bkp"
            source.write_bytes(b"source")
            patch_path = root / "patch.json"
            patch_path.write_text(json.dumps(patch), encoding="utf-8")
            connection = mock.MagicMock()
            connection.__enter__.return_value = object()
            connection.__exit__.return_value = False

            def apply_patch(_connection, _case, _patch, _workspace, *, run_case_func):
                summary = run_case_func(workspace / "run", source, allow_run=True)
                return {
                    "status": summary["status"],
                    "patch_status": "APPLIED",
                    "deliverable": False,
                    "run_verification": summary["status"],
                    "run_summary": summary,
                    "topology_diff": {"preserved": True},
                }

            with (
                mock.patch.object(flowsheet_patch, "AspenConnection", return_value=connection),
                mock.patch.object(flowsheet_patch, "apply_patch", side_effect=apply_patch),
                mock.patch.object(
                    flowsheet_patch,
                    "run_case_via_formal_cli",
                    create=True,
                    return_value=_worker_summary(spec),
                ) as runner,
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                returncode = flowsheet_patch.main([
                    "apply",
                    "--case", str(source),
                    "--patch", str(patch_path),
                    "--workspace", str(workspace),
                    "--hard-timeout", "0.2",
                    "--stop-grace", "0.05",
                    "--run-id", "patch-entry",
                ])

        self.assertEqual(returncode, 7)
        self.assertEqual(runner.call_args.kwargs["hard_timeout"], 0.2)
        self.assertEqual(runner.call_args.kwargs["stop_grace"], 0.05)
        self.assertEqual(runner.call_args.kwargs["run_id"], "patch-entry")
        self.assertTrue(json.loads(output.getvalue())["topology_diff"]["preserved"])


if __name__ == "__main__":
    unittest.main()
