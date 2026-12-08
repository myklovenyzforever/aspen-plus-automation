from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "scripts" / "aspen-plus-automation" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import aspen_connection

SCRIPT = SCRIPT_DIR / "flowsheet_patch.py"
SPEC = importlib.util.spec_from_file_location("flowsheet_patch", SCRIPT)
assert SPEC and SPEC.loader
flowsheet_patch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flowsheet_patch)


TEMP_PATH = r"\Data\Blocks\B1\Input\TEMP"
DUTY_PATH = r"\Data\Blocks\B1\Output\DUTY"
INITIAL_STATE = {
    "blocks": {
        "B1": {
            "type": "HEATER",
            "ports": {"F(IN)": ["S1"], "P(OUT)": ["S2"]},
        },
        "B2": {
            "type": "HEATER",
            "ports": {"F(IN)": ["S2"], "P(OUT)": []},
        },
        "EMPTY": {
            "type": "HEATER",
            "ports": {"F(IN)": [], "P(OUT)": []},
        },
    },
    "streams": {
        "S1": {"type": "MATERIAL"},
        "S2": {"type": "MATERIAL"},
        "ORPHAN": {"type": "MATERIAL"},
    },
    "values": {
        TEMP_PATH: {"value": 25.0, "unit": "C"},
        DUTY_PATH: {"value": 100.0, "unit": "kW"},
    },
    "incomplete": 0,
}


def _case_bytes(state):
    return json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")


class FakeLeaf:
    def __init__(self, app, value, unit=""):
        self.app = app
        self._value = value
        self.UnitString = unit

    @property
    def Value(self):
        return self._value

    @Value.setter
    def Value(self, value):
        if value not in self.app.reject_writes:
            self._value = value


class FakeNode:
    def __init__(self, app, name, kind="plain"):
        self.app = app
        self.Name = name
        self.Elements = FakeElements(app, self, kind)

    def NextIncomplete(self, _path):
        return self.app.incomplete


class FakeElements:
    def __init__(self, app, owner, kind="plain"):
        self.app = app
        self.owner = owner
        self.kind = kind
        self.children = []

    @property
    def Count(self):
        return len(self.children)

    def __iter__(self):
        return iter(self.children)

    def __call__(self, name):
        for child in self.children:
            if child.Name.casefold() == str(name).casefold():
                return child
        raise KeyError(name)

    def Item(self, index):
        if isinstance(index, str):
            return self(index)
        return self.children[index]

    def add_node(self, node):
        self.children.append(node)
        return node

    def _touch_topology(self):
        if self.app.incomplete_after is not None:
            self.app.incomplete = self.app.incomplete_after

    def Add(self, specification):
        if self.kind == "ports":
            name = str(specification)
            if any(child.Name.casefold() == name.casefold() for child in self.children):
                raise RuntimeError(f"duplicate connection: {name}")
            self.add_node(FakeNode(self.app, name))
            self._touch_topology()
            return

        name, separator, model = str(specification).partition("!")
        if not separator or not name or not model:
            raise RuntimeError(f"invalid Add specification: {specification}")
        if any(child.Name.casefold() == name.casefold() for child in self.children):
            raise RuntimeError(f"duplicate element: {name}")
        if self.kind == "blocks":
            self.add_node(_make_block(self.app, name, model, {}))
        elif self.kind == "streams":
            self.add_node(FakeNode(self.app, name))
        else:
            raise RuntimeError(f"Add is unsupported for {self.kind}")
        self._touch_topology()

    def Remove(self, name):
        for index, child in enumerate(self.children):
            if child.Name.casefold() == str(name).casefold():
                del self.children[index]
                self._touch_topology()
                return
        raise KeyError(name)


def _make_block(app, name, model, ports):
    block = FakeNode(app, name)
    block.ModelType = model
    ports_node = block.Elements.add_node(FakeNode(app, "Ports"))
    for port_name, connections in ports.items():
        port = FakeNode(app, port_name, "ports")
        for stream in connections:
            port.Elements.add_node(FakeNode(app, stream))
        ports_node.Elements.add_node(port)
    if not ports:
        for port_name in ("F(IN)", "P(OUT)"):
            ports_node.Elements.add_node(FakeNode(app, port_name, "ports"))
    return block


class FakeTree:
    def __init__(self, app, state):
        self.app = app
        self.app.incomplete = state.get("incomplete", 0)
        self.data = FakeNode(app, "Data")
        self.blocks = self.data.Elements.add_node(FakeNode(app, "Blocks", "blocks"))
        self.streams = self.data.Elements.add_node(FakeNode(app, "Streams", "streams"))
        for name, block in state["blocks"].items():
            self.blocks.Elements.add_node(
                _make_block(app, name, block["type"], block["ports"])
            )
        for name in state["streams"]:
            self.streams.Elements.add_node(FakeNode(app, name))
        self.values = {
            path: FakeLeaf(app, item["value"], item.get("unit", ""))
            for path, item in state["values"].items()
        }

    def FindNode(self, path):
        if path in self.values:
            return self.values[path]
        if path == r"\Data":
            return self.data
        prefix = "\\Data\\"
        if not path.startswith(prefix):
            return None
        node = self.data
        try:
            for part in path[len(prefix):].split("\\"):
                node = node.Elements(part)
            return node
        except (KeyError, AttributeError):
            return None


class FakeApp:
    def __init__(self, state):
        self.state = copy.deepcopy(state)
        self.Tree = FakeTree(self, self.state)
        self.reject_writes = set()
        self.incomplete_after = None
        self.opened = []
        self.saved = []

    def _load(self, path):
        source = Path(path)
        self.Tree = FakeTree(self, json.loads(source.read_text(encoding="utf-8")))
        self.case = source

    def InitFromArchive2(self, path):
        self.opened.append(("InitFromArchive2", Path(path)))
        self._load(path)

    def InitFromFile2(self, path, _visible):
        self.opened.append(("InitFromFile2", Path(path)))
        self._load(path)

    def SaveAs2(self, path, overwrite):
        if not overwrite:
            raise RuntimeError("overwrite must be enabled")
        destination = Path(path)
        destination.write_bytes(_case_bytes(self.state_dump()))
        self.saved.append(destination)

    def state_dump(self):
        blocks = {}
        for block in self.Tree.blocks.Elements:
            ports_node = block.Elements("Ports")
            ports = {
                port.Name: [stream.Name for stream in port.Elements]
                for port in ports_node.Elements
            }
            blocks[block.Name] = {"type": block.ModelType, "ports": ports}
        streams = {
            stream.Name: {"type": "MATERIAL"} for stream in self.Tree.streams.Elements
        }
        return {
            "blocks": blocks,
            "streams": streams,
            "values": {
                path: {"value": leaf.Value, "unit": leaf.UnitString}
                for path, leaf in self.Tree.values.items()
            },
            "incomplete": self.incomplete,
        }


class FlowsheetPatchTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name).resolve()

    def fixture(self, name, state=None, suffix=".bkp"):
        base = self.root / name
        workspace = base / "工作 空间"
        workspace.mkdir(parents=True)
        source = base / f"源 案例{suffix}"
        source.write_bytes(_case_bytes(state or INITIAL_STATE))
        app = FakeApp(state or INITIAL_STATE)
        connection = aspen_connection.AspenConnection(app=app)
        return source, workspace, app, connection

    def patch(self, operations, patch_id="patch-001", **extra):
        value = {"patch_id": patch_id, "operations": operations}
        value.update(extra)
        return value

    def test_full_patch_returns_diff_readbacks_and_preserves_source(self):
        source, workspace, app, connection = self.fixture("success")
        original = source.read_bytes()
        patch = self.patch(
            [
                {"op": "set", "path": TEMP_PATH, "value": 50.0, "unit": "C"},
                {"op": "add_block", "id": "B3", "type": "HEATER"},
                {"op": "add_stream", "id": "S3", "type": "MATERIAL"},
                {"op": "add_stream", "id": "S4", "type": "MATERIAL"},
                {"op": "connect", "block": "B3", "port": "F(IN)", "stream": "S3"},
                {"op": "connect", "block": "B3", "port": "P(OUT)", "stream": "S4"},
                {"op": "remove_block", "id": "EMPTY"},
                {"op": "remove_stream", "id": "ORPHAN"},
            ],
            metrics=[{"path": DUTY_PATH, "unit": "kW"}],
        )

        result = flowsheet_patch.apply_patch(connection, source, patch, workspace)

        self.assertEqual(result["status"], "BUILT")
        self.assertEqual(result["patch_status"], "APPLIED")
        self.assertEqual(result["run_verification"], "NOT_RUN")
        self.assertFalse(result["deliverable"])
        self.assertEqual(result["patch_id"], "patch-001")
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(result["source_sha256_before"], hashlib.sha256(original).hexdigest())
        self.assertEqual(result["source_sha256_after"], result["source_sha256_before"])
        self.assertEqual(result["topology_diff"]["blocks"], {"added": ["B3"], "removed": ["EMPTY"]})
        self.assertEqual(result["topology_diff"]["streams"], {"added": ["S3", "S4"], "removed": ["ORPHAN"]})
        self.assertEqual(len(result["topology_diff"]["connections"]["added"]), 2)
        self.assertEqual(result["topology_diff"]["connections"]["removed"], [])
        parameter = result["parameter_changes"][0]
        self.assertEqual(parameter["patch_id"], "patch-001")
        self.assertEqual(parameter["old"], {"value": 25.0, "unit": "C"})
        self.assertEqual(parameter["new"], {"value": 50.0, "unit": "C"})
        self.assertEqual(result["metrics"][0]["old"]["value"], 100.0)
        self.assertEqual(result["metrics"][0]["new"]["value"], 100.0)
        self.assertEqual(result["metrics"][0]["patch_id"], "patch-001")
        self.assertEqual(result["input_completeness"], {"before": 0, "after": 0})
        self.assertEqual(app.opened[0][0], "InitFromArchive2")
        self.assertTrue(all(method == "InitFromFile2" for method, _ in app.opened[1:]))
        run_dir = workspace / "patches" / "patch-001"
        self.assertEqual(Path(result["work_copy"]), run_dir / "work.apwz")
        self.assertTrue((run_dir / "checkpoint.apwz").is_file())
        self.assertEqual(
            result["checkpoint_sha256"],
            hashlib.sha256((run_dir / "checkpoint.apwz").read_bytes()).hexdigest(),
        )
        self.assertEqual(
            json.loads((run_dir / "patch_result.json").read_text(encoding="utf-8"))["patch_id"],
            "patch-001",
        )
        added_blocks = [
            block.Name
            for block in app.Tree.blocks.Elements
            if block.Name == "B3"
        ]
        self.assertEqual(added_blocks, ["B3"])
        self.assertIsNotNone(app.Tree.FindNode(TEMP_PATH))
        self.assertEqual(app.Tree.FindNode(TEMP_PATH).Value, 50.0)

    def test_disconnect_removes_only_the_exact_connection(self):
        source, workspace, app, connection = self.fixture("disconnect")
        result = flowsheet_patch.apply_patch(
            connection,
            source,
            self.patch([
                {"op": "disconnect", "block": "B1", "port": "P(OUT)", "stream": "S2"}
            ]),
            workspace,
        )

        removed = result["topology_diff"]["connections"]["removed"]
        self.assertEqual(removed, [{"block": "B1", "port": "P(OUT)", "stream": "S2"}])
        self.assertEqual(result["topology_diff"]["connections"]["added"], [])
        remaining = result["after"]["connections"]
        self.assertIn({"block": "B1", "port": "F(IN)", "stream": "S1"}, remaining)
        self.assertIn({"block": "B2", "port": "F(IN)", "stream": "S2"}, remaining)

    def test_connected_block_and_stream_removal_are_rejected(self):
        for name, operation in (
            ("block", {"op": "remove_block", "id": "B1"}),
            ("stream", {"op": "remove_stream", "id": "S1"}),
        ):
            with self.subTest(name=name):
                source, workspace, app, connection = self.fixture(f"connected-{name}")
                original = source.read_bytes()
                with self.assertRaises(flowsheet_patch.PatchApplyError) as caught:
                    flowsheet_patch.apply_patch(
                        connection, source, self.patch([operation]), workspace
                    )
                report = caught.exception.report
                self.assertEqual(report["status"], "FAILED")
                self.assertIn("connected", report["error"]["message"].lower())
                self.assertTrue(report["recovery"]["work_copy_restored"])
                self.assertTrue(report["recovery"]["session_restored"])
                self.assertTrue(report["recovery"]["topology_restored"])
                self.assertEqual(source.read_bytes(), original)
                self.assertEqual(app.state_dump()["blocks"].keys(), INITIAL_STATE["blocks"].keys())
                self.assertEqual(app.state_dump()["streams"].keys(), INITIAL_STATE["streams"].keys())

    def test_failure_after_set_restores_checkpoint_and_live_session(self):
        source, workspace, app, connection = self.fixture("rollback")
        original = source.read_bytes()
        with self.assertRaises(flowsheet_patch.PatchApplyError) as caught:
            flowsheet_patch.apply_patch(
                connection,
                source,
                self.patch([
                    {"op": "set", "path": TEMP_PATH, "value": 99.0},
                    {"op": "disconnect", "block": "B1", "port": "MISSING", "stream": "S2"},
                ]),
                workspace,
            )

        report = caught.exception.report
        self.assertEqual(report["error"]["operation_index"], 1)
        self.assertTrue(report["recovery"]["verified"])
        self.assertTrue(report["recovery"]["parameters_restored"])
        self.assertEqual(app.Tree.FindNode(TEMP_PATH).Value, 25.0)
        self.assertEqual(source.read_bytes(), original)
        run_dir = workspace / "patches" / "patch-001"
        self.assertEqual(
            hashlib.sha256((run_dir / "work.apwz").read_bytes()).hexdigest(),
            hashlib.sha256((run_dir / "checkpoint.apwz").read_bytes()).hexdigest(),
        )
        self.assertTrue((run_dir / "patch_result.json").is_file())

    def test_write_readback_mismatch_is_failure(self):
        source, workspace, app, connection = self.fixture("reject-write")
        app.reject_writes.add(99.0)
        with self.assertRaises(flowsheet_patch.PatchApplyError) as caught:
            flowsheet_patch.apply_patch(
                connection,
                source,
                self.patch([{"op": "set", "path": TEMP_PATH, "value": 99.0}]),
                workspace,
            )
        self.assertIn("readback", caught.exception.report["error"]["message"].lower())
        self.assertEqual(app.Tree.FindNode(TEMP_PATH).Value, 25.0)
        self.assertTrue(caught.exception.report["recovery"]["verified"])

    def test_incomplete_topology_is_rolled_back(self):
        source, workspace, app, connection = self.fixture("incomplete")
        app.incomplete_after = 2
        with self.assertRaises(flowsheet_patch.PatchApplyError) as caught:
            flowsheet_patch.apply_patch(
                connection,
                source,
                self.patch([{"op": "add_stream", "id": "S3", "type": "MATERIAL"}]),
                workspace,
            )
        self.assertIn("incomplete", caught.exception.report["error"]["message"].lower())
        self.assertEqual(app.incomplete, 0)
        self.assertNotIn("S3", app.state_dump()["streams"])

    def test_unknown_operations_and_models_fail_offline_validation(self):
        unknown_operation = self.patch([{"op": "replace_flowsheet"}])
        unknown_model = self.patch([{"op": "add_block", "id": "X", "type": "IMAGINARY"}])
        self.assertTrue(any("operation" in error.lower() for error in flowsheet_patch.validate_patch(unknown_operation)))
        self.assertTrue(any("model" in error.lower() for error in flowsheet_patch.validate_patch(unknown_model)))

    def test_non_list_metrics_are_rejected(self):
        patch = self.patch(
            [{"op": "remove_block", "id": "EMPTY"}],
            metrics={"path": DUTY_PATH},
        )
        self.assertIn("metrics must be a list", flowsheet_patch.validate_patch(patch))

    def test_existing_id_is_rejected_case_insensitively(self):
        source, workspace, _app, connection = self.fixture("duplicate")
        with self.assertRaises(flowsheet_patch.PatchApplyError) as caught:
            flowsheet_patch.apply_patch(
                connection,
                source,
                self.patch([{"op": "add_block", "id": "b1", "type": "HEATER"}]),
                workspace,
            )
        self.assertIn("exists", caught.exception.report["error"]["message"].lower())

    def test_unit_mismatch_does_not_write_the_parameter(self):
        source, workspace, app, connection = self.fixture("unit")
        with self.assertRaises(flowsheet_patch.PatchApplyError):
            flowsheet_patch.apply_patch(
                connection,
                source,
                self.patch([{"op": "set", "path": TEMP_PATH, "value": 50.0, "unit": "K"}]),
                workspace,
            )
        self.assertEqual(app.Tree.FindNode(TEMP_PATH).Value, 25.0)

    def test_computed_patch_id_is_stable_and_content_sensitive(self):
        first = self.patch([{"op": "set", "path": TEMP_PATH, "value": 50.0}], patch_id=None)
        first.pop("patch_id")
        reordered = {"operations": first["operations"]}
        changed = copy.deepcopy(first)
        changed["operations"][0]["value"] = 51.0
        self.assertEqual(flowsheet_patch.patch_identifier(first), flowsheet_patch.patch_identifier(reordered))
        self.assertNotEqual(flowsheet_patch.patch_identifier(first), flowsheet_patch.patch_identifier(changed))

    def test_unauthorized_run_is_built_and_never_calls_runner(self):
        source, workspace, _app, connection = self.fixture("run-unauthorized")
        calls = []
        patch = self.patch(
            [{"op": "remove_block", "id": "EMPTY"}],
            run={"allow_run": False},
            targets=[],
        )
        result = flowsheet_patch.apply_patch(
            connection,
            source,
            patch,
            workspace,
            run_case_func=lambda *args, **kwargs: calls.append((args, kwargs)),
        )
        self.assertEqual(result["status"], "BUILT")
        self.assertEqual(result["patch_status"], "APPLIED")
        self.assertEqual(result["run_verification"], "NOT_RUN")
        self.assertIsNone(result["run_summary"])
        self.assertFalse(result["deliverable"])
        self.assertEqual(calls, [])
        self.assertFalse((workspace / "patches" / "patch-001" / "run").exists())

    def test_authorized_run_forwards_contract_and_persists_formal_summary(self):
        source, workspace, _app, connection = self.fixture("run-pass")
        targets = [{
            "path": TEMP_PATH,
            "unit": "C",
            "comparator": "==",
            "value": 50.0,
            "tolerance": 0.0,
            "required": True,
        }]
        reconcile = True
        calls = []

        def fake_runner(run_workspace, source_case, **kwargs):
            calls.append((Path(run_workspace), Path(source_case), kwargs))
            state = json.loads(Path(source_case).read_text(encoding="utf-8"))
            target = kwargs["targets"][0]
            actual = state["values"][target["path"]]
            target_pass = (
                actual["unit"] == target["unit"]
                and abs(actual["value"] - target["value"]) <= target["tolerance"]
            )
            target_result = dict(target)
            target_result.update({
                "status": "PASS" if target_pass else "FAIL",
                "actual_value": actual["value"],
                "actual_unit": actual["unit"],
            })
            warm = {"temperature": actual["value"], "temperature_unit": actual["unit"]}
            cold = copy.deepcopy(warm)
            comparison = {
                "status": "PASS" if warm == cold else "FAIL",
                "mismatches": [],
                "unit_mismatches": [],
                "metric_count": 1,
            }
            passed = target_pass and comparison["status"] == "PASS"
            return {
                "status": "PASS" if passed else "NOT_DELIVERABLE",
                "run_id": "fake-run-001",
                "source_case": str(source_case),
                "acceptance": kwargs["acceptance"],
                "reconcile": kwargs["reconcile"],
                "delivery_complete": passed,
                "readback": {"quantitative": True, "values": warm},
                "targets": [target_result],
                "cold_reopen": {
                    "status": "PASS" if passed else "NOT_DELIVERABLE",
                    "readback": {"quantitative": True, "values": cold},
                    "targets": [copy.deepcopy(target_result)],
                    "comparison": comparison,
                },
                "diagnostics": [],
            }

        patch = self.patch(
            [{"op": "set", "path": TEMP_PATH, "value": 50.0, "unit": "C"}],
            run={"allow_run": True},
            targets=targets,
            acceptance="strict-zero",
            reconcile=reconcile,
        )
        result = flowsheet_patch.apply_patch(
            connection, source, patch, workspace, run_case_func=fake_runner
        )

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["patch_status"], "APPLIED")
        self.assertEqual(result["run_verification"], "PASS")
        self.assertTrue(result["deliverable"])
        self.assertEqual(len(calls), 1)
        run_workspace, run_case, kwargs = calls[0]
        self.assertEqual(run_case, Path(result["work_copy"]))
        self.assertEqual(kwargs, {
            "allow_run": True,
            "acceptance": "strict-zero",
            "targets": targets,
            "reconcile": reconcile,
        })
        run_dir = workspace / "patches" / "patch-001"
        self.assertEqual(run_workspace, run_dir / "run")
        self.assertEqual(result["run_summary"]["targets"][0]["actual_value"], 50.0)
        self.assertEqual(result["run_summary"]["cold_reopen"]["comparison"]["status"], "PASS")
        self.assertEqual(result["run_summary"]["reconcile"], reconcile)
        self.assertEqual(result["run_summary"]["patch_id"], "patch-001")
        summary_path = run_dir / "run" / "run_summary.json"
        self.assertEqual(Path(result["run_summary_path"]), summary_path)
        self.assertEqual(
            json.loads(summary_path.read_text(encoding="utf-8"))["status"], "PASS"
        )
        self.assertEqual(
            json.loads((run_dir / "patch_result.json").read_text(encoding="utf-8"))["status"],
            "PASS",
        )

    def test_failed_run_preserves_patch_and_failure_summary(self):
        source, workspace, _app, connection = self.fixture("run-failed")
        original = source.read_bytes()

        def fake_runner(_workspace, _source_case, **_kwargs):
            return {
                "status": "NOT_DELIVERABLE",
                "run_id": "fake-run-failed",
                "delivery_complete": False,
                "targets": [{"path": TEMP_PATH, "status": "FAIL", "required": True}],
                "cold_reopen": {
                    "status": "NOT_DELIVERABLE",
                    "comparison": {
                        "status": "FAIL",
                        "mismatches": [{"path": "temperature", "warm": 50.0, "cold": 49.0}],
                    },
                },
                "diagnostics": ["required target failed", "cold reopen mismatch"],
            }

        patch = self.patch(
            [{"op": "set", "path": TEMP_PATH, "value": 50.0}],
            run={"allow_run": True},
            targets=[],
        )
        result = flowsheet_patch.apply_patch(
            connection, source, patch, workspace, run_case_func=fake_runner
        )
        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["patch_status"], "APPLIED")
        self.assertEqual(result["run_verification"], "NOT_DELIVERABLE")
        self.assertFalse(result["deliverable"])
        self.assertNotIn("recovery", result)
        self.assertEqual(result["parameter_changes"][0]["new"]["value"], 50.0)
        self.assertEqual(result["run_summary"]["cold_reopen"]["comparison"]["status"], "FAIL")
        self.assertEqual(source.read_bytes(), original)
        run_dir = workspace / "patches" / "patch-001"
        self.assertNotEqual(
            (run_dir / "work.apwz").read_bytes(),
            (run_dir / "checkpoint.apwz").read_bytes(),
        )
        self.assertEqual(
            json.loads((run_dir / "run" / "run_summary.json").read_text(encoding="utf-8"))["status"],
            "NOT_DELIVERABLE",
        )
        self.assertEqual(
            json.loads((run_dir / "patch_result.json").read_text(encoding="utf-8"))["status"],
            "NOT_DELIVERABLE",
        )

    def test_runner_exception_keeps_patch_and_returns_not_deliverable(self):
        source, workspace, _app, connection = self.fixture("run-exception")

        def fake_runner(_workspace, _source_case, **_kwargs):
            raise RuntimeError("fake run exploded")

        result = flowsheet_patch.apply_patch(
            connection,
            source,
            self.patch(
                [{"op": "set", "path": TEMP_PATH, "value": 50.0}],
                run={"allow_run": True},
            ),
            workspace,
            run_case_func=fake_runner,
        )
        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["patch_status"], "APPLIED")
        self.assertEqual(result["run_verification"], "ERROR")
        self.assertFalse(result["deliverable"])
        self.assertIn("fake run exploded", result["run_error"]["message"])
        self.assertIn("fake run exploded", " ".join(result["run_summary"]["diagnostics"]))
        self.assertTrue(Path(result["work_copy"]).is_file())
        self.assertTrue(Path(result["run_summary_path"]).is_file())

    def test_bare_pass_summary_is_not_accepted_as_delivery(self):
        source, workspace, _app, connection = self.fixture("run-bare-pass")
        result = flowsheet_patch.apply_patch(
            connection,
            source,
            self.patch(
                [{"op": "remove_block", "id": "EMPTY"}],
                run={"allow_run": True},
            ),
            workspace,
            run_case_func=lambda *_args, **_kwargs: {"status": "PASS"},
        )
        self.assertEqual(result["status"], "NOT_DELIVERABLE")
        self.assertEqual(result["patch_status"], "APPLIED")
        self.assertEqual(result["run_verification"], "INVALID_SUMMARY")
        self.assertFalse(result["deliverable"])
        self.assertEqual(result["run_summary"]["status"], "NOT_DELIVERABLE")
        self.assertTrue(result["topology_diff"]["blocks"]["removed"], ["EMPTY"])

    def test_run_authorization_and_acceptance_are_validated_offline(self):
        invalid_authorization = self.patch(
            [{"op": "remove_block", "id": "EMPTY"}], run={"allow_run": "yes"}
        )
        invalid_acceptance = self.patch(
            [{"op": "remove_block", "id": "EMPTY"}], acceptance="casual"
        )
        self.assertTrue(any(
            "allow_run" in error for error in flowsheet_patch.validate_patch(invalid_authorization)
        ))
        self.assertTrue(any(
            "acceptance" in error for error in flowsheet_patch.validate_patch(invalid_acceptance)
        ))

    def test_validate_cli_is_offline(self):
        patch_path = self.root / "patch.json"
        patch_path.write_text(
            json.dumps(self.patch([{"op": "remove_block", "id": "EMPTY"}])),
            encoding="utf-8",
        )
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "validate", str(patch_path)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("VALID", completed.stdout)


if __name__ == "__main__":
    unittest.main()
