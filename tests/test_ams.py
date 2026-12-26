import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bambu_studio_mcp.ams import _collect_slots, _device_slots, _validate_window, open_editor
from bambu_studio_mcp.materials import Dialog


def button(name, *children, offscreen=False, enabled=True):
    return SimpleNamespace(
        CurrentName=name,
        CurrentIsOffscreen=offscreen,
        CurrentIsEnabled=enabled,
        children=children,
    )


class AmsSlotTests(unittest.TestCase):
    def collect(self, *buttons):
        return _collect_slots(buttons, lambda row: row.children)

    def test_available_materials_and_edit_permissions(self):
        edit = button("Edit filament")
        slots = self.collect(
            button("A1"),
            button("A1"),
            button("A2"),
            button("A2 PETG", edit),
            button("A3", button("Edit filament", enabled=False)),
            button("A4 PLA", button("View filament")),
            button("B1 PETG-CF", button("View filament")),
        )
        self.assertEqual(
            {name: row.material for name, row in slots.items()},
            {
                "A1": None,
                "A2": "PETG",
                "A3": None,
                "A4": "PLA",
                "B1": "PETG-CF",
            },
        )
        self.assertEqual([name for name, row in slots.items() if row.editor], ["A2"])
        self.assertIs(slots["A2"].editor, edit)
        self.assertEqual(slots["A4"].viewer.CurrentName, "View filament")
        self.assertIsNone(slots["A3"].viewer)

    def test_read_only_material_and_named_color_ignore_unrelated_labels(self):
        dialog = Mock()
        dialog.labels.return_value = {
            1: "PETG HF (33501)",
            2: "Lime Green (#6EE53CFF)",
            3: "SN:",
            4: "010203040506",
        }
        self.assertEqual(Dialog.material(dialog), "PETG HF")
        self.assertEqual(Dialog.color(dialog), "#6EE53CFF")
        dialog.labels.return_value[5] = "Black (#000000FF)"
        with self.assertRaisesRegex(ValueError, "material color"):
            Dialog.color(dialog)

    def test_editor_rejects_view_only_slot(self):
        slots = self.collect(button("A4 PETG", button("View filament")))
        with (
            patch("bambu_studio_mcp.ams._validate_window", return_value=42),
            patch("bambu_studio_mcp.ams._automation") as automation,
            patch("bambu_studio_mcp.ams._device_slots", return_value=slots),
            self.assertRaisesRegex(ValueError, "No available filament control"),
        ):
            automation.return_value.__enter__.return_value = (Mock(), Mock())
            open_editor(123, "A4")

    def test_ignores_offscreen_and_unrelated_buttons(self):
        slots = self.collect(
            button("A2 PLA", button("Edit filament"), offscreen=True),
            button("A2 PETG", button("View filament")),
            button("A3", button("View filament"), button("Edit filament", offscreen=True)),
            button("A0"),
            button("Bambu Lab A1"),
        )
        self.assertEqual(list(slots), ["A2", "A3"])
        self.assertIsNone(slots["A3"].editor)

    def test_duplicate_actions_for_one_slot_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "more than one"):
            self.collect(
                button("A2", button("Edit filament")),
                button("A2 PETG", button("View filament")),
            )

    def test_conflicting_materials_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "conflicting materials"):
            self.collect(button("A1 PLA"), button("A1 PETG", button("View filament")))

    def test_only_reads_verified_filament_webview_and_rejects_switches(self):
        automation = Mock()
        host = automation.ElementFromHandle.return_value
        host.CurrentNativeWindowHandle = 123
        host.CurrentProcessId = 7
        with (
            patch("bambu_studio_mcp.ams.windows.Controls") as controls,
            patch("bambu_studio_mcp.ams.windows.device_view") as view,
            patch("bambu_studio_mcp.ams._collect_slots", return_value={"A2": button("A2")}),
        ):
            controls.return_value.root = 55
            view.side_effect = [("ams_control_web", 123), ("hotend_rack", 128)]
            with self.assertRaisesRegex(ValueError, "Filament"):
                _device_slots(Mock(), automation, 55, 7)
            automation.ElementFromHandle.assert_called_once_with(123)

    def test_requires_device_controls(self):
        with self.assertRaisesRegex(ValueError, "Device tab"):
            self.collect(button("A1"), button("A1"))

    @patch("bambu_studio_mcp.ams.windows.studio_windows", return_value=[123])
    def test_invalid_window_is_rejected(self, _):
        with self.assertRaisesRegex(ValueError, "Studio project"):
            _validate_window(456)

    def test_invalid_slot_is_rejected_before_window_discovery(self):
        with self.assertRaisesRegex(ValueError, "AMS slot"):
            open_editor(456, "A2 PETG")


if __name__ == "__main__":
    unittest.main()
