"""Cross-check a saved single-filament project against Studio and the AMS."""

from pathlib import Path


def _single(settings, key):
    values = settings.get(key)
    if not isinstance(values, list) or len(values) != 1:
        raise ValueError(f"Expected a single project value for {key}.")
    return values[0]


def _filament_label(settings):
    name = _single(settings, "filament_settings_id")
    return name.split(" @", 1)[0].strip()


def process_report(filename, saved, live):
    settings = saved["settings"]
    if Path(filename).stem != live["project"]:
        raise ValueError("Select the window for this project.")
    expected = {
        "printer_model": settings.get("printer_model"),
        "nozzle_diameter": settings.get("nozzle_diameter"),
        "filament": _filament_label(settings),
    }
    active = {
        "printer_model": live["printer"],
        "nozzle_diameter": live["preset_nozzle_mm"],
        "filament": live["filaments"].get(1, "").removeprefix("* ")
        if len(live["filaments"]) == 1
        else None,
    }
    for key in (
        "layer_height",
        "initial_layer_print_height",
        "wall_loops",
        "sparse_infill_density",
        "initial_layer_speed",
        "initial_layer_infill_speed",
        "inner_wall_speed",
        "outer_wall_speed",
        "top_surface_speed",
    ):
        expected[key] = settings.get(
            "sparse_infill_density_percent" if key == "sparse_infill_density" else key
        )
        active[key] = live["settings"].get(key)
    return {
        "pid": live["pid"],
        "filename": filename,
        "project_revision": saved["revision"],
        "process_revision": live["revision"],
        "slice_status": live["slice_status"],
        **_compare(expected, active),
    }


def _compare(expected, displayed):
    mismatches = {}
    unknown = []
    matched = []
    for key, value in expected.items():
        actual = displayed.get(key)
        if isinstance(value, list):
            if not value or len(set(value)) != 1:
                unknown.append(key)
                continue
            value = value[0]
        if value is None or actual is None:
            unknown.append(key)
        elif value != actual:
            mismatches[key] = {"saved": value, "displayed": actual}
        else:
            matched.append(key)
    return {"matched": matched, "mismatches": mismatches, "unverified": unknown}


def slot_report(saved, slot, material):
    settings = saved["settings"]
    color = _single(settings, "filament_colour").upper()
    if len(color) == 7:
        color += "FF"
    expected = {
        "material": _single(settings, "filament_type"),
        "preset": _filament_label(settings),
        "color": color,
    }
    observed = {"material": material, "preset": slot["preset"], "color": slot["color"].upper()}
    # Studio omits the Bambu brand in the numbered, read-only spool view.
    if slot.get("read_only") and expected["preset"] == f"Bambu {observed['preset']}":
        expected["preset"] = observed["preset"]
    return {
        "pid": slot["pid"],
        "slot": slot["slot"],
        "project_revision": saved["revision"],
        "observed": observed,
        **_compare(expected, observed),
        "print_dialog_mapping_verified": False,
    }
