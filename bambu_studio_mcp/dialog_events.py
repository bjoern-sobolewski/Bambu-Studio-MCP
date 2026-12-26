"""Report blocking dialogs at the shared boundary of live CLI and MCP operations."""

from functools import wraps
from inspect import signature

import win32api

from . import dialogs, windows

# These operations intentionally interact with an existing modal or wait for it.
_DIALOG_TOOLS = {
    "open_print_dialog",
    "select_printer",
    "read_print_dialog",
    "set_ams_mapping",
    "set_print_options",
    "validate_print_job",
    "send_print_job",
    "verify_print_started",
    "cancel_print_job",
    "list_dialogs",
    "read_dialogs",
    "review_preset",
    "inspect_preset_warning",
    "acknowledge_warning",
    "cancel_dialog",
    "wait_for_event",
}
_HANDOFFS = {
    "discard_material_preview": "Materials Setting",
    "resolve_sync_prompt": "sync",
    "complete_save_as": "Save file as:",
}


def _pending(pids, directory, *, dismiss_info=False):
    for pid in pids:
        if notice := dialogs.blocking(pid, directory, dismiss_info=dismiss_info):
            return notice
    return None


def _targets(arguments):
    if "pid" in arguments:
        return [arguments["pid"]]
    return [
        int(key)
        for key in arguments.get("projects", {})
        if key.isascii() and key.isdecimal() and len(key) <= 10
    ]


def _after_launch(result, directory, filename):
    # A new window can appear several seconds before it starts loading the file.
    event = dialogs.wait_for_event(result["pid"], directory, "ready", 10, launching=filename or "")
    if event["status"] == "timeout":
        return {**result, "next_action": "wait_for_event"}
    return {**event, "operation": "open_studio", "operation_state": "launched"}


def observe_operation(operation, projects_folder, read_only):
    name = operation.__name__
    parameters = signature(operation)
    if name in _DIALOG_TOOLS or (
        "pid" not in parameters.parameters and name not in {"open_studio", "restart_for_filament"}
    ):
        return operation

    @wraps(operation)
    def observed(*args, **kwargs):
        arguments = parameters.bind(*args, **kwargs).arguments
        directory = projects_folder()
        targets = _targets(arguments)
        notice = _pending(targets, directory)
        if notice and _HANDOFFS.get(name) not in (notice["dialog"], notice["title"]):
            return {**notice, "operation": name, "operation_state": "not_started"}

        try:
            result = operation(*args, **kwargs)
        except (ValueError, RuntimeError, OSError, win32api.error):
            if notice := _pending(targets, directory):
                return {**notice, "operation": name, "operation_state": "interrupted"}
            raise
        if name == "open_studio":
            return _after_launch(result, directory, arguments.get("filename"))
        if name == "restart_for_filament" and result.get("pending"):
            targets = [windows.process_id(handle) for handle in windows.studio_windows()]
        if notice := _pending(targets, directory, dismiss_info=name not in read_only):
            return {
                **notice,
                "operation": name,
                "operation_state": "returned",
                "operation_result": result,
            }
        return result

    return observed
