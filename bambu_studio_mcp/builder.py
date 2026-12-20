"""Build an editable local Bambu Studio project from an STL and selected presets."""

import json
import msvcrt
import ntpath
import os
import re
import shutil
import subprocess
import zipfile
from contextlib import ExitStack
from copy import copy
from pathlib import Path
from tempfile import TemporaryDirectory

from .catalog import DEFAULT_PRESET_ROOT, Catalog
from .filaments import UserFilaments, _overrides, _read_preset
from .project import (
    _MAX_ARCHIVE_BYTES,
    _PROJECT_SETTINGS,
    _archive_members,
    _check_archive_directory,
    _close_handle,
    _open_checked_handle,
    _read_metadata,
)
from .settings import editable_ranges

_BED_TYPES = {
    "Cool Plate",
    "Engineering Plate",
    "High Temp Plate",
    "Textured PEI Plate",
    "Cool Plate SuperTack",
}
_PROCESS_ENUMS = {
    "brim_type": {"no_brim", "auto_brim", "outer_only", "inner_only", "outer_and_inner"},
    "seam_position": {"aligned", "nearest", "back", "random"},
    "sparse_infill_pattern": {
        "alignedrectilinear",
        "concentric",
        "grid",
        "gyroid",
        "honeycomb",
        "lightning",
        "rectilinear",
        "triangles",
    },
    "support_style": {"default", "grid", "snug", "tree_slim", "tree_strong", "tree_hybrid"},
    "support_type": {"normal(auto)", "tree(auto)", "normal(manual)", "tree(manual)"},
    "wall_generator": {"arachne", "classic"},
}
_SOLID_PATTERNS = {"alignedrectilinear", "concentric"}
_EXTRA_PROCESS_RANGES = {
    "line_width": (0.1, 2, 3),
    "brim_width": (0, 30, 2),
    "bridge_speed": (1, 500, 1),
    "gap_infill_speed": (1, 500, 1),
    "internal_solid_infill_speed": (1, 500, 1),
    "overhang_1_4_speed": (1, 500, 1),
    "overhang_2_4_speed": (1, 500, 1),
    "overhang_3_4_speed": (1, 500, 1),
    "overhang_4_4_speed": (1, 500, 1),
    "sparse_infill_speed": (1, 500, 1),
    "support_interface_speed": (1, 500, 1),
    "support_speed": (1, 500, 1),
    "support_top_z_distance": (0.05, 0.6, 3),
    "support_interface_spacing": (0, 2, 2),
    "support_interface_top_layers": (0, 10, 0),
    "support_threshold_angle": (0, 90, 0),
    "travel_speed": (1, 1000, 1),
}
_BOOLEAN_PROCESS_SETTINGS = {
    "enable_support",
    "enable_overhang_speed",
    "support_on_build_plate_only",
    "support_remove_small_overhang",
    "enable_wrapping_detection",
    "enable_prime_tower",
}
_COLOR = re.compile(r"#[0-9A-Fa-f]{6}\Z")
_FILAMENT_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_DEFAULT_EXECUTABLE = DEFAULT_PRESET_ROOT.parents[2] / "bambu-studio.exe"
_CLI_TIMEOUT_SECONDS = 60


class ProjectBuilder:
    """Export a new, unsliced project in a dedicated local directory."""

    def __init__(
        self,
        root: Path,
        catalog: Catalog,
        user_filaments: UserFilaments,
        executable: Path | None = None,
    ):
        self._root = Path(os.path.abspath(root))
        self._catalog = catalog
        self._user_filaments = user_filaments
        self._executable = executable or _DEFAULT_EXECUTABLE

    def build(
        self,
        source: str,
        output: str,
        printer: str,
        nozzle: float,
        process: str,
        filament: str,
        *,
        bed_type: str = "Textured PEI Plate",
        filament_origin: str = "stock",
        process_settings: dict | None = None,
        filament_settings: dict | None = None,
        filament_color: str | None = None,
    ) -> dict:
        """Create a new 3MF and return the selected profiles in its metadata."""
        _validate_filename(source, ".stl")
        _validate_filename(output, ".3mf")
        if not re.fullmatch(r"[A-Za-z]:", self._root.drive) or self._root.parent == self._root:
            raise ValueError("Select a dedicated local project directory.")
        if not isinstance(bed_type, str) or bed_type not in _BED_TYPES:
            raise ValueError("Use a supported Bambu Studio build plate type.")
        if filament_color is not None and (
            not isinstance(filament_color, str) or not _COLOR.fullmatch(filament_color)
        ):
            raise ValueError("Filament color must be a #RRGGBB value.")
        machine_name = self._catalog._machine_name(printer, nozzle)
        destination = self._root / output
        with ExitStack() as handles:
            for directory in (*reversed(self._root.parents), self._root):
                handles.callback(_close_handle, _open_checked_handle(directory, directory=True))
            if os.path.lexists(destination):
                raise ValueError("A file already uses the requested output name.")
            machine = self._catalog.installed_template(printer, nozzle, "machine", machine_name)
            print_preset = self._catalog.installed_template(printer, nozzle, "process", process)
            process_overrides = _process_overrides(
                process_settings,
                print_preset,
                self._catalog.layer_limits(printer, nozzle),
            )
            filament_preset = self.filament_preset(printer, nozzle, filament, filament_origin)
            filament_overrides = _overrides(
                {} if filament_settings is None else filament_settings,
                filament_preset,
            )
            print_preset.update(process_overrides, curr_bed_type=bed_type)
            filament_preset.update(filament_overrides)
            if filament_color is not None:
                filament_preset["default_filament_colour"] = [filament_color.upper()]
            with TemporaryDirectory(prefix="studio-build-", dir=self._root) as scratch:
                staging = Path(scratch)
                _stage_stl(self._root / source, staging / "model.stl")
                for name, preset in (
                    ("machine", machine),
                    ("process", print_preset),
                    ("filament", filament_preset),
                ):
                    (staging / f"{name}.json").write_text(
                        json.dumps(preset, allow_nan=False),
                        encoding="utf-8",
                    )
                archive = _export(self._executable, staging)
                expected_settings = {
                    "printer_model": printer,
                    "printer_settings_id": machine_name,
                    "nozzle_diameter": machine["nozzle_diameter"],
                    "print_settings_id": process,
                    "filament_settings_id": [filament_preset["name"]],
                    "curr_bed_type": bed_type,
                    "layer_height": print_preset["layer_height"],
                    **process_overrides,
                    **filament_overrides,
                }
                archive = _verify_export(
                    archive,
                    expected_settings,
                    filament_color,
                    process_overrides,
                    filament_overrides,
                )
                try:
                    # The verified file appears at its final name without a window for overwrite.
                    os.link(archive, destination)
                except FileExistsError:
                    raise ValueError("A file already uses the requested output name.") from None
                except OSError:
                    raise ValueError(
                        "Could not publish the new project in the selected directory."
                    ) from None
        return {
            "filename": output,
            "printer": printer,
            "nozzle": nozzle,
            "process": process,
            "filament": filament_preset["name"],
            "bed_type": bed_type,
            "sliced_plates": 0,
        }

    def filament_preset(self, printer: str, nozzle: float, filament: str, origin: str) -> dict:
        if origin == "stock":
            return self._catalog.installed_template(printer, nozzle, "filament", filament)
        if origin != "user":
            raise ValueError("Filament origin must be stock or user.")
        details = self._user_filaments.describe(printer, nozzle, filament)
        installed = self._catalog.list_presets(printer, nozzle, "filament")
        base = details["base"]
        allowed_settings = details["settings"]
        if base not in installed:
            filament_types = allowed_settings.get("filament_type", [])
            material = (
                filament_types[0] if isinstance(filament_types, list) and filament_types else None
            )
            candidates = (
                [name for name in installed if name.startswith(f"Generic {material} @")]
                if isinstance(material, str)
                else []
            )
            if not candidates:
                raise ValueError("The user filament needs a compatible installed material base.")
            base = candidates[0]
        preset = self._catalog.installed_template(printer, nozzle, "filament", base)
        path = self._user_filaments._find_path(filament)
        user_preset, _ = _read_preset(path)
        preset.update(
            allowed_settings,
            name=details["name"],
            filament_settings_id=[details["name"]],
        )
        identity = user_preset.get("filament_id")
        if isinstance(identity, str) and _FILAMENT_ID.fullmatch(identity):
            preset["filament_id"] = identity
        return preset


def _validate_filename(filename: str, suffix: str) -> None:
    if (
        not isinstance(filename, str)
        or len(filename) <= len(suffix)
        or len(filename.encode("utf-16-le", errors="surrogatepass")) > 510
        or filename != filename.strip()
        or not filename.casefold().endswith(suffix)
        or ntpath.isreserved(filename)
        or any(character in filename for character in "/\\:")
        or any(0xD800 <= ord(character) <= 0xDFFF for character in filename)
    ):
        raise ValueError(f"Provide a simple {suffix} filename in the project directory.")


def _process_overrides(
    changes: dict | None, preset: dict, layer_limits: tuple[float, float]
) -> dict:
    if changes is None:
        return {}
    if not isinstance(changes, dict):
        raise ValueError("Process settings must be an object.")
    ranges = editable_ranges(layer_limits)
    overrides = {}
    for key, value in changes.items():
        if key in _PROCESS_ENUMS:
            if not isinstance(value, str) or value not in _PROCESS_ENUMS[key]:
                raise ValueError(f"Invalid value for process setting {key!r}.")
            overrides[key] = value
            continue
        if key in _BOOLEAN_PROCESS_SETTINGS:
            if type(value) is not bool:
                raise ValueError(f"Process setting {key!r} requires true or false.")
            original = preset.get(key)
            encoded = str(int(value))
            overrides[key] = (
                [encoded] * len(original) if isinstance(original, list) and original else encoded
            )
            continue
        if key in ranges:
            limits = ranges[key]
            minimum, maximum, decimals = limits["min"], limits["max"], limits["decimals"]
        elif key in _EXTRA_PROCESS_RANGES:
            minimum, maximum, decimals = _EXTRA_PROCESS_RANGES[key]
        else:
            raise ValueError(f"{key!r} is not an editable process setting.")
        if (
            type(value) not in (int, float)
            or not minimum <= value <= maximum
            or round(value, decimals) != value
        ):
            raise ValueError(
                f"{key!r} requires a number from {minimum} to {maximum} with up to {decimals} decimals."
            )
        encoded = str(int(value)) if int(value) == value else str(value)
        if key in ranges and ranges[key]["unit"] == "%":
            encoded += "%"
        original = preset.get(key)
        overrides[key] = (
            [encoded] * len(original) if isinstance(original, list) and original else encoded
        )
    density = overrides.get("sparse_infill_density", preset.get("sparse_infill_density"))
    if density == "100%":
        pattern = overrides.get("sparse_infill_pattern")
        if pattern is not None and pattern not in _SOLID_PATTERNS:
            raise ValueError("Use alignedrectilinear or concentric for 100% infill.")
        if preset.get("sparse_infill_pattern") not in _SOLID_PATTERNS and pattern is None:
            overrides["sparse_infill_pattern"] = "alignedrectilinear"
    return overrides


def _stage_stl(source: Path, staged: Path) -> None:
    handle = _open_checked_handle(source, directory=False)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close_handle(handle)
        raise
    with os.fdopen(descriptor, "rb") as model:
        stats = os.fstat(descriptor)
        if stats.st_nlink != 1 or not 0 < stats.st_size <= _MAX_ARCHIVE_BYTES:
            raise ValueError("Use a nonempty local STL with one filesystem link.")
        with staged.open("xb") as copy_of_model:
            shutil.copyfileobj(model, copy_of_model, length=1024 * 1024)


def _export(executable: Path, staging: Path) -> Path:
    environment = dict(os.environ)
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        directory = staging / key.lower()
        directory.mkdir()
        environment[key] = str(directory)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    try:
        result = subprocess.run(
            [
                str(executable),
                "--load-settings",
                "machine.json;process.json",
                "--load-filaments",
                "filament.json",
                "--arrange",
                "1",
                "--orient",
                "0",
                "--export-3mf",
                "project.3mf",
                "model.stl",
            ],
            cwd=staging,
            env=environment,
            timeout=_CLI_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            startupinfo=startup,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("Bambu Studio timed out while exporting the editable project.") from None
    except OSError:
        raise ValueError("Could not start the installed Bambu Studio CLI.") from None
    archive = staging / "project.3mf"
    if result.returncode or not archive.is_file():
        status = result.returncode
        raise ValueError(
            f"Bambu Studio could not export the editable project (exit code {status})."
        )
    return archive


def mark_overrides(settings: dict, process: dict, filament: dict) -> None:
    """Studio restores preset defaults on open unless each overridden field is recorded."""
    groups = len(settings["filament_settings_id"]) + 2
    differences = settings.setdefault("different_settings_to_system", [""] * groups)
    parents = settings.setdefault("inherits_group", [""] * groups)
    for values in (differences, parents):
        if (
            not isinstance(values, list)
            or len(values) != groups
            or not all(isinstance(item, str) for item in values)
        ):
            raise ValueError("Unexpected preset groups in this project.")
    if process and not parents[0]:
        parents[0] = settings["print_settings_id"]
    for index, changed in enumerate((process, filament)):
        if changed:
            previous = set(differences[index].split(";")) - {""}
            differences[index] = ";".join(sorted(previous.union(changed)))


def _verify_export(
    archive: Path, expected: dict, color: str | None, process: dict, filament: dict
) -> Path:
    try:
        with archive.open("rb") as handle:
            _check_archive_directory(handle)
            with zipfile.ZipFile(handle) as project:
                members = _archive_members(project)
                if "3d/3dmodel.model" not in members or any(
                    name.endswith(".gcode") for name in members
                ):
                    raise ValueError("Bambu Studio did not produce an editable model archive.")
                metadata = members[_PROJECT_SETTINGS.casefold()]
                settings = json.loads(_read_metadata(project, metadata))
                if not isinstance(settings, dict) or any(
                    settings.get(name) != value for name, value in expected.items()
                ):
                    raise ValueError("Bambu Studio did not retain the selected print settings.")
                if not process and not filament and color is None:
                    return archive
                mark_overrides(settings, process, filament)
                if color is not None:
                    settings["filament_colour"] = [color.upper()]
                configured = archive.with_name("configured.3mf")
                with zipfile.ZipFile(configured, "x") as output:
                    for entry in project.infolist():
                        if entry == metadata:
                            output.writestr(copy(entry), json.dumps(settings).encode("utf-8"))
                        else:
                            with (
                                project.open(entry) as source,
                                output.open(copy(entry), "w") as target,
                            ):
                                shutil.copyfileobj(source, target, length=1024 * 1024)
                return configured
    except (KeyError, OSError, UnicodeError, json.JSONDecodeError, zipfile.BadZipFile):
        raise ValueError("Could not verify the Bambu Studio project export.") from None
