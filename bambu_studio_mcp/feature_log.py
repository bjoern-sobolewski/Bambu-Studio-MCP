"""Append a dated entry to the feature log in the configured projects folder."""

from datetime import date
from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT

import ntsecuritycon
import win32api
import win32con
import win32file

from .slices import _locked_directory

FILENAME = "Bambu-Studio-MCP-Feature-Log.md"
HEADER = "# Bambu Studio MCP missing features\n"


def append_feature(projects: Path, feature: str) -> dict[str, str]:
    summary = " ".join(feature.split())
    if not 1 <= len(summary) <= 300 or not summary.isprintable():
        raise ValueError("Describe one missing feature in 1 to 300 printable characters.")
    entry = f"- {date.today().isoformat()} | {summary}"
    try:
        with _locked_directory(projects) as root:
            handle = win32file.CreateFile(
                str(root / FILENAME),
                ntsecuritycon.FILE_APPEND_DATA | ntsecuritycon.FILE_READ_ATTRIBUTES,
                win32con.FILE_SHARE_READ,
                None,
                win32con.OPEN_ALWAYS,
                win32file.FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            try:
                attributes, _, _, _, _, high, low, links, _, _ = (
                    win32file.GetFileInformationByHandle(handle)
                )
                if attributes & FILE_ATTRIBUTE_REPARSE_POINT or links != 1:
                    raise ValueError("The feature log must be a regular, unlinked file.")
                header = HEADER if not (high or low) else ""
                win32file.WriteFile(handle, f"{header}\n{entry}\n".encode())
            finally:
                handle.Close()
    except (OSError, win32api.error):
        raise ValueError("Could not append to the feature log in the projects folder.") from None
    return {"file": FILENAME, "entry": entry}
