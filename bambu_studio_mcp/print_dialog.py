"""Native controls for English Studio 2.9.2.65, H2C, one right-nozzle filament."""

import ctypes
import re
from time import sleep

import win32api
import win32con as con
import win32gui as gui
from PIL import ImageGrab

from . import dialogs, windows
from .windows import process_id, unique, wait_until

TITLE = "Send print job"
PRINTER = "Bambu H2C"
OPTIONS = {
    "timelapse": "Timelapse",
    "bed_leveling": "Auto Bed Leveling",
    "flow_calibration": "Flow Dynamics Calibration",
    "nozzle_offset": "Nozzle Offset Calibration",
}

# Studio paints these labels itself. The masks are the foreground pixels of
# the English labels at 100% scaling. Unknown renderings must fail closed.
_SLOT_LABELS = {
    "180c1c1c1c3c340c360c260c7f0c430cc18c": "A1",
    "181c1c3e1c2234063606260c7f18433fc1bf": "A2",
}
_A2_PICKER = "181c1c3e1c263406360e760c7f18433fc33f"


def label_mask(image, box, threshold=150):
    ink = image.crop(box).convert("L").point(lambda p: 255 if p > threshold else 0, "1")
    return ink.crop(ink.getbbox()).tobytes().hex() if ink.getbbox() else ""


def children(parent):
    found = []

    def collect(handle, _):
        if gui.IsWindowVisible(handle) and gui.GetParent(handle) == parent:
            found.append(handle)

    gui.EnumChildWindows(parent, collect, None)
    return found


def size(handle):
    return gui.GetClientRect(handle)[2:]


def press(owner, handle, x=None, y=None):
    if not (
        gui.IsWindowEnabled(owner)
        and gui.IsWindowVisible(handle)
        and gui.IsWindowEnabled(handle)
        and process_id(owner) == process_id(handle)
        and (owner == handle or gui.IsChild(owner, handle))
    ):
        raise ValueError("The Studio control changed or is disabled.")
    width, height = size(handle)
    point = win32api.MAKELONG(x or width // 2, y or height // 2)
    gui.PostMessage(handle, con.WM_LBUTTONDOWN, con.MK_LBUTTON, point)
    gui.PostMessage(handle, con.WM_LBUTTONUP, 0, point)


def _popup(owner):
    matches = []

    def find(handle, _):
        if (
            gui.IsWindowVisible(handle)
            and gui.GetWindow(handle, con.GW_OWNER) == owner
            and process_id(handle) == process_id(owner)
            and gui.GetClassName(handle) == "wxWindowNR"
        ):
            matches.append(handle)

    gui.EnumWindows(find, None)
    return unique(matches, "print picker") if matches else None


def pre_print_check(pid):
    # Some Studio versions use a wxFrame instead of a modal for this warning.
    matches = []

    def find(handle, _):
        if (
            gui.IsWindowVisible(handle)
            and gui.GetWindowText(handle) == "Pre-print check"
            and process_id(handle) == pid
        ):
            matches.append(handle)

    gui.EnumWindows(find, None)
    return bool(matches)


def open_dialog(pid):
    tree = windows.Controls(pid)
    tree.label("GLCanvas")
    button = tree.label("Print plate")
    if gui.GetClassName(button) != "wxWindowNR" or dialogs.scan(pid):
        raise ValueError("Select Print plate and finish slicing in Preview.")
    press(tree.root, button, 14)
    wait_until(lambda: dialogs.scan(pid), "Studio did not open the print dialog.", 8)
    wait_until(
        lambda: any("Timelapse" in p.texts or p.title != TITLE for p in dialogs.scan(pid)),
        "Printer options did not load.",
        12,
    )
    wait_until(
        lambda: any(p.title != TITLE or "Send" in dict(p.buttons) for p in dialogs.scan(pid)),
        "Printer unavailable. Inspect read_print_dialog and list_dialogs.",
        12,
    )
    sleep(0.5)
    return PrintDialog(pid)


def _choices(name):
    return [True, False] if name == "timelapse" else ["auto", True, False]


def _option_value(handle, choices):
    with ImageGrab.grab(window=handle) as image:
        if image.size != (8 + 44 * len(choices), 28):
            raise ValueError("Unsupported option size. Check Studio scaling.")
        selected = []
        for index, value in enumerate(choices):
            edge = [image.getpixel((x + index * 44, 3)) for x in range(8, 44)]
            if all(green - red > 80 and green - blue > 45 for red, green, blue in edge):
                selected.append(value)
        return unique(selected, "highlighted option")


class PrintDialog:
    def __init__(self, pid):
        self.pid = pid
        self.prompt = unique(dialogs.scan(pid), "print dialog without additional prompts")
        prompt = self.prompt
        if prompt.title != TITLE or not prompt.enabled or prompt.owner != prompt.root:
            raise ValueError("Studio needs input. Check list_dialogs before continuing.")
        self.handle = prompt.handle
        self.controls = []

        def collect(h, _):
            if gui.IsWindowVisible(h) and process_id(h) == pid:
                self.controls.append(h)

        gui.EnumChildWindows(self.handle, collect, None)

    def label(self, name):
        return unique((h for h in self.controls if gui.GetWindowText(h) == name), name)

    def _printer(self):
        group = gui.GetParent(self.label("Printer"))
        return unique(
            (
                h
                for h in self.controls
                if gui.GetClassName(h) == "wxWindow"
                and gui.IsChild(group, h)
                and gui.GetWindowText(h) not in {"", "panel"}
            ),
            "selected printer",
        )

    def _option(self, name):
        parent = gui.GetParent(self.label(OPTIONS[name]))
        return unique(
            (h for h in children(parent) if gui.GetClassName(h) == "wxWindowNR"), OPTIONS[name]
        )

    def _filament(self):
        self.label("Left Nozzle")
        right = gui.GetParent(self.label("Right Nozzle"))
        tile = unique(
            (
                h
                for h in self.controls
                if size(h) == (67, 86) and gui.GetClassName(h) == "wxWindowNR"
            ),
            "filament tile",
        )
        if gui.GetParent(tile) != right:
            raise ValueError("Expected one right-nozzle filament.")
        return tile

    def _slot(self):
        with ImageGrab.grab(window=self._filament()) as image:
            return _SLOT_LABELS.get(label_mask(image, (30, 28, 48, 41)))

    def read(self):
        texts = self.prompt.texts
        if len(texts) < 5 or texts[3] != "Printer" or not re.fullmatch(r"[0-9.]+ g", texts[2]):
            raise ValueError("Unexpected job summary. Inspect the print dialog.")
        expected = {
            "Filament",
            "Left Nozzle",
            "Right Nozzle",
            "Not satisfied with the grouping of filaments? Regroup and slice ->",
            *OPTIONS.values(),
        }
        warnings = [label for label in texts[5:] if label not in expected]
        # PrinterMsgPanel creates a 16 DIP icon even for owner-drawn WikiWarningLabel.
        if any(gui.GetClassName(h) == "Button" and size(h) == (16, 16) for h in self.controls):
            warnings.append("Review the printer or filament warning in Studio.")
        if pre_print_check(self.pid):
            warnings.append("Studio requires a pre-print check.")
        if _popup(self.handle):
            warnings.append("A print picker is open.")
        printer = gui.GetWindowText(self._printer())
        if printer != PRINTER:
            warnings.append("Select Bambu H2C.")
        if "Send" not in dict(self.prompt.buttons):
            warnings.append("Studio has disabled Send.")
        options = {}
        for name in OPTIONS:
            options[name] = _option_value(self._option(name), _choices(name))
        return {
            "pid": self.pid,
            "name": texts[0],
            "duration": texts[1],
            "weight": texts[2],
            "printer": printer,
            "bed": texts[4],
            "ams_mapping": {"1": self._slot()},
            "options": options,
            "warnings": warnings,
        }

    def _pick(self, control, x, y):
        if _popup(self.handle):
            raise ValueError("Close the current picker before continuing.")
        press(self.handle, control, x, y)
        wait_until(lambda: _popup(self.handle), "Studio did not open the picker.")
        sleep(0.25)
        return _popup(self.handle)

    def select(self, printer):
        if printer != PRINTER:
            raise ValueError("Only Bambu H2C is supported.")
        # Studio's read-only wxComboBox handles arrow keys on its own HWND.
        combo = self._printer()
        stamp = win32api.GetLastInputInfo()
        for direction in (con.VK_UP, con.VK_DOWN):
            for _ in range(32):
                current = gui.GetWindowText(combo)
                if current == printer:
                    return PrintDialog(self.pid).read()
                if (
                    stamp != win32api.GetLastInputInfo()
                    or PrintDialog(self.pid)._printer() != combo
                    or not gui.IsWindowEnabled(combo)
                    or _popup(self.handle)
                ):
                    raise ValueError("The printer picker changed.")
                windows.send(combo, con.WM_KEYDOWN, direction, 1)
                windows.send(combo, con.WM_KEYUP, direction, 1)
                sleep(0.25)
                if gui.GetWindowText(combo) == current:
                    break
        result = PrintDialog(self.pid).read()
        if result["printer"] != printer:
            raise ValueError("Studio did not select the requested printer.")
        return result

    def set_mapping(self, mapping):
        if mapping != {"1": "A2"}:
            raise ValueError("This H2C layout supports filament 1 in A2.")
        if self._slot() != "A2":
            popup = self._pick(self._filament(), 45, 35)
            candidates = []

            def collect(h, _):
                if size(h) == (48, 60) and gui.IsWindowVisible(h) and gui.IsWindowEnabled(h):
                    group = sorted(children(gui.GetParent(h)), key=gui.GetWindowRect)
                    if len(group) == 4 and group[1] == h:
                        with ImageGrab.grab(window=h) as image:
                            if label_mask(image, (8, 20, 40, 37)) == _A2_PICKER:
                                candidates.append(h)

            gui.EnumChildWindows(popup, collect, None)
            slot = unique(candidates, "compatible A2 spool")
            press(popup, slot)
            wait_until(lambda: not _popup(self.handle), "Check the filament picker.")
            sleep(0.35)
        result = PrintDialog(self.pid).read()
        if result["ams_mapping"] != mapping:
            raise ValueError("Studio did not confirm A2.")
        return result

    def configure(self, options):
        for name, value in options.items():
            current = PrintDialog(self.pid)
            state = current.read()
            if state["warnings"]:
                return state
            if state["options"][name] != value:
                choices = _choices(name)
                control = current._option(name)
                center = int((choices.index(value) + 0.5) * size(control)[0] / len(choices))
                press(current.handle, control, center)
                sleep(0.2)
        result = PrintDialog(self.pid).read()
        if not options.items() <= result["options"].items():
            raise ValueError("Studio did not keep the requested options.")
        return result

    def rename(self, job_id):
        # A unique job name lets Device identify our submission even without a task ID label.
        title = self.label(self.prompt.texts[0])
        pencil = unique(
            (
                h
                for h in children(gui.GetParent(title))
                if gui.GetClassName(h) == "Static" and size(h) == (20, 20)
            ),
            "job name editor",
        )
        press(self.handle, pencil)
        sleep(0.25)
        edit = unique(
            (h for h in PrintDialog(self.pid).controls if gui.GetClassName(h) == "Edit"),
            "job name input",
        )
        buffer = ctypes.create_unicode_buffer(job_id)
        windows.send(edit, con.WM_SETTEXT, 0, ctypes.addressof(buffer))
        gui.PostMessage(edit, con.WM_KEYDOWN, con.VK_RETURN, 1)
        gui.PostMessage(edit, con.WM_KEYUP, con.VK_RETURN, 1)
        wait_until(
            lambda: PrintDialog(self.pid).prompt.texts[0] == job_id, "Job name was rejected."
        )

    def send(self):
        button = self.prompt.button("Send")
        if PrintDialog(self.pid).prompt != self.prompt or gui.GetClassName(button) != "wxWindow":
            raise ValueError("Print dialog changed before dispatch.")
        press(self.handle, button)
