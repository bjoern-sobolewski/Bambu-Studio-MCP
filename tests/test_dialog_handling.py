"""Exercise dialog handling without input to any running Studio window."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from bambu_studio_mcp import cli, dialogs
from bambu_studio_mcp.catalog import Catalog
from bambu_studio_mcp.operations import TOOLS

PRESET = "Example PLA @Bambu Lab H2C 0.4 nozzle"
CUSTOM = dialogs.Prompt(
    81,
    10,
    11,
    10,
    "Customized Preset",
    (
        (
            f"The 3mf has following customized filament or printer presets:\n-{PRESET}\n\n"
            "Please confirm that the G-codes within these presets are safe to prevent any damage to the machine!"
        ),
        "Don't show again",
    ),
    (("OK", 123),),
    True,
    True,
)
LOADING = replace(
    CUSTOM,
    handle=12,
    title="Loading...",
    texts=("Loading file: Example.3mf",),
    enabled=False,
    buttons=(("Cancel", 77),),
    has_checkbox=False,
)


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", {"BAMBU_PROJECTS": str(self.directory)}))
        self.scan = self.enterContext(patch.object(dialogs, "scan", return_value=[CUSTOM, LOADING]))
        self.press = self.enterContext(patch.object(dialogs, "_press"))
        self.launch = self.enterContext(patch.object(dialogs, "_launched_with", return_value=True))
        self.enterContext(patch.object(dialogs, "exclusive_session"))
        self.enterContext(
            patch("bambu_studio_mcp.preset_review.Catalog", return_value=Catalog(self.directory))
        )
        machine = "Bambu Lab H2C 0.4 nozzle"
        for kind, name, fields in [
            (
                "machine",
                machine,
                {
                    "machine_start_gcode": "; installed start",
                    "description": "Machine",
                    "min_layer_height": ["0.08"],
                    "max_layer_height": ["0.28"],
                },
            ),
            ("process", "Base", {"layer_height": "0.16", "wall_loops": "2"}),
            (
                "filament",
                "Generic PLA @Example",
                {"filament_start_gcode": ["; installed filament"], "nozzle_temperature": ["210"]},
            ),
        ]:
            target = self.directory / kind
            target.mkdir()
            (target / "preset.json").write_text(
                json.dumps(
                    {
                        "type": kind,
                        "name": name,
                        "instantiation": "true",
                        "compatible_printers": [machine],
                        **fields,
                    }
                )
            )
        self.settings = {
            "printer_model": "Bambu Lab H2C",
            "printer_settings_id": machine,
            "nozzle_diameter": ["0.4"],
            "print_settings_id": "Base",
            "filament_settings_id": [PRESET],
            "filament_type": ["PLA"],
            "machine_start_gcode": "; installed start",
            "filament_start_gcode": ["; installed filament"],
            "nozzle_temperature": ["220"],
            "wall_loops": "4",
        }
        self.write_project()

    def write_project(self, extra=None, model=None):
        with ZipFile(self.directory / "Example.3mf", "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("_rels/.rels", "<Relationships/>")
            archive.writestr("Metadata/project_settings.config", json.dumps(self.settings))
            if extra:
                archive.writestr(extra, "other commands")
            if model:
                archive.writestr("Metadata/model_settings.config", model)

    def review(self):
        return cli.invoke("review_preset", {"pid": 81, "dialog_id": CUSTOM.identifier})

    def test_detects_blocker_before_side_effects_and_returns_review(self):
        with patch("bambu_studio_mcp.operations.Session") as session:
            result = cli.invoke("slice_plate", {"pid": 81, "revision": "old"})
            session.assert_not_called()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["operation_state"], "not_started")
        self.assertIn("acknowledge_warning", result["actions"])
        self.assertNotIn("cancel_dialog", result["actions"])
        self.assertEqual(
            result["review"]["numeric_differences"]["wall_loops"], {"installed": 2, "project": 4}
        )
        self.assertNotIn("installed filament", json.dumps(result))
        self.press.assert_not_called()

    def test_open_reports_warning_and_wait_returns_the_same_review(self):
        with patch("bambu_studio_mcp.application.open_window", return_value={"pid": 81}):
            opened = TOOLS["open_studio"](filename="Example.3mf")
        event = cli.invoke("wait_for_event", {"pid": 81, "timeout_seconds": 0})
        self.assertEqual(opened["review_id"], event["review_id"])
        self.assertEqual(opened["operation_state"], "launched")
        self.press.assert_not_called()

    def test_refuses_foreign_file_and_changed_or_missing_scripts(self):
        self.launch.return_value = False
        self.assertNotIn("review_id", self.review())
        self.launch.return_value = True
        self.settings["machine_start_gcode"] = "unreviewed commands"
        self.write_project()
        result = self.review()
        self.assertNotIn("review_id", result)
        self.assertEqual(result["review"]["gcode"]["machine_start_gcode"], "different")
        self.assertNotIn("unreviewed commands", json.dumps(result))
        del self.settings["machine_start_gcode"]
        self.write_project()
        self.assertNotIn("review_id", self.review())
        self.press.assert_not_called()

    def test_pre_sliced_or_embedded_script_requires_manual_review(self):
        for entry in (
            "Metadata/plate_1.gcode",
            "Metadata/custom_gcode_per_layer.xml",
            "Metadata/custom_layer_gcode.xml",
            "Metadata/filament_settings_1.config",
        ):
            self.write_project(extra=entry)
            self.assertNotIn("review_id", self.review())

    def test_post_processing_and_model_commands_require_manual_review(self):
        self.settings["post_process"] = ["custom processor"]
        self.write_project()
        report = self.review()
        self.assertNotIn("review_id", report)
        self.assertNotIn("custom processor", json.dumps(report))
        self.settings["post_process"] = []
        self.write_project(model='<config><metadata key="gcode_file" value=""/></config>')
        self.assertIn("review_id", self.review())
        self.write_project(model='<config><metadata key="gcode_file" value="custom"/></config>')
        self.assertNotIn("review_id", self.review())

    def test_stale_review_and_missing_consent_cannot_click(self):
        review = self.review()
        arguments = {"pid": 81, "dialog_id": CUSTOM.identifier, "review_id": review["review_id"]}
        with self.assertRaisesRegex(ValueError, "confirmation"):
            cli.invoke("acknowledge_warning", arguments)
        self.settings["wall_loops"] = "5"
        self.write_project()
        with self.assertRaisesRegex(ValueError, "changed"):
            cli.invoke("acknowledge_warning", {**arguments, "confirmed": True})
        self.scan.return_value = [replace(CUSTOM, handle=101), LOADING]
        with self.assertRaisesRegex(ValueError, "dialog changed"):
            cli.invoke("acknowledge_warning", {**arguments, "confirmed": True})
        self.press.assert_not_called()

    def test_only_exact_confirmation_can_acknowledge(self):
        result = cli.invoke(
            "acknowledge_warning",
            {
                "pid": 81,
                "dialog_id": CUSTOM.identifier,
                "review_id": self.review()["review_id"],
                "confirmed": True,
            },
        )
        self.assertEqual(result["status"], "acknowledged")
        self.press.assert_called_once_with(CUSTOM, "OK")

    def test_suppression_prevents_acknowledgement(self):
        reviewed = self.review()
        self.assertIn("unchecked", reviewed["recommendation"])
        checked = replace(CUSTOM, suppression_blocked=True)
        self.scan.return_value = [checked, LOADING]
        result = TOOLS["review_preset"](81, checked.identifier)
        self.assertNotIn("review_id", result)
        self.assertNotIn("acknowledge_warning", result["actions"])
        with self.assertRaisesRegex(ValueError, "dialog changed"):
            TOOLS["acknowledge_warning"](
                81, CUSTOM.identifier, reviewed["review_id"], confirmed=True
            )
        self.press.assert_not_called()

    def test_cancel_never_uses_another_dialog_or_close_button(self):
        with self.assertRaisesRegex(ValueError, "Cancel"):
            TOOLS["cancel_dialog"](81, CUSTOM.identifier)
        self.press.assert_not_called()
        active = replace(LOADING, enabled=True)
        self.scan.return_value = [active]
        TOOLS["cancel_dialog"](81, active.identifier)
        self.press.assert_called_once_with(active, "Cancel")

    def test_safety_unsaved_and_unknown_prompts_pause(self):
        for text, kind in [
            ("Hardware collision risk", "hardware_safety"),
            ("Save changes?", "unsaved_changes"),
            ("Replace it?", "overwrite"),
            ("Not compatible with printer", "compatibility"),
            ("Unknown warning", "unknown"),
            ("Operation failed", "error"),
        ]:
            self.scan.return_value = [replace(CUSTOM, title="Warning", texts=(text,))]
            result = TOOLS["wait_for_event"](81, timeout_seconds=0)
            self.assertEqual(result["dialog"], kind)
            self.assertEqual(result["actions"], [])
        self.press.assert_not_called()

    def test_timeout_interrupted_by_prompt_reports_state(self):
        warning = replace(CUSTOM, title="Warning", texts=("Save changes?",))
        self.scan.side_effect = [[], [warning]]
        with patch("bambu_studio_mcp.application.close_saved_window", side_effect=TimeoutError()):
            result = TOOLS["close_studio"](81, "Example")
        self.assertEqual(result["dialog"], "unsaved_changes")
        self.assertEqual(result["operation_state"], "interrupted")

    def test_post_operation_notice_preserves_result(self):
        self.scan.side_effect = [[], [replace(CUSTOM, title="Warning", texts=("Check printer",))]]
        with patch("bambu_studio_mcp.application.workspace", return_value={"page": "Device"}):
            result = TOOLS["select_workspace"](81, "Device")
        self.assertEqual(result["operation_result"], {"page": "Device"})
        self.assertEqual(result["operation_state"], "returned")
        self.press.assert_not_called()

    def test_only_recognized_post_operation_information_is_dismissed(self):
        info = replace(
            CUSTOM, title="Information", texts=("Export succeeded.",), has_checkbox=False
        )
        self.scan.return_value = [info]
        self.assertEqual(TOOLS["list_dialogs"](81)["dialogs"][0]["dialog"], "information")
        self.press.assert_not_called()
        self.scan.side_effect = [[], [info], []]
        with patch("bambu_studio_mcp.slices.export_slice", return_value={"ok": True}):
            self.assertEqual(TOOLS["export_slice"](81, 1, "digest", "out.gcode"), {"ok": True})
        self.press.assert_called_once_with(info, "OK")

    def test_wait_timeout_and_window_closed(self):
        self.scan.return_value = []
        with patch.object(dialogs.windows, "studio_windows", return_value=[]):
            self.assertEqual(TOOLS["wait_for_event"](81)["status"], "window_unavailable")
        with (
            patch.object(dialogs.windows, "studio_windows", return_value=[10]),
            patch.object(dialogs.windows, "process_id", return_value=81),
            patch.object(dialogs.gui, "IsWindowEnabled", return_value=False),
        ):
            self.assertEqual(TOOLS["wait_for_event"](81, timeout_seconds=0)["status"], "timeout")
        with self.assertRaises(ValueError):
            TOOLS["wait_for_event"](81, timeout_seconds=121)
