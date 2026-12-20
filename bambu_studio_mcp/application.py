"""Launch Studio and select a workspace without controlling the printer."""

import os
import subprocess
from pathlib import Path

import win32con
import win32gui as gui

from .windows import (
    STUDIO,
    Controls,
    find_studio,
    process_id,
    studio_windows,
    unique,
    wait_until,
)


def workspace(pid: int, page: str):
    if page not in ("Prepare", "Preview", "Device"):
        raise ValueError("Choose Prepare, Preview or Device.")
    tree = Controls(pid)
    tree.click(" " + page)
    expected = {"Prepare": "Process", "Preview": "GLCanvas", "Device": "Printing Progress"}
    wait_until(lambda: Controls(pid).labels[expected[page]], "Workspace did not open.", 6)
    return {"pid": pid, "page": page}


def open_window(root: Path, filename: str | None):
    command = [str(STUDIO)]
    if filename is not None:
        file = root / filename
        if (
            Path(filename).name != filename
            or os.path.isreserved(filename)
            or filename.startswith("-")
            or file.suffix.lower() not in {".stl", ".3mf"}
            or file.resolve().parent != root.resolve()
            or file.is_symlink()
            or not file.is_file()
        ):
            raise ValueError("Expected an existing STL or 3MF filename in the projects folder.")
        command.append(str(file.resolve()))
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=STUDIO.parent,
    )
    return {"pid": process.pid, "status": "launch_requested"}


def close_saved_window(pid: int, expected_title: str):
    root = find_studio(pid)
    title = gui.GetWindowText(root)
    if (
        not expected_title
        or expected_title != title
        or title.startswith("*")
        or "Untitled" in title
    ):
        raise ValueError("Project changed or unsaved. Save it before closing.")
    gui.PostMessage(root, win32con.WM_CLOSE, 0, 0)

    def closed():
        if not gui.IsWindow(root):
            return True
        if not gui.IsWindowEnabled(root) and dialogs(pid)["dialogs"]:
            raise ValueError("Studio needs input before closing.")
        return False

    wait_until(closed, "Studio is waiting for input. Resolve any dialog.", 8)
    return {"pid": pid, "status": "closed"}


def dialogs(pid: int):
    from .dialogs import scan

    root = unique(
        (handle for handle in studio_windows() if process_id(handle) == pid), "Studio window"
    )
    results = [{"title": item.title, "text": list(item.texts)} for item in scan(pid)]
    return {"pid": process_id(root), "dialogs": results}
