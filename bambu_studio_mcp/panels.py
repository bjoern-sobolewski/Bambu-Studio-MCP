"""Named, layout-checked sidebar and Device switches in English Studio 2.9.2.65."""

import re

import win32gui as gui

from . import windows
from .ams import _automation, _elements
from .layout import PAGES


def _target(pid, title):
    tree = windows.Controls(pid)
    if not title or gui.GetWindowText(tree.root) != title:
        raise ValueError("The Studio project title changed.")
    return tree


def _mode(tree):
    tree.label("GLCanvas")
    tree.label("Process")
    objects = bool(tree.labels["dataviewCtrl"] and tree.labels["searchCtrl"])
    global_tabs = all(tree.labels[name] for name in PAGES)
    if objects == global_tabs:
        raise ValueError("Cannot identify the active process mode.")
    return "Objects" if objects else "Global"


def _process_switch(tree):
    label = tree.label("Process")
    _, top, left, bottom = gui.GetWindowRect(label)
    advanced = windows.unique(
        (h for h in tree.siblings(label) if gui.GetWindowText(h) == "Advanced"),
        "Advanced sidebar label",
    )
    right = gui.GetWindowRect(advanced)[0]
    matches = []
    for handle in tree.siblings(label):
        if gui.GetClassName(handle) != "Button" or gui.GetWindowText(handle):
            continue
        x, y, end, lower = gui.GetWindowRect(handle)
        if (
            left <= x < end <= right
            and y < bottom
            and lower > top
            and 3 * (lower - y) < end - x < 7 * (lower - y)
        ):
            matches.append(handle)
    return windows.unique(matches, "Global/Objects switch")


def process_mode(pid, expected_title, mode):
    if mode not in {"Global", "Objects"}:
        raise ValueError("Choose Global or Objects.")
    windows.wait_until(
        lambda: _target(pid, expected_title).labels["Process"],
        "Open Prepare and expand the process sidebar.",
    )
    tree = _target(pid, expected_title)
    if _mode(tree) != mode:
        tree._press(_process_switch(tree), 0.25 if mode == "Global" else 0.75)
        windows.wait_until(
            lambda: _mode(_target(pid, expected_title)) == mode,
            "Studio did not change process mode.",
        )
    return {"pid": pid, "mode": mode}


_ROUTES = {"Filament": "ams_control_web", "Hotends": "hotend_rack"}


def _device_view(tree):
    tree.label("Printing Progress")
    tree.label("Control")
    matches = [
        (route, host)
        for route in _ROUTES.values()
        for label, handles in tree.labels.items()
        if label.endswith("#/device_page/" + route)
        for handle in handles
        for host in tree.labels["wxWebView"]
        if gui.IsChild(host, handle)
    ]
    if not matches:
        return None
    route, view = windows.unique(matches, "Device status panel")
    tree._check(view)
    return route, view


def _device_switch(tree, view):
    # The two-segment selector is the only childless panel centered just above the WebView.
    left, top, right, _ = gui.GetWindowRect(view)
    switches = []
    for parent, controls in tree.children.items():
        if not gui.IsChild(parent, view):
            continue
        for handle in controls:
            if gui.GetClassName(handle) != "wxWindowNR" or gui.GetWindowText(handle) != "panel":
                continue
            x, y, end, lower = gui.GetWindowRect(handle)
            height = lower - y
            if (
                0 <= top - lower <= height
                and abs(x + end - left - right) <= 4
                and 3 * height < end - x < 7 * height
                and not tree.children.get(handle)
            ):
                switches.append(handle)
    return windows.unique(switches, "Filament/Hotends switch")


def _hotends(labels):
    if "Induction Hotend Rack" not in labels or "Toolhead" not in labels:
        raise ValueError("Wait for the induction hotend rack to load.")
    rack = {}
    current = None
    toolhead = []
    for label in labels:
        if label in {"Row A", "Row B"}:
            break
        if label in {"Toolhead", "Induction Hotend Rack"}:
            current = toolhead if label == "Toolhead" else None
        elif re.fullmatch("[1-6]", label) and label not in rack:
            current = rack[label] = []
        elif current is not None:
            current.append(label)
    if len(rack) != 6 or not toolhead or not all(rack.values()):
        raise ValueError("Incomplete rack readout. Wait for Device status to update.")
    return {
        "toolhead": " ".join(toolhead),
        "rack": {key: " ".join(rack[key]) for key in sorted(rack)},
    }


def _read_panel(view, panel):
    with _automation() as (ui, automation):
        root = automation.ElementFromHandle(view)
        nodes = root.FindAll(ui.TreeScope_Descendants, automation.CreateTrueCondition())
        labels = []
        for element in _elements(nodes):
            if element.CurrentIsOffscreen:
                continue
            kind = element.CurrentControlType
            name = element.CurrentName
            if name and (
                kind == ui.UIA_TextControlTypeId
                or (
                    panel == "Filament"
                    and kind == ui.UIA_ButtonControlTypeId
                    and re.fullmatch(r"(?:[A-Z][1-4]|Ext)(?: .+)?", name)
                )
            ):
                labels.append(name)
        if panel == "Hotends":
            return _hotends(labels)
        if not labels:
            raise ValueError("Wait for the filament readout to load.")
        return {"labels": labels}


def device_panel(pid, expected_title, panel):
    if panel not in _ROUTES:
        raise ValueError("Choose Filament or Hotends.")
    tree = _target(pid, expected_title)
    original = _device_view(tree)
    if not original:
        raise ValueError("Open Device > Status and wait for the filament or hotend panel.")
    if original[0] != _ROUTES[panel]:
        tree._press(_device_switch(tree, original[1]), 0.25 if panel == "Filament" else 0.75)

    def ready():
        current = _device_view(_target(pid, expected_title))
        return current and current[0] == _ROUTES[panel]

    windows.wait_until(ready, "Studio did not switch Device panels.", 5)
    selected = _device_view(_target(pid, expected_title))
    if not selected or selected[0] != _ROUTES[panel]:
        raise ValueError("The Device panel changed during inspection.")
    result = _read_panel(selected[1], panel)
    current = _target(pid, expected_title)
    if current.root != tree.root or _device_view(current) != selected:
        raise ValueError("The Device panel changed during inspection.")
    return {"pid": pid, "panel": panel, **result}
