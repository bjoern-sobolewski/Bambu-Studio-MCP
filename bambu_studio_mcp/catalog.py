"""Read-only catalog of the system presets bundled with Bambu Studio."""

import json
from copy import deepcopy
from math import isfinite
from pathlib import Path

DEFAULT_PRESET_ROOT = Path(r"C:\Program Files\Bambu Studio\resources\profiles\BBL")
PRINTERS = ("Bambu Lab H2C", "Bambu Lab A2L")
NOZZLES = (0.2, 0.4, 0.6, 0.8)
PROFILE_FIELDS = ("type", "instantiation", "inherits", "include", "compatible_printers")

# Keep the public settings limited to fields that describe printing behavior.
SETTING_KEYS = {
    "process": (
        "layer_height",
        "initial_layer_print_height",
        "line_width",
        "wall_loops",
        "wall_generator",
        "top_shell_layers",
        "bottom_shell_layers",
        "sparse_infill_density",
        "sparse_infill_pattern",
        "enable_support",
        "support_type",
        "support_style",
        "support_threshold_angle",
        "brim_type",
        "brim_width",
        "seam_position",
        "outer_wall_speed",
        "inner_wall_speed",
        "sparse_infill_speed",
        "top_surface_speed",
        "initial_layer_speed",
        "travel_speed",
    ),
    "filament": (
        "chamber_temperatures",
        "filament_extruder_variant",
        "filament_type",
        "filament_vendor",
        "filament_density",
        "filament_diameter",
        "filament_flow_ratio",
        "filament_retraction_length",
        "filament_max_volumetric_speed",
        "nozzle_temperature",
        "nozzle_temperature_initial_layer",
        "nozzle_temperature_range_low",
        "nozzle_temperature_range_high",
        "hot_plate_temp",
        "hot_plate_temp_initial_layer",
        "textured_plate_temp",
        "textured_plate_temp_initial_layer",
        "cool_plate_temp",
        "cool_plate_temp_initial_layer",
        "eng_plate_temp",
        "eng_plate_temp_initial_layer",
        "supertack_plate_temp",
        "supertack_plate_temp_initial_layer",
        "fan_min_speed",
        "fan_max_speed",
        "filament_is_support",
    ),
    "machine": (
        "printer_model",
        "printer_variant",
        "nozzle_diameter",
        "printable_area",
        "printable_height",
        "min_layer_height",
        "max_layer_height",
        "default_print_profile",
        "default_filament_profile",
        "machine_max_speed_x",
        "machine_max_speed_y",
        "machine_max_speed_z",
        "support_chamber_temp_control",
    ),
}


class Catalog:
    """Lazily load installed presets by kind and interpret their compatibility."""

    def __init__(self, root: Path = DEFAULT_PRESET_ROOT):
        self._root = root
        self._presets_by_kind: dict[str, dict[str, dict]] = {}

    def list_presets(self, printer: str, nozzle: float, kind: str, search: str = "") -> list[str]:
        machine = self._machine_name(printer, nozzle)
        if not isinstance(search, str):
            raise ValueError("Preset search must be a string.")
        presets = self._presets(kind)
        query = search.strip().casefold()
        return sorted(
            (
                name
                for name in presets
                if query in name.casefold()
                and self._compatible_preset(presets, kind, machine, name) is not None
            ),
            key=str.casefold,
        )

    def describe(self, printer: str, nozzle: float, kind: str, name: str) -> dict:
        machine = self._machine_name(printer, nozzle)
        if not isinstance(name, str) or not name:
            raise ValueError("Preset name must be a non-empty string.")
        presets = self._presets(kind)
        preset = self._compatible_preset(presets, kind, machine, name)
        if preset is None:
            raise ValueError("Preset is unavailable for the selected printer and nozzle.")
        settings = {
            key: value
            for key in SETTING_KEYS[kind]
            if (value := preset.get(key)) is not None and _is_setting_value(value)
        }
        return {"name": name, "kind": kind, "settings": deepcopy(settings)}

    def installed_template(self, printer: str, nozzle: float, kind: str, name: str) -> dict:
        """Resolve the entire stock template locally, including scripts omitted by describe()."""
        self.describe(printer, nozzle, kind, name)
        directory = self._root / kind
        presets = {}
        for path in directory.rglob("*.json"):
            if path.resolve() != path.absolute():
                continue
            try:
                preset = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError):
                continue
            if isinstance(preset, dict) and isinstance(preset.get("name"), str):
                presets[preset["name"]] = preset
        resolved = _resolve_preset(presets, name, frozenset())
        if resolved is None:
            raise ValueError("Could not resolve the selected installed preset.")
        resolved.pop("include", None)
        resolved.update(inherits="", type=kind)
        return resolved

    def layer_limits(self, printer: str, nozzle: float) -> tuple[float, float]:
        machine = self._machine_name(printer, nozzle)
        settings = self.describe(printer, nozzle, "machine", machine)["settings"]
        try:
            minimum = max(_layer_heights(settings["min_layer_height"]))
            maximum = min(_layer_heights(settings["max_layer_height"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("The machine preset has invalid or missing layer limits.") from None
        if maximum < minimum:
            raise ValueError("The machine preset has conflicting layer limits.")
        return minimum, maximum

    @staticmethod
    def _machine_name(printer: str, nozzle: float) -> str:
        if printer not in PRINTERS:
            raise ValueError("Printer must be Bambu Lab H2C or Bambu Lab A2L.")
        if not isinstance(nozzle, (int, float)) or nozzle not in NOZZLES:
            raise ValueError("Nozzle diameter must be 0.2, 0.4, 0.6 or 0.8 mm.")
        return f"{printer} {nozzle:g} nozzle"

    def _presets(self, kind: str) -> dict[str, dict]:
        if not isinstance(kind, str) or kind not in SETTING_KEYS:
            raise ValueError("Preset kind must be process, filament or machine.")
        if kind not in self._presets_by_kind:
            presets = {}
            for path in (self._root / kind).rglob("*.json"):
                try:
                    preset = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, RecursionError):
                    continue
                if not isinstance(preset, dict) or preset.get("type") not in (kind, None):
                    continue
                name = preset.get("name")
                if isinstance(name, str) and name:
                    presets[name] = {
                        field: preset[field]
                        for field in PROFILE_FIELDS + SETTING_KEYS[kind]
                        if field in preset
                    }
            self._presets_by_kind[kind] = presets
        return self._presets_by_kind[kind]

    @staticmethod
    def _compatible_preset(
        presets: dict[str, dict], kind: str, machine: str, name: str
    ) -> dict | None:
        preset = presets.get(name)
        if not preset or preset.get("type") != kind:
            return None
        instantiated = preset.get("instantiation")
        if instantiated is not True and instantiated != "true":
            return None
        if kind == "machine" and name != machine:
            return None
        compatible = preset.get("compatible_printers")
        if (
            kind != "machine"
            and compatible is not None
            and not _matches_machine(compatible, machine)
        ):
            return None
        resolved = _resolve_preset(presets, name, frozenset())
        if resolved is None or kind == "machine":
            return resolved
        if _matches_machine(resolved.get("compatible_printers"), machine):
            return resolved
        return None


def _resolve_preset(presets: dict[str, dict], name: str, ancestors: frozenset[str]) -> dict | None:
    if name not in presets or name in ancestors or len(ancestors) >= 64:
        return None
    preset = presets[name]
    parent = preset.get("inherits", "")
    includes = preset.get("include", [])
    if not isinstance(parent, str) or not isinstance(includes, list):
        return None
    references = ([parent] if parent else []) + includes
    resolved = {}
    for reference in references:
        if not isinstance(reference, str):
            return None
        dependency = _resolve_preset(presets, reference, ancestors | {name})
        if dependency is None:
            return None
        resolved.update(dependency)
    resolved.update(preset)
    return resolved


def _matches_machine(compatible: object, machine: str) -> bool:
    return isinstance(compatible, list) and machine in compatible


def _is_setting_value(value: object) -> bool:
    values = value if isinstance(value, list) else [value]
    return all(
        isfinite(item) if isinstance(item, float) else isinstance(item, (bool, int, str))
        for item in values
    )


def _layer_heights(value: object) -> list[float]:
    values = value if isinstance(value, list) else [value]
    heights = []
    for item in values:
        if isinstance(item, bool):
            raise ValueError("Layer heights must be numeric values.")
        height = float(item)
        if not isfinite(height) or height <= 0:
            raise ValueError("Layer heights must be positive finite values.")
        heights.append(height)
    return heights
