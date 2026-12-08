from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import aspen_common  # noqa: E402


class CloseAspenTests(unittest.TestCase):
    def test_raw_close_reports_call_returned_but_exit_unverified(self) -> None:
        from unittest import mock

        calls: list[tuple[str, tuple]] = []

        class FakeApp:
            def Close(self, *args) -> None:
                calls.append(("Close", args))

            def Quit(self) -> None:
                calls.append(("Quit", ()))

        logger = mock.Mock()
        report = aspen_common.close_aspen(FakeApp(), logger)

        self.assertEqual(calls, [("Close", (False,))])
        self.assertEqual(report["status"], "CLOSE_PENDING")
        self.assertTrue(report["close_call_returned"])
        self.assertFalse(report["verified"])
        self.assertEqual(report["pending_pids"], [])
        self.assertFalse(any(
            "CLOSE OK" in str(argument)
            for call in logger.method_calls
            for argument in call.args
        ))

    def test_owned_close_delegates_to_bounded_confirmation(self) -> None:
        from unittest import mock

        expected = {
            "status": "CLOSED",
            "verified": True,
            "owned_pids": [200],
            "pending_pids": [],
        }
        with mock.patch.object(
            aspen_common,
            "_canonical_close_owned_app",
            create=True,
            return_value=expected,
        ) as close_owned:
            report = aspen_common.close_aspen(
                object(),
                logging.getLogger("test"),
                owned_pids={200},
                timeout=0.2,
                poll_seconds=0.01,
            )

        self.assertIs(report, expected)
        self.assertEqual(close_owned.call_args.args, (close_owned.call_args.args[0], {200}))
        self.assertEqual(close_owned.call_args.kwargs["timeout"], 0.2)
        self.assertEqual(close_owned.call_args.kwargs["poll_seconds"], 0.01)

    def test_connect_owned_returns_only_new_pids(self) -> None:
        from unittest import mock

        app = object()
        with (
            mock.patch.object(
                aspen_common,
                "_canonical_aspen_pid_snapshot",
                create=True,
                side_effect=[{100}, {100, 200, 300}],
            ),
            mock.patch.object(aspen_common, "connect_aspen", return_value=app),
        ):
            connected, owned = aspen_common.connect_aspen_owned("unused.bkp")

        self.assertIs(connected, app)
        self.assertEqual(owned, {200, 300})


class DispatchAspenTests(unittest.TestCase):
    def test_dispatch_delegates_to_canonical_connection_layer(self) -> None:
        from unittest import mock

        app = object()
        legacy_win32 = mock.Mock()
        legacy_win32.Dispatch.side_effect = AssertionError("naked Dispatch must not be used")
        with (
            mock.patch.object(
                aspen_common,
                "import_pywin32",
                return_value=(object(), legacy_win32),
            ),
            mock.patch.object(
                aspen_common,
                "_canonical_dispatch_document",
                create=True,
                return_value=(app, 2),
            ) as dispatch,
        ):
            result = aspen_common.dispatch_aspen(
                "Apwn.Document", logging.getLogger("test")
            )

        self.assertIs(result, app)
        dispatch.assert_called_once_with("Apwn.Document")
        legacy_win32.Dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
