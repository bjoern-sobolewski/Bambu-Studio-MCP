"""Read the supported print settings from a saved 3MF archive."""

import ctypes
import json
import math
import msvcrt
import ntpath
import os
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path

_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_ENTRIES = 4096
_MAX_DIRECTORY_BYTES = 2 * 1024 * 1024
_MAX_METADATA_BYTES = 512 * 1024
_MAX_METADATA_RATIO = 250
_MAX_SETTING_VALUES = 32
_END_OF_DIRECTORY = struct.Struct("<4s4H2LH")

_PROJECT_SETTINGS = "Metadata/project_settings.config"
_SLICE_INFO = "Metadata/slice_info.config"
_PLATE_GCODE = re.compile(r"Metadata/plate_([1-9][0-9]{0,2})\.gcode\Z", re.IGNORECASE)
_PACKAGE_FILES = {"[content_types].xml", "_rels/.rels"}

RETRACTION_LIMITS = {
    "retraction_length": (0, 100),
    "retraction_speed": (0, 500),
    "retraction_minimum_travel": (0, 100),
    "wipe": (0, 1),
    "wipe_distance": (0, 100),
    "filament_retraction_length": (0, 100),
    "filament_retraction_speed": (0, 500),
    "filament_retraction_minimum_travel": (0, 100),
    "filament_wipe": (0, 1),
    "filament_wipe_distance": (0, 100),
}

_NUMERIC_SETTINGS = {
    **RETRACTION_LIMITS,
    "layer_height": (0.01, 5),
    "enable_wrapping_detection": (0, 1),
    "enable_prime_tower": (0, 1),
    "support_on_build_plate_only": (0, 1),
    "support_top_z_distance": (0, 2),
    "support_interface_spacing": (0, 5),
    "support_interface_top_layers": (0, 20),
    "support_interface_speed": (0, 2000),
    "bridge_speed": (0, 2000),
    "initial_layer_print_height": (0.01, 5),
    "nozzle_diameter": (0.1, 5),
    "wall_loops": (0, 100),
    "chamber_temperatures": (0, 120),
    "filament_map": (0, 64),
    "nozzle_temperature": (0, 500),
    "nozzle_temperature_initial_layer": (0, 500),
    "hot_plate_temp": (0, 200),
    "cool_plate_temp": (0, 200),
    "textured_plate_temp": (0, 200),
    "textured_plate_temp_initial_layer": (0, 200),
    "filament_density": (0.1, 10),
    "filament_max_volumetric_speed": (0.1, 100),
    "enable_support": (0, 1),
    "outer_wall_speed": (0, 2000),
    "inner_wall_speed": (0, 2000),
    "initial_layer_speed": (0, 2000),
    "initial_layer_infill_speed": (0, 2000),
    "top_surface_speed": (0, 2000),
    "travel_speed": (0, 2000),
}
_PRINTER_MODELS = frozenset(
    {
        "Bambu Lab A2L",
        "Bambu Lab A1",
        "Bambu Lab A1 mini",
        "Bambu Lab P1P",
        "Bambu Lab P1S",
        "Bambu Lab P2S",
        "Bambu Lab X1",
        "Bambu Lab X1 Carbon",
        "Bambu Lab X1E",
        "Bambu Lab H2D",
        "Bambu Lab H2S",
        "Bambu Lab H2C",
    }
)
_FILAMENT_TYPES = frozenset(
    {
        "PLA",
        "PLA-CF",
        "PETG",
        "PETG-CF",
        "ABS",
        "ABS-GF",
        "ASA",
        "ASA-CF",
        "ASA-GF",
        "PC",
        "PC-FR",
        "TPU",
        "TPU-AMS",
        "TPE",
        "PA",
        "PA-CF",
        "PA-GF",
        "PA6-CF",
        "PA6-GF",
        "PA12-CF",
        "PPA",
        "PPA-CF",
        "PPA-GF",
        "PPS",
        "PPS-CF",
        "PET",
        "PET-CF",
        "PVA",
        "BVOH",
        "HIPS",
    }
)

# Open each path component itself and keep its handle open. Excluding write
# and delete sharing keeps the checked path stable until the read finishes.
_FILE_READ_ATTRIBUTES = 0x80
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 1
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_ATTRIBUTE_TAG_INFO = 9
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_create_file = _kernel32.CreateFileW
_create_file.argtypes = (
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
)
_create_file.restype = wintypes.HANDLE
_close_handle = _kernel32.CloseHandle
_close_handle.argtypes = (wintypes.HANDLE,)
_close_handle.restype = wintypes.BOOL
_get_file_information = _kernel32.GetFileInformationByHandleEx
_get_file_information.argtypes = (
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.DWORD,
)
_get_file_information.restype = wintypes.BOOL


class _FileAttributeTagInfo(ctypes.Structure):
    _fields_ = (("file_attributes", wintypes.DWORD), ("reparse_tag", wintypes.DWORD))


def _open_checked_handle(path: Path, *, directory: bool) -> int:
    access = _FILE_READ_ATTRIBUTES if directory else _GENERIC_READ
    handle = _create_file(
        "\\\\?\\" + str(path),
        access,
        _FILE_SHARE_READ,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == _INVALID_HANDLE:
        raise ValueError("The project directory or file could not be opened.")
    try:
        info = _FileAttributeTagInfo()
        if not _get_file_information(
            handle, _FILE_ATTRIBUTE_TAG_INFO, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise ValueError("The project path could not be verified.")
        if info.file_attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("The project path contains a reparse point.")
        if bool(info.file_attributes & _FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise ValueError("The project path has an unexpected file type.")
    except BaseException:
        _close_handle(handle)
        raise
    return handle


@contextmanager
def _open_project(root: Path, filename: str):
    if (
        not isinstance(filename, str)
        or len(filename) > 255
        or not filename.casefold().endswith(".3mf")
        or len(filename) == len(".3mf")
        or ntpath.isreserved(filename)
        or "/" in filename
        or "\\" in filename
    ):
        raise ValueError("Provide a single .3mf filename.")
    root = Path(os.path.abspath(root))
    if not re.fullmatch(r"[A-Za-z]:", root.drive) or root.parent == root:
        raise ValueError("Select a dedicated local project directory.")
    with ExitStack() as handles:
        for directory in (*reversed(root.parents), root):
            handles.callback(_close_handle, _open_checked_handle(directory, directory=True))
        handle = _open_checked_handle(root / filename, directory=False)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close_handle(handle)
            raise
        with os.fdopen(descriptor, "rb") as project:
            if os.fstat(descriptor).st_nlink != 1:
                raise ValueError("The project file has multiple filesystem links.")
            yield project


def _check_archive_directory(project) -> None:
    archive_size = project.seek(0, os.SEEK_END)
    if not _END_OF_DIRECTORY.size <= archive_size <= _MAX_ARCHIVE_BYTES:
        raise ValueError("The 3MF archive size is outside the supported range.")
    tail_start = max(0, archive_size - 65535 - _END_OF_DIRECTORY.size)
    project.seek(tail_start)
    tail = project.read()
    end_offset = tail.rfind(b"PK\x05\x06")
    if end_offset < 0 or len(tail) - end_offset < _END_OF_DIRECTORY.size:
        raise ValueError("The 3MF archive directory is missing.")
    _, disk, directory_disk, disk_entries, entries, size, offset, comment_size = (
        _END_OF_DIRECTORY.unpack_from(tail, end_offset)
    )
    directory_end = tail_start + end_offset
    zip64 = False
    if directory_end >= 20:
        project.seek(directory_end - 20)
        zip64 = project.read(4) == b"PK\x06\x07"
    if (
        disk
        or directory_disk
        or disk_entries != entries
        or zip64
        or entries > _MAX_ENTRIES
        or size > _MAX_DIRECTORY_BYTES
        or offset + size != directory_end
        or comment_size != len(tail) - end_offset - _END_OF_DIRECTORY.size
    ):
        raise ValueError("The 3MF archive directory is unsupported or invalid.")


def _archive_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    entries = archive.infolist()
    if len(entries) > _MAX_ENTRIES:
        raise ValueError("The 3MF archive has too many entries.")
    members = {}
    for entry in entries:
        name = entry.orig_filename
        name_parts = name.removesuffix("/").split("/")
        key = name.casefold()
        if (
            "\\" in name
            or "\0" in name
            or any(part in {"", ".", ".."} for part in name_parts)
            or key in members
            or entry.flag_bits & 1
            or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
        ):
            raise ValueError("The 3MF archive contains an invalid or duplicate entry.")
        members[key] = entry
    if not _PACKAGE_FILES.issubset(members):
        raise ValueError("The archive is missing required 3MF package entries.")
    return members


def _read_metadata(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> str:
    if (
        entry.file_size > _MAX_METADATA_BYTES
        or entry.file_size > max(1, entry.compress_size) * _MAX_METADATA_RATIO
    ):
        raise ValueError("The 3MF metadata exceeds the supported size.")
    with archive.open(entry) as metadata:
        return metadata.read(_MAX_METADATA_BYTES + 1).decode("utf-8-sig")


def _number(value, minimum: float, maximum: float) -> int | float | None:
    if type(value) not in {str, float, int}:
        return None
    if isinstance(value, str) and len(value) > 32:
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return int(number) if number.is_integer() else number


def _setting_values(value, normalize):
    if isinstance(value, list):
        if not 0 < len(value) <= _MAX_SETTING_VALUES:
            return None
        values = [normalize(item) for item in value]
        return values if all(item is not None for item in values) else None
    return normalize(value)


def _known_text(value, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _print_settings(document: str) -> dict:
    settings = json.loads(document)
    if not isinstance(settings, dict):
        raise ValueError("The 3MF print settings are invalid.")
    summary = {}
    for name, (minimum, maximum) in _NUMERIC_SETTINGS.items():
        value = _setting_values(
            settings.get(name), lambda item, low=minimum, high=maximum: _number(item, low, high)
        )
        if value is not None:
            summary[name] = value

    for field in (
        "curr_bed_type",
        "sparse_infill_pattern",
        "filament_settings_id",
        "filament_colour",
    ):
        value = _setting_values(
            settings.get(field),
            lambda item: (
                item
                if isinstance(item, str) and item.isprintable() and 0 < len(item) <= 160
                else None
            ),
        )
        if value is not None:
            summary[field] = value

    infill = settings.get("sparse_infill_density")
    if isinstance(infill, str):
        infill = infill.removesuffix("%")
    infill_percent = _number(infill, 0, 100)
    if infill_percent is not None:
        summary["sparse_infill_density_percent"] = infill_percent

    printer_model = _known_text(settings.get("printer_model"), _PRINTER_MODELS)
    if printer_model is not None:
        summary["printer_model"] = printer_model
    filament_type = _setting_values(
        settings.get("filament_type"), lambda item: _known_text(item, _FILAMENT_TYPES)
    )
    if filament_type is not None:
        summary["filament_type"] = filament_type
    return summary


def _plate_estimates(document: str, sliced_plates: set[int]) -> list[dict]:
    if "<!DOCTYPE" in document:
        raise ValueError("The 3MF slice metadata contains a document type declaration.")
    slice_info = ET.fromstring(document)
    estimates = {}
    for plate in slice_info.findall("plate"):
        fields = {item.get("key"): item.get("value") for item in plate.findall("metadata")}
        index = _number(fields.get("index"), 1, 999)
        if type(index) is not int or index not in sliced_plates or index in estimates:
            continue
        estimate = {"plate": index}
        seconds = _number(fields.get("prediction"), 0, 31_536_000)
        if seconds is not None:
            estimate["estimated_print_seconds"] = seconds
        grams = _number(fields.get("weight"), 0, 100_000)
        if grams is not None:
            estimate["estimated_filament_grams"] = grams
        if len(estimate) > 1:
            estimates[index] = estimate
    return [estimates[index] for index in sorted(estimates)]


def inspect_project(root: Path, filename: str) -> dict:
    """Summarize supported print settings for one project in a dedicated directory."""
    try:
        with _open_project(root, filename) as project:
            _check_archive_directory(project)
            with zipfile.ZipFile(project) as archive:
                members = _archive_members(archive)
                settings = {}
                settings_entry = members.get(_PROJECT_SETTINGS.casefold())
                if settings_entry is not None:
                    settings = _print_settings(_read_metadata(archive, settings_entry))
                plate_numbers = {
                    int(match.group(1))
                    for entry in members.values()
                    if entry.file_size and (match := _PLATE_GCODE.fullmatch(entry.filename))
                }
                summary = {"settings": settings, "sliced_plates": len(plate_numbers)}
                slice_entry = members.get(_SLICE_INFO.casefold())
                if plate_numbers and slice_entry is not None:
                    estimates = _plate_estimates(
                        _read_metadata(archive, slice_entry), plate_numbers
                    )
                    if estimates:
                        summary["plate_estimates"] = estimates
                return summary
    except (
        OSError,
        RuntimeError,
        zipfile.BadZipFile,
        ET.ParseError,
        UnicodeError,
        json.JSONDecodeError,
        zlib.error,
    ):
        raise ValueError("The saved 3MF project could not be read.") from None
