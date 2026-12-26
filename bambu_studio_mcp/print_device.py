"""Camera, readiness and task-specific stop controls on the H2C Device page."""

from base64 import b64encode
from io import BytesIO
from time import sleep

import win32con as con
import win32gui as gui
from PIL import ImageGrab, ImageStat

from . import ams, application, dialogs, jobs, windows
from .print_dialog import PRINTER, children, label_mask, press, size
from .windows import unique, wait_until

# Foreground mask for the owner-drawn "Bambu H2C" Device selector.
_H2C_NAME = (
    "fc00000180000604781f00c600000180000604cc3180c300000180000604862000"
    "c31e2e71f8860604066000c6333b99cc86060c044000fe013119848607fc0c4000"
    "c31f310984860604184000c133310984860604306000c121310984860604602000"
    "c32331098cce0604c03180fe1f3109787e0604fe1f00"
)


def device(pid):
    tree = windows.Controls(pid)
    if not tree.labels["Printing Progress"]:
        application.workspace(pid, "Device")
        tree = windows.Controls(pid)
    tree.label("Printing Progress")
    menu = tree.siblings(tree.label("Status"))
    heading = unique((h for h in menu if gui.GetWindowText(h) == "panel"), "Device selector")
    selector = unique(children(heading), "printer name")
    with ImageGrab.grab(window=selector) as image:
        if image.size != (220, 50) or label_mask(image, (48, 10, 180, 40), 135) != _H2C_NAME:
            raise ValueError("Select Bambu H2C on Device > Status at 100% scaling.")
    return tree


def _device_guard(tree):
    # The Device pane stays alive while Preview owns the print dialog.
    sidebar = gui.GetParent(tree.label("Status"))
    page = gui.GetParent(sidebar)
    status = gui.GetParent(gui.GetParent(gui.GetParent(tree.label("Printing Progress"))))
    title, stop, _ = progress(tree)
    return {
        "title": title,
        "stop": stop,
        "groups": [h for h in tree.children[page] if h not in (sidebar, status)],
    }


def notices(root, guard):
    messages = []

    def collect(handle, _):
        if gui.GetClassName(handle) == "Static" and (text := gui.GetWindowText(handle)):
            messages.append(text)

    for group in guard["groups"]:
        if not gui.IsChild(root, group):
            raise ValueError("Device notices changed. Repeat preflight.")
        gui.EnumChildWindows(group, collect, None)
    return sorted(messages)


def check_device(root, check):
    guard = check["guard"]
    if (
        not gui.IsChild(root, guard["stop"])
        or not gui.IsChild(root, guard["title"])
        or gui.IsWindowEnabled(guard["stop"])
        or gui.GetWindowText(guard["title"]) != check["device"]["job_name"]
        or notices(root, guard) != check["advisories"]
    ):
        raise ValueError("Device status or HMS messages changed. Repeat preflight.")


def _camera(tree):
    toolbar = tree.label("MediaPlayCtrl")
    left, top, right, _ = gui.GetWindowRect(toolbar)
    play = unique(
        (
            h
            for h in children(toolbar)
            if gui.GetClassName(h) == "wxWindow" and gui.GetWindowRect(h)[0] == left
        ),
        "camera playback control",
    )
    video = unique(
        (
            h
            for h in tree.siblings(toolbar)
            if gui.GetWindowRect(h)[::2] == (left, right)
            and gui.GetWindowRect(h)[3] == top
            and size(h)[1] >= 120
        ),
        "camera image",
    )
    return video, play


def snapshot(pid):
    tree = device(pid)
    video, play = _camera(tree)
    started = not tree.labels["Playing..."]
    if started:
        press(tree.root, play)
    try:
        wait_until(
            lambda: windows.Controls(pid).labels["Playing..."],
            "No live video. Check the Studio camera connection.",
            20,
        )
        sleep(0.65)
        live = device(pid)
        video, _ = _camera(live)
        with ImageGrab.grab(window=video) as frame:
            if min(ImageStat.Stat(frame).stddev) < 5 or not device(pid).labels["Playing..."]:
                raise ValueError("Could not verify a live camera frame.")
            output = BytesIO()
            frame.save(output, format="PNG")
            return {
                "pid": pid,
                "title": PRINTER,
                "png_base64": b64encode(output.getvalue()).decode("ascii"),
            }
    finally:
        if started and gui.IsWindowEnabled(tree.root) and gui.IsWindowVisible(play):
            current = windows.Controls(pid)
            if current.labels["Playing..."] and _camera(current)[1] == play:
                press(tree.root, play)


def progress(tree):
    pane = gui.GetParent(gui.GetParent(tree.label("Printing Progress")))
    # During cancellation Studio hides Stop behind an animation.
    buttons = []

    def collect(handle, _):
        if (
            gui.GetClassName(handle) == "Button"
            and not gui.GetWindowText(handle)
            and gui.GetParent(handle) in tree.children[pane]
        ):
            buttons.append(handle)

    gui.EnumChildWindows(pane, collect, None)
    buttons.sort(key=gui.GetWindowRect)
    if len(buttons) != 2 or gui.GetParent(buttons[0]) != gui.GetParent(buttons[1]):
        raise ValueError("Cannot identify the Device pause and stop buttons.")
    stop = buttons[-1]
    title_row = unique(
        (
            group
            for group in tree.children[pane]
            if gui.GetClassName(group) == "wxWindowNR"
            and gui.GetWindowRect(group)[3] <= gui.GetWindowRect(gui.GetParent(stop))[1]
            and any(
                gui.GetClassName(h) == "Static" and size(h)[0] > 160 for h in tree.children[group]
            )
        ),
        "job title row",
    )
    title = unique(
        (
            h
            for h in tree.children[title_row]
            if gui.GetClassName(h) == "Static" and size(h)[0] > 160
        ),
        "job title",
    )
    labels = [
        text
        for text, handles in tree.labels.items()
        for h in handles
        if gui.IsChild(pane, h)
        and h != title
        and gui.GetClassName(h) == "Static"
        and text != "Printing Progress"
    ]
    return title, stop, labels


def task(tree):
    title, stop, labels = progress(tree)
    name = gui.GetWindowText(title)
    status = jobs._job_status(tree.process, tree.root, [name, *labels], {}).status
    visible = gui.IsWindowVisible(stop)
    active = bool(visible and gui.IsWindowEnabled(stop))
    state = status["state"]
    if not visible:
        state = "stopping"
    elif active and state not in {"paused", "printing", "preparing"}:
        state = "active"
    return {
        "job_name": name,
        "state": state,
        "can_stop": active,
        "labels": labels,
        **{
            k: status[k]
            for k in ("current_layer", "total_layers", "progress_percent", "job_id")
            if k in status
        },
    }


def preflight(pid):
    tree = device(pid)
    slots = ams.read_slots(tree.root)
    tree = device(pid)
    guard = _device_guard(tree)
    return {
        "printer": PRINTER,
        "device": task(tree),
        "ams": slots,
        "guard": guard,
        "advisories": notices(tree.root, guard),
    }


def _cancel_prompt(tree):
    # This is a separate, ownerless wxFrame, not a standard modal dialog.
    matches = []

    def collect(handle, _):
        if (
            gui.IsWindowVisible(handle)
            and gui.GetWindowText(handle) == "Cancel print"
            and gui.GetClassName(handle) == "wxWindowNR"
            and windows.process_id(handle) == tree.process
            and gui.GetWindow(handle, con.GW_OWNER) in (0, tree.root)
        ):
            matches.append(dialogs._snapshot(tree.process, tree.root, handle))

    gui.EnumWindows(collect, None)
    return unique(matches, "cancel confirmation") if matches else None


def cancel(pid, job_id):
    tree = device(pid)
    title, stop, _ = progress(tree)
    if (
        gui.GetWindowText(title) != job_id
        or not gui.IsWindowEnabled(stop)
        or not gui.IsWindowVisible(stop)
        or dialogs.scan(pid)
        or _cancel_prompt(tree)
    ):
        raise ValueError("No matching active print or a prompt is open. No cancellation requested.")
    gui.PostMessage(stop, con.BM_CLICK, 0, 0)
    wait_until(lambda: _cancel_prompt(tree), "No cancel confirmation appeared.", 4)
    prompt = _cancel_prompt(tree)
    if (
        not prompt
        or prompt.texts != ("Are you sure you want to stop this print?",)
        or sorted(label for label, _ in prompt.buttons) != ["No", "Yes"]
        or dialogs.scan(pid)
        or progress(device(pid))[:2] != (title, stop)
        or gui.GetWindowText(title) != job_id
        or not gui.IsWindowEnabled(stop)
        or not gui.IsWindowVisible(stop)
        or _cancel_prompt(tree) != prompt
    ):
        raise ValueError("The job or cancellation prompt changed. Check Studio now.")
    press(prompt.handle, prompt.button("Yes"))
    wait_until(lambda: not _cancel_prompt(tree), "Check the cancel confirmation in Studio.", 4)
