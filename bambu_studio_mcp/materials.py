"""Change the material label of a single editable AMS slot through Studio."""

import re
from contextlib import contextmanager
from time import sleep

import win32api
import win32con
import win32gui as gui

from . import ams
from .windows import find_studio, process_id, unique, wait_until

_SPOOL_LABEL = re.compile(r"([A-Z][A-Za-z0-9 +.-]{1,48}) \(\d{5}\)")
_COLOR_LABEL = re.compile(r"(?:[^()]{1,48} )?\((#[0-9A-Fa-f]{8})\)")


def owned_dialog(owner, title):
    matches = []

    def collect(handle, _):
        if (
            gui.IsWindowVisible(handle)
            and gui.GetWindow(handle, win32con.GW_OWNER) == owner
            and process_id(owner) == process_id(handle)
            and gui.GetWindowText(handle) == title
            and gui.GetClassName(handle) == "#32770"
        ):
            matches.append(handle)

    gui.EnumWindows(collect, None)
    if len(matches) > 1:
        raise ValueError("Multiple matching Studio dialogs.")
    return matches[0] if matches else None


class Dialog:
    def __init__(self, owner, title):
        self.owner = owner
        self.title = title
        wait_until(lambda: owned_dialog(owner, title), f"Studio did not open {title}.", 5)
        self.handle = owned_dialog(owner, title)
        self.input_stamp = win32api.GetLastInputInfo()

    def labels(self, kind):
        result = {}

        def collect(handle, _):
            if gui.IsWindowVisible(handle) and gui.GetClassName(handle) == kind:
                label = gui.GetWindowText(handle)
                if label:
                    result[handle] = label

        gui.EnumChildWindows(self.handle, collect, None)
        return result

    def click(self, label, kind="wxWindow"):
        if (
            owned_dialog(self.owner, self.title) != self.handle
            or not gui.IsWindowEnabled(self.handle)
            or self.input_stamp != win32api.GetLastInputInfo()
        ):
            raise ValueError("Studio dialog or user input changed. Check the open editor.")
        handle = unique(
            (key for key, name in self.labels(kind).items() if name == label), "dialog option"
        )
        if not gui.IsWindowEnabled(handle) or process_id(handle) != process_id(self.owner):
            raise ValueError("Disabled or unexpected dialog option.")
        # Opening a nested modal blocks synchronous window messages.
        point = win32api.MAKELONG(6, 6)
        gui.PostMessage(handle, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, point)
        gui.PostMessage(handle, win32con.WM_LBUTTONUP, 0, point)

    def finish(self, action):
        self.click(action)
        wait_until(
            lambda: not owned_dialog(self.owner, self.title),
            "Check the open Studio dialog before retrying.",
            5,
        )

    def material(self):
        labels = self.labels("Static")
        if "Filament" not in labels.values():
            return unique(
                (match[1] for label in labels.values() if (match := _SPOOL_LABEL.fullmatch(label))),
                "read-only spool name",
            )
        heading = unique((h for h, text in labels.items() if text == "Filament"), "filament label")
        panel = gui.GetParent(heading)
        return unique(
            (
                name
                for handle, name in labels.items()
                if gui.GetParent(gui.GetParent(handle)) == panel
                and not name.startswith("Nozzle Temperature")
            ),
            "selected material",
        )

    def color(self):
        return unique(
            (
                match[1]
                for name in self.labels("Static").values()
                if (match := _COLOR_LABEL.fullmatch(name))
            ),
            "material color",
        )

    def choose_swatch(self, swatch):
        if type(swatch) is not int or not 1 <= swatch <= 23:
            raise ValueError("Select a preset color from 1 to 23.")
        groups = {}
        for handle, name in self.labels("wxWindowNR").items():
            if name == "panel":
                groups.setdefault(gui.GetParent(handle), []).append(handle)
        palette = unique(
            (items for items in groups.values() if len(items) == 26), "Studio color palette"
        )
        palette.sort(key=lambda handle: gui.GetWindowRect(handle)[1::-1])
        handle = palette[swatch - 1]
        _, _, width, height = gui.GetClientRect(handle)
        if (
            width != height
            or not 16 <= width <= 64
            or not gui.IsWindowEnabled(handle)
            or self.input_stamp != win32api.GetLastInputInfo()
        ):
            raise ValueError("Unexpected swatch or user input.")
        point = win32api.MAKELONG(width // 2, height // 2)
        gui.PostMessage(handle, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, point)
        gui.PostMessage(handle, win32con.WM_LBUTTONUP, 0, point)
        sleep(0.2)
        return self.color()

    def choose(self, current, desired):
        self.click(current, "Static")
        picker = Dialog(self.handle, "Select Filament")
        wait_until(
            lambda: "System presets" in picker.labels("wxWindow").values(),
            "System presets are unavailable.",
        )
        picker.click("System presets")
        wait_until(
            lambda: "Generic" in picker.labels("Static").values(),
            "Studio did not display system presets.",
        )
        if desired not in picker.labels("Static").values():
            picker.finish("Close")
            raise ValueError("Preset not shown in Studio. Enable it first.")
        picker.click(desired, "Static")
        sleep(0.35)
        picker.finish("Confirm")
        wait_until(
            lambda: self.material() == desired, "Studio did not select the requested preset."
        )


@contextmanager
def editor(root, slot, open_slot=ams.open_editor):
    open_slot(root, slot)
    dialog = Dialog(root, "Materials Setting")
    try:

        def loaded():
            labels = dialog.labels("Static").values()
            return "Filament" in labels or (
                open_slot is ams.open_details
                and any(_SPOOL_LABEL.fullmatch(label) for label in labels)
            )

        wait_until(loaded, "Material details unavailable.")
        yield dialog
    finally:
        if owned_dialog(root, dialog.title) and gui.IsWindowEnabled(dialog.handle):
            dialog.finish("Close")
            # The Device webview ignores immediate repeat invocations while closing.
            sleep(0.55)


def slot_details(pid, slot):
    root = find_studio(pid)
    with editor(root, slot, ams.open_details) as dialog:
        details = {
            "pid": process_id(root),
            "slot": slot,
            "preset": dialog.material(),
            "color": dialog.color(),
        }
        if "Filament" not in dialog.labels("Static").values():
            details["read_only"] = True
        return details


def assign(pid, slot, expected, preset, *, preview):
    root = find_studio(pid)
    with editor(root, slot) as dialog:
        current = dialog.material()
        if current != expected:
            raise ValueError("Slot changed. Inspect the slot again.")
        if current == preset:
            return {"status": "unchanged", "slot": slot, "preset": current}
        dialog.choose(current, preset)
        if preview:
            return {"status": "preview", "slot": slot, "before": current, "after": preset}
        if dialog.material() != preset:
            raise ValueError("Selection changed before confirmation.")
        dialog.finish("Confirm")
    sleep(1.2)
    result = slot_details(pid, slot)
    if result["preset"] != preset:
        raise ValueError("Slot readback differs. Check Device before retrying.")
    return {"status": "verified", **result}


def set_color(pid, slot, expected, before, swatch, desired):
    root = find_studio(pid)
    with editor(root, slot) as dialog:
        if dialog.material() != expected or dialog.color() != before:
            raise ValueError("The material or color changed. Read the slot again.")
        after = dialog.choose_swatch(swatch)
        if desired is None:
            return {"status": "preview", "before": before, "after": after, "swatch": swatch}
        if after != desired or dialog.material() != expected:
            raise ValueError("The swatch did not match the confirmed color.")
        dialog.finish("Confirm")
    sleep(1.2)
    result = slot_details(pid, slot)
    if result["color"] != desired or result["preset"] != expected:
        raise ValueError("Color readback differs. Check Device.")
    return {"status": "verified", **result}
