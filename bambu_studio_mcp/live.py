"""Read, preview and change the visible global process in a single Studio window."""

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from time import sleep

import win32api
import win32event
import win32gui

from .catalog import NOZZLES, Catalog
from .layout import PAGES, active_page, context, editors, slice_status
from .settings import editable_ranges, plan_changes
from .windows import Controls, unique, wait_until


@contextmanager
def exclusive_session():
    # The same client can run multiple MCP processes on one desktop.
    mutex = win32event.CreateMutex(None, False, r"Local\BambuStudioMcpOperations")
    try:
        if win32event.WaitForSingleObject(mutex, 0) not in (
            win32event.WAIT_OBJECT_0,
            win32event.WAIT_ABANDONED,
        ):
            raise RuntimeError("Another Studio operation is in progress.")
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def base_process(catalog: Catalog, printer: str, profile: str) -> tuple[str, float]:
    # The H2C shows every nozzle size in the UI, including inactive ones.
    known = {
        name: diameter
        for diameter in NOZZLES
        for name in catalog.list_presets(printer, diameter, "process")
    }
    if profile in known:
        return profile, known[profile]

    root = Path(os.environ["APPDATA"]) / "BambuStudio" / "user"
    preset = unique(
        (path for path in root.glob("*/process/*.json") if path.stem == profile),
        "matching user preset or installed process",
    )
    if not preset.resolve().is_relative_to(root.resolve()) or preset.stat().st_size > 512_000:
        raise ValueError("Invalid user process file.")
    document = json.loads(preset.read_text(encoding="utf-8-sig"))
    parent = document.get("inherits")
    if document.get("name") != profile or parent not in known:
        raise ValueError("Cannot determine the nozzle from the process preset.")
    return parent, known[parent]


def revision_for(state: dict, window: int) -> str:
    payload = json.dumps([window, state], sort_keys=True, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


class Session:
    def __init__(self, catalog: Catalog, pid: int | None):
        self.catalog = catalog
        tree = Controls(pid)
        self.pid = tree.process
        self.window = tree.root
        self.original = context(tree)
        self.base, self.nozzle = base_process(
            catalog, self.original["printer"], self.original["profile"]
        )
        self.limits = catalog.layer_limits(self.original["printer"], self.nozzle)
        self.input_stamp = win32api.GetLastInputInfo()

    def ensure_idle(self):
        if self.input_stamp != win32api.GetLastInputInfo():
            raise ValueError("User input detected. Check for partial edits before retrying.")

    def controls(self):
        tree = Controls(self.pid)
        current = context(tree)
        if tree.root != self.window or any(
            current[key] != value for key, value in self.original.items() if key != "modified"
        ):
            raise ValueError("The active Studio project, preset or filaments changed.")
        return tree

    def select(self, page):
        tree = self.controls()
        if active_page(tree) != page:
            tree.click(page)
            wait_until(
                lambda: (
                    win32gui.IsWindowVisible(tree.root)
                    and Controls(self.pid).labels[PAGES[page][0].title]
                ),
                "Studio did not show the requested page.",
            )
            tree = self.controls()
        if active_page(tree) != page:
            raise ValueError("Unexpected process tab.")
        return tree

    @contextmanager
    def visit_pages(self):
        original = active_page(self.controls())
        try:
            yield
        finally:
            if win32gui.IsWindowEnabled(self.window):
                self.select(original)

    def read(self):
        before = context(self.controls())
        settings = {}
        with self.visit_pages():
            for page in PAGES:
                tree = self.select(page)
                settings.update({key: tree.number(handle) for key, handle in editors(tree).items()})
        tree = self.controls()
        if context(tree) != before:
            raise ValueError("The active preset changed during inspection.")
        state = {
            **before,
            "base_process": self.base,
            "preset_nozzle_mm": self.nozzle,
            "settings": settings,
        }
        limits = editable_ranges(self.limits)
        return {
            **state,
            "revision": revision_for(state, self.window),
            "slice_status": slice_status(tree),
            "editable": {key: limits[key] for key in settings},
        }

    def check(self, revision):
        current = self.read()
        if current["revision"] != revision:
            raise ValueError("Stale settings. Read the current process again.")
        return current

    def update(self, revision, changes, *, preview):
        current = self.check(revision)
        plan = plan_changes(current["settings"], changes, self.limits)
        if preview or not plan:
            return {"status": "preview" if preview else "unchanged", "changes": plan}

        with self.visit_pages():
            for page, sections in PAGES.items():
                fields = [
                    key for section in sections for key in section.names.values() if key in plan
                ]
                for key in fields:
                    tree = self.select(page)
                    handle = editors(tree)[key]
                    self.ensure_idle()
                    tree.replace_number(handle, plan[key]["before"], plan[key]["after"])

        result = self.read()
        expected = current["settings"] | changes
        if result["settings"] != expected:
            raise ValueError("Studio adjusted settings. Read the process before any more edits.")
        return {"status": "applied", "changes": plan, "state": result}

    def slice(self, revision):
        from .application import dialogs

        current = self.check(revision)
        if current["slice_status"] == "output_ready":
            return {"status": "already_ready"}
        tree = self.controls()
        if slice_status(tree) != "can_slice":
            raise ValueError("Slice plate is unavailable. Check the selected plate in Studio.")
        self.ensure_idle()
        tree.click("Slice plate")

        def output_ready():
            sleep(0.25)
            if dialogs(self.pid)["dialogs"]:
                raise ValueError("Studio needs input. Read the dialog before continuing.")
            return slice_status(Controls(self.pid)) == "output_ready"

        wait_until(output_ready, "Slice requested. Check Preview in Studio.", timeout=90)
        self.check(revision)
        return {"status": "output_ready"}
