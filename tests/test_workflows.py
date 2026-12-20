"""Exercise the shared interface without sending input to Studio or a printer."""

import ctypes
import io
import json
from unittest import TestCase
from unittest.mock import patch

import win32con

from bambu_studio_mcp import cli, operations, windows
from bambu_studio_mcp.verification import process_report, slot_report


class InterfaceTests(TestCase):
    def test_each_tool_has_one_access_category(self):
        groups = (
            operations.READ_ONLY,
            operations.LOCAL_ACTIONS,
            operations.WRITE_LOCAL,
            operations.PRINTER_ACTIONS,
        )
        self.assertEqual(len(operations.TOOLS), sum(len(group) for group in groups))

    def test_cli_and_mcp_share_operations_and_validation(self):
        self.assertEqual(cli.run(["list"]).keys(), operations.TOOLS.keys())
        for name in ("update_process", "assign_filament", "delete_filament"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                cli.run([name, '{"preview":"false"}'])
        with patch("sys.stdin", io.StringIO('{"pid": true}')), self.assertRaises(ValueError):
            cli.run(["read_process", "-"])

    def test_cli_returns_one_json_error_and_nonzero_exit(self):
        output = io.StringIO()
        with patch("sys.argv", ["run.py", "unknown"]), patch("sys.stdout", output):
            self.assertEqual(cli.main(), 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_integer_control_receives_integer_text(self):
        tree = object.__new__(windows.Controls)
        sent = []

        def capture(handle, message, first, second):
            if message == win32con.WM_SETTEXT:
                sent.append(ctypes.wstring_at(second))

        with (
            patch.object(tree, "number", side_effect=[4, 2]),
            patch.object(windows, "send", capture),
        ):
            tree.replace_number(456, 4, 2.0)
        self.assertEqual(sent, ["2"])


class ProjectComparisonTests(TestCase):
    def setUp(self):
        self.saved = {
            "revision": "file",
            "settings": {
                "filament_settings_id": ["Generic PA @Example"],
                "filament_type": ["PA"],
                "filament_colour": ["#161616"],
                "wall_loops": 4,
                "sparse_infill_density_percent": 100,
                "inner_wall_speed": [60, 120],
            },
        }

    def test_reports_defaults_restored_by_studio_and_ambiguous_speeds(self):
        live = {
            "pid": 42,
            "project": "Box",
            "printer": "Example",
            "preset_nozzle_mm": 0.4,
            "filaments": {1: "* Generic PA"},
            "settings": {"wall_loops": 2, "sparse_infill_density": 15},
            "revision": "session",
            "slice_status": "can_slice",
        }
        result = process_report("Box.3mf", self.saved, live)
        self.assertEqual(result["matched"], ["filament"])
        self.assertEqual(result["mismatches"]["wall_loops"], {"saved": 4, "displayed": 2})
        self.assertIn("sparse_infill_density", result["mismatches"])
        self.assertIn("inner_wall_speed", result["unverified"])
        with self.assertRaises(ValueError):
            process_report("Other.3mf", self.saved, live)

    def test_only_read_only_spools_can_omit_the_bambu_prefix(self):
        self.saved["settings"]["filament_settings_id"] = ["Bambu PETG HF @BBL H2C"]
        self.saved["settings"]["filament_type"] = ["PETG"]
        slot = {"pid": 42, "slot": "A4", "preset": "PETG HF", "color": "#161616ff"}
        self.assertIn("preset", slot_report(self.saved, slot, "PETG")["mismatches"])
        slot["read_only"] = True
        self.assertIn("preset", slot_report(self.saved, slot, "PETG")["matched"])
        slot["preset"] = "PETG Matte"
        self.assertIn("preset", slot_report(self.saved, slot, "PETG")["mismatches"])

    def test_slot_matches_do_not_imply_print_dialog_assignment(self):
        slot = {"pid": 42, "slot": "A2", "preset": "Generic PA", "color": "#161616ff"}
        result = slot_report(self.saved, slot, "PA")
        self.assertEqual(result["matched"], ["material", "preset", "color"])
        self.assertFalse(result["print_dialog_mapping_verified"])
        self.assertIn("material", slot_report(self.saved, slot, "PETG")["mismatches"])


class MaterialTests(TestCase):
    def setUp(self):
        self.enterContext(patch("bambu_studio_mcp.dialog_events._pending", return_value=None))
        self.enterContext(patch("bambu_studio_mcp.materials.find_studio", return_value=123))
        self.dialog = self.enterContext(
            patch("bambu_studio_mcp.materials.editor")
        ).return_value.__enter__.return_value
        self.dialog.material.return_value = "PLA"
        self.dialog.color.return_value = "#000000FF"
        self.dialog.choose_swatch.return_value = "#FFFFFFFF"

    def test_color_preview_cannot_confirm_without_the_displayed_color(self):
        args = {"pid": 42, "slot": "A2", "expected": "PLA", "before": "#000000FF", "swatch": 3}
        result = cli.invoke("set_slot_color", args)
        self.assertEqual(result["after"], "#FFFFFFFF")
        with self.assertRaisesRegex(ValueError, "swatch"):
            cli.invoke("set_slot_color", args | {"confirm_color": "#123456FF"})
        self.dialog.finish.assert_not_called()

    def test_discard_requires_matching_preset(self):
        self.enterContext(patch.object(windows, "studio_windows", return_value=[123]))
        self.enterContext(patch.object(windows, "process_id", return_value=42))
        dialog = self.enterContext(patch("bambu_studio_mcp.materials.Dialog")).return_value
        dialog.material.return_value = "PA"
        with self.assertRaises(ValueError):
            operations.discard_material_preview(42, "PLA")
        dialog.finish.assert_not_called()
        operations.discard_material_preview(42, "PA")
        dialog.finish.assert_called_once_with("Close")
