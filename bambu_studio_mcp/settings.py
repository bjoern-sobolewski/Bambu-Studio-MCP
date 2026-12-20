"""Editable numeric process settings for Bambu Studio."""

from math import isfinite
from typing import TypeGuard

_FIXED_RANGES = {
    "raft_layers": (0, 10, 0, "layers"),
    "skirt_loops": (0, 20, 0, "loops"),
    "skirt_height": (1, 20, 0, "layers"),
    "skirt_distance": (0, 50, 2, "mm"),
    "brim_width": (0, 30, 2, "mm"),
    "brim_object_gap": (0, 2, 2, "mm"),
    "wall_loops": (1, 15, 0, "loops"),
    "top_shell_layers": (0, 20, 0, "layers"),
    "bottom_shell_layers": (0, 20, 0, "layers"),
    "top_shell_thickness": (0, 10, 3, "mm"),
    "bottom_shell_thickness": (0, 10, 3, "mm"),
    "sparse_infill_density": (0, 100, 1, "%"),
    "outer_wall_speed": (1, 500, 1, "mm/s"),
    "inner_wall_speed": (1, 500, 1, "mm/s"),
    "top_surface_speed": (1, 500, 1, "mm/s"),
    "initial_layer_speed": (1, 500, 1, "mm/s"),
    "initial_layer_infill_speed": (1, 500, 1, "mm/s"),
    "ironing_speed": (1, 500, 1, "mm/s"),
    "ironing_flow": (0, 100, 1, "%"),
    "ironing_spacing": (0.01, 2, 3, "mm"),
    "ironing_inset": (0, 10, 3, "mm"),
}


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and isfinite(value))


def editable_ranges(layer_limits: tuple[float, float]) -> dict[str, dict]:
    """Return value bounds, decimal precision, and units for supported settings."""
    minimum_height, maximum_height = layer_limits
    if (
        not _is_finite_number(minimum_height)
        or not _is_finite_number(maximum_height)
        or not 0 <= minimum_height <= maximum_height
    ):
        raise ValueError("Invalid layer height limits.")
    ranges = {
        "layer_height": (minimum_height, maximum_height, 3, "mm"),
        "initial_layer_print_height": (minimum_height, maximum_height, 3, "mm"),
        **_FIXED_RANGES,
    }
    return {
        name: {"min": minimum, "max": maximum, "decimals": decimals, "unit": unit}
        for name, (minimum, maximum, decimals, unit) in ranges.items()
    }


def plan_changes(
    current: dict[str, float],
    changes: dict[str, object],
    layer_limits: tuple[float, float],
) -> dict[str, dict]:
    """Validate all requested changes and return the differences for visible fields."""
    if not isinstance(changes, dict):
        raise ValueError("Changes must be an object.")

    ranges = editable_ranges(layer_limits)
    planned_changes = {}
    for name, desired_value in changes.items():
        if name not in ranges:
            raise ValueError(f"{name!r} is not an editable setting.")
        if name not in current:
            raise ValueError(f"{name!r} is not visible in Bambu Studio.")
        if not _is_finite_number(desired_value):
            raise ValueError(f"{name!r} must be a finite number.")

        bounds = ranges[name]
        minimum, maximum = bounds["min"], bounds["max"]
        if not minimum <= desired_value <= maximum:
            raise ValueError(f"{name!r} must be between {minimum} and {maximum}.")
        decimals = bounds["decimals"]
        if round(desired_value, decimals) != desired_value:
            raise ValueError(f"{name!r} allows at most {decimals} decimal places.")

        if current[name] != desired_value:
            planned_changes[name] = {"before": current[name], "after": desired_value}
    return planned_changes
