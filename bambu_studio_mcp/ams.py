"""Read AMS slots in Studio's Device tab and open a slot's filament editor."""

import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import win32gui
from comtypes import CoInitialize, COMError, CoUninitialize
from comtypes.client import CreateObject, GetModule

from . import windows

_SLOT = re.compile(r"[A-Z][1-4]")
_SLOT_LABEL = re.compile(r"([A-Z][1-4])(?: ([A-Z0-9][A-Z0-9 +.-]{0,23}))?")
_EDIT_ACTION = "Edit filament"
_VIEW_ACTION = "View filament"


@dataclass
class _AmsSlot:
    material: str | None
    editor: Any = None
    viewer: Any = None


def _validate_window(hwnd: int) -> int:
    if type(hwnd) is not int or hwnd not in windows.studio_windows():
        raise ValueError("Select an open Bambu Studio project.")
    if win32gui.IsIconic(hwnd) or not win32gui.IsWindowEnabled(hwnd):
        raise ValueError("Restore the Studio window and close its dialogs.")
    return windows.process_id(hwnd)


@contextmanager
def _automation():
    CoInitialize()
    try:
        ui = GetModule("UIAutomationCore.dll")
        automation = CreateObject(ui.CUIAutomation, interface=ui.IUIAutomation)
        yield ui, automation
    except COMError:
        raise ValueError("Studio's Device controls are unavailable.") from None
    finally:
        CoUninitialize()


def _elements(collection):
    for index in range(collection.Length):
        yield collection.GetElement(index)


def _collect_slots(buttons, child_buttons) -> dict[str, _AmsSlot]:
    slots = {}
    seen_actions = set()
    for button in buttons:
        if button.CurrentIsOffscreen:
            continue
        label = _SLOT_LABEL.fullmatch(button.CurrentName or "")
        if label is None:
            continue
        slot, material = label.groups()
        actions = [
            child
            for child in child_buttons(button)
            if not child.CurrentIsOffscreen and child.CurrentName in {_EDIT_ACTION, _VIEW_ACTION}
        ]
        if len(actions) > 1 or (actions and slot in seen_actions):
            raise ValueError(f"Studio shows more than one filament control for {slot}.")
        if actions:
            seen_actions.add(slot)

        current = slots.setdefault(slot, _AmsSlot(material))
        if material:
            if current.material and current.material != material:
                raise ValueError(f"Studio shows conflicting materials for {slot}.")
            current.material = material
        if actions and actions[0].CurrentIsEnabled:
            if actions[0].CurrentName == _EDIT_ACTION:
                current.editor = actions[0]
            else:
                current.viewer = actions[0]

    if not seen_actions:
        raise ValueError("Open Studio's Device tab and wait for AMS slots to appear.")
    return slots


def _filament_view(hwnd, process):
    tree = windows.Controls(process)
    selected = windows.device_view(tree)
    if tree.root != hwnd or not selected or selected[0] != windows.DEVICE_ROUTES["Filament"]:
        raise ValueError("Select Device > Status > Filament and wait for AMS slots.")
    return selected[1]


def _device_slots(ui, automation, hwnd: int, process: int) -> dict[str, _AmsSlot]:
    view = _filament_view(hwnd, process)
    root = automation.ElementFromHandle(view)
    if root.CurrentNativeWindowHandle != view or root.CurrentProcessId != process:
        raise ValueError("The Studio window changed.")
    buttons_only = automation.CreatePropertyCondition(
        ui.UIA_ControlTypePropertyId, ui.UIA_ButtonControlTypeId
    )
    buttons = _elements(root.FindAll(ui.TreeScope_Descendants, buttons_only))

    def children(button):
        return _elements(button.FindAll(ui.TreeScope_Children, buttons_only))

    slots = _collect_slots(buttons, children)
    if _filament_view(hwnd, process) != view:
        raise ValueError("The AMS view changed.")
    return slots


def read_slots(hwnd: int) -> dict[str, dict]:
    """Return AMS materials and whether Studio exposes an enabled edit button."""
    process = _validate_window(hwnd)
    with _automation() as (ui, automation):
        slots = _device_slots(ui, automation, hwnd, process)
        return {
            slot: {"material": entry.material, "editable": entry.editor is not None}
            for slot, entry in sorted(slots.items())
        }


def open_editor(hwnd: int, slot: str) -> None:
    """Open Studio's existing filament editor for one editable AMS slot."""
    _open_slot(hwnd, slot, (_EDIT_ACTION,))


def open_details(hwnd: int, slot: str) -> None:
    """Open a slot for inspection, including read-only spools."""
    _open_slot(hwnd, slot, (_VIEW_ACTION, _EDIT_ACTION))


def _open_slot(hwnd: int, slot: str, actions: tuple[str, ...]) -> None:
    if not isinstance(slot, str) or not _SLOT.fullmatch(slot):
        raise ValueError("Provide an AMS slot like A1.")
    process = _validate_window(hwnd)
    with _automation() as (ui, automation):
        entry = _device_slots(ui, automation, hwnd, process).get(slot)
        if entry is None:
            raise ValueError(f"Studio does not show slot {slot}.")
        control = (
            entry.viewer if _VIEW_ACTION in actions and entry.viewer is not None else entry.editor
        )
        if control is None:
            raise ValueError(f"No available filament control for {slot} supports this action.")
        expected = _VIEW_ACTION if control is entry.viewer else _EDIT_ACTION
        if (
            _validate_window(hwnd) != process
            or control.CurrentName != expected
            or control.CurrentIsOffscreen
            or not control.CurrentIsEnabled
        ):
            raise ValueError("The filament control changed.")
        pattern = control.GetCurrentPattern(ui.UIA_InvokePatternId)
        if not pattern:
            raise ValueError("Studio does not expose a filament action.")
        pattern.QueryInterface(ui.IUIAutomationInvokePattern).Invoke()
