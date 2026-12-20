"""Verify that viewport inspection is restricted to the requested Studio window."""

from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from bambu_studio_mcp import preview
from bambu_studio_mcp.operations import inspect_viewport
from bambu_studio_mcp.server import _report_operation_errors


class ViewportTests(TestCase):
    def setUp(self):
        self.tree = self.enterContext(patch.object(preview.windows, "Controls")).return_value
        self.tree.root = 12
        self.tree.labels = {"GLCanvas": [7], "Printing Progress": []}
        self.enterContext(
            patch.object(preview.win32gui, "GetWindowText", return_value="Box - BambuStudio")
        )
        self.find = self.enterContext(patch.object(preview.windows, "find_studio", return_value=12))
        self.grab = self.enterContext(
            patch.object(preview.ImageGrab, "grab", return_value=Image.new("RGB", (5, 5)))
        )

    def test_rejects_changed_viewport_before_dragging(self):
        session = Mock()
        session.controls.return_value = self.tree
        with (
            patch.object(preview.windows, "send") as send,
            self.assertRaisesRegex(ValueError, "size changed"),
        ):
            preview.move_on_plate(session, "revision", [10, 20], [30, 40], (1000, 900))
        send.assert_not_called()

    def test_preset_image_requires_the_same_warning_after_capture(self):
        prompt = Mock(handle=45, preset="Example", title="Customized Preset")
        with (
            patch(
                "bambu_studio_mcp.dialogs._current",
                side_effect=[(prompt, []), ValueError("changed")],
            ),
            self.assertRaisesRegex(ValueError, "changed"),
        ):
            preview.capture_preset_warning(42, "original")
        self.grab.assert_called_once_with(window=45)

    def test_refuses_wrong_title_or_device_view_before_capture(self):
        with self.assertRaises(ValueError):
            preview.capture(42, "Wrong title")
        self.tree.labels["Printing Progress"] = [19]
        with self.assertRaises(ValueError):
            preview.capture(42, "Box - BambuStudio")
        self.grab.assert_not_called()

    def test_rejects_replaced_window(self):
        self.find.return_value = 22
        with self.assertRaises(ValueError):
            preview.capture(42, "Box - BambuStudio")

    def test_image_is_returned_as_mcp_content_with_only_metadata_in_structured_result(self):
        tool = _report_operation_errors(inspect_viewport)
        result = tool(pid=42, expected_title="Box - BambuStudio")
        self.grab.assert_called_once_with(window=12)
        self.assertEqual(result.content[0].mime_type, "image/png")
        self.assertEqual(result.structured_content, {"pid": 42, "title": "Box - BambuStudio"})
