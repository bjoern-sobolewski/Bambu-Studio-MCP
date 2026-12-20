"""Exercise managed restart sequencing without calling the Windows desktop."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

from bambu_studio_mcp.restart import TITLE_SUFFIX, managed_edit

ARGUMENTS = {
    "printer": "Bambu Lab H2C",
    "nozzle": 0.4,
    "name": "Test PLA",
    "base": "PLA",
    "settings": {},
}


class ManagedRestartTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mapping = {"100": "First.3mf", "200": "Second.3mf"}
        self.windows = {100: 1000, 200: 2000}
        self.titles = {1000: "First" + TITLE_SUFFIX, 2000: "Second.3mf" + TITLE_SUFFIX}
        self.running = set(self.windows)
        self.events = []
        self.revision = "fixture filament revision"
        self.filaments = Mock()
        self.filaments.create.side_effect = self.edit
        self.filaments.describe.return_value = {"revision": self.revision}
        for filename in self.mapping.values():
            with ZipFile(self.root / filename, "w") as archive:
                for name in ("[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"):
                    archive.writestr(name, "<fixture/>")

        self.start_patch("_running_processes", side_effect=lambda: self.running.copy())
        self.start_patch("_visible_windows", side_effect=lambda: self.windows.copy())
        self.input_stamp = self.start_patch("win32api.GetLastInputInfo", return_value=10)
        self.start_patch("win32gui.GetWindowText", side_effect=self.titles.__getitem__)
        self.start_patch(
            "win32gui.IsWindow", side_effect=lambda handle: handle in self.windows.values()
        )
        self.start_patch("win32gui.IsWindowEnabled", return_value=True)
        self.start_patch("win32gui.IsIconic", return_value=False)
        self.start_patch(
            "win32gui.EnumWindows",
            side_effect=lambda fn, extra: [fn(handle, extra) for handle in self.windows.values()],
        )
        self.start_patch("win32gui.IsWindowVisible", return_value=True)
        self.start_patch(
            "process_id",
            side_effect=lambda handle: next(
                pid for pid, win in self.windows.items() if win == handle
            ),
        )
        self.start_patch("Controls", side_effect=lambda pid: Mock(root=self.windows[pid]))
        self.context = self.start_patch(
            "context", return_value={"modified": False, "filaments": {1: "PLA"}}
        )
        self.slice_status = self.start_patch("slice_status", return_value="can_slice")
        self.close_project = self.start_patch("close_saved_window", side_effect=self.close)
        self.open_project = self.start_patch("open_window", side_effect=self.open)
        self.start_patch("wait_until", side_effect=self.wait)

    def start_patch(self, name, **kwargs):
        patcher = patch(f"bambu_studio_mcp.restart.{name}", **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def run_managed(self, preview=True):
        return managed_edit(self.root, self.filaments, self.mapping, "create", ARGUMENTS, preview)

    def edit(self, *, preview, **_):
        self.events.append("preview" if preview else "edit")
        return {"revision": self.revision, "preview": preview}

    def close(self, pid, title):
        self.assertEqual(self.titles[self.windows[pid]], title)
        self.events.append(f"close {pid}")
        self.running.remove(pid)
        del self.windows[pid]

    def open(self, root, filename):
        self.assertEqual(root, self.root)
        self.events.append(f"open {filename}")
        pid = 101 if filename == "First.3mf" else 201
        self.running.add(pid)
        self.windows[pid] = pid * 10
        self.titles[pid * 10] = Path(filename).stem + TITLE_SUFFIX
        return {"pid": pid}

    @staticmethod
    def wait(predicate, message, _):
        if not predicate():
            raise TimeoutError(message)

    def test_preview_preflights_every_window_without_closing_or_editing(self):
        result = self.run_managed()
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["projects"], self.mapping)
        self.assertEqual(self.events, ["preview"])
        self.assertGreaterEqual(self.context.call_count, 2)

    def test_edits_between_closing_and_reopening_and_verifies_revision(self):
        result = self.run_managed(False)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(
            self.events,
            ["preview", "close 100", "close 200", "edit", "open First.3mf", "open Second.3mf"],
        )
        self.assertEqual(
            result["reopened"],
            [{"filename": "First.3mf", "pid": 101}, {"filename": "Second.3mf", "pid": 201}],
        )
        self.assertFalse(result["pending"])
        self.filaments.describe.assert_called_once_with("Bambu Lab H2C", 0.4, "Test PLA")

    def test_rejects_unsaved_window_or_slicing_before_closing_any(self):
        self.titles[2000] = "* Second" + TITLE_SUFFIX
        with self.assertRaisesRegex(ValueError, "unsaved"):
            self.run_managed(False)
        self.titles[2000] = "Second" + TITLE_SUFFIX
        self.slice_status.return_value = "waiting"
        with self.assertRaisesRegex(ValueError, "pending work"):
            self.run_managed(False)
        self.close_project.assert_not_called()
        self.open_project.assert_not_called()

    def test_rejects_hidden_extra_process_and_unmatched_filename(self):
        self.running.add(300)
        with self.assertRaisesRegex(ValueError, "every running"):
            self.run_managed(False)
        self.running.remove(300)
        self.titles[2000] = "Wrong filename" + TITLE_SUFFIX
        with self.assertRaisesRegex(ValueError, "matched"):
            self.run_managed(False)
        self.close_project.assert_not_called()

    def test_recovers_closed_project_and_leaves_close_dialog_alone(self):
        def close_project(pid, title):
            if pid == 200:
                raise TimeoutError("Studio is waiting for input.")
            self.close(pid, title)

        self.close_project.side_effect = close_project
        result = self.run_managed(False)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.events, ["preview", "close 100", "open First.3mf"])
        self.assertEqual(result["pending"], ["Second.3mf"])
        self.assertEqual(result["error"], "Studio is waiting for input.")

    def test_recovers_project_when_desktop_input_interrupts_the_restart(self):
        def close_project(pid, title):
            self.close(pid, title)
            self.input_stamp.return_value = 11

        self.close_project.side_effect = close_project
        result = self.run_managed(False)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Desktop input was detected during the restart.")
        self.assertEqual(self.events, ["preview", "close 100", "open First.3mf"])
        self.assertEqual(result["pending"], [])

    def test_recovers_all_closed_projects_when_edit_fails(self):
        def edit(*, preview, **kwargs):
            if not preview:
                raise ValueError("The filament preset changed.")
            return self.edit(preview=preview, **kwargs)

        self.filaments.create.side_effect = edit
        result = self.run_managed(False)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "The filament preset changed.")
        self.assertEqual(len(result["reopened"]), 2)
        self.assertIsNone(result["edit"])

    def test_verifies_result_and_continues_after_a_relaunch_error(self):
        self.filaments.describe.return_value = {"revision": "other"}
        first = self.open

        def open_project(root, filename):
            if filename == "First.3mf":
                raise OSError("fixture launch failure")
            return first(root, filename)

        self.open_project.side_effect = open_project
        result = self.run_managed(False)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "The offline filament edit could not be verified.")
        self.assertEqual(result["pending"], ["First.3mf"])
        self.assertEqual(result["reopened"], [{"filename": "Second.3mf", "pid": 201}])

    def test_rejects_invalid_mapping_or_unexpected_arguments_before_preview(self):
        for mapping in (
            {"01": "First.3mf"},
            {"100": "../First.3mf"},
            {"100": "First.3mf", "200": "first.3mf"},
            {"100": "First.3mf", "200": "First.3mf.3mf"},
        ):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                managed_edit(self.root, self.filaments, mapping, "create", ARGUMENTS, False)
        with self.assertRaises(ValueError):
            managed_edit(
                self.root, self.filaments, self.mapping, "create", {**ARGUMENTS, "preview": False}
            )
        self.filaments.create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
