"""Inspect or copy a finished G-code cache file from a verified Studio process."""

import hashlib
import math
import msvcrt
import ntpath
import os
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO

import win32api
import win32con
import win32process

from . import windows
from .project import _FILAMENT_TYPES, RETRACTION_LIMITS, _close_handle, _open_checked_handle

_MAX_BYTES = 256 * 1024 * 1024
_MAX_LINE_BYTES = 128 * 1024
_MAX_CACHE_ENTRIES = 4096
_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
_NUMBER = rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
_PARAMETER = re.compile(rb"([A-Z])(" + _NUMBER + rb")")
_COMMAND = re.compile(rb"([GMT])([0-9]{1,6})(?=[ \tA-Z]|$)")
_DURATION = re.compile(r"(?:(\d{1,3})d *)?(?:(\d{1,3})h *)?(?:(\d{1,3})m *)?(?:(\d{1,3})s)?")
_CONFIG_LIMITS = {
    **RETRACTION_LIMITS,
    "layer_height": (0.01, 5),
    "initial_layer_print_height": (0.01, 5),
    "initial_layer_line_width": (0.01, 5),
    "enable_wrapping_detection": (0, 1),
    "enable_prime_tower": (0, 1),
    "support_on_build_plate_only": (0, 1),
    "support_top_z_distance": (0, 2),
    "support_interface_spacing": (0, 5),
    "support_interface_top_layers": (0, 20),
    "support_interface_speed": (0, 2000),
    "bridge_speed": (0, 2000),
    "enable_support": (0, 1),
    "wall_loops": (0, 100),
    "nozzle_diameter": (0.1, 5),
    "nozzle_temperature": (0, 500),
    "hot_plate_temp": (0, 250),
    "textured_plate_temp": (0, 250),
    "outer_wall_speed": (0, 2000),
    "inner_wall_speed": (0, 2000),
    "travel_speed": (0, 2000),
    "initial_layer_speed": (0, 2000),
    "sparse_infill_speed": (0, 2000),
    "sparse_infill_density": (0, 100),
}
_TEMPERATURES = {
    104: "nozzle",
    109: "nozzle",
    140: "bed",
    190: "bed",
    141: "chamber",
    191: "chamber",
}


@contextmanager
def _locked_directory(path: Path):
    path = Path(os.path.abspath(path))
    if not re.fullmatch(r"[A-Za-z]:", path.drive) or path.parent == path:
        raise ValueError("Select a dedicated local directory.")
    with ExitStack() as locks:
        for directory in (*reversed(path.parents), path):
            locks.callback(_close_handle, _open_checked_handle(directory, directory=True))
        yield path


def _cache_directories(root: Path, pid: int) -> list[Path]:
    marker = f"#{pid}#"
    remaining = _MAX_CACHE_ENTRIES
    candidates = []
    with os.scandir(root) as cache_groups:
        for group in cache_groups:
            remaining -= 1
            if remaining < 0:
                raise ValueError("The Studio slice cache contains too many entries.")
            if not group.is_dir(follow_symlinks=False):
                continue
            attributes = group.stat(follow_symlinks=False).st_file_attributes
            if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            directory = Path(group.path)
            with ExitStack() as locks:
                locks.callback(_close_handle, _open_checked_handle(directory, directory=True))
                with os.scandir(directory) as archives:
                    for archive in archives:
                        remaining -= 1
                        if remaining < 0:
                            raise ValueError("The Studio slice cache contains too many entries.")
                        if marker in archive.name:
                            candidates.append(Path(archive.path))
    return candidates


def _process_start(pid: int) -> float:
    process = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION, False, pid)
    try:
        return win32process.GetProcessTimes(process)["CreationTime"].timestamp()
    finally:
        process.Close()


def _cache_file(path):
    handle = _open_checked_handle(path, directory=False)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close_handle(handle)
        raise
    return os.fdopen(descriptor, "rb")


def _verify_extracted_plate(pid, archive, name, source):
    """Studio preserves ZIP modification times. Bind extracted G-code to the launched 3MF."""
    from .dialogs import _launched_with
    from .project import _archive_members, _check_archive_directory, _open_project

    with _cache_file(archive / "origin.txt") as origin:
        project = Path(origin.read(4096).decode("utf-8-sig"))
    projects = Path(os.environ.get("BAMBU_PROJECTS", Path.home() / "BambuProjects"))
    if (
        ".." in project.parts
        or not project.is_absolute()
        or not project.is_relative_to(projects)
        or not _launched_with(pid, project)
    ):
        raise ValueError("Reopen the saved sliced 3MF from the configured projects folder.")
    with _open_project(project.parent, project.name) as stream:
        _check_archive_directory(stream)
        with zipfile.ZipFile(stream) as package:
            member = _archive_members(package).get(f"metadata/{name}")
            if not member or member.file_size != os.fstat(source.fileno()).st_size:
                raise ValueError("Sliced plate does not match the launched 3MF.")
            with package.open(member) as embedded:
                if (
                    hashlib.file_digest(embedded, "sha256").digest()
                    != hashlib.file_digest(source, "sha256").digest()
                ):
                    raise ValueError("Extracted G-code differs from the launched 3MF.")
            source.seek(0)


@contextmanager
def _open_slice(pid: int, plate: int, *, print_root: int | None = None):
    if type(pid) is not int or pid <= 0 or type(plate) is not int or not 1 <= plate <= 999:
        raise ValueError("Provide a Studio PID and a positive plate number.")

    def current_window():
        if print_root is None:
            return windows.find_studio(pid)
        if print_root not in windows.studio_windows() or windows.process_id(print_root) != pid:
            raise ValueError("The print window changed.")
        return print_root

    hwnd = current_window()
    process_start = _process_start(pid)
    cache = Path(tempfile.gettempdir()) / "bamboo_model"
    with _locked_directory(cache) as root:
        archives = _cache_directories(root, pid)
        if len(archives) != 1:
            raise ValueError("The Studio slice cache is missing or ambiguous for this process.")
        with _locked_directory(archives[0] / "Metadata") as metadata:
            path = metadata / f".{pid}.{plate - 1}.gcode"
            if print_root is not None:
                files = list(metadata.glob("*.gcode"))
                if len(files) != 1 or files[0].name not in {path.name, f"plate_{plate}.gcode"}:
                    raise ValueError("Printing requires one unambiguous sliced plate.")
                path = files[0]
            elif not path.exists():
                path = metadata / f"plate_{plate}.gcode"
            extracted = path.name == f"plate_{plate}.gcode"
            with _cache_file(path) as source:
                info = os.fstat(source.fileno())
                timestamp = info.st_birthtime if extracted else info.st_mtime
                if info.st_nlink != 1 or timestamp < process_start:
                    raise ValueError(
                        "The Studio slice cache is linked or predates the open process."
                    )
                if not 0 < info.st_size <= _MAX_BYTES:
                    raise ValueError("The sliced G-code size is outside the supported range.")
                if extracted:
                    _verify_extracted_plate(pid, archives[0], path.name, source)
                if current_window() != hwnd:
                    raise ValueError("The Studio window changed.")
                yield source


def _numeric(text: str, minimum: float, maximum: float) -> int | float | None:
    if len(text) > 24:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return int(number) if number.is_integer() else number


def _config_value(key: str, text: str):
    fields = [field.strip() for field in re.split("[,;]", text)]
    if not 1 <= len(fields) <= 32:
        return None
    if key == "printer_model":
        return text if text in {"Bambu Lab H2C", "Bambu Lab A2L"} else None
    if key == "filament_type":
        values = fields if all(field in _FILAMENT_TYPES for field in fields) else None
    elif key == "filament_colour":
        if not all(re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?", field) for field in fields):
            return None
        values = fields
    elif key == "filament_map":
        if not all(field in {"1", "2"} for field in fields):
            return None
        values = [int(field) for field in fields]
    elif key in _CONFIG_LIMITS:
        if key == "sparse_infill_density":
            fields = [field.removesuffix("%") for field in fields]
        values = [_numeric(field, *_CONFIG_LIMITS[key]) for field in fields]
        if None in values:
            return None
    else:
        return None
    return values[0] if values and len(values) == 1 else values


def _seconds(value: str) -> int | None:
    match = _DURATION.fullmatch(value.strip())
    if not match or not any(match.groups()):
        return None
    return sum(int(part or 0) * unit for part, unit in zip(match.groups(), (86400, 3600, 60, 1)))


def _header_value(line: str, summary: dict) -> None:
    for label, field in (
        ("model printing time:", "model_print_seconds"),
        ("total estimated time:", "estimated_print_seconds"),
    ):
        if label in line:
            value = _seconds(line.split(label, 1)[1].split(";", 1)[0])
            if value is not None:
                summary[field] = value
    for label, field, maximum in (
        ("total layer number", "total_layers", 100_000),
        ("total filament length [mm]", "filament_length_mm", 10_000_000),
        ("total filament weight [g]", "filament_weight_g", 100_000),
    ):
        key, separator, text = line.partition(":")
        if separator and key.strip() == label:
            if field.startswith("filament_") and "," in text:
                parts = text.split(",")
                if len(parts) > 32:
                    return
                amounts = [_numeric(part.strip(), 0, maximum) for part in parts]
                if None not in amounts and sum(amounts) <= maximum:
                    summary[field] = round(sum(amounts), 6)
                    summary[field + "_by_filament"] = amounts
                return
            value = _numeric(text.strip(), 0, maximum)
            if value is not None:
                summary[field] = value


def _motion_summary(code: bytes, checks: dict) -> None:
    match = _COMMAND.match(code)
    if not match:
        return
    command = int(match[2])
    if match[1] == b"T" and command < 32:
        checks["tool_commands"] += 1
        if checks["last_tool"] is not None and checks["last_tool"] != command:
            checks["tool_changes"] += 1
        checks["last_tool"] = command
        checks["tools"].add(command)
    elif match[1] == b"G" and command in {0, 1, 2, 3}:
        for label, text in _PARAMETER.findall(code[match.end() :]):
            if label == b"F" and (feed := _numeric(text.decode("ascii"), 0, 1_000_000)) is not None:
                checks["max_feed_mm_per_min"] = max(checks["max_feed_mm_per_min"], feed)
    elif match[1] == b"M" and command in _TEMPERATURES:
        group = checks["temperatures"].setdefault(
            _TEMPERATURES[command], {"count": 0, "max_c": None}
        )
        for label, text in _PARAMETER.findall(code[match.end() :]):
            if (
                label in {b"S", b"R"}
                and (temperature := _numeric(text.decode("ascii"), -100, 2000)) is not None
            ):
                group["count"] += 1
                current = group["max_c"]
                group["max_c"] = temperature if current is None else max(current, temperature)


def _inspect(source: BinaryIO) -> dict:
    digest = hashlib.sha256()
    size = 0
    block = None
    completed_blocks = set()
    feature_sections = {}
    feature_heights = {}
    layer_z = None
    settings = {}
    summary = {}
    checks = {
        "tool_commands": 0,
        "tool_changes": 0,
        "last_tool": None,
        "tools": set(),
        "max_feed_mm_per_min": 0,
        "temperatures": {},
    }
    while line := source.readline(_MAX_LINE_BYTES + 1):
        size += len(line)
        if len(line) > _MAX_LINE_BYTES or size > _MAX_BYTES or b"\0" in line:
            raise ValueError("The sliced G-code contains unsupported content.")
        digest.update(line)
        body, _, comment = line.partition(b";")
        if body.strip():
            _motion_summary(body.strip(), checks)
        elif comment:
            text = comment.strip()
            if block == b"EXECUTABLE" and text == b"CHANGE_LAYER":
                layer_z = None
            elif block == b"EXECUTABLE" and text.startswith(b"Z_HEIGHT:"):
                layer_z = _numeric(text[9:].strip().decode("ascii", "replace"), 0, 5000)
            elif block == b"EXECUTABLE" and text.startswith(b"FEATURE:"):
                feature = text.removeprefix(b"FEATURE:").strip().lower()
                if feature in {b"support", b"support interface", b"prime tower", b"wipe tower"}:
                    label = feature.decode("ascii")
                    feature_sections[label] = feature_sections.get(label, 0) + 1
                if layer_z is not None and feature in {
                    b"support",
                    b"support interface",
                    b"overhang wall",
                    b"bridge",
                }:
                    heights = feature_heights.setdefault(feature.decode("ascii"), set())
                    heights.add(layer_z)
                    if len(heights) > 100_000:
                        raise ValueError("Too many distinct feature heights in the slice.")
            for name in (b"HEADER", b"CONFIG", b"EXECUTABLE"):
                if text == name + b"_BLOCK_START":
                    block = name
                    break
                if text == name + b"_BLOCK_END" and block == name:
                    completed_blocks.add(name)
                    block = None
                    break
            else:
                if block == b"HEADER":
                    _header_value(text.decode("ascii", "replace"), summary)
                elif block == b"CONFIG" and len(text) <= 1024:
                    key, separator, value = text.decode("ascii", "replace").partition("=")
                    if (
                        separator
                        and (parsed := _config_value(key.strip(), value.strip())) is not None
                    ):
                        settings[key.strip()] = parsed
    if block is not None or not {b"HEADER", b"CONFIG", b"EXECUTABLE"}.issubset(completed_blocks):
        raise ValueError("The cache does not contain a complete supported Studio slice.")
    return {
        **summary,
        "sha256": digest.hexdigest(),
        "bytes": size,
        "settings": settings,
        "feature_sections": feature_sections,
        "feature_layer_z_mm": {
            name: {"first": min(levels), "last": max(levels), "count": len(levels)}
            for name, levels in feature_heights.items()
        },
        "tool_commands": checks["tool_commands"],
        "tool_changes": checks["tool_changes"],
        "tools": sorted(checks["tools"]),
        "max_feed_mm_per_min": checks["max_feed_mm_per_min"],
        "temperature_commands": {
            key: value for key, value in checks["temperatures"].items() if value["count"]
        },
    }


def read_slice(pid: int, plate: int = 1) -> dict:
    """Summarize a completed plate in the selected process's slice cache."""
    try:
        with _open_slice(pid, plate) as source:
            return {"pid": pid, "plate": plate, **_inspect(source)}
    except (OSError, win32api.error):
        raise ValueError("The Studio slice cache could not be read.") from None


def export_slice(root: Path, pid: int, plate: int, sha256: str, output: str) -> dict:
    """Copy the matching Studio slice to a new .gcode file in the project directory."""
    if (
        not isinstance(output, str)
        or not 6 < len(output) <= 255
        or not output.casefold().endswith(".gcode")
        or ntpath.isreserved(output)
        or "/" in output
        or "\\" in output
    ):
        raise ValueError("Provide a single .gcode output filename.")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise ValueError("Provide the slice SHA-256 from the inspection.")
    try:
        with _open_slice(pid, plate) as source, _locked_directory(root) as directory:
            summary = _inspect(source)
            if summary["sha256"] != sha256.lower():
                raise ValueError("The slice changed. Inspect it again before exporting.")
            source.seek(0)
            staged = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=directory, suffix=".tmp", delete=False
                ) as target:
                    staged = Path(target.name)
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                # On Windows rename fails if the destination already exists.
                staged.rename(directory / output)
                staged = None
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
            return {"output": output, "sha256": summary["sha256"], "bytes": summary["bytes"]}
    except FileExistsError:
        raise ValueError("The G-code output already exists.") from None
    except (OSError, win32api.error):
        raise ValueError("The G-code export could not be completed.") from None
