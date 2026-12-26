"""Print workflow regression tests. No connection to a printer or Studio is required."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bambu_studio_mcp import print_device, submission
from bambu_studio_mcp.cli import invoke
from bambu_studio_mcp.dialogs import Prompt


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=folder))
        self.state = {
            "printer": "Bambu H2C",
            "name": "Cube",
            "duration": "9m8s",
            "weight": "0.70 g",
            "ams_mapping": {"1": "A2"},
            "bed": "Textured PEI ...",
            "warnings": [],
            "options": {"bed_leveling": True, "flow_calibration": True, "timelapse": False},
        }
        self.check = {
            "device": {"state": "finished", "can_stop": False},
            "printer": "Bambu H2C",
            "ams": {"A2": {"material": "PLA"}},
            "advisories": [],
        }
        self.report = {
            "sha256": "a" * 64,
            "estimated_print_seconds": 548,
            "filament_weight_g": 0.70,
        }
        self.dialog = Mock(handle=42, prompt=SimpleNamespace(root=100))
        self.dialog.read.side_effect = lambda: dict(self.state)
        self.dialog.rename.side_effect = lambda name: self.state.update(name=name)
        self.enterContext(patch.object(submission, "PrintDialog", return_value=self.dialog))
        self.enterContext(patch.object(submission, "open_dialog", return_value=self.dialog))
        self.enterContext(patch.object(submission, "_slice", return_value=self.report))
        self.enterContext(patch.object(submission, "time", return_value=12345))
        self.enterContext(patch.object(submission, "pre_print_check", return_value=False))
        self.enterContext(patch.object(submission.slices, "_process_start", return_value=100))
        self.enterContext(patch.object(submission.windows, "find_studio", return_value=100))
        self.enterContext(patch.object(submission.windows, "studio_windows", return_value=[100]))
        self.enterContext(patch.object(submission.application, "workspace"))
        self.enterContext(patch.object(submission.dialogs, "scan", return_value=[]))
        self.enterContext(patch.object(submission.gui, "GetWindowText", return_value="Cube"))
        self.enterContext(patch.object(submission.win32api, "GetLastInputInfo", return_value=10))
        self.enterContext(patch.object(print_device, "snapshot", return_value={}))
        self.enterContext(patch.object(print_device, "preflight", return_value=self.check))
        self.enterContext(patch.object(print_device, "check_device"))
        self.enterContext(patch.object(print_device, "device"))
        self.task = self.enterContext(patch.object(print_device, "task"))
        self.task.side_effect = lambda tree: {"job_name": self.state["name"], "can_stop": True}
        self.snapshot = submission.camera(7)["snapshot_id"]
        submission.prepare(7, 1)

    def validate(self):
        return submission.validate(7, [])["revision"]

    def send(self, revision):
        return submission.send(7, revision, self.snapshot, True, True)

    def test_confirmations_and_camera_are_required(self):
        revision = self.validate()
        for plate, confirmed in [(False, True), (True, False), (True, "true")]:
            with self.subTest(plate=plate, confirmed=confirmed), self.assertRaises(ValueError):
                submission.send(7, revision, self.snapshot, plate, confirmed)
        with self.assertRaises(ValueError):
            submission.send(7, revision, "stale", True, True)
        with patch.object(submission, "time", return_value=13000), self.assertRaises(ValueError):
            self.send(revision)
        self.dialog.send.assert_not_called()

    def test_changed_options_warning_and_stale_approval_cannot_dispatch(self):
        revision = self.validate()
        self.state["options"]["timelapse"] = True
        with self.assertRaisesRegex(ValueError, "changed"):
            self.send(revision)
        self.state["warnings"] = ["Nozzle incompatible"]
        result = submission.validate(7, ["Nozzle incompatible"])
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("revision", result)
        self.state["warnings"] = []
        with self.assertRaises(ValueError):
            self.send(revision)
        self.dialog.send.assert_not_called()

    def test_readiness_and_compatibility(self):
        for field, value in [
            ("device", {"state": "active", "can_stop": True}),
            ("device", {"state": "unknown", "can_stop": False}),
            ("printer", "Other"),
            ("ams", {"A2": {"material": "PETG"}}),
        ]:
            with self.subTest(field=field), patch.dict(self.check, {field: value}):
                submission.prepare(7, 1)
                self.assertEqual(submission.validate(7, [])["status"], "blocked")
        submission.prepare(7, 1)
        for key, value in [
            ("weight", "0.80 g"),
            ("duration", "9m"),
            ("ams_mapping", {"1": "A1"}),
            ("bed", "Unknown"),
        ]:
            with self.subTest(key=key), patch.dict(self.state, {key: value}):
                self.assertEqual(submission.validate(7, [])["status"], "blocked")
        self.dialog.send.assert_not_called()

    def test_hms_review_is_limited_to_known_advisories(self):
        self.check["advisories"] = [submission._STORAGE]
        submission.prepare(7, 1)
        self.assertEqual(submission.validate(7, [])["status"], "blocked")
        self.assertEqual(submission.validate(7, self.check["advisories"])["status"], "ready")
        self.state["options"]["timelapse"] = True
        self.assertEqual(submission.validate(7, self.check["advisories"])["status"], "blocked")
        self.check["advisories"] = ["Unexpected hardware error"]
        submission.prepare(7, 1)
        self.assertEqual(submission.validate(7, self.check["advisories"])["status"], "blocked")

    def test_only_matching_active_job_confirms_start(self):
        result = self.send(self.validate())
        self.assertEqual(result["status"], "started")
        self.assertEqual(result["job_id"], self.state["name"])
        for name, active in [(result["job_id"], False), ("Different job", True)]:
            self.task.side_effect = None
            self.task.return_value = {"job_name": name, "can_stop": active}
            self.assertEqual(submission.verify(7, result["job_id"], 0)["status"], "unverified")
        self.dialog.send.assert_called_once()

    def test_timeout_remains_reserved_after_reopen(self):
        self.dialog.send.side_effect = TimeoutError("Uncertain transfer")
        result = self.send(self.validate())
        self.assertEqual(result["status"], "unverified")
        self.assertIn("job_id", result)
        self.state["name"] = "Cube"
        submission.prepare(7, 1)
        self.assertIn("Already dispatched", str(submission.validate(7, [])["warnings"]))
        self.dialog.send.assert_called_once()

    def test_options_changed_by_rename_prevent_dispatch(self):
        self.dialog.rename.side_effect = lambda name: self.state.update(
            name=name, ams_mapping={"1": "A1"}
        )
        with self.assertRaisesRegex(ValueError, "changed"):
            self.send(self.validate())
        self.dialog.send.assert_not_called()

    def test_pending_warning_after_dispatch(self):
        revision = self.validate()
        with patch.object(submission, "pre_print_check", return_value=True):
            result = self.send(revision)
        self.assertEqual(result["status"], "input_required")
        self.dialog.send.assert_called_once()

    def test_cancel_requires_known_job_and_waits_for_terminal_evidence(self):
        job_id = self.send(self.validate())["job_id"]
        with patch.object(print_device, "cancel") as cancel, patch.object(submission, "sleep"):
            with self.assertRaises(ValueError):
                submission.cancel(7, job_id, False)
            with self.assertRaises(ValueError):
                submission.cancel(7, "MCP-" + "0" * 16, True)
            cancel.assert_not_called()
            self.task.side_effect = [
                {"job_name": "N/A", "state": "stopping", "can_stop": False},
                {"job_name": "N/A", "state": "canceled", "can_stop": False},
            ]
            self.assertEqual(submission.cancel(7, job_id, True)["status"], "canceled")
            cancel.assert_called_once_with(7, job_id)

    def test_slice_change_is_never_dispatched(self):
        revision = self.validate()
        self.report["sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "slice changed"):
            self.send(revision)
        self.dialog.send.assert_not_called()

    def test_cli_rejects_string_confirmation_before_access(self):
        with self.assertRaisesRegex(ValueError, "Invalid arguments"):
            invoke("cancel_print_job", {"pid": 7, "job_id": "fake", "confirmed": "yes"})
        self.assertNotIn("validated", json.loads(submission._session(7).read_text()))


class CancelWindowTests(unittest.TestCase):
    def setUp(self):
        self.prompt = Prompt(
            7,
            100,
            200,
            0,
            "Cancel print",
            ("Are you sure you want to stop this print?",),
            (("Yes", 201), ("No", 202)),
            True,
            False,
        )
        self.tree = SimpleNamespace(process=7, root=100)
        self.enterContext(patch.object(print_device, "device", return_value=self.tree))
        self.enterContext(patch.object(print_device, "progress", return_value=(101, 102, [])))
        self.enterContext(patch.object(print_device.dialogs, "scan", return_value=[]))
        self.gui = self.enterContext(patch.object(print_device, "gui"))
        self.gui.GetWindowText.side_effect = {101: "target", 200: "Cancel print"}.get
        self.gui.GetClassName.return_value = "wxWindowNR"
        self.gui.GetWindow.return_value = 0
        self.enterContext(patch.object(print_device.windows, "process_id", return_value=7))
        self.enterContext(patch.object(print_device.dialogs, "_snapshot", return_value=self.prompt))
        self.press = self.enterContext(patch.object(print_device, "press"))

        def enumerate_windows(collect, _):
            if self.gui.PostMessage.called and not self.press.called:
                collect(200, None)

        self.gui.EnumWindows.side_effect = enumerate_windows

    def test_hidden_stop_during_cancellation_does_not_confirm_stopped(self):
        self.gui.IsWindowVisible.return_value = False
        self.assertEqual(print_device.task(self.tree)["state"], "stopping")
        self.assertFalse(print_device.task(self.tree)["can_stop"])

    def test_exact_ownerless_wxframe_is_confirmed(self):
        print_device.cancel(7, "target")
        self.press.assert_called_once_with(200, 201)

    def test_rejects_different_task_and_changes_during_confirmation(self):
        with self.assertRaises(ValueError):
            print_device.cancel(7, "other")
        self.gui.PostMessage.assert_not_called()
        with (
            patch.object(print_device, "progress", side_effect=[(101, 102, []), (104, 105, [])]),
            self.assertRaises(ValueError),
        ):
            print_device.cancel(7, "target")
        self.press.assert_not_called()
