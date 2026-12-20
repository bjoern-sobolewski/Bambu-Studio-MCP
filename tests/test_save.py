import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from bambu_studio_mcp.save import complete_save_as, prepare_save_as, save_as


class SaveAsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.revision = "a" * 64
        self.session = self.enterContext(patch("bambu_studio_mcp.save.Session")).return_value
        self.session.window = 456
        self.enterContext(patch("bambu_studio_mcp.save._process_start", return_value=1234))
        self.enterContext(
            patch("bambu_studio_mcp.save.gui.GetWindowText", return_value="Trial - BambuStudio")
        )
        self.enterContext(patch("bambu_studio_mcp.save.windows.studio_windows", return_value=[456]))
        self.enterContext(patch("bambu_studio_mcp.save.windows.process_id", return_value=123))
        self.enabled = self.enterContext(
            patch("bambu_studio_mcp.save.gui.IsWindowEnabled", return_value=False)
        )
        self.enterContext(patch("bambu_studio_mcp.save.gui.IsWindow", return_value=False))
        self.find_dialog = self.enterContext(
            patch("bambu_studio_mcp.save._save_dialog", return_value=789)
        )
        self.write_destination = self.enterContext(patch("bambu_studio_mcp.save._put_destination"))

    def prepare(self):
        result = prepare_save_as(self.root, 123, "New.3mf", self.revision)
        self.assertEqual(result["status"], "open_save_as_dialog")
        self.find_dialog.assert_not_called()
        return result["token"]

    def test_save_returns_handoff_without_input_if_focus_does_not_change(self):
        self.enterContext(patch("bambu_studio_mcp.save.windows.find_studio", return_value=456))
        self.enterContext(patch("bambu_studio_mcp.save.gui.GetForegroundWindow", return_value=789))
        self.enterContext(patch("bambu_studio_mcp.save.gui.SetForegroundWindow"))
        with patch("ctypes.windll.user32.SendInput") as send_input:
            result = save_as(self.root, 123, "New.3mf", self.revision)
            self.assertEqual(result["status"], "open_save_as_dialog")
            send_input.assert_not_called()

    def test_existing_destination_rejected_before_application_interaction(self):
        path = self.root / "Existing.3mf"
        path.write_text("keep")
        with self.assertRaisesRegex(ValueError, "already exists"):
            prepare_save_as(self.root, 123, path.name, self.revision)
        self.session.check.assert_not_called()
        self.assertEqual(path.read_text(), "keep")

    def test_only_plain_3mf_basenames_are_accepted(self):
        for name in (
            "../escape.3mf",
            r"folder\escape.3mf",
            "NUL.3mf",
            "out.3mf:hidden.3mf",
            "out.zip",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "single .3mf"):
                prepare_save_as(self.root, 123, name, self.revision)
        self.session.check.assert_not_called()

    def test_stale_revision_stops_before_save_dialog(self):
        self.session.check.side_effect = ValueError("Stale settings")
        with self.assertRaisesRegex(ValueError, "Stale settings"):
            prepare_save_as(self.root, 123, "New.3mf", self.revision)
        self.session.check.assert_called_once_with(self.revision)
        self.find_dialog.assert_not_called()

    def test_changed_destination_and_invalid_token_are_rejected(self):
        token = self.prepare()
        for filename, candidate in (("Elsewhere.3mf", token), ("New.3mf", "not a token")):
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "Prepare"):
                complete_save_as(self.root, 123, filename, candidate)
        self.find_dialog.assert_not_called()
        self.write_destination.assert_not_called()

    def test_open_dialog_is_required_before_writing(self):
        token = self.prepare()
        self.enabled.return_value = True
        with self.assertRaisesRegex(ValueError, "Open the Save As dialog"):
            complete_save_as(self.root, 123, "New.3mf", token)
        self.write_destination.assert_not_called()

    def test_completion_rechecks_destination_before_writing(self):
        token = self.prepare()
        destination = self.root / "New.3mf"
        destination.write_text("keep")
        with self.assertRaisesRegex(ValueError, "already exists"):
            complete_save_as(self.root, 123, destination.name, token)
        self.assertEqual(destination.read_text(), "keep")
        self.write_destination.assert_not_called()

    def test_save_uses_target_path_and_verifies_archive(self):
        def simulate_save(dialog, destination):
            self.assertEqual(dialog, 789)
            self.assertEqual(destination, self.root / "New.3mf")
            with zipfile.ZipFile(destination, "w") as archive:
                archive.writestr("[Content_Types].xml", "<Types/>")
            self.enabled.return_value = True

        self.write_destination.side_effect = simulate_save
        token = self.prepare()
        result = complete_save_as(self.root, 123, "New.3mf", token)
        self.assertEqual(result, {"pid": 123, "filename": "New.3mf", "status": "saved"})


if __name__ == "__main__":
    unittest.main()
