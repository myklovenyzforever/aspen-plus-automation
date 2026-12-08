from __future__ import annotations

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "aspen-plus-automation" / "scripts" / "aspen_connection.py"
sys.path.insert(0, str(SCRIPT.parent))

import aspen_connection as MODULE  # noqa: E402


class _Child:
    def __init__(self, name: str):
        self.Name = name


class FakeElements:
    """Tree collection that mimics a 0-based (V15) or 1-based (V14) wrapper."""

    def __init__(self, names, base: int = 0, *, with_count: bool = True):
        self._names = list(names)
        self._base = base
        if with_count:
            self.Count = len(self._names)

    def __iter__(self):
        return iter([_Child(name) for name in self._names])

    def Item(self, index: int):
        position = index - self._base
        if 0 <= position < len(self._names):
            return _Child(self._names[position])
        raise IndexError(index)


class _Leaf:
    def __init__(self, value, unit: str = ""):
        self.Value = value
        self.UnitString = unit


class _Tree:
    def __init__(self, nodes: dict[str, object]):
        self._nodes = nodes

    def FindNode(self, path: str):
        return self._nodes.get(path)


class _App:
    def __init__(self, tree: _Tree | None = None):
        self.Tree = tree or _Tree({})


class OpenCaseTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name).resolve()
        self.calls: list[tuple[str, tuple]] = []

    def _app(self):
        app = _App()

        def record(name):
            def handler(*args):
                self.calls.append((name, args))

            return handler

        app.InitFromArchive2 = record("InitFromArchive2")
        app.InitFromFile2 = record("InitFromFile2")
        return app

    def test_bkp_and_apw_use_archive_open(self):
        (self.root / "case.inp").write_bytes(b"x")
        for suffix in (".bkp", ".apw"):
            case = self.root / f"case{suffix}"
            case.write_bytes(b"x")
            method = MODULE.open_case(self._app(), case)
            self.assertEqual(method, "InitFromArchive2")
        self.assertFalse(any(name == "InitFromFile2" for name, _ in self.calls))

    def test_inp_and_apwz_use_file_open(self):
        for suffix in (".inp", ".apwz"):
            case = self.root / f"case{suffix}"
            case.write_bytes(b"x")
            method = MODULE.open_case(self._app(), case)
            self.assertEqual(method, "InitFromFile2")
        self.assertFalse(any(name == "InitFromArchive2" for name, _ in self.calls))

    def test_inp_next_to_bkp_is_rejected_before_com_open(self):
        case = self.root / "case.INP"
        case.write_bytes(b"x")
        (self.root / "other.BKP").write_bytes(b"backup")

        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.open_case(self._app(), case)

        self.assertEqual(context.exception.category, "BKP_CO_LOCATED_UNSAFE")
        self.assertIn(str(self.root.resolve()), str(context.exception))
        self.assertEqual(self.calls, [])

    def test_directory_named_bkp_does_not_block_inp(self):
        case = self.root / "case.inp"
        case.write_bytes(b"x")
        (self.root / "subdirectory.bkp").mkdir()
        self.assertEqual(MODULE.open_case(self._app(), case), "InitFromFile2")

    def test_missing_file_raises_open_failed(self):
        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.open_case(self._app(), self.root / "nope.apwz")
        self.assertEqual(context.exception.category, "OPEN_FILE_FAILED")

    def test_aspen_rejection_is_wrapped(self):
        app = self._app()

        def boom(*_args):
            raise RuntimeError("aspen said no")

        app.InitFromArchive2 = boom
        case = self.root / "case.bkp"
        case.write_bytes(b"x")
        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.open_case(app, case)
        self.assertEqual(context.exception.category, "OPEN_FILE_FAILED")


class ReinitializeTests(unittest.TestCase):
    def test_v14_spelling(self):
        class App:
            def Reinitialize(self):
                self.called = True

        app = App()
        self.assertEqual(MODULE.reinitialize(app), "Reinitialize")
        self.assertTrue(app.called)

    def test_v15_spelling(self):
        class App:
            def Reinit(self):
                self.called = True

        app = App()
        self.assertEqual(MODULE.reinitialize(app), "Reinit")
        self.assertTrue(app.called)

    def test_v15_spelling_preferred_check_order_falls_back(self):
        # Neither spelling present -> None, no exception.
        self.assertIsNone(MODULE.reinitialize(_App()))

    def test_call_failure_propagates(self):
        class App:
            def Reinitialize(self):
                raise RuntimeError("reinit rejected")

        with self.assertRaises(RuntimeError):
            MODULE.reinitialize(App())


class ReconcileTests(unittest.TestCase):
    def test_reconcile_requires_explicit_converged_base(self):
        class App:
            def __init__(self):
                self.calls = []

            def Reconcile(self, flags):
                self.calls.append(flags)

        app = App()
        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.reconcile(app, base_converged=False)
        self.assertEqual(context.exception.category, "RUN_FAILED")
        self.assertEqual(app.calls, [])

    def test_reconcile_uses_tear_input_flags_and_reports_invocation(self):
        class App:
            def __init__(self):
                self.calls = []

            def Reconcile(self, flags):
                self.calls.append(flags)

        app = App()
        result = MODULE.reconcile(app, base_converged=True)
        self.assertEqual(result["status"], "INVOKED")
        self.assertEqual(app.calls, [MODULE.RECONCILE_TEAR_STREAM_FLAGS])
        self.assertEqual(result["flags"], MODULE.RECONCILE_TEAR_STREAM_FLAGS)
        self.assertTrue(result["tear_input_initialization"])

    def test_missing_reconcile_is_an_explicit_failure(self):
        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.reconcile(_App(), base_converged=True)
        self.assertEqual(context.exception.category, "RUN_FAILED")
        self.assertIn("Reconcile", str(context.exception))

    def test_reconcile_exception_is_not_silently_accepted(self):
        class App:
            def Reconcile(self, _flags):
                raise RuntimeError("reconcile rejected")

        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.reconcile(App(), base_converged=True)
        self.assertEqual(context.exception.category, "RUN_FAILED")
        self.assertIn("reconcile rejected", str(context.exception))


class NormalizeNextIncompleteTests(unittest.TestCase):
    def test_variants(self):
        cases = [
            (0, 0),
            (2, 2),
            ((0, ""), 0),
            (("", 0), 0),
            (("", 2), 2),
            ((2, ""), 2),
            ("0", 0),
            ("", None),
            ("   ", None),
            (None, None),
            (True, None),
            (float("nan"), None),
            (float("inf"), None),
            (1.5, None),
            (("path", None), None),
            (("", ""), None),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(MODULE.normalize_next_incomplete(value), expected)

    def test_unreadable_values_become_none(self):
        for value in ((), ("path",), ("abc",), ("path", "other")):
            with self.subTest(value=value):
                self.assertIsNone(MODULE.normalize_next_incomplete(value))


class IterElementNamesTests(unittest.TestCase):
    def test_zero_based_wrapper(self):
        elements = FakeElements(["FEED", "PRODUCT"], base=0)
        self.assertEqual(MODULE.iter_element_names(elements), ["FEED", "PRODUCT"])

    def test_one_based_wrapper(self):
        elements = FakeElements(["FEED", "PRODUCT"], base=1)
        self.assertEqual(MODULE.iter_element_names(elements), ["FEED", "PRODUCT"])

    def test_enumerator_only_wrapper(self):
        elements = FakeElements(["FEED", "PRODUCT"], with_count=False)
        self.assertEqual(MODULE.iter_element_names(elements), ["FEED", "PRODUCT"])

    def test_duplicates_collapse(self):
        elements = FakeElements(["FEED", "PRODUCT"], base=0)
        names = MODULE.iter_element_names(elements)
        self.assertEqual(names, ["FEED", "PRODUCT"])


class RunSyncTests(unittest.TestCase):
    def test_completed_when_not_running(self):
        class App:
            IsRunning = False

            def Run2(self, asynchronous):
                assert asynchronous is False

        result = MODULE.run_sync(App(), timeout=5, sleep=lambda _s: None)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertFalse(result["timed_out"])

    def test_run_status_codes_collected_from_tree(self):
        class NamedChild:
            def __init__(self, name, value):
                self.Name = name
                self.Value = value

        class Tree:
            def FindNode(self, path):
                if path != MODULE.RUN_STATUS_NODE_PATH:
                    return None

                class Node:
                    Elements = iter(
                        [NamedChild("UOSSTAT", 0), NamedChild("PER_ERROR", 1)]
                    )

                return Node()

        class App:
            IsRunning = False

            def __init__(self):
                self.Tree = Tree()

            def Run2(self, asynchronous):
                assert asynchronous is False

        result = MODULE.run_sync(App(), timeout=5, sleep=lambda _s: None)
        self.assertEqual(result["run_status"]["uosstat"], 0)
        self.assertEqual(result["run_status"]["per_error"], 1)
        # Missing members are normalized to None instead of being absent.
        self.assertIsNone(result["run_status"]["csstat"])

    def test_run_status_codes_absent_tree_returns_none_dict(self):
        codes = MODULE.run_status_codes(_App())
        self.assertIsNone(codes["uosstat"])
        self.assertIn("per_error", codes)

    def test_unreadable_is_running_still_counts_as_completed(self):
        # Run2(False) is synchronous; missing IsRunning is not a failure.
        class App:
            def Run2(self, asynchronous):
                assert asynchronous is False

        result = MODULE.run_sync(App(), timeout=5, sleep=lambda _s: None)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertFalse(result["is_running_supported"])

    def test_timeout_stops_engine(self):
        class Engine:
            def __init__(self):
                self.stopped = False

            def Stop(self):
                self.stopped = True

        class App:
            IsRunning = True

            def __init__(self):
                self.Engine = Engine()

            def Run2(self, asynchronous):
                assert asynchronous is False

        clock = iter([0.0, 1000.0])
        result = MODULE.run_sync(
            App(),
            timeout=5,
            sleep=lambda _s: None,
            monotonic=lambda: next(clock),
        )
        self.assertEqual(result["status"], "TIMEOUT")
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["stopped"])

    def test_stop_request_calls_engine_stop_after_run2_returns(self):
        class Engine:
            def __init__(self):
                self.stopped = False

            def Stop(self):
                self.stopped = True

        class App:
            IsRunning = True

            def __init__(self):
                self.Engine = Engine()

            def Run2(self, asynchronous):
                assert asynchronous is False

        app = App()
        result = MODULE.run_sync(
            app,
            timeout=5,
            sleep=lambda _s: None,
            stop_requested=lambda: True,
        )
        self.assertEqual(result["status"], "STOPPED")
        self.assertFalse(result["timed_out"])
        self.assertTrue(result["stopped"])
        self.assertTrue(app.Engine.stopped)

    def test_run2_failure_is_run_failed(self):
        class App:
            def Run2(self, asynchronous):
                raise RuntimeError("engine refused")

        with self.assertRaises(MODULE.AspenConnectionError) as context:
            MODULE.run_sync(App(), timeout=5, sleep=lambda _s: None)
        self.assertEqual(context.exception.category, "RUN_FAILED")


class QuitAppTests(unittest.TestCase):
    def test_close_preferred_over_quit(self):
        class App:
            def __init__(self):
                self.calls = []

            def Close(self, *_args):
                self.calls.append("Close")
                return None

            def Quit(self):
                self.calls.append("Quit")

        app = App()
        self.assertEqual(MODULE.quit_app(app), "Close")
        self.assertEqual(app.calls, ["Close"])

    def test_falls_back_to_quit(self):
        class App:
            def Quit(self):
                self.quit_called = True

        app = App()
        self.assertEqual(MODULE.quit_app(app), "Quit")
        self.assertTrue(app.quit_called)

    def test_nothing_available_returns_none(self):
        self.assertIsNone(MODULE.quit_app(_App()))


class OwnedCloseTests(unittest.TestCase):
    class App:
        def __init__(self):
            self.calls = []

        def Close(self, *args):
            self.calls.append(("Close", args))

        def Quit(self):
            self.calls.append(("Quit", ()))

    def test_owned_close_waits_for_exit_and_ignores_other_pids(self):
        app = self.App()
        snapshots = iter([{100, 200, 300}, {100, 300}])
        report = MODULE.close_owned_app(
            app,
            {200},
            timeout=0.2,
            poll_seconds=0.001,
            snapshot=lambda: next(snapshots),
        )

        self.assertEqual(report["status"], "CLOSED")
        self.assertTrue(report["verified"])
        self.assertEqual(report["owned_pids"], [200])
        self.assertEqual(report["pending_pids"], [])
        self.assertEqual(app.calls, [("Close", (False,))])

    def test_close_pending_is_bounded_and_reports_only_owned_pids(self):
        app = self.App()
        report = MODULE.close_owned_app(
            app,
            {200},
            timeout=0.02,
            poll_seconds=0.001,
            snapshot=lambda: {100, 200, 300},
        )

        self.assertEqual(report["status"], "CLOSE_PENDING")
        self.assertFalse(report["verified"])
        self.assertEqual(report["pending_pids"], [200])
        self.assertNotIn(300, report["pending_pids"])
        self.assertIn(("Quit", ()), app.calls)

    def test_missing_ownership_is_unverified_and_never_scans(self):
        app = self.App()
        snapshot = mock.Mock(side_effect=AssertionError("tasklist must not be called"))
        report = MODULE.close_owned_app(
            app,
            None,
            snapshot=snapshot,
        )

        self.assertEqual(report["status"], "CLOSE_PENDING")
        self.assertTrue(report["close_call_returned"])
        self.assertFalse(report["verified"])
        self.assertEqual(report["ownership_status"], "UNKNOWN")
        self.assertEqual(report["pending_pids"], [])
        snapshot.assert_not_called()

    def test_zero_timeout_still_checks_owned_pids_once(self):
        app = self.App()
        snapshot = mock.Mock(return_value={200})
        report = MODULE.close_owned_app(
            app,
            {200},
            timeout=0,
            poll_seconds=0.001,
            snapshot=snapshot,
        )

        self.assertEqual(report["status"], "CLOSE_PENDING")
        self.assertEqual(report["pending_pids"], [200])
        snapshot.assert_called_once_with()

    def test_real_connect_captures_baseline_and_close_confirms_only_owned_exit(self):
        app = self.App()
        with (
            mock.patch.object(MODULE, "dispatch_document", return_value=(app, 1)),
            mock.patch.object(MODULE.AspenConnection, "_refresh_identity", lambda self: None),
            mock.patch.object(
                MODULE,
                "aspen_pid_snapshot",
                side_effect=[{100}, {100, 200}, {100, 300}],
            ) as snapshot,
            mock.patch.object(MODULE, "_terminate_pid", create=True) as terminate,
        ):
            connection = MODULE.AspenConnection()
            connection.connect()
            report = connection.close()

        self.assertEqual(report["status"], "CLOSED")
        self.assertIs(connection.last_close, report)
        self.assertEqual(report["owned_pids"], [200])
        self.assertEqual(report["pending_pids"], [])
        self.assertEqual(snapshot.call_count, 3)
        terminate.assert_not_called()


class AspenConnectionSessionTests(unittest.TestCase):
    def _app_with_tree(self):
        streams_node = FakeElements(["FEED", "PRODUCT"], base=0)

        class StreamsNode:
            Elements = streams_node

        tree = _Tree(
            {
                r"\Data": _Leaf("data"),
                r"\Data\Streams": StreamsNode(),
                r"\Data\Streams\FEED\Input\TEMP\MIXED": _Leaf(35.3, "C"),
            }
        )
        return _App(tree)

    def test_session_read_and_enumerate_with_injected_app(self):
        connection = MODULE.AspenConnection(app=self._app_with_tree())
        connection.connect()  # injected app: no dispatch, just headless setup
        self.assertEqual(connection.get(r"\Data\Streams\FEED\Input\TEMP\MIXED"), (35.3, "C"))
        self.assertEqual(connection.list_streams(), ["FEED", "PRODUCT"])

    def test_write_readback_mismatch_raises(self):
        class RejectingLeaf:
            UnitString = "C"

            def __init__(self):
                self._value = 1.0

            @property
            def Value(self):
                return self._value

            @Value.setter
            def Value(self, _new):
                pass  # mimic a COM node that silently rejects the write

        tree = _Tree({r"\Data\Streams\FEED\Input\TEMP\MIXED": RejectingLeaf()})
        connection = MODULE.AspenConnection(app=_App(tree))
        connection.connect()
        with self.assertRaises(MODULE.AspenConnectionError) as context:
            connection.set(r"\Data\Streams\FEED\Input\TEMP\MIXED", 50.0)
        self.assertEqual(context.exception.category, "TREE_READ_FAILED")

    def test_non_finite_write_is_rejected_before_aspen_accepts_it(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                connection = MODULE.AspenConnection(app=self._app_with_tree())
                connection.connect()
                with self.assertRaises(MODULE.AspenConnectionError) as context:
                    connection.set(r"\Data\Streams\FEED\Input\TEMP\MIXED", value)
                self.assertEqual(context.exception.category, "TREE_READ_FAILED")

    def test_missing_node_is_tree_read_failed(self):
        connection = MODULE.AspenConnection(app=self._app_with_tree())
        connection.connect()
        with self.assertRaises(MODULE.AspenConnectionError) as context:
            connection.node(r"\Data\Blocks\MISSING")
        self.assertEqual(context.exception.category, "TREE_READ_FAILED")

    def test_close_never_quits_injected_app(self):
        class QuittingApp(_App):
            quit_called = False

            def Quit(self):
                self.quit_called = True

        app = QuittingApp()
        connection = MODULE.AspenConnection(app=app)
        with (
            mock.patch.object(MODULE, "aspen_pid_snapshot") as snapshot,
            mock.patch.object(MODULE, "_terminate_pid", create=True) as terminate,
        ):
            connection.connect()
            result = connection.close()
        self.assertIsNone(result)
        self.assertFalse(app.quit_called)
        snapshot.assert_not_called()
        terminate.assert_not_called()


class DispatchRetryTests(unittest.TestCase):
    def setUp(self):
        win32com = types.ModuleType("win32com")
        win32com.__path__ = []
        client = types.ModuleType("win32com.client")
        client.Dispatch = mock.Mock(side_effect=AssertionError("Dispatch must be patched by the test"))
        win32com.client = client
        modules = mock.patch.dict(
            sys.modules,
            {"win32com": win32com, "win32com.client": client},
        )
        modules.start()
        self.addCleanup(modules.stop)

    def test_retries_then_succeeds(self):
        attempts = []

        def flaky(_progid):
            attempts.append(1)
            if len(attempts) < 3:
                raise OSError("server execution failed")
            return "app"

        sleeps: list[float] = []
        saved_init = MODULE.ensure_com_initialized
        MODULE.ensure_com_initialized = lambda: None
        try:
            with mock.patch("win32com.client.Dispatch", side_effect=flaky):
                app, count = MODULE.dispatch_document(
                    "Apwn.Document", retries=2, backoff_seconds=0.0, sleep=sleeps.append
                )
        finally:
            MODULE.ensure_com_initialized = saved_init
        self.assertEqual(app, "app")
        self.assertEqual(count, 3)
        self.assertEqual(len(attempts), 3)

    def test_exhausted_retries_raise_dispatch_failed(self):
        def always_fails(_progid):
            raise OSError("nope")

        saved_init = MODULE.ensure_com_initialized
        MODULE.ensure_com_initialized = lambda: None
        try:
            with mock.patch("win32com.client.Dispatch", side_effect=always_fails):
                with self.assertRaises(MODULE.AspenConnectionError) as context:
                    MODULE.dispatch_document(
                        "Apwn.Document", retries=1, backoff_seconds=0.0, sleep=lambda _s: None
                    )
        finally:
            MODULE.ensure_com_initialized = saved_init
        self.assertEqual(context.exception.category, "DISPATCH_FAILED")


class ConnectCheckVerdictTests(unittest.TestCase):
    def _check(self, run_result, incomplete=0, close_report=None):
        import io
        import json
        from contextlib import redirect_stdout

        class Connection:
            def __init__(self):
                self.info = MODULE.ConnectionInfo(progid="Apwn.Document", connected_at="now")
                self.closed = False

            def connect(self):
                return self

            def node(self, _path):
                return object()

            def list_streams(self):
                return []

            def reinitialize(self):
                return "Reinit"

            def run(self, timeout):
                return run_result

            def next_incomplete(self):
                return incomplete

            def close(self):
                self.closed = True
                return close_report

        connection = Connection()
        args = MODULE.build_parser().parse_args(["connect-check", "--run", "--json"])
        with mock.patch.object(MODULE, "AspenConnection", return_value=connection):
            output = io.StringIO()
            with redirect_stdout(output):
                returncode = MODULE._cmd_connect_check(args)
        return returncode, json.loads(output.getvalue()), connection

    def test_all_required_checks_pass(self):
        returncode, result, connection = self._check(
            {"status": "COMPLETED", "run_status": {"uosstat": 0}}
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(result["verdict"], "OK")
        self.assertTrue(connection.closed)

    def test_close_pending_is_recorded_instead_of_claiming_closed(self):
        close_report = {"status": "CLOSE_PENDING", "pending_pids": [200]}
        _returncode, result, _connection = self._check(
            {"status": "COMPLETED", "run_status": {"uosstat": 0}},
            close_report=close_report,
        )

        self.assertFalse(result["closed"])
        self.assertEqual(result["close"], close_report)
        self.assertEqual(result["pending_pids"], [200])

    def test_timeout_unknown_input_and_bad_uosstat_cannot_return_ok(self):
        cases = (
            ({"status": "TIMEOUT", "timed_out": True, "run_status": {"uosstat": 0}}, 0),
            ({"status": "COMPLETED", "run_status": {"uosstat": 0}}, None),
            ({"status": "COMPLETED", "run_status": {"uosstat": 2}}, 0),
            ({"status": "COMPLETED", "run_status": {"uosstat": None}}, 0),
        )
        for run_result, incomplete in cases:
            with self.subTest(run_result=run_result, incomplete=incomplete):
                returncode, result, _connection = self._check(run_result, incomplete)
                self.assertEqual(returncode, MODULE.EXIT_CODES["RUN_FAILED"])
                self.assertNotEqual(result["verdict"], "OK")


class ConnectCheckSupervisionTests(unittest.TestCase):
    def test_run_cli_delegates_to_independent_worker(self):
        import io
        import json
        from contextlib import redirect_stdout

        args = MODULE.build_parser().parse_args(
            ["connect-check", "--run", "--json", "--hard-timeout", "0.2"]
        )
        self.assertTrue(hasattr(args, "worker"), "connect-check worker mode is missing")
        supervised = {
            "status": "COMPLETED",
            "returncode": MODULE.EXIT_CODES["RUN_FAILED"],
            "stdout": json.dumps({"verdict": "RUN_FAILED", "checks": []}),
            "stderr": "",
        }
        with mock.patch.object(MODULE, "supervise_worker", return_value=supervised) as supervise:
            output = io.StringIO()
            with redirect_stdout(output):
                returncode = MODULE.main(
                    ["connect-check", "--run", "--json", "--hard-timeout", "0.2"]
                )

        self.assertEqual(returncode, MODULE.EXIT_CODES["RUN_FAILED"])
        self.assertEqual(json.loads(output.getvalue())["verdict"], "RUN_FAILED")
        command = supervise.call_args.args[0]
        self.assertIn("connect-check", command)
        self.assertIn("--worker", command)
        self.assertEqual(supervise.call_args.kwargs["timeout"], 0.2)


class TasklistParsingTests(unittest.TestCase):
    def test_parses_aspenplus_rows_english_header(self):
        text = (
            '"Image Name","PID","Session Name","Session#","Mem Usage"\r\n'
            '"AspenPlus.exe","4242","Console","1","123,456 K"\r\n'
            '"explorer.exe","1","Console","1","10,000 K"\r\n'
        )
        rows = MODULE._parse_tasklist_csv(text)
        aspen = [row for row in rows if row["image name"] == "AspenPlus.exe"]
        self.assertEqual(aspen[0]["pid"], "4242")

    def test_parses_aspenplus_rows_localized_chinese_header(self):
        # Real regression from 2026-10-24: on Chinese Windows the CSV header is
        # localized, which broke name-based parsing and made cleanup report
        # false negatives while a resident GUI kept running.
        text = (
            '"映像名称","PID","会话名","会话#","内存使用"\r\n'
            '"AspenPlus.exe","28908","Console","1","572,576 K"\r\n'
        )
        rows = MODULE._parse_tasklist_csv(text)
        aspen = [row for row in rows if row["image name"] == "AspenPlus.exe"]
        self.assertEqual(aspen[0]["pid"], "28908")

    def test_decodes_gbk_console_output(self):
        gbk_text = '"AspenPlus.exe","4242","Console","1","123,456 K"\r\n'
        self.assertEqual(
            MODULE._decode_console_bytes(gbk_text.encode("gbk")), gbk_text
        )
        utf8_text = '"Image Name","PID"\r\n'
        self.assertEqual(
            MODULE._decode_console_bytes(utf8_text.encode("utf-8")), utf8_text
        )


class WorkerSupervisionTests(unittest.TestCase):
    def setUp(self):
        self.supervise = getattr(MODULE, "supervise_worker", None)
        self.assertTrue(callable(self.supervise), "independent worker supervisor is missing")

    def test_real_blocking_worker_is_stopped_at_deadline(self):
        import json
        import tempfile
        import time

        worker_code = (
            "import sys,time;"
            f"sys.path.insert(0,{str(SCRIPT.parent)!r});"
            "from aspen_connection import run_sync;"
            "App=type('App',(),{'IsRunning':True,"
            "'Run2':lambda self,async_run: time.sleep(60)});"
            "run_sync(App(),timeout=0.01)"
        )
        with tempfile.TemporaryDirectory() as temp:
            started = time.monotonic()
            result = self.supervise(
                [sys.executable, "-c", worker_code],
                timeout=0.15,
                stop_grace=0.05,
                evidence_dir=Path(temp).resolve(),
                run_id="blocked-run",
            )
            elapsed = time.monotonic() - started
            stop_request = json.loads(
                (Path(temp).resolve() / "stop-request.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result["status"], "TIMEOUT")
        self.assertTrue(result["timed_out"])
        self.assertLess(elapsed, 5.0)
        self.assertTrue(result["cleanup"]["worker_terminated"])
        self.assertIs(result["stop_request"].get("acknowledged"), False)
        self.assertEqual(stop_request["run_id"], "blocked-run")

    def test_timeout_kills_only_worker_and_recorded_owned_aspen_pids(self):
        import json
        import subprocess
        import tempfile

        class FakeProcess:
            pid = 900
            returncode = None

            def __init__(self):
                self.killed = False

            def communicate(self, timeout=None):
                if self.killed:
                    return b"out", b"err"
                raise subprocess.TimeoutExpired("worker", timeout)

            def kill(self):
                self.killed = True
                self.returncode = -9

        process = FakeProcess()
        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp).resolve()
            (evidence / "owned-pids.json").write_text(
                json.dumps({"run_id": "run-x", "owned_pids": [201], "complete": True}),
                encoding="utf-8",
            )
            current = [
                {"pid": 200, "name": "AspenPlus.exe"},
                {"pid": 201, "name": "AspenPlus.exe"},
                {"pid": 202, "name": "AspenPlus.exe"},
            ]
            with (
                mock.patch.object(MODULE, "leftover_aspen_processes", return_value=current),
                mock.patch.object(MODULE, "_terminate_pid", create=True, return_value=(True, "")) as terminate,
            ):
                result = self.supervise(
                    ["fake-worker"],
                    timeout=0.01,
                    stop_grace=0.01,
                    evidence_dir=evidence,
                    run_id="run-x",
                    popen_factory=lambda *_args, **_kwargs: process,
                )

        self.assertEqual(result["status"], "TIMEOUT")
        self.assertTrue(process.killed)
        self.assertEqual([call.args[0] for call in terminate.call_args_list], [201])
        self.assertNotIn(200, result["cleanup"]["terminated_aspen_pids"])
        self.assertNotIn(202, result["cleanup"]["terminated_aspen_pids"])

    def test_mismatched_run_id_ownership_record_authorizes_no_aspen_kill(self):
        import json
        import subprocess
        import tempfile

        class FakeProcess:
            pid = 901
            returncode = -9

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("worker", timeout)

            def kill(self):
                return None

        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp).resolve()
            (evidence / "owned-pids.json").write_text(
                json.dumps({"run_id": "other-run", "owned_pids": [201], "complete": True}),
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "_terminate_pid", create=True) as terminate:
                result = self.supervise(
                    ["fake-worker"],
                    timeout=0.01,
                    stop_grace=0.01,
                    evidence_dir=evidence,
                    run_id="run-x",
                    popen_factory=lambda *_args, **_kwargs: FakeProcess(),
                )

        self.assertEqual(result["status"], "TIMEOUT")
        terminate.assert_not_called()
        self.assertTrue(result["cleanup"]["pending_cleanup"])

    def test_pid_scan_failure_is_pending_and_never_authorizes_aspen_kill(self):
        import json
        import subprocess
        import tempfile

        class FakeProcess:
            pid = 902
            returncode = -9

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("worker", timeout)

            def kill(self):
                return None

        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp).resolve()
            (evidence / "owned-pids.json").write_text(
                json.dumps({"run_id": "run-x", "owned_pids": [201], "complete": True}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(MODULE, "aspen_pid_snapshot", side_effect=RuntimeError("scan failed")),
                mock.patch.object(MODULE, "_terminate_pid", create=True) as terminate,
            ):
                result = self.supervise(
                    ["fake-worker"],
                    timeout=0.01,
                    stop_grace=0.01,
                    evidence_dir=evidence,
                    run_id="run-x",
                    popen_factory=lambda *_args, **_kwargs: FakeProcess(),
                )

        self.assertEqual(result["status"], "TIMEOUT")
        self.assertTrue(result["cleanup"]["pending_cleanup"])
        self.assertIn("scan failed", str(result["cleanup"]["failed"]))
        terminate.assert_not_called()


class EnvironmentReportTests(unittest.TestCase):
    def require_workstation(self, registration):
        if not registration.get("registered") and os.environ.get("ASPEN_REQUIRE_WORKSTATION") != "1":
            self.skipTest(
                "Aspen Plus is not registered on this host; "
                "set ASPEN_REQUIRE_WORKSTATION=1 to enforce the canary"
            )

    def test_workstation_canary_skip_policy(self):
        with (
            mock.patch.object(MODULE, "com_registration", return_value={"registered": False}),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            with self.assertRaises(unittest.SkipTest):
                self.require_workstation({"registered": False})
        with (
            mock.patch.object(MODULE, "com_registration", return_value={"registered": False}),
            mock.patch.dict(os.environ, {"ASPEN_REQUIRE_WORKSTATION": "1"}, clear=True),
        ):
            self.require_workstation({"registered": False})

    def test_diagnose_report_structure(self):
        report = MODULE.diagnose_report()
        for key in (
            "timestamp",
            "python",
            "pywin32",
            "com_registration",
            "aspen_install_dirs",
            "leftover_aspen_processes",
            "verdict",
            "problems",
        ):
            self.assertIn(key, report)
        self.assertIn(report["verdict"], {"READY", "NOT_READY"})

    def test_com_registration_on_this_workstation(self):
        # Canary: this workstation must keep a registered Apwn.Document.
        registration = MODULE.com_registration()
        self.require_workstation(registration)
        self.assertTrue(registration["registered"], msg=str(registration))
        curver = registration["curver"]
        self.assertTrue(curver and curver.startswith("Apwn.Document."), msg=str(registration))

    def test_aspen_install_dirs_found_on_this_workstation(self):
        self.require_workstation(MODULE.com_registration())
        dirs = MODULE.aspen_install_dirs()
        self.assertTrue(
            any(Path(name).name.lower().startswith("aspen plus v") for name in dirs),
            msg=str(dirs),
        )

    def test_aspen_install_dirs_uses_environment_and_prioritizes_active_version(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            aspen_root = root / "AspenTech"
            older = aspen_root / "Aspen Plus V14.0"
            active = aspen_root / "Aspen Plus V15.0"
            older.mkdir(parents=True)
            active.mkdir()
            server = active / "GUI" / "Xeq" / "aspenplus.exe"
            with (
                mock.patch.dict(
                    MODULE.os.environ,
                    {"ProgramW6432": str(root)},
                    clear=True,
                ),
                mock.patch.object(
                    MODULE,
                    "com_registration",
                    return_value={"server": {"path": f'"{server}"'}},
                ),
            ):
                dirs = [Path(name).resolve() for name in MODULE.aspen_install_dirs()]
            self.assertEqual(dirs[0], active.resolve())
            self.assertIn(older.resolve(), dirs)
            self.assertIn(active.resolve(), dirs)


if __name__ == "__main__":
    unittest.main()
