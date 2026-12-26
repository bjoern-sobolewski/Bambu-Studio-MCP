"""English Studio 2.9.2.65. Match numeric rows by section, visual order and units."""

from dataclasses import dataclass

import win32gui as gui

from .catalog import PRINTERS
from .windows import Controls, unique


# Check the complete unit sequence before trusting any ordinal. Non-editable
# rows stay in the signature because Studio can hide them as options change.
@dataclass(frozen=True)
class Section:
    title: str
    units: tuple[str, ...]
    names: dict[int, str]


PAGES = {
    "Quality": (
        Section(
            "Layer height",
            ("mm", "mm"),
            {
                0: "layer_height",
                1: "initial_layer_print_height",
            },
        ),
        Section(
            "Ironing",
            ("mm/s", "%", "mm", "mm"),
            {
                0: "ironing_speed",
                1: "ironing_flow",
                2: "ironing_spacing",
                3: "ironing_inset",
            },
        ),
    ),
    "Strength": (
        Section("Walls", ("",), {0: "wall_loops"}),
        Section(
            "Top/bottom shells",
            ("%", "", "mm", "", "%", "", "mm", ""),
            {
                1: "top_shell_layers",
                2: "top_shell_thickness",
                5: "bottom_shell_layers",
                6: "bottom_shell_thickness",
            },
        ),
        Section(
            "Sparse infill",
            ("%", "", "mm or %", "mm or %", "mm"),
            {
                0: "sparse_infill_density",
            },
        ),
    ),
    "Speed": (
        Section(
            "Initial layer speed",
            ("mm/s", "mm/s"),
            {
                0: "initial_layer_speed",
                1: "initial_layer_infill_speed",
            },
        ),
        Section(
            "Other layers speed",
            (
                "mm/s",
                "mm/s",
                "mm/s or %",
                "mm",
                "mm/s",
                "mm/s",
                "mm/s or %",
                *("mm/s",) * 10,
            ),
            {0: "outer_wall_speed", 1: "inner_wall_speed", 7: "top_surface_speed"},
        ),
    ),
    "Support": (Section("Raft", ("layers",), {0: "raft_layers"}),),
    "Others": (
        Section(
            "Bed adhesion",
            ("", "layers", "mm", "mm", "mm"),
            {
                0: "skirt_loops",
                1: "skirt_height",
                2: "skirt_distance",
                3: "brim_width",
                4: "brim_object_gap",
            },
        ),
    ),
}


def active_page(tree: Controls) -> str:
    return unique(
        (name for name, sections in PAGES.items() if tree.labels[sections[0].title]),
        "global process settings page",
    )


def process_label(tree: Controls) -> str:
    tabs = tree.siblings(tree.label("Quality"))
    if [gui.GetWindowText(tab) for tab in tabs] != list(PAGES):
        raise ValueError("Select Global process settings in Prepare.")
    tab_bar = gui.GetParent(tabs[0])
    return unique(
        (
            gui.GetWindowText(item)
            for panel in tree.siblings(tab_bar)
            if panel != tab_bar
            for item in tree.children[panel]
            if gui.GetClassName(item) == "wxWindow" and gui.GetWindowText(item) not in {"", "panel"}
        ),
        "process preset",
    )


def filaments(tree: Controls) -> dict[int, str]:
    heading = tree.label("Project Filaments")
    sidebar = gui.GetParent(gui.GetParent(heading))
    rows_top = gui.GetWindowRect(heading)[3]
    rows_bottom = gui.GetWindowRect(tree.label("Process"))[1]
    slots = {}
    for number, handles in tree.labels.items():
        if not number.isdecimal() or not 1 <= int(number) <= 64:
            continue
        for button in handles:
            if (
                gui.GetClassName(button) != "Button"
                or not gui.IsChild(sidebar, button)
                or not rows_top <= gui.GetWindowRect(button)[1] < rows_bottom
            ):
                continue
            names = [
                gui.GetWindowText(item).strip()
                for item in tree.siblings(button)
                if gui.GetClassName(item) == "wxWindow"
            ]
            if int(number) in slots:
                raise ValueError("Duplicate project filament number.")
            slots[int(number)] = unique(names, "project filament name")
    return slots


def context(tree: Controls) -> dict:
    printer = unique((model for model in PRINTERS if tree.labels[model]), "supported printer")
    label = process_label(tree)
    return {
        "pid": tree.process,
        "project": gui.GetWindowText(tree.root).removeprefix("* ").removesuffix(" - BambuStudio"),
        "printer": printer,
        "profile": label.removeprefix("* "),
        "modified": label.startswith("* "),
        "filaments": filaments(tree),
    }


def slice_status(tree: Controls) -> str:
    buttons = tree.labels["Slice plate"]
    if len(buttons) != 1 or gui.GetClassName(buttons[0]) != "wxWindowNR":
        return "unavailable"
    if gui.IsWindowEnabled(buttons[0]):
        return "can_slice"
    for label in ("Print plate", "Export plate sliced file", "Export G-code file", "Send"):
        if any(gui.IsWindowEnabled(control) for control in tree.labels[label]):
            return "output_ready"
    return "waiting"


def numeric_rows(tree: Controls, section: Section) -> dict[str, int]:
    heading = tree.label(section.title)
    siblings = tree.siblings(heading)
    panel_index = siblings.index(heading) + 1
    if panel_index >= len(siblings) or gui.GetWindowText(siblings[panel_index]):
        raise ValueError(f"Unexpected {section.title} panel.")
    rows = []
    for row in tree.children[siblings[panel_index]]:
        for editor in tree.children[row]:
            if gui.GetClassName(editor) == "Edit":
                rows.append((gui.GetWindowRect(row)[1], gui.GetWindowText(row), editor))
    rows.sort()
    if not rows and section.title == "Ironing":
        return {}
    if tuple(unit for _, unit, _ in rows) != section.units:
        raise ValueError(f"Unexpected {section.title} layout. Check Advanced mode and preset.")
    return {
        name: rows[index][2]
        for index, name in section.names.items()
        if gui.IsWindowEnabled(rows[index][2])
    }


def editors(tree: Controls) -> dict[str, int]:
    return {
        key: handle
        for section in PAGES[active_page(tree)]
        for key, handle in numeric_rows(tree, section).items()
    }
