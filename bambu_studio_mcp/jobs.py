"""Read the current job from Studio's native Device status pane."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from . import windows
from .ams import _automation, _elements

_STATES = {
    "Idle": "idle",
    "Printing": "printing",
    "Paused": "paused",
    "Preparing": "preparing",
    "Finished": "finished",
    "The task was canceled.": "canceled",
    "Print finished": "finished",
    "Print failed": "failed",
    "Offline": "offline",
}
_ACTIONS = {
    "pause": ("Pause print", {"printing"}),
    "resume": ("Resume print", {"paused"}),
    "cancel": ("Cancel print", {"printing", "paused", "preparing"}),
}
_LAYER = re.compile(r"Layer: +([0-9]{1,6}) */ *([0-9]{1,6})")
_PROGRESS = re.compile(r"([0-9]{1,3}) *%")
_JOB_ID = re.compile(r"(?:Job|Task) ID: ([A-Za-z0-9_-]{1,64})")
_REVISION = re.compile(r"[0-9a-f]{64}")
_MAX_STATUS_CONTROLS = 64


@dataclass
class _Job:
    status: dict[str, Any]
    buttons: dict[str, Any]


def _job_status(pid: int, hwnd: int, labels: list[str], buttons: dict[str, Any]) -> _Job:
    # The first text field can contain a user-chosen print name.
    status_fields = labels[1:]
    status_fields = [
        f"{value}%"
        if value.isdecimal() and status_fields[index + 1 : index + 2] == ["%"]
        else value
        for index, value in enumerate(status_fields)
    ]
    states = {_STATES[label] for label in status_fields if label in _STATES}
    other_labels = [label for label in labels if label not in {"N/A", "Layer: N/A"}]
    state = next(iter(states)) if len(states) == 1 else "unknown"
    if not other_labels and labels.count("N/A") >= 3 and "Layer: N/A" in labels:
        state = "no_job_reported"

    status = {"pid": pid, "state": state}
    if labels and labels[0] not in {"N/A", ""}:
        status["job_name"] = labels[0]
    layers = {
        tuple(map(int, match.groups()))
        for label in status_fields
        if (match := _LAYER.fullmatch(label))
    }
    if len(layers) == 1:
        current_layer, total_layers = next(iter(layers))
        if current_layer <= total_layers:
            status.update(current_layer=current_layer, total_layers=total_layers)
    percentages = {
        int(match[1]) for label in status_fields if (match := _PROGRESS.fullmatch(label))
    }
    if len(percentages) == 1 and (percent := next(iter(percentages))) <= 100:
        status["progress_percent"] = percent

    identifiers = {match[1] for label in status_fields if (match := _JOB_ID.fullmatch(label))}
    # Repeated prints can share a name and progress, so a displayed ID is required.
    identity = next(iter(identifiers)) if len(identifiers) == 1 else None
    if identity:
        status["job_id"] = identity
    revision_fields = [hwnd, identity, status]
    status["revision"] = hashlib.sha256(
        json.dumps(revision_fields, sort_keys=True).encode()
    ).hexdigest()
    permitted = {
        action: buttons[name]
        for action, (name, states) in _ACTIONS.items()
        if identity and state in states and name in buttons
    }
    status["confirmations"] = {action: _confirmation(pid, action) for action in permitted}
    return _Job(status, permitted)


def _confirmation(pid: int, action: str) -> str:
    return f"{action.upper()} PRINT ON STUDIO PID {pid}"


def _check_pid(pid: int) -> None:
    if type(pid) is not int or pid <= 0:
        raise ValueError("Provide the PID of the open Studio window.")


def _read_pane(ui, automation, hwnd: int, pid: int) -> _Job:
    root = automation.ElementFromHandle(hwnd)
    if root.CurrentNativeWindowHandle != hwnd or root.CurrentProcessId != pid:
        raise ValueError("The Studio window changed.")
    header_condition = automation.CreateAndCondition(
        automation.CreatePropertyCondition(ui.UIA_NamePropertyId, "Printing Progress"),
        automation.CreatePropertyCondition(ui.UIA_ControlTypePropertyId, ui.UIA_TextControlTypeId),
    )
    headers = [
        element
        for element in _elements(root.FindAll(ui.TreeScope_Descendants, header_condition))
        if element.CurrentProcessId == pid
        and not element.CurrentIsOffscreen
        and element.CurrentClassName == "Static"
    ]
    if len(headers) != 1:
        raise ValueError("Open Studio's Device Status page to read the print job.")

    walker = automation.RawViewWalker
    heading_group = walker.GetParentElement(headers[0])
    pane = walker.GetParentElement(heading_group) if heading_group else None
    if not pane or pane.CurrentProcessId != pid or pane.CurrentClassName != "wxWindowNR":
        raise ValueError("Studio's print job pane changed.")
    collection = pane.FindAll(ui.TreeScope_Descendants, automation.CreateTrueCondition())
    if collection.Length > _MAX_STATUS_CONTROLS:
        raise ValueError("Studio's print job pane changed.")

    labels = []
    button_candidates = {}
    action_labels = {name for name, _ in _ACTIONS.values()}
    for element in _elements(collection):
        if element.CurrentProcessId != pid or element.CurrentIsOffscreen:
            continue
        label = element.CurrentName
        if label == "Printing Progress" or len(label or "") > 160:
            continue
        if (
            element.CurrentControlType == ui.UIA_TextControlTypeId
            and element.CurrentClassName == "Static"
        ):
            if label or not labels:
                labels.append(label or "")
        elif element.CurrentControlType == ui.UIA_ButtonControlTypeId and label in action_labels:
            button_candidates.setdefault(label, []).append(element)
    buttons = {
        name: candidates[0]
        for name, candidates in button_candidates.items()
        if len(candidates) == 1 and candidates[0].CurrentIsEnabled
    }
    return _job_status(pid, hwnd, labels, buttons)


def read_job(pid: int) -> dict[str, Any]:
    """Read the selected Device Status page without changing Studio or the printer."""
    _check_pid(pid)
    hwnd = windows.find_studio(pid)
    with _automation() as (ui, automation):
        return _read_pane(ui, automation, hwnd, pid).status


def control_job(pid: int, action: str, expected_revision: str, confirmation: str) -> dict[str, Any]:
    """Invoke an explicitly named action for the expected live job when available."""
    _check_pid(pid)
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError("Select pause, resume, or cancel.")
    if not isinstance(expected_revision, str) or not _REVISION.fullmatch(expected_revision):
        raise ValueError("Read the job and provide its current revision.")
    if confirmation != _confirmation(pid, action):
        raise ValueError("Provide the exact confirmation shown for this action.")
    hwnd = windows.find_studio(pid)
    with _automation() as (ui, automation):
        job = _read_pane(ui, automation, hwnd, pid)
        if job.status["revision"] != expected_revision:
            raise ValueError("The print job changed. Read the job again.")
        button = job.buttons.get(action)
        if button is None:
            raise ValueError("Studio has no verified print job control for this action.")
        name, _ = _ACTIONS[action]
        if (
            windows.find_studio(pid) != hwnd
            or button.CurrentName != name
            or button.CurrentIsOffscreen
            or not button.CurrentIsEnabled
        ):
            raise ValueError("The print job control changed.")
        pattern = button.GetCurrentPattern(ui.UIA_InvokePatternId)
        if not pattern:
            raise ValueError("Studio does not expose a print job action.")
        pattern.QueryInterface(ui.IUIAutomationInvokePattern).Invoke()
    return {"pid": pid, "action": action, "dispatched": True}
