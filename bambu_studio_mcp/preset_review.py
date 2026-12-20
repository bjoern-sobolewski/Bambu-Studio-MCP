"""Compare the active project's preset metadata with installed Studio templates."""

import hashlib
import json
import xml.etree.ElementTree as ET
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

from .catalog import Catalog
from .filaments import NUMERIC_SETTINGS
from .project import (
    _PROJECT_SETTINGS,
    _archive_members,
    _check_archive_directory,
    _number,
    _open_project,
    _read_metadata,
    _setting_values,
)
from .projects import project_revision
from .settings import editable_ranges


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate project setting.")
        result[key] = value
    return result


def _command_setting(key):
    name = key.casefold()
    return "gcode" in name or "script" in name.split("_") or name == "post_process"


def _has_model_commands(document):
    if "<!DOCTYPE" in document:
        raise ValueError("Unsupported model metadata declaration.")
    for element in ET.fromstring(document).iter():
        key = element.get("key", "")
        if _command_setting(key) and (element.get("value") or (element.text or "").strip()):
            return True
    return False


def _read_settings(stream):
    _check_archive_directory(stream)
    with zipfile.ZipFile(stream) as archive:
        members = _archive_members(archive)
        entry = members.get(_PROJECT_SETTINGS.casefold())
        if not entry:
            raise ValueError("No Bambu Studio preset metadata.")
        # Presliced plates and separately embedded presets have their own sources of commands.
        extra_commands = any(
            key.endswith((".gcode", ".gcode.3mf", ".gco", ".bgcode"))
            or "custom_gcode" in key
            or "custom_layer_gcode" in key
            or key.startswith(
                (
                    "metadata/filament_settings_",
                    "metadata/machine_settings_",
                    "metadata/process_settings_",
                )
            )
            for key in members
        )
        model = members.get("metadata/model_settings.config")
        if model and _has_model_commands(_read_metadata(archive, model)):
            extra_commands = True
        settings = json.loads(_read_metadata(archive, entry), object_pairs_hook=_unique_fields)
    if not isinstance(settings, dict) or not settings:
        raise ValueError("Missing or malformed project settings.")
    return settings, extra_commands


def _installed_profiles(settings, preset):
    printer = settings.get("printer_model")
    diameters = settings.get("nozzle_diameter")
    if (
        not isinstance(diameters, list)
        or not diameters
        or any(item != diameters[0] for item in diameters)
    ):
        raise ValueError("Review requires a single nozzle diameter.")
    nozzle = _number(diameters[0], 0.2, 0.8)
    if settings.get("filament_settings_id") != [preset]:
        raise ValueError("Expected the same single filament preset as the dialog.")
    catalog = Catalog()
    names = {
        "machine": settings.get("printer_settings_id"),
        "process": settings.get("print_settings_id"),
        "filament": preset,
    }
    available = catalog.list_presets(printer, nozzle, "filament")
    if preset not in available:
        materials = settings.get("filament_type")
        if not isinstance(materials, list) or len(materials) != 1:
            raise ValueError("Cannot identify the material.")
        candidates = [name for name in available if name.startswith(f"Generic {materials[0]} @")]
        if len(candidates) != 1:
            raise ValueError("Cannot identify a unique installed material reference.")
        names["filament"] = candidates[0]
    baseline = {}
    for kind, name in names.items():
        baseline.update(catalog.installed_template(printer, nozzle, kind, name))
    return names, baseline, catalog.layer_limits(printer, nozzle)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _numeric(value):
    if isinstance(value, str):
        value = value.removesuffix("%")
    return _number(value, -1000, 100000)


def _compare(settings, baseline, layer_limits):
    # Compare every script in either direction, including removed scripts. Never return script text.
    scripts = {}
    for key in sorted(settings.keys() | baseline.keys()):
        if not _command_setting(key):
            continue
        if key == "gcode_add_line_number" and settings.get(key) == "0" and key not in baseline:
            continue
        if not any(
            key in source and source[key] not in ("", [], [""]) for source in (settings, baseline)
        ):
            continue
        scripts[key] = "match" if settings.get(key) == baseline.get(key) else "different"
    differences = {}
    for key in sorted(NUMERIC_SETTINGS.keys() | editable_ranges(layer_limits).keys()):
        if key not in settings or settings[key] == baseline.get(key):
            continue
        differences[key] = {
            "installed": _setting_values(baseline.get(key), _numeric),
            "project": _setting_values(settings[key], _numeric),
        }
    return scripts, differences


@contextmanager
def compare_project(root: Path, filename: str, preset: str):
    """Keep the Windows file handle locked through the final dialog identity check."""
    with _open_project(root, filename) as stream:
        try:
            settings, extra_commands = _read_settings(stream)
            names, baseline, layer_limits = _installed_profiles(settings, preset)
            scripts, changes = _compare(settings, baseline, layer_limits)
            matches = "machine_start_gcode" in scripts and all(
                value == "match" for value in scripts.values()
            )
            report = {
                "filename": filename,
                "revision": project_revision(stream),
                "references": names,
                "reference_revision": _digest(baseline),
                "gcode": scripts,
                "extra_command_sources": extra_commands,
                "numeric_differences": changes,
                "matching_templates": matches and not extra_commands,
            }
        except (
            OSError,
            KeyError,
            TypeError,
            RecursionError,
            ET.ParseError,
            zipfile.BadZipFile,
            zlib.error,
        ):
            raise ValueError("Cannot compare this 3MF with installed presets.") from None
        yield report
