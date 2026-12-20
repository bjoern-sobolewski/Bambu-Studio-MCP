"""Read the Studio viewport, including warnings drawn directly on the OpenGL canvas."""

from base64 import b64encode
from io import BytesIO

import win32gui
from PIL import ImageGrab

from . import windows

_DRAG_STEPS = 12


def capture(pid: int, expected_title: str) -> dict:
    tree = windows.Controls(pid)
    root = tree.root
    if not expected_title or win32gui.GetWindowText(root) != expected_title:
        raise ValueError("Check the target project title before inspecting the viewport.")
    if not tree.labels["GLCanvas"] or tree.labels["Printing Progress"]:
        raise ValueError("Select the Studio Preview or Prepare workspace.")
    with ImageGrab.grab(window=root) as image:
        if windows.find_studio(pid) != root or win32gui.GetWindowText(root) != expected_title:
            raise ValueError("The Studio window changed during inspection.")
        image.thumbnail((2200, 1550))
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return {
            "pid": pid,
            "title": expected_title,
            "png_base64": b64encode(buffer.getvalue()).decode("ascii"),
        }


def capture_preset_warning(pid: int, dialog_id: str) -> dict:
    from .dialogs import _current

    prompt, _ = _current(pid, dialog_id)
    if not prompt.preset:
        raise ValueError("Expected the customized preset warning.")
    with ImageGrab.grab(window=prompt.handle) as image:
        _current(pid, dialog_id)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return {
            "pid": pid,
            "title": prompt.title,
            "png_base64": b64encode(buffer.getvalue()).decode("ascii"),
        }


def move_on_plate(session, revision, start, end, viewport_size):
    """Move a visible model or tower with an in-canvas drag in Prepare."""
    from time import sleep

    import win32api
    import win32con

    session.check(revision)
    tree = session.controls()
    canvas = tree.label("GLCanvas")
    tree._check(canvas)
    width, height = viewport_size
    with ImageGrab.grab(window=tree.root) as frame:
        frame.thumbnail((2200, 1550))
        if frame.size != viewport_size:
            raise ValueError("The viewport size changed. Inspect it again.")
    _, _, right, bottom = win32gui.GetClientRect(tree.root)
    _, _, canvas_width, canvas_height = win32gui.GetClientRect(canvas)

    def relative(point):
        x, y = point
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Both points must be inside the viewport.")
        screen = win32gui.ClientToScreen(
            tree.root, (round(x * right / width), round(y * bottom / height))
        )
        local_x, local_y = win32gui.ScreenToClient(canvas, screen)
        if not (32 <= local_x < canvas_width - 64 and 88 <= local_y < canvas_height - 90):
            raise ValueError("Choose points inside the plate, away from the toolbar.")
        return local_x, local_y

    source_x, source_y = relative(start)
    target_x, target_y = relative(end)
    if any(
        win32api.GetAsyncKeyState(key) & 0x8000
        for key in (win32con.VK_CONTROL, win32con.VK_SHIFT, win32con.VK_MENU, win32con.VK_LBUTTON)
    ):
        raise ValueError("Release the mouse and modifier keys.")
    session.ensure_idle()
    point = win32api.MAKELONG(source_x, source_y)
    windows.send(canvas, win32con.WM_MOUSEMOVE, 0, point)
    sleep(0.3)
    session.ensure_idle()
    tree._check(canvas)
    windows.send(canvas, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, point)
    try:
        for step in range(1, _DRAG_STEPS + 1):
            session.ensure_idle()
            point = win32api.MAKELONG(
                round(source_x + (target_x - source_x) * step / _DRAG_STEPS),
                round(source_y + (target_y - source_y) * step / _DRAG_STEPS),
            )
            windows.send(canvas, win32con.WM_MOUSEMOVE, win32con.MK_LBUTTON, point)
            sleep(0.04)
    finally:
        windows.send(canvas, win32con.WM_LBUTTONUP, 0, point)
    return {"pid": session.pid, "status": "drag_requested", "next_action": "inspect_viewport"}
