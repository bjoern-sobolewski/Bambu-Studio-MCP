"""Small, bounded Win32 operations for the Studio desktop adapter."""

import ctypes
import os
from collections import defaultdict
from pathlib import Path
from time import monotonic, sleep

import win32api
import win32con
import win32gui
import win32process

STUDIO = Path(os.environ["ProgramFiles"]) / "Bambu Studio" / "bambu-studio.exe"
SUPPORTED = (2, 9, 2, 65)


def version() -> tuple[int, ...]:
    info = win32api.GetFileVersionInfo(str(STUDIO), "\\")
    return tuple(
        part for tag in ("FileVersionMS", "FileVersionLS") for part in divmod(info[tag], 65536)
    )


def unique(items, description):
    matches = list(items)
    if len(matches) != 1:
        raise ValueError(f"Expected one {description}, found {len(matches)}.")
    return matches[0]


def wait_until(predicate, message, timeout=2.0):
    deadline = monotonic() + timeout
    while not predicate():
        if monotonic() >= deadline:
            raise TimeoutError(message)
        sleep(0.06)


def process_id(handle):
    return win32process.GetWindowThreadProcessId(handle)[1]


def studio_windows():
    def collect(handle, matches):
        if not win32gui.IsWindowVisible(handle):
            return
        if not win32gui.GetWindowText(handle).endswith(" - BambuStudio"):
            return
        access = win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ
        process = win32api.OpenProcess(access, False, process_id(handle))
        try:
            if Path(win32process.GetModuleFileNameEx(process, 0)) == STUDIO:
                matches.append(handle)
        finally:
            process.Close()

    if version() != SUPPORTED:
        raise ValueError("Unsupported Studio version. Check the Windows control layout first.")
    matches = []
    win32gui.EnumWindows(collect, matches)
    return matches


def find_studio(requested_pid=None):
    matches = studio_windows()
    if requested_pid is not None:
        matches = [handle for handle in matches if process_id(handle) == requested_pid]
    root = unique(matches, "open Studio project")
    if win32gui.IsIconic(root) or not win32gui.IsWindowEnabled(root):
        raise ValueError("Restore the Studio window and close its dialogs.")
    return root


class Controls:
    """One snapshot. Rebuild when Studio changes the page or recreates controls."""

    def __init__(self, requested_pid=None):
        self.root = find_studio(requested_pid)
        self.process = process_id(self.root)
        self.children = defaultdict(list)
        self.labels = defaultdict(list)
        win32gui.EnumChildWindows(self.root, self._record, None)

    def _record(self, handle, _):
        if win32gui.IsWindowVisible(handle):
            self.children[win32gui.GetParent(handle)].append(handle)
            label = win32gui.GetWindowText(handle)
            if label:
                self.labels[label].append(handle)

    def label(self, name):
        return unique(self.labels[name], name)

    def siblings(self, handle):
        return self.children[win32gui.GetParent(handle)]

    def _check(self, handle):
        if not (
            win32gui.IsChild(self.root, handle)
            and process_id(handle) == self.process
            and win32gui.IsWindowEnabled(self.root)
            and win32gui.IsWindowVisible(handle)
            and win32gui.IsWindowEnabled(handle)
        ):
            raise ValueError("The Studio control is unavailable.")

    def click(self, label):
        handle = self.label(label)
        if label not in {
            "Quality",
            "Strength",
            "Speed",
            "Slice plate",
            " Device",
            " Prepare",
            " Preview",
            "Support",
            "Others",
        }:
            raise ValueError("Unsupported control.")
        if win32gui.GetWindowText(handle) != label:
            raise ValueError("Studio changed before the click.")
        self._press(handle)

    def _press(self, handle, horizontal_fraction=0.5):
        self._check(handle)
        if find_studio(self.process) != self.root:
            raise ValueError("Studio changed before the click.")
        _, _, width, height = win32gui.GetClientRect(handle)
        if min(width, height) < 8:
            raise ValueError("Collapsed control.")
        point = win32api.MAKELONG(int(width * horizontal_fraction), height // 2)
        send(handle, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, point)
        # Rebuilding the sidebar on a large project can take several seconds.
        send(handle, win32con.WM_LBUTTONUP, 0, point, timeout_ms=6000)

    def number(self, handle):
        self._check(handle)
        if win32gui.GetClassName(handle) != "Edit":
            raise ValueError("Expected a numeric editor.")
        buffer = ctypes.create_unicode_buffer(48)
        send(handle, win32con.WM_GETTEXT, len(buffer), ctypes.addressof(buffer))
        return float(buffer.value.strip().removesuffix("%"))

    def replace_number(self, handle, previous, desired):
        if self.number(handle) != previous:
            raise ValueError("Setting changed while editing.")
        buffer = ctypes.create_unicode_buffer(format(desired, "g"))
        send(handle, win32con.WM_SETTEXT, 0, ctypes.addressof(buffer))
        # wxWidgets validates numeric editors when they lose focus.
        send(handle, win32con.WM_KILLFOCUS, 0, 0)
        if self.number(handle) != desired:
            raise ValueError("Studio rejected the new value.")


def send(handle, message, first, second, *, timeout_ms=1200):
    return win32gui.SendMessageTimeout(
        handle, message, first, second, win32con.SMTO_ABORTIFHUNG, timeout_ms
    )


DEVICE_ROUTES = {"Filament": "ams_control_web", "Hotends": "hotend_rack"}


def device_view(tree):
    tree.label("Printing Progress")
    tree.label("Control")
    matches = [
        (route, host)
        for route in DEVICE_ROUTES.values()
        for label, handles in tree.labels.items()
        if label.endswith("#/device_page/" + route)
        for handle in handles
        for host in tree.labels["wxWebView"]
        if win32gui.IsChild(host, handle)
    ]
    if not matches:
        return None
    route, view = unique(matches, "Device status panel")
    tree._check(view)
    return route, view
