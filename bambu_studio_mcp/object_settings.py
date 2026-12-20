"""Bambu project palette and local object/part overrides."""

import re
from xml.etree import ElementTree as ET

from .builder import _process_overrides
from .geometry import _value

# Only values in the local process override whitelist can be written into model settings.
LOCAL_KEYS = frozenset(
    [
        "wall_loops",
        "top_shell_layers",
        "bottom_shell_layers",
        "top_shell_thickness",
        "bottom_shell_thickness",
        "sparse_infill_density",
        "sparse_infill_pattern",
        "seam_position",
        "wall_generator",
        "outer_wall_speed",
        "inner_wall_speed",
        "top_surface_speed",
        "sparse_infill_speed",
        "internal_solid_infill_speed",
        "bridge_speed",
        "gap_infill_speed",
        "line_width",
        "enable_support",
        "support_style",
        "support_type",
        "support_threshold_angle",
        "support_on_build_plate_only",
    ]
)

# Non-prefixed vector settings owned by the filament preset in Studio 2.9.
_MATERIAL_KEYS = frozenset(
    [
        "activate_air_filtration",
        "additional_cooling_fan_speed",
        "additional_fan_full_speed_layer",
        "chamber_temperatures",
        "circle_compensation_speed",
        "close_additional_fan_first_x_layers",
        "close_fan_the_first_x_layers",
        "close_optional_fan_first_x_layers",
        "complete_print_exhaust_fan_speed",
        "cooling_perimeter_transition_distance",
        "cooling_slowdown_logic",
        "counter_coef_1",
        "counter_coef_2",
        "counter_coef_3",
        "counter_limit_max",
        "counter_limit_min",
        "default_filament_colour",
        "diameter_limit",
        "during_print_exhaust_fan_speed",
        "enable_overhang_bridge_fan",
        "enable_pressure_advance",
        "fan_cooling_layer_time",
        "fan_max_speed",
        "fan_min_speed",
        "fins_extrude_safe_temp",
        "first_x_layer_fan_speed",
        "first_x_layer_optional_fan_speed",
        "first_x_layer_part_fan_speed",
        "full_fan_speed_layer",
        "hole_coef_1",
        "hole_coef_2",
        "hole_coef_3",
        "hole_limit_max",
        "hole_limit_min",
        "impact_strength_z",
        "ironing_fan_speed",
        "long_retractions_when_ec",
        "min_temperature_when_ec",
        "no_slow_down_for_cooling_on_outwalls",
        "nozzle_temperature",
        "nozzle_temperature_initial_layer",
        "nozzle_temperature_range_high",
        "nozzle_temperature_range_low",
        "optional_cooling_fan_speed",
        "optional_fan_full_speed_layer",
        "overhang_fan_speed",
        "overhang_fan_threshold",
        "overhang_threshold_participating_cooling",
        "override_process_overhang_speed",
        "pre_start_fan_time",
        "pressure_advance",
        "reduce_fan_stop_start_freq",
        "required_nozzle_HRC",
        "retraction_distances_when_ec",
        "slow_down_for_layer_cooling",
        "slow_down_layer_time",
        "slow_down_min_speed",
        "temperature_vitrification",
        "volumetric_speed_coefficients",
    ]
)


def set_field(node, key, value):
    fields = [child for child in node.findall("metadata") if child.get("key") == key]
    if len(fields) > 1:
        raise ValueError(f"Duplicate metadata for {key}.")
    if fields:
        if value is None:
            node.remove(fields[0])
        else:
            fields[0].set("value", str(value))
    elif value is not None:
        field = ET.Element("metadata", key=key, value=str(value))
        node.insert(0, field)


def _extend_material(settings, colors):
    if (
        len(settings["filament_type"]) != 1
        or settings.get("filament_is_mixed", ["0"]) != ["0"]
        or settings.get("filament_map_mode", "Auto For Flush") == "Manual"
    ):
        raise ValueError("Adding slots needs one unmixed filament and automatic nozzle grouping.")
    count = 1 + len(colors)
    for key, values in settings.items():
        if not isinstance(values, list):
            continue
        if key in {"inherits_group", "different_settings_to_system"}:
            if len(values) != 3:
                raise ValueError("Unexpected preset group layout.")
            settings[key] = [values[0], *([values[1]] * count), values[2]]
        elif key == "filament_self_index":
            settings[key] = [str(index) for index in range(1, count + 1) for _ in values]
        elif key.startswith("filament_") or key in _MATERIAL_KEYS or "_plate_temp" in key:
            settings[key] = values * count
    settings["filament_colour"][1:] = [color.upper() for color in colors]
    # Let Studio recalculate purge volumes for the expanded palette.
    for key in ("flush_volumes_matrix", "flush_volumes_vector"):
        settings.pop(key, None)


def palette(settings):
    materials = settings.get("filament_type", [])
    colors = settings.get("filament_colour", [""] * len(materials))
    if (
        not isinstance(materials, list)
        or not isinstance(colors, list)
        or not 1 <= len(materials) <= 32
        or len(colors) != len(materials)
    ):
        raise ValueError("Expected 1 to 32 project filaments with matching colors.")
    return [
        {"slot": number, "material": str(kind)[:40], "color": str(color)[:9]}
        for number, (kind, color) in enumerate(zip(materials, colors), 1)
    ]


def recolor(project, settings, edit):
    slots = palette(settings)
    if edit.slot > len(slots) or "filament_colour" not in settings:
        raise ValueError("Choose an existing project filament slot.")
    if any(_value(plate, "locked") == "true" for plate in project.plates.values()):
        raise ValueError("Unlock all plates before changing a project-wide color.")
    settings["filament_colour"][edit.slot - 1] = edit.color.upper()
    if edit.add_colors:
        if any(_value(p, "filament_map_mode") == "Manual" for p in project.plates.values()):
            raise ValueError("Adding slots requires automatic plate grouping.")
        _extend_material(settings, edit.add_colors)
        for plate in project.plates.values():
            for key in ("filament_maps", "filament_volume_maps"):
                set_field(plate, key, None)
    return {"palette": palette(settings), "check_purge_volumes": True}


def validate_slot(settings, slot):
    if not 0 <= slot <= len(settings["filament_type"]):
        raise ValueError("Choose a filament from the project palette.")


def local_settings(node):
    return {
        entry.get("key"): entry.get("value", "")[:64]
        for entry in node.findall("metadata")
        if entry.get("key") in LOCAL_KEYS
    }


def _overrides(node, changes, settings):
    invalid = set(changes) - LOCAL_KEYS
    if invalid:
        raise ValueError(f"Unsupported local settings: {sorted(invalid)}.")
    if node.tag == "part" and any("support" in key for key in changes):
        raise ValueError("Set support options on the whole object.")
    inherited = {
        key: settings.get(key) for key in ("sparse_infill_density", "sparse_infill_pattern")
    }
    existing = local_settings(node)
    for key, value in changes.items():
        if value is None:
            set_field(node, key, None)
            existing.pop(key, None)
    updates = {key: value for key, value in changes.items() if value is not None}
    if updates:
        encoded = _process_overrides(updates, {**inherited, **existing}, (0, 1))
        for key, value in encoded.items():
            set_field(node, key, value)


def update_properties(node, item, settings, edit):
    if not any(
        value is not None
        for value in (edit.name, edit.printable, edit.filament, edit.role, edit.settings)
    ):
        raise ValueError("Specify a property to set.")
    if edit.name is not None:
        if not edit.name.strip() or re.search(r"[\x00-\x1f]", edit.name):
            raise ValueError("Choose a nonempty display name without control characters.")
        set_field(node, "name", edit.name.strip())
    if edit.role is not None:
        if node.tag != "part":
            raise ValueError("Only parts have a role.")
        node.set("subtype", edit.role)
    if edit.printable is not None:
        if node.tag != "object":
            raise ValueError("Printable applies to a whole instance.")
        item.set("printable", str(int(edit.printable)))
    if edit.filament is not None:
        validate_slot(settings, edit.filament)
        if node.tag == "object" and edit.filament == 0:
            raise ValueError("Use a one-based slot on objects. Only parts inherit.")
        if edit.filament and node.get("subtype", "normal_part") not in {
            "normal_part",
            "modifier_part",
        }:
            raise ValueError("Only solids and modifiers can be assigned a filament.")
        set_field(node, "extruder", edit.filament)
        if node.tag == "object":
            for part in node.findall("part"):
                if part.get("subtype", "normal_part") == "normal_part":
                    set_field(part, "extruder", 0)
    if edit.settings is not None:
        _overrides(node, edit.settings, settings)
