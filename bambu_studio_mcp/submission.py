"""Two-phase print submission. All entry points run under the desktop mutex."""

import hashlib
import json
import os
import re
from pathlib import Path
from time import monotonic, sleep, time
from uuid import uuid4

import win32api
import win32gui as gui

from . import application, dialogs, jobs, print_device, slices, windows
from .print_dialog import PRINTER, TITLE, PrintDialog, open_dialog, pre_print_check

_MAX_AGE_SECONDS = 120
# These informational HMS reminders may be reviewed individually. A print
# dialog warning, a new message or another HMS condition always stops dispatch.
_MAINTENANCE = {
    "Threaded rods need lubrication now.",
    "Please clean and lubricate the X-axis linear rail, YZ-axis linear rods, and the extruder lift linear rail.",
}
_STORAGE = (
    "Not enough external storage space. Video recording or timelapse may be unavailable. Delete some files\n"
    "from the external storage."
)


def _records():
    folder = Path(os.environ["LOCALAPPDATA"]) / "BambuStudioMCP" / "prints"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _session(pid):
    jobs._check_pid(pid)
    return _records() / f"session-{pid}.json"


def _load(path):
    if not path.is_file():
        raise ValueError("Missing print record. Check the PID and requested job.")
    return json.loads(path.read_text(encoding="utf-8"))


def _revision(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _slice(pid, root, plate):
    with slices._open_slice(pid, plate, print_root=root) as source:
        report = slices._inspect(source)
    settings = report["settings"]
    if (
        plate != 1
        or settings.get("printer_model") != "Bambu Lab H2C"
        or settings.get("filament_map") != 2
        or settings.get("filament_type") != "PLA"
        or settings.get("nozzle_diameter") not in (0.4, [0.4, 0.4])
        or report["tools"] != [0]
        or not report.get("estimated_print_seconds")
        or not report.get("total_layers")
        or not report.get("filament_weight_g")
    ):
        raise ValueError("Expected plate 1, H2C, one PLA filament on the right 0.4 mm nozzle.")
    return {
        key: report[key]
        for key in ("sha256", "filament_weight_g", "estimated_print_seconds", "total_layers")
    }


def camera(pid):
    result = print_device.snapshot(pid)
    snapshot_id = uuid4().hex
    session = {
        "pid": pid,
        "root": windows.find_studio(pid),
        "started": slices._process_start(pid),
        "captured": time(),
        "snapshot_id": snapshot_id,
    }
    _session(pid).write_text(json.dumps(session), encoding="utf-8")
    return {**result, "snapshot_id": snapshot_id}


def prepare(pid, plate):
    root = windows.find_studio(pid)
    report = _slice(pid, root, plate)
    path = _session(pid)
    session = _load(path) if path.exists() else {}
    if session.get("root") != root or session.get("started") != slices._process_start(pid):
        session = {"pid": pid, "root": root, "started": slices._process_start(pid)}
    check = print_device.preflight(pid)
    application.workspace(pid, "Preview")
    dialog = open_dialog(pid)
    state = dialog.read()
    session.update(
        check=check,
        plate=plate,
        slice=report,
        dialog=dialog.handle,
        project=gui.GetWindowText(root),
        name=state["name"],
    )
    session.pop("validated", None)
    path.write_text(json.dumps(session), encoding="utf-8")
    return {
        **state,
        **{k: v for k, v in check.items() if k != "guard"},
        "slice": report,
        "plate": plate,
    }


def _issues(session, state, reviewed):
    issues = list(state["warnings"])
    check = session["check"]
    if (
        check["device"]["state"] not in {"idle", "finished", "no_job_reported"}
        or check["device"]["can_stop"]
    ):
        issues.append("Printer is busy or its status is unknown.")
    if state["printer"] != PRINTER or check["printer"] != PRINTER:
        issues.append("Printer changed.")
    if state["ams_mapping"] != {"1": "A2"} or check["ams"].get("A2", {}).get("material") != "PLA":
        issues.append("Expected PLA in AMS A2 mapped to filament 1.")
    if state["bed"] not in {"Textured PEI ...", "Textured PEI Plate"}:
        issues.append("Check plate compatibility.")
    allowed = set(_MAINTENANCE)
    if state["options"]["timelapse"] is False:
        allowed.add(_STORAGE)
    for notice in check["advisories"]:
        if notice not in reviewed or notice not in allowed:
            issues.append(notice)
    if set(reviewed) - set(check["advisories"]):
        issues.append("The reviewed Device advisories changed.")
    report = session["slice"]
    if (
        abs(float(state["weight"].split()[0]) - report["filament_weight_g"]) > 0.011
        or slices._seconds(state["duration"]) != report["estimated_print_seconds"]
    ):
        issues.append("Dialog time or weight differs from the inspected slice.")
    if not 0 <= time() - session.get("captured", 0) <= _MAX_AGE_SECONDS:
        issues.append("Review a fresh camera snapshot before opening the dialog.")
    return issues


def _check(pid, session, reviewed):
    dialog = PrintDialog(pid)
    if (
        session.get("dialog") != dialog.handle
        or session["root"] != dialog.prompt.root
        or session["started"] != slices._process_start(pid)
        or session["project"] != gui.GetWindowText(session["root"])
    ):
        raise ValueError("Open a new print dialog through the MCP.")
    if _slice(pid, session["root"], session["plate"]) != session["slice"]:
        raise ValueError("The slice changed.")
    state = PrintDialog(pid).read()
    print_device.check_device(session["root"], session["check"])
    issues = _issues(session, state, reviewed)
    marker = _records() / f"{session['slice']['sha256']}.sent"
    if marker.exists():
        previous = marker.read_text(encoding="utf-8")
        issues.append(f"Already dispatched or uncertain. Verify {previous}. Do not retry.")
    return state, issues


def validate(pid, reviewed):
    path = _session(pid)
    session = _load(path)
    if session.pop("validated", None):
        path.write_text(json.dumps(session), encoding="utf-8")
    state, issues = _check(pid, session, reviewed)
    if state["name"] != session["name"]:
        issues.append("The job name changed.")
    result = {
        **state,
        "slice": session["slice"],
        "advisories": session["check"]["advisories"],
        "status": "blocked" if issues else "ready",
        "warnings": issues,
    }
    if not issues:
        session["validated"] = {"state": state, "reviewed": reviewed, "nonce": uuid4().hex}
        result["revision"] = _revision(session)
    path.write_text(json.dumps(session), encoding="utf-8")
    return result


def _reserve(session, job_id):
    # Exclusive creation survives process crashes and separate CLI/MCP processes.
    # An ambiguous upload must never be retried automatically.
    record = {
        "job_id": job_id,
        "pid": session["pid"],
        "started": session["started"],
        "root": session["root"],
        "slice": session["slice"],
        "submitted": time(),
    }
    with (_records() / (record["slice"]["sha256"] + ".sent")).open("x", encoding="utf-8") as marker:
        marker.write(job_id)
    with (_records() / (job_id + ".json")).open("x", encoding="utf-8") as output:
        json.dump(record, output)


def send(pid, revision, snapshot_id, plate_clear, confirmed):
    if confirmed is not True or plate_clear is not True:
        raise ValueError("Confirm the print and visually check the clear plate first.")
    session = _load(_session(pid))
    if (
        not session.get("validated")
        or _revision(session) != revision
        or not snapshot_id
        or snapshot_id != session.get("snapshot_id")
    ):
        raise ValueError("Use the current validation revision and reviewed camera snapshot ID.")
    validated = session["validated"]
    state, issues = _check(pid, session, validated["reviewed"])
    if issues or state != validated["state"]:
        raise ValueError("Print state changed or blocked. Validate again.")
    job_id = "MCP-" + uuid4().hex[:16].upper()
    PrintDialog(pid).rename(job_id)
    stamp = win32api.GetLastInputInfo()
    final = PrintDialog(pid)
    if (
        final.read() != {**state, "name": job_id}
        or final.handle != session["dialog"]
        or time() - session["captured"] > _MAX_AGE_SECONDS
    ):
        raise ValueError("Print settings changed before Send.")
    print_device.check_device(session["root"], session["check"])
    _reserve(session, job_id)
    try:
        if stamp != win32api.GetLastInputInfo():
            raise ValueError("Input changed just before Send.")
        final.send()
        return verify(pid, job_id, 25)
    except (ValueError, RuntimeError, OSError, win32api.error) as error:
        return {
            "pid": pid,
            "job_id": job_id,
            "status": "unverified",
            "detail": str(error),
            "next_action": "verify_print_started",
        }


def _record(pid, job_id):
    if not re.fullmatch(r"MCP-[0-9A-F]{16}", job_id):
        raise ValueError("Provide the MCP job ID issued at dispatch.")
    record = _load(_records() / (job_id + ".json"))
    if (
        record["pid"] != pid
        or record["job_id"] != job_id
        or slices._process_start(pid) != record["started"]
        or record["root"] not in windows.studio_windows()
    ):
        raise ValueError("The Studio process or job changed.")
    return record


def verify(pid, job_id, timeout_seconds):
    if not 0 <= timeout_seconds <= 90:
        raise ValueError("Use a timeout from 0 to 90 seconds.")
    _record(pid, job_id)
    deadline = monotonic() + timeout_seconds
    result = {
        "pid": pid,
        "job_id": job_id,
        "status": "unverified",
        "next_action": "verify_print_started",
    }
    while True:
        prompts = dialogs.scan(pid)
        if pre_print_check(pid):
            return {
                **result,
                "status": "input_required",
                "warning": "Pre-print check. Review in Studio.",
            }
        if any(p.title != TITLE for p in prompts):
            return {
                **result,
                "status": "input_required",
                "dialogs": [p.describe() for p in prompts],
            }
        if not prompts:
            tree = print_device.device(pid)
            task = print_device.task(tree)
            result["device"] = task
            if task["job_name"] == job_id and task["can_stop"]:
                return {"pid": pid, "job_id": job_id, "status": "started", "device": task}
        if monotonic() >= deadline:
            return result
        sleep(0.5)


def cancel(pid, job_id, confirmed):
    if confirmed is not True:
        raise ValueError("Explicit confirmation is required to stop this print.")
    _record(pid, job_id)
    print_device.cancel(pid, job_id)
    deadline = monotonic() + 48
    result = {"pid": pid, "job_id": job_id, "status": "cancel_requested"}
    while monotonic() < deadline:
        prompts = dialogs.scan(pid)
        if prompts:
            if (
                len(prompts) == 1
                and prompts[0].title == "Error"
                and prompts[0].texts[:1] == ("The task was canceled.",)
            ):
                return {
                    "pid": pid,
                    "job_id": job_id,
                    "status": "canceled",
                    "message": prompts[0].texts[0],
                }
            return {**result, "dialogs": [p.describe() for p in prompts]}
        current = print_device.task(print_device.device(pid))
        result["device"] = current
        if current["job_name"] not in {"", job_id, "N/A"}:
            break
        if current["state"] == "canceled":
            return {**result, "status": "canceled"}
        if not current["can_stop"] and current["state"] in {
            "finished",
            "stopped",
            "idle",
        }:
            return {**result, "status": "stopped"}
        sleep(0.5)
    return result
