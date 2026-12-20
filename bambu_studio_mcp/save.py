"""Save a Studio project through its owned Windows Save As dialog."""

import base64
import ctypes
import json
import ntpath
import re
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time

import win32api
import win32con as con
import win32crypt
import win32gui as gui
import win32process

from . import windows
from .catalog import Catalog
from .live import Session
from .project import _open_project
from .slices import _locked_directory, _process_start

_FILENAME_COMBO_ID = 0x047C
_EDIT_VALUE_LIMIT = 260
_SAVE_DIALOG = "Save file as:"
_REVISION = re.compile(r"[a-f0-9]{64}")
_HANDOFF_SECONDS = 120


@dataclass(frozen=True)
class _SaveHandoff:
    hwnd: int
    title: str
    destination: str
    pid: int
    process_started_at: float
    expires_at: float


_TOKEN_CONTEXT = b"Bambu Studio MCP Save As handoff v1"


def _protect(handoff: _SaveHandoff) -> str:
    payload = json.dumps(asdict(handoff)).encode()
    encrypted = win32crypt.CryptProtectData(payload, None, _TOKEN_CONTEXT, None, None, 1)
    return base64.urlsafe_b64encode(encrypted).decode("ascii")


def _unprotect(token: str) -> _SaveHandoff:
    if not isinstance(token, str) or not 1 <= len(token) <= 8192:
        raise ValueError("Prepare this Save As destination again.")
    try:
        encrypted = base64.b64decode(token, altchars=b"-_", validate=True)
        _, payload = win32crypt.CryptUnprotectData(encrypted, _TOKEN_CONTEXT, None, None, 1)
        return _SaveHandoff(**json.loads(payload))
    except (ValueError, TypeError, win32api.error):
        raise ValueError("Prepare this Save As destination again.") from None


def _owned_dialogs(hwnd: int) -> list[int]:
    thread, pid = win32process.GetWindowThreadProcessId(hwnd)
    matches = []

    def collect(handle, _):
        if (
            handle != hwnd
            and gui.IsWindowVisible(handle)
            and gui.GetClassName(handle) == "#32770"
            and windows.process_id(handle) == pid
            and gui.GetWindow(handle, con.GW_OWNER) == hwnd
        ):
            matches.append(handle)
        return True

    gui.EnumThreadWindows(thread, collect, None)
    return matches


def _save_dialog(hwnd: int) -> int:
    dialogs = _owned_dialogs(hwnd)
    if len(dialogs) != 1 or gui.GetWindowText(dialogs[0]) != _SAVE_DIALOG:
        raise ValueError("Open File → Save Project as in the prepared Studio window.")
    return dialogs[0]


def _put_destination(dialog: int, destination: Path) -> None:
    editors = []

    def collect(handle, _):
        if gui.GetClassName(handle) != "Edit" or not gui.IsWindowVisible(handle):
            return True
        parent = gui.GetParent(handle)
        if (
            gui.GetDlgCtrlID(handle) == 1001
            and gui.GetClassName(parent) == "ComboBox"
            and gui.GetClassName(gui.GetParent(parent)) == "FloatNotifySink"
        ):
            editors.append(handle)
            return True
        ancestor = handle
        while ancestor and ancestor != dialog:
            if gui.GetDlgCtrlID(ancestor) == _FILENAME_COMBO_ID:
                editors.append(handle)
                break
            ancestor = gui.GetParent(ancestor)
        return True

    gui.EnumChildWindows(dialog, collect, None)
    editor = windows.unique(editors, "Save As filename editor")
    save_button = gui.GetDlgItem(dialog, con.IDOK)
    if (
        not save_button
        or not gui.IsWindowEnabled(save_button)
        or gui.GetClassName(save_button) != "Button"
    ):
        raise ValueError("Studio's Save As button is unavailable.")
    input_stamp = win32api.GetLastInputInfo()
    filename = str(destination)
    desired = ctypes.create_unicode_buffer(filename)
    actual = ctypes.create_unicode_buffer(_EDIT_VALUE_LIMIT)
    windows.send(editor, con.WM_SETTEXT, 0, ctypes.addressof(desired))
    windows.send(editor, con.WM_GETTEXT, len(actual), ctypes.addressof(actual))
    if actual.value != filename:
        raise ValueError("Studio did not accept the requested save path.")
    _require_absent(destination)
    if win32api.GetLastInputInfo() != input_stamp:
        raise ValueError("User input detected. Check the Save As dialog and retry.")
    gui.PostMessage(save_button, con.BM_CLICK, 0, 0)


def _require_absent(destination: Path) -> None:
    if destination.exists(follow_symlinks=False):
        raise ValueError("The Save As destination already exists.")


def _check_destination(root: Path, pid: int, filename: str) -> None:
    if type(pid) is not int or pid <= 0:
        raise ValueError("Provide an explicit Studio PID.")
    if (
        not isinstance(filename, str)
        or not 4 < len(filename) <= 255
        or not filename.casefold().endswith(".3mf")
        or ntpath.isreserved(filename)
        or "/" in filename
        or "\\" in filename
        or len(str(Path(root).absolute() / filename)) >= _EDIT_VALUE_LIMIT
    ):
        raise ValueError("Provide a single .3mf filename for the projects directory.")


def prepare_save_as(root: Path, pid: int, filename: str, revision: str) -> dict:
    """Verify the project and prepare a short-lived dialog handoff."""
    _check_destination(root, pid, filename)
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        raise ValueError("Read Studio's Global process settings and provide its revision.")
    with _locked_directory(root) as directory:
        destination = directory / filename
        _require_absent(destination)
        session = Session(Catalog(), pid)
        session.check(revision)
        session.ensure_idle()
        handoff = _SaveHandoff(
            session.window,
            gui.GetWindowText(session.window),
            str(destination),
            pid,
            _process_start(pid),
            time() + _HANDOFF_SECONDS,
        )
    return {
        "pid": pid,
        "filename": filename,
        "status": "open_save_as_dialog",
        "token": _protect(handoff),
        "expires_in_seconds": _HANDOFF_SECONDS,
    }


def complete_save_as(root: Path, pid: int, filename: str, token: str) -> dict:
    """Use the verified window's already open Save As dialog."""
    _check_destination(root, pid, filename)
    with _locked_directory(root) as directory:
        destination = directory / filename
        _require_absent(destination)
        handoff = _unprotect(token)
        if (
            handoff.pid != pid
            or handoff.expires_at < time()
            or handoff.destination != str(destination)
        ):
            raise ValueError("Prepare this Save As destination again.")
        hwnd = handoff.hwnd
        if (
            hwnd not in windows.studio_windows()
            or windows.process_id(hwnd) != pid
            or _process_start(pid) != handoff.process_started_at
            or gui.GetWindowText(hwnd) != handoff.title
            or gui.IsWindowEnabled(hwnd)
        ):
            raise ValueError("Open the Save As dialog in the prepared Studio project.")
        dialog = _save_dialog(hwnd)
        try:
            _put_destination(dialog, destination)
        except win32api.error:
            raise ValueError("Studio's Save As controls became unavailable.") from None

        def saved():
            if gui.IsWindow(dialog) and not gui.IsWindowEnabled(dialog):
                raise ValueError("Studio is asking for confirmation. No overwrite was confirmed.")
            return not gui.IsWindow(dialog) and destination.is_file() and gui.IsWindowEnabled(hwnd)

        windows.wait_until(saved, "Studio did not finish saving the project.", timeout=20)
        with _open_project(directory, filename) as project:
            if not zipfile.is_zipfile(project):
                raise ValueError("Studio did not produce a readable 3MF archive.")
        return {"pid": pid, "filename": filename, "status": "saved"}


def save_as(root: Path, pid: int, filename: str, revision: str) -> dict:
    """Use Studio's fixed shortcut only in the active, verified project."""
    handoff = prepare_save_as(root, pid, filename, revision)
    hwnd = windows.find_studio(pid)
    if gui.GetForegroundWindow() != hwnd:
        try:
            gui.SetForegroundWindow(hwnd)
        except win32api.error:
            return handoff
        if gui.GetForegroundWindow() != hwnd:
            return handoff
    modifiers = (con.VK_SHIFT, con.VK_CONTROL, con.VK_MENU, con.VK_LWIN, con.VK_RWIN)
    if any(win32api.GetAsyncKeyState(key) & 0x8000 for key in modifiers):
        raise ValueError("Release modifier keys before saving.")

    # Send the complete chord as a single input batch. Never supply arbitrary keys.
    import ctypes.wintypes as wt

    class KeyboardInput(ctypes.Structure):
        _fields_ = [
            ("key", wt.WORD),
            ("scan", wt.WORD),
            ("flags", wt.DWORD),
            ("timestamp", wt.DWORD),
            ("extra", ctypes.c_size_t),
        ]

    class InputBody(ctypes.Union):
        _fields_ = [
            ("keyboard", KeyboardInput),
            ("padding", ctypes.c_byte * (32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 24)),
        ]

    class Input(ctypes.Structure):
        _fields_ = [("kind", wt.DWORD), ("body", InputBody)]

    keys = [con.VK_CONTROL, con.VK_SHIFT, ord("S")]
    chord = (Input * 6)()
    for event, key in zip(chord, keys + keys[::-1]):
        event.kind = 1
        event.body.keyboard.key = key
    for event in chord[3:]:
        event.body.keyboard.flags = con.KEYEVENTF_KEYUP
    if gui.GetForegroundWindow() != hwnd or not gui.IsWindowEnabled(hwnd):
        raise ValueError("The Studio window lost focus.")
    if ctypes.windll.user32.SendInput(len(chord), chord, ctypes.sizeof(Input)) != len(chord):
        raise ValueError("Windows did not accept the Save As shortcut.")
    windows.wait_until(lambda: _owned_dialogs(hwnd), "Studio did not open Save As.", 4)
    return complete_save_as(root, pid, filename, handoff["token"])
