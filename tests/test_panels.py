"""Named sidebar and hardware status selection should never edit a printer."""

from collections import defaultdict
from unittest import TestCase
from unittest.mock import Mock, patch

from bambu_studio_mcp import layout, panels


class PanelTests(TestCase):
    def setUp(self):
        self.tree = Mock(root=12)
        self.tree.labels = defaultdict(list, {"Process": [1], "GLCanvas": [2]})
        self.enterContext(patch.object(panels.windows, "Controls", return_value=self.tree))
        self.enterContext(patch.object(panels.gui, "GetWindowText", return_value="Project"))

    def test_sidebar_rejects_ambiguous_controls_and_skips_active_mode(self):
        with self.assertRaisesRegex(ValueError, "active process mode"):
            panels.process_mode(12, "Project", "Global")
        self.tree.labels.update({"searchCtrl": [3], "dataviewCtrl": [4]})
        self.assertEqual(panels.process_mode(12, "Project", "Objects")["mode"], "Objects")
        self.tree._press.assert_not_called()

    def test_unexpected_project_cannot_select_a_panel(self):
        with self.assertRaisesRegex(ValueError, "title"):
            panels.device_panel(12, "Other", "Hotends")
        self.tree._press.assert_not_called()

    def test_device_panel_switch_waits_for_matching_route_and_rechecks_handle(self):
        hotends = ("hotend_rack", 43)
        with (
            patch.object(
                panels,
                "_device_view",
                side_effect=[("ams_control_web", 41), None, hotends, hotends, ("hotend_rack", 44)],
            ),
            patch.object(panels, "_device_switch", return_value=25),
            patch.object(panels, "_read_panel", return_value={}),
            self.assertRaisesRegex(ValueError, "changed"),
        ):
            panels.device_panel(12, "Project", "Hotends")
        self.tree._press.assert_called_once_with(25, 0.75)

    def test_project_filaments_ignore_other_numbered_buttons_and_reject_duplicates(self):
        tree = Mock(labels={"1": [4, 5], "2": [6]})
        tree.label.side_effect = {"Project Filaments": 1, "Process": 2}.get
        tree.siblings.return_value = [7]
        with patch.object(layout, "gui") as gui:
            gui.GetClassName.side_effect = lambda h: "wxWindow" if h == 7 else "Button"
            gui.GetWindowText.return_value = " PLA Basic"
            gui.GetWindowRect.side_effect = lambda h: (
                0,
                {1: 0, 2: 90, 4: 40, 5: 40, 6: 110}[h],
                60,
                20,
            )
            gui.IsChild.side_effect = lambda _, h: h != 5
            self.assertEqual(layout.filaments(tree), {1: "PLA Basic"})
            gui.IsChild.side_effect = None
            gui.IsChild.return_value = True
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                layout.filaments(tree)

    def test_hotend_labels_keep_physical_slot_numbers_in_two_rows(self):
        labels = [
            "Toolhead",
            "0.4 mm",
            "Standard",
            "Induction Hotend Rack",
            "1",
            "Empty",
            "3",
            "0.2 mm",
            "Standard",
            "5",
            "0.2 mm",
            "Standard",
            "2",
            "0.4 mm",
            "Standard",
            "4",
            "0.2 mm",
            "Standard",
            "6",
            "0.6 mm",
            "High Flow",
            "Row A",
            "Row B",
        ]
        report = panels._hotends(labels)
        self.assertEqual(report["rack"]["3"], "0.2 mm Standard")
        self.assertEqual(report["rack"]["6"], "0.6 mm High Flow")
        self.assertEqual(report["toolhead"], "0.4 mm Standard")
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            panels._hotends(labels[:-5])
