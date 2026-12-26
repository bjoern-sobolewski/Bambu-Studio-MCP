import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bambu_studio_mcp.jobs import _job_status, control_job, read_job

_PID = 123
_HWND = 456
_ACTIVE_LABELS = ["My print", "Printing", "Job ID: TASK_987", "45%", "Layer: 18/40"]


class JobStatusTests(unittest.TestCase):
    def test_idle_placeholders_do_not_claim_printer_is_connected(self):
        job = _job_status(_PID, _HWND, ["N/A", "N/A", "N/A", "Layer: N/A"], {})
        self.assertEqual(job.status["state"], "no_job_reported")
        self.assertEqual(job.status["confirmations"], {})
        self.assertNotIn("progress_percent", job.status)

    def test_reports_progress_and_only_state_appropriate_controls(self):
        pause_button = object()
        job = _job_status(
            _PID,
            _HWND,
            _ACTIVE_LABELS,
            {
                "Pause print": pause_button,
                "Resume print": object(),
                "Cancel print": object(),
            },
        )
        self.assertEqual(job.status["state"], "printing")
        self.assertEqual(job.status["progress_percent"], 45)
        self.assertEqual(job.status["current_layer"], 18)
        self.assertEqual(job.status["total_layers"], 40)
        self.assertEqual(
            job.status["confirmations"],
            {
                "pause": "PAUSE PRINT ON STUDIO PID 123",
                "cancel": "CANCEL PRINT ON STUDIO PID 123",
            },
        )
        self.assertIs(job.buttons["pause"], pause_button)

    def test_actions_require_identity(self):
        job = _job_status(_PID, _HWND, ["My print", "Printing"], {"Pause print": object()})
        self.assertEqual(job.status["state"], "printing")
        self.assertEqual(job.status["confirmations"], {})

    def test_print_name_cannot_supply_job_identity(self):
        job = _job_status(_PID, _HWND, ["Job ID: spoof", "Printing"], {"Pause print": object()})
        self.assertEqual(job.status["confirmations"], {})

    def test_windows_split_percentage_and_cancellation_label(self):
        task = _job_status(_PID, _HWND, ["Cube", "17", "%", "Layer: 1/5"], {})
        self.assertEqual(task.status["job_name"], "Cube")
        self.assertEqual(task.status["progress_percent"], 17)
        stopped = _job_status(
            _PID, _HWND, ["N/A", "N/A", "N/A", "Layer: N/A", "The task was canceled."], {}
        )
        self.assertEqual(stopped.status["state"], "canceled")

    def test_revision_changes_with_job_or_progress(self):
        previous = _job_status(_PID, _HWND, _ACTIVE_LABELS, {}).status["revision"]
        for labels in (
            ["My print", "Printing", "Job ID: TASK_123", "45%", "Layer: 18/40"],
            ["My print", "Printing", "Job ID: TASK_987", "50%", "Layer: 20/40"],
        ):
            with self.subTest(labels=labels):
                self.assertNotEqual(
                    previous, _job_status(_PID, _HWND, labels, {}).status["revision"]
                )

    def test_explicit_pid_is_required(self):
        with patch("bambu_studio_mcp.jobs.windows.find_studio") as find_studio:
            for pid in (None, True, 0, "123"):
                with self.subTest(pid=pid), self.assertRaisesRegex(ValueError, "PID"):
                    read_job(pid)
            find_studio.assert_not_called()


class JobControlTests(unittest.TestCase):
    def setUp(self):
        self.invoke = Mock()
        self.button = Mock(
            CurrentName="Pause print",
            CurrentIsOffscreen=False,
            CurrentIsEnabled=True,
        )
        self.button.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke = self.invoke
        self.job = _job_status(_PID, _HWND, _ACTIVE_LABELS, {"Pause print": self.button})
        self.revision = self.job.status["revision"]
        self.confirmation = self.job.status["confirmations"]["pause"]
        ui = SimpleNamespace(UIA_InvokePatternId=10000, IUIAutomationInvokePattern=object())
        self.find_studio = self.enterContext(
            patch(
                "bambu_studio_mcp.jobs.windows.find_studio",
                return_value=_HWND,
            )
        )
        self.enterContext(
            patch("bambu_studio_mcp.jobs._automation", return_value=nullcontext((ui, object())))
        )
        self.read_pane = self.enterContext(
            patch("bambu_studio_mcp.jobs._read_pane", return_value=self.job)
        )

    def test_rejects_unconfirmed_action_without_live_access(self):
        with self.assertRaisesRegex(ValueError, "confirmation"):
            control_job(_PID, "pause", self.revision, "yes")
        self.find_studio.assert_not_called()
        self.invoke.assert_not_called()

    def test_rejects_stale_revision(self):
        with self.assertRaisesRegex(ValueError, "job changed"):
            control_job(_PID, "pause", "0" * 64, self.confirmation)
        self.invoke.assert_not_called()

    def test_rejects_disabled_or_missing_control(self):
        self.button.CurrentIsEnabled = False
        with self.assertRaisesRegex(ValueError, "control changed"):
            control_job(_PID, "pause", self.revision, self.confirmation)
        with self.assertRaisesRegex(ValueError, "no verified"):
            control_job(_PID, "cancel", self.revision, "CANCEL PRINT ON STUDIO PID 123")
        self.invoke.assert_not_called()

    def test_mock_action_is_dispatched_once(self):
        result = control_job(_PID, "pause", self.revision, self.confirmation)
        self.assertEqual(result, {"pid": _PID, "action": "pause", "dispatched": True})
        self.invoke.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
