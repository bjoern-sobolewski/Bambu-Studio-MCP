"""Non-destructive configuration of saved Bambu Studio projects."""

import hashlib
import json

from .builder import _BED_TYPES, _COLOR, _process_overrides, mark_overrides
from .filaments import _overrides
from .geometry import PROJECT_SETTINGS, _project


def project_revision(stream):
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest()


def configure(
    root, catalog, source, output, revision, process, filament, bed_type, color, extruder
):
    with _project(root, source) as (directory, project):
        if project_revision(project.archive.fp) != revision:
            raise ValueError("The saved project changed. Inspect it again.")
        # Process changes preserve model and assembly transforms.
        settings = json.loads(project.read(PROJECT_SETTINGS, 512 * 1024))
        printer = settings["printer_model"]
        nozzles = settings["nozzle_diameter"]
        if not isinstance(nozzles, list) or len(set(nozzles)) != 1:
            raise ValueError("This operation needs a single nozzle diameter.")
        limits = catalog.layer_limits(printer, float(nozzles[0]))
        process_overrides = _process_overrides(process, settings, limits)
        if (filament or color or extruder is not None) and len(settings["filament_type"]) != 1:
            raise ValueError("Select a single-filament project for material changes.")
        filament_overrides = _overrides(filament or {}, settings)
        settings.update(process_overrides)
        settings.update(filament_overrides)
        if bed_type is not None:
            if bed_type not in _BED_TYPES:
                raise ValueError("Unsupported plate.")
            settings["curr_bed_type"] = bed_type
        if color is not None:
            if not _COLOR.fullmatch(color):
                raise ValueError("Use #RRGGBB for the filament color.")
            settings["filament_colour"] = [color.upper()]
        if extruder is not None:
            if type(extruder) is not int or not 1 <= extruder <= len(nozzles):
                raise ValueError("Invalid one-based extruder number.")
            settings["filament_map"] = [str(extruder)]
            settings["filament_map_mode"] = "Manual"
            for plate in project.plates.values():
                for field in plate.findall("metadata"):
                    if field.get("key") == "filament_map_mode":
                        field.set("value", "Manual")
                    if field.get("key") == "filament_maps":
                        field.set("value", str(extruder))
        mark_overrides(settings, process_overrides, filament_overrides)
        return project.save(directory, output, settings)


def set_project_filament(root, builder, source, output, revision, preset, origin, color, overrides):
    """Replace the sole material preset while retaining the machine, process and placement."""
    if not _COLOR.fullmatch(color):
        raise ValueError("Use #RRGGBB for the filament color.")
    with _project(root, source) as (directory, project):
        if project_revision(project.archive.fp) != revision:
            raise ValueError("The saved project changed. Inspect it again.")
        settings = json.loads(project.read(PROJECT_SETTINGS, 512 * 1024))
        diameters = settings["nozzle_diameter"]
        if not isinstance(diameters, list) or len(set(diameters)) != 1:
            raise ValueError("Select one nozzle diameter.")
        if len(settings["filament_settings_id"]) != 1 or settings.get(
            "filament_is_mixed", ["0"]
        ) != ["0"]:
            raise ValueError("Select a single, unmixed project filament.")
        profile = builder.filament_preset(
            settings["printer_model"], float(diameters[0]), preset, origin
        )
        if profile.get("filament_extruder_variant") != settings.get("filament_extruder_variant"):
            raise ValueError("This preset uses different extruder variants.")
        for key in ("filament_start_gcode", "filament_end_gcode"):
            if profile.get(key) != settings.get(key):
                raise ValueError("The filament templates differ. Build a new project in Studio.")
        # Studio stores filament parameters as vectors even for a single material.
        for key, value in profile.items():
            if "gcode" in key or "script" in key or not isinstance(settings.get(key), list):
                continue
            settings[key] = value if isinstance(value, list) else [value]
        settings["filament_settings_id"] = [preset]
        settings["filament_ids"] = [profile["filament_id"]]
        settings["filament_colour"] = [color.upper()]
        settings["filament_multi_colour"] = [color.upper()]
        settings["inherits_group"][1] = ""
        settings["different_settings_to_system"][1] = ""
        changes = _overrides(overrides or {}, settings)
        settings.update(changes)
        mark_overrides(settings, {}, changes)
        return project.save(directory, output, settings)
