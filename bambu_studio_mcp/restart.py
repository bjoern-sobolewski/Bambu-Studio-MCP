"""Gracefully restart explicitly mapped saved Studio projects for an offline preset edit."""

import hashlib
import os
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import pythoncom
import win32api
import win32gui
from win32com.client import GetObject

from .application import close_saved_window, open_window
from .filaments import UserFilaments
from .layout import context, slice_status
from .live import exclusive_session
from .project import _archive_members, _check_archive_directory, _open_project
from .windows import Controls, process_id, studio_windows, wait_until

TITLE_SUFFIX = " - BambuStudio"
ACTIONS = {
    "create": frozenset({"printer", "nozzle", "name", "base", "settings"}),
    "update": frozenset({"printer", "nozzle", "name", "revision", "settings"}),
    "delete": frozenset({"printer", "nozzle", "name", "revision"}),
}


@dataclass(frozen=True)
class SavedWindow:
    pid: int
    handle: int
    title: str
    filename: str
    revision: str


def _running_processes() -> set[int]:
    pythoncom.CoInitialize()
    try:
        connection = GetObject(r"winmgmts:\\.\root\cimv2")
        rows = connection.ExecQuery(
            "SELECT ProcessId FROM Win32_Process WHERE Name = 'bambu-studio.exe'"
        )
        return {int(row.ProcessId) for row in rows}
    except pythoncom.com_error:
        raise ValueError("Could not verify every running Bambu Studio process.") from None
    finally:
        pythoncom.CoUninitialize()


def _project_mapping(projects: dict[str, str]) -> dict[int, str]:
    if not isinstance(projects, dict) or len(projects) > 8:
        raise ValueError("Supply an explicit mapping for at most eight Studio projects.")
    mapping = {}
    expected_titles = set()
    for key, filename in projects.items():
        if not isinstance(key, str) or not key.isascii() or not key.isdecimal() or len(key) > 10:
            raise ValueError("Map canonical Studio process IDs to project filenames.")
        pid = int(key)
        if not 0 < pid < 2**32 or str(pid) != key:
            raise ValueError("Map canonical Studio process IDs to project filenames.")
        if (
            not isinstance(filename, str)
            or not filename.casefold().endswith(".3mf")
            or not 4 < len(filename) <= 255
            or filename.startswith(("-", "*"))
            or filename != filename.strip()
            or os.path.isreserved(filename)
            or "/" in filename
            or "\\" in filename
        ):
            raise ValueError(
                "Map each process ID to an existing .3mf filename in the approved folder."
            )
        titles = {Path(filename).stem.casefold(), filename.casefold()}
        if titles & expected_titles:
            raise ValueError(
                "Each Studio process must map to a distinct, unambiguous project filename."
            )
        if "untitled" in filename.casefold() or Path(filename).stem.casefold() == "unsaved":
            raise ValueError("Save every Studio project under an identifiable name first.")
        mapping[pid] = filename
        expected_titles.update(titles)
    return mapping


def _digest(stream) -> str:
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _saved_revision(stream) -> str:
    try:
        _check_archive_directory(stream)
        with zipfile.ZipFile(stream) as archive:
            entries = _archive_members(archive)
            if "3d/3dmodel.model" not in entries:
                raise ValueError("The confirmed project is missing its 3MF model.")
        return _digest(stream)
    except (OSError, zipfile.BadZipFile):
        raise ValueError("The confirmed project is not a readable 3MF file.") from None


def _visible_windows() -> dict[int, int]:
    handles = {}
    for handle in studio_windows():
        pid = process_id(handle)
        if pid in handles:
            raise ValueError("A Studio process has several windows. Project identity is ambiguous.")
        handles[pid] = handle
    return handles


def _titles_match(title: str, filename: str) -> bool:
    return title in (Path(filename).stem + TITLE_SUFFIX, filename + TITLE_SUFFIX)


def _ready_window(pid: int, handle: int, filename: str) -> str:
    title = win32gui.GetWindowText(handle)
    if (
        not _titles_match(title, filename)
        or win32gui.IsIconic(handle)
        or not win32gui.IsWindowEnabled(handle)
    ):
        raise ValueError(
            "A Studio project has changed, is unsaved, or cannot be matched to the confirmed file."
        )
    other_windows = []

    def collect(candidate, _):
        if (
            candidate != handle
            and win32gui.IsWindowVisible(candidate)
            and process_id(candidate) == pid
        ):
            other_windows.append(candidate)

    win32gui.EnumWindows(collect, None)
    if other_windows:
        raise ValueError("Close any Studio dialogs before restarting.")
    tree = Controls(pid)
    state = context(tree)
    if (
        tree.root != handle
        or state["modified"]
        or any(name.startswith("*") for name in state["filaments"].values())
        or slice_status(tree) not in {"can_slice", "output_ready"}
    ):
        raise ValueError("Select Prepare and finish pending work before restarting Studio.")
    if win32gui.GetWindowText(handle) != title or not win32gui.IsWindowEnabled(handle):
        raise ValueError("A Studio project changed during preflight.")
    return title


def _check_windows(mapping: dict[int, str]) -> dict[int, int]:
    if _running_processes() != mapping.keys():
        raise ValueError("The project mapping must cover every running Bambu Studio process.")
    handles = _visible_windows()
    if handles.keys() != mapping.keys():
        raise ValueError("Some Studio processes lack one identifiable open project window.")
    return handles


def _check_unchanged(windows: list[SavedWindow], input_stamp: int):
    if win32api.GetLastInputInfo() != input_stamp:
        raise ValueError("Desktop input was detected during the restart.")
    handles = _check_windows({window.pid: window.filename for window in windows})
    if any(
        handles[window.pid] != window.handle
        or _ready_window(window.pid, window.handle, window.filename) != window.title
        for window in windows
    ):
        raise ValueError("A Studio project changed during the restart.")
    if win32api.GetLastInputInfo() != input_stamp:
        raise ValueError("Desktop input was detected during the restart.")


def _verify_edit(
    filaments: UserFilaments, action: str, arguments: dict, result: dict, expected_revision: str
):
    if result.get("preview") is not False or result.get("revision") != expected_revision:
        raise ValueError("The offline filament edit returned an unexpected revision.")
    if action == "delete":
        source = filaments._local_root / f"{result['name']}.json"
        backup = filaments._backup_root / result["backup"]
        if (
            os.path.lexists(source)
            or hashlib.sha256(backup.read_bytes()).hexdigest() != expected_revision
        ):
            raise ValueError("The offline deletion or its backup could not be verified.")
    elif (
        filaments.describe(arguments["printer"], arguments["nozzle"], arguments["name"])["revision"]
        != expected_revision
    ):
        raise ValueError("The offline filament edit could not be verified.")


def _reopen(root: Path, window: SavedWindow) -> int:
    if win32gui.IsWindow(window.handle):
        # A blocked close still belongs to the user. Never answer or dismiss it.
        raise ValueError("The original Studio window is still present.")
    if any(
        _titles_match(win32gui.GetWindowText(handle), window.filename)
        for handle in _visible_windows().values()
    ):
        raise ValueError("A window with this project title already exists.")
    with _open_project(root, window.filename) as stream:
        if _digest(stream) != window.revision:
            raise ValueError("A confirmed project file changed.")
        launched_pid = open_window(root, window.filename)["pid"]

        def opened():
            handles = _visible_windows()
            return (
                launched_pid in handles
                and launched_pid in _running_processes()
                and _titles_match(win32gui.GetWindowText(handles[launched_pid]), window.filename)
                and win32gui.IsWindowEnabled(handles[launched_pid])
            )

        wait_until(opened, "Studio did not reopen the confirmed project.", 12)
    return launched_pid


def _recover(root: Path, requested: list[SavedWindow]) -> tuple[list[dict], list[str]]:
    restored = []
    pending = []
    for window in requested:
        try:
            launched_pid = _reopen(root, window)
            restored.append({"filename": window.filename, "pid": launched_pid})
        except Exception:  # noqa: BLE001 - Continue restoring the remaining windows.
            # Keep recovering other windows if one launch fails or shows a dialog.
            pending.append(window.filename)
    return restored, pending


def managed_edit(
    root: Path,
    filaments: UserFilaments,
    projects: dict[str, str],
    action: str,
    arguments: dict,
    preview: bool = True,
) -> dict:
    """Use a caller-confirmed PID/file mapping and keep UI actions off by default."""
    if type(preview) is not bool or not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("Choose a filament create, update or delete action and a boolean preview.")
    if not isinstance(arguments, dict) or arguments.keys() != ACTIONS[action]:
        raise ValueError("Supply exactly the arguments required by the selected filament action.")
    mapping = _project_mapping(projects)
    arguments = dict(arguments)
    edit = getattr(filaments, action)
    root = Path(os.path.abspath(root))
    with exclusive_session():
        requested = []
        applied = None
        error = None
        with ExitStack() as locks:
            expected = edit(**arguments, preview=True)
            input_stamp = win32api.GetLastInputInfo()
            handles = _check_windows(mapping)
            windows = []
            for pid, filename in mapping.items():
                handle = handles[pid]
                title = _ready_window(pid, handle, filename)
                stream = locks.enter_context(_open_project(root, filename))
                windows.append(SavedWindow(pid, handle, title, filename, _saved_revision(stream)))
            _check_unchanged(windows, input_stamp)
            if preview:
                return {"status": "preview", "edit": expected, "projects": dict(projects)}
            try:
                remaining = windows.copy()
                for window in windows:
                    _check_unchanged(remaining, input_stamp)
                    requested.append(window)
                    close_saved_window(window.pid, window.title)
                    wait_until(
                        lambda pid=window.pid: pid not in _running_processes(),
                        "A Studio process did not exit.",
                        5,
                    )
                    remaining.remove(window)
                _check_unchanged([], input_stamp)
                applied = edit(**arguments, preview=False)
                _verify_edit(filaments, action, arguments, applied, expected["revision"])
            except Exception as exc:  # noqa: BLE001 - Recover closed projects on any edit failure.
                error = (
                    str(exc)
                    if isinstance(exc, (ValueError, TimeoutError))
                    else "The restart operation failed."
                )
        reopened, pending = _recover(root, requested)
        return {
            "status": "failed" if error or pending else "applied",
            "edit": applied,
            "error": error,
            "reopened": reopened,
            "pending": pending,
        }
