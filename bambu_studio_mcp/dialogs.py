"""Inspect Studio modals and perform only narrowly scoped, verified actions."""

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep

import win32api
import win32con as con
import win32gui as gui

from . import windows
from .layout import slice_status
from .live import exclusive_session
from .preset_review import compare_project

_CUSTOM = re.compile(
    r"The 3mf has following customized filament or printer presets:\s*"
    r"-([^\r\n]{1,256})\s+Please confirm that the G-codes within these presets "
    r"are safe to prevent any damage to the machine!"
)
_SYNC = "The nozzle type and AMS quantity information has not been synced"
_INFO = {"Export succeeded.", "Export completed successfully."}
_PROGRESS = {"Loading...", "Loading…", "Slicing...", "Slicing…"}
_POLL_SECONDS = 0.2


def classify(title, message):
    normalized = (title + " " + message).casefold()
    if title == "Customized Preset":
        return "customized_preset", "Review profile settings and G-code before continuing."
    if title == "Warning" and message.startswith(_SYNC):
        return "sync", "Check the nozzle and AMS configuration before choosing whether to sync."
    if any(
        term in normalized for term in ("hardware", "overheat", "collision", "damage", "safety")
    ):
        return "hardware_safety", "Pause for human review in Studio."
    if any(term in normalized for term in ("unsaved", "save changes", "save the changes")):
        return "unsaved_changes", "Preserve the edits before continuing."
    if "overwrite" in normalized or "replace it" in normalized:
        return "overwrite", "Get explicit permission before replacing the file."
    if "incompatible" in normalized or "not compatible" in normalized:
        return "compatibility", "Check the printer, nozzle and material compatibility."
    if title == "Information" and message in _INFO:
        return "information", "The operation completed."
    if "error" in normalized or "failed" in normalized:
        return "error", "Inspect the error before retrying."
    if title in _PROGRESS:
        return "progress", "Wait for Studio to finish."
    return "unknown", "Pause and inspect this dialog in Studio."


@dataclass(frozen=True)
class Prompt:
    pid: int
    root: int
    handle: int
    owner: int
    title: str
    texts: tuple[str, ...]
    buttons: tuple[tuple[str, int], ...]
    enabled: bool
    has_checkbox: bool
    suppression_blocked: bool = False

    @property
    def message(self):
        return "\n".join(line for line in self.texts if line != "Don't show again")

    @property
    def kind(self):
        return classify(self.title, self.message)[0]

    @property
    def identifier(self):
        return hashlib.sha256(repr(self).encode()).hexdigest()

    @property
    def preset(self):
        match = _CUSTOM.fullmatch(self.message) if self.kind == "customized_preset" else None
        return match.group(1).strip() if match else None

    def button(self, label):
        return windows.unique((handle for text, handle in self.buttons if text == label), label)

    def describe(self):
        kind, recommendation = classify(self.title, self.message)
        result = {
            "pid": self.pid,
            "dialog_id": self.identifier,
            "dialog": kind,
            "title": self.title,
            "text": list(self.texts),
            "enabled": self.enabled,
            "severity": {"information": "info", "progress": "info", "error": "error"}.get(
                kind, "warning"
            ),
            "recommendation": recommendation,
            "actions": [],
        }
        if self.preset:
            result["preset"] = self.preset
        if not self.enabled or self.owner != self.root:
            return result
        labels = [text for text, _ in self.buttons]
        if self.preset:
            result["actions"].append("review_preset")
        if kind == "sync":
            result["actions"].append("resolve_sync_prompt")
        if labels.count("Cancel") == 1 and kind in {
            "customized_preset",
            "unsaved_changes",
            "overwrite",
            "compatibility",
            "progress",
        }:
            result["actions"].append("cancel_dialog")
        return result


def _suppression_blocked(button):
    # Owner-drawn buttons can report zero regardless of their visual state.
    # Reject positive or unreadable states and request visual confirmation for the rest.
    try:
        sent, state = windows.send(button, con.BM_GETCHECK, 0, 0)
    except win32api.error:
        return True
    return not sent or state != 0


def _snapshot(pid, root, handle):
    title = gui.GetWindowText(handle)
    texts, buttons = [], []
    has_checkbox = False
    suppression_blocked = False

    def observe(child, _):
        nonlocal has_checkbox, suppression_blocked
        if not gui.IsWindowVisible(child) or windows.process_id(child) != pid:
            return
        kind = gui.GetClassName(child)
        text = gui.GetWindowText(child).strip()
        if kind == "Static" and text and len(texts) < 24:
            texts.append(text[:1024])
        elif kind in {"Button", "wxWindow"} and gui.IsWindowEnabled(child):
            if text:
                buttons.append((text, child))
            elif kind == "Button":
                has_checkbox = True
                if title == "Customized Preset":
                    suppression_blocked = suppression_blocked or _suppression_blocked(child)

    gui.EnumChildWindows(handle, observe, None)
    return Prompt(
        pid,
        root,
        handle,
        gui.GetWindow(handle, con.GW_OWNER),
        title,
        tuple(texts),
        tuple(buttons),
        bool(gui.IsWindowEnabled(handle)),
        has_checkbox,
        suppression_blocked,
    )


def scan(pid):
    roots = [root for root in windows.studio_windows() if windows.process_id(root) == pid]
    if not roots:
        return []
    root = windows.unique(roots, "Studio project")
    prompts = []

    def observe(handle, _):
        if (
            gui.IsWindowVisible(handle)
            and gui.GetClassName(handle) == "#32770"
            and windows.process_id(handle) == pid
        ):
            prompts.append(_snapshot(pid, root, handle))

    gui.EnumWindows(observe, None)
    return prompts


def list_active(pid):
    prompts = scan(pid)
    if not prompts and not any(windows.process_id(h) == pid for h in windows.studio_windows()):
        return {"pid": pid, "status": "window_unavailable", "dialogs": []}
    return {"pid": pid, "dialogs": [item.describe() for item in prompts]}


def _current(pid, dialog_id):
    prompts = scan(pid)
    prompt = windows.unique((item for item in prompts if item.enabled), "active dialog")
    if prompt.identifier != dialog_id or prompt.owner != prompt.root:
        raise ValueError("The dialog changed. List dialogs again.")
    return prompt, prompts


def _press(prompt, label):
    button = prompt.button(label)
    fresh, _ = _current(prompt.pid, prompt.identifier)
    if (
        fresh != prompt
        or not gui.IsChild(prompt.handle, button)
        or not gui.IsWindowEnabled(button)
        or windows.process_id(button) != prompt.pid
        or gui.GetWindowText(button) != label
    ):
        raise ValueError("Dialog changed before confirmation.")
    kind = gui.GetClassName(button)
    if kind == "Button":
        gui.PostMessage(button, con.BM_CLICK, 0, 0)
    elif kind == "wxWindow":
        point = win32api.MAKELONG(6, 6)
        gui.PostMessage(button, con.WM_LBUTTONDOWN, con.MK_LBUTTON, point)
        gui.PostMessage(button, con.WM_LBUTTONUP, 0, point)
    else:
        raise ValueError("Unsupported dialog button.")
    windows.wait_until(
        lambda: not gui.IsWindowVisible(prompt.handle),
        "The dialog is still open. Inspect Studio before retrying.",
        3,
    )


def cancel(pid, dialog_id):
    with exclusive_session():
        prompt, _ = _current(pid, dialog_id)
        if "cancel_dialog" not in prompt.describe()["actions"]:
            raise ValueError("No verified Cancel button on this dialog.")
        _press(prompt, "Cancel")
        return {"pid": pid, "status": "cancel_requested", "dialogs": list_active(pid)["dialogs"]}


def _matches_command(pid, path):
    # Release the WMI objects before uninitializing COM on this worker.
    from win32com.client.dynamic import Dispatch

    service = Dispatch("WbemScripting.SWbemLocator").ConnectServer(".", r"root\cimv2")
    query = (
        f"SELECT CommandLine FROM Win32_Process WHERE Name='bambu-studio.exe' AND ProcessId={pid}"
    )
    expected = subprocess.list2cmdline([str(windows.STUDIO), str(path)])
    return any(process.CommandLine == expected for process in service.ExecQuery(query))


def _launched_with(pid, path):
    # A loading dialog gives only a basename. Do not authorize a same-named file elsewhere.
    import pythoncom

    if type(pid) is not int or pid <= 0:
        return False
    initialized = False
    try:
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
            initialized = True
        except pythoncom.com_error as error:
            if error.hresult != -2147417850:  # RPC_E_CHANGED_MODE, already initialized as STA.
                raise
        return _matches_command(pid, path)
    except pythoncom.com_error:
        return False
    finally:
        if initialized:
            pythoncom.CoUninitialize()


def _loading_file(prompt, prompts):
    names = [
        text.removeprefix("Loading file: ")
        for item in prompts
        if item.owner == prompt.root and item.kind == "progress"
        for text in item.texts
        if text.startswith("Loading file: ")
    ]
    return windows.unique(names, "loading project")


def _review(prompt, report, root):
    eligible = (
        report["matching_templates"]
        and not prompt.suppression_blocked
        and [label for label, _ in prompt.buttons] == ["OK"]
        and _launched_with(prompt.pid, (root / report["filename"]).resolve())
    )
    result = {**prompt.describe(), "review": report, "status": "review_required"}
    if eligible:
        result["actions"].append("acknowledge_warning")
        result["review_id"] = hashlib.sha256(
            json.dumps(result, sort_keys=True).encode()
        ).hexdigest()
        result["recommendation"] = "Installed G-code templates match. Review numeric differences."
        if prompt.has_checkbox or "Don't show again" in prompt.texts:
            result["recommendation"] += " Verify 'Don't show again' is unchecked before approving."
    elif prompt.suppression_blocked:
        result["recommendation"] = (
            "Check that 'Don't show again' is clear in Studio, then review again."
        )
    elif report["extra_command_sources"]:
        result["recommendation"] = (
            "Additional command sources found. Review the project manually in Studio."
        )
    elif not report["matching_templates"]:
        result["recommendation"] = (
            "G-code templates differ or are missing. Review manually in Studio."
        )
    else:
        result["recommendation"] = (
            "Could not verify the file, templates or controls. Review manually in Studio."
        )
    return result


def review(root: Path, pid, dialog_id):
    prompt, prompts = _current(pid, dialog_id)
    if not prompt.preset:
        raise ValueError("Expected a recognized single customized preset warning.")
    filename = _loading_file(prompt, prompts)
    with compare_project(root, filename, prompt.preset) as report:
        result = _review(prompt, report, root)
        latest, prompts = _current(pid, dialog_id)
        if _loading_file(latest, prompts) != filename:
            raise ValueError("Project changed during review.")
        return result


def acknowledge(root, pid, dialog_id, review_id, confirmed):
    if confirmed is not True:
        raise ValueError("Explicit user confirmation of the reviewed preset is required.")
    with exclusive_session():
        prompt, prompts = _current(pid, dialog_id)
        if not prompt.preset:
            raise ValueError("Only a reviewed customized preset can be acknowledged.")
        filename = _loading_file(prompt, prompts)
        with compare_project(root, filename, prompt.preset) as report:
            checked = _review(prompt, report, root)
            if not review_id or checked.get("review_id") != review_id:
                raise ValueError("Review unavailable or changed. Review the current preset again.")
            latest, prompts = _current(pid, dialog_id)
            if _loading_file(latest, prompts) != filename:
                raise ValueError("The loading project changed.")
            _press(latest, "OK")
        return {"pid": pid, "status": "acknowledged", "dialogs": list_active(pid)["dialogs"]}


def blocking(pid, root, *, dismiss_info=False):
    prompts = scan(pid)
    for prompt in prompts:
        if not prompt.enabled or prompt.kind == "progress":
            continue
        if (
            dismiss_info
            and prompt.kind == "information"
            and not prompt.has_checkbox
            and prompt.owner == prompt.root
            and len(prompt.texts) == 1
            and [label for label, _ in prompt.buttons] == ["OK"]
        ):
            with exclusive_session():
                _press(prompt, "OK")
            return blocking(pid, root)
        if prompt.preset:
            try:
                return review(root, pid, prompt.identifier)
            except (ValueError, RuntimeError, OSError, win32api.error):
                return {
                    **prompt.describe(),
                    "status": "review_required",
                    "actions": [],
                    "recommendation": "Automatic preset comparison unavailable. Review in Studio.",
                }
        status = "review_required" if prompt.kind == "customized_preset" else "input_required"
        return {"status": status, **prompt.describe()}
    return None


def wait_for_event(pid, root, event, timeout_seconds, *, launching=None):
    if not 0 <= timeout_seconds <= 120:
        raise ValueError("Choose a timeout between 0 and 120 seconds.")
    deadline = monotonic() + timeout_seconds
    while True:
        if notice := blocking(pid, root):
            return notice
        handles = [h for h in windows.studio_windows() if windows.process_id(h) == pid]
        if not handles and launching is None:
            return {"pid": pid, "status": "window_unavailable"}
        handle = windows.unique(handles, "Studio project") if handles else None
        if handle and gui.IsWindowEnabled(handle) and not gui.IsIconic(handle):
            title = (
                gui.GetWindowText(handle).removesuffix(" - BambuStudio").removeprefix("* ").strip()
            )
            if event == "ready" and title and (not launching or title == Path(launching).stem):
                return {"pid": pid, "status": "ready"}
            if event == "slice" and slice_status(windows.Controls(pid)) == "output_ready":
                return {"pid": pid, "status": "output_ready"}
        remaining = deadline - monotonic()
        if remaining <= 0:
            return {"pid": pid, "status": "timeout"}
        sleep(min(remaining, _POLL_SECONDS))
