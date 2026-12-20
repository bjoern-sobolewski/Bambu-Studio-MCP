"""Local Bambu Studio filament presets and file-free preset creation."""

import csv
import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import win32event

from .catalog import SETTING_KEYS, Catalog

# The desktop integration targets Studio 2.9.2.65.
PRESET_VERSION = "2.9.2.65"
PRESET_FIELDS = SETTING_KEYS["filament"]
BED_TYPES = ("cool", "eng", "hot", "supertack", "textured")
NUMERIC_SETTINGS = {
    "filament_density": (0.1, 10, 3),
    "filament_flow_ratio": (0.5, 1.5, 3),
    "filament_retraction_length": (0, 3, 2),
    "filament_max_volumetric_speed": (0.1, 100, 2),
    "nozzle_temperature": (1, 350, 0),
    "nozzle_temperature_initial_layer": (1, 350, 0),
    "fan_min_speed": (0, 100, 0),
    "fan_max_speed": (0, 100, 0),
    "chamber_temperatures": (0, 60, 0),
    **{
        f"{plate}_plate_temp{suffix}": (0, 120, 0)
        for plate in BED_TYPES
        for suffix in ("", "_initial_layer")
    },
}


class UserFilaments:
    """Edit offline presets while Studio is closed and inspect user presets on disk."""

    def __init__(
        self,
        catalog: Catalog,
        user_root: Path | None = None,
        backup_root: Path | None = None,
    ):
        self._catalog = catalog
        self._studio_user_root = (
            Path(os.environ.get("APPDATA", Path.home())) / "BambuStudio" / "user"
        )
        self._local_root = user_root or self._studio_user_root / "default" / "filament"
        self._discover_accounts = user_root is None
        self._backup_root = backup_root or (
            Path(os.environ.get("LOCALAPPDATA", Path.home()))
            / "BambuStudioMCP"
            / "filament-backups"
        )

    def list_presets(self, printer: str, nozzle: float, search: str = "") -> list[str]:
        self._catalog.list_presets(printer, nozzle, "filament")
        if not isinstance(search, str):
            raise ValueError("Preset search must be a string.")
        names = []
        for paths in self._paths_by_name().values():
            if len(paths) != 1 or search.strip().casefold() not in paths[0].stem.casefold():
                continue
            try:
                self._describe_path(printer, nozzle, paths[0])
            except ValueError:
                continue
            names.append(paths[0].stem)
        return sorted(names, key=str.casefold)

    def describe(self, printer: str, nozzle: float, name: str) -> dict:
        return self._describe_path(printer, nozzle, self._find_path(name))

    def build_preset(
        self, printer: str, nozzle: float, name: str, base: str, settings: dict
    ) -> dict:
        """Build a Studio-format JSON object with a compatible installed preset as its base."""
        _validate_name(name)
        installed = self._catalog.list_presets(printer, nozzle, "filament")
        if name.casefold() in {item.casefold() for item in installed}:
            raise ValueError("A built-in filament preset already uses this name.")
        base_settings = self._catalog.describe(printer, nozzle, "filament", base)["settings"]
        preset = {
            "from": "User",
            "name": name,
            "inherits": base,
            "version": PRESET_VERSION,
            "filament_settings_id": [name],
            "compatible_printers": [f"{printer} {nozzle:g} nozzle"],
        }
        if variants := base_settings.get("filament_extruder_variant"):
            preset["filament_extruder_variant"] = variants
        return {**preset, **_overrides(settings, base_settings)}

    def create(
        self,
        printer: str,
        nozzle: float,
        name: str,
        base: str,
        settings: dict,
        preview: bool = True,
    ) -> dict:
        _validate_preview(preview)
        preset = self.build_preset(printer, nozzle, name, base, settings)
        path = self._local_root / f"{name}.json"
        payload = _encode(preset)
        with _lock_edits():
            if (
                self._paths_by_name().get(name.casefold())
                or os.path.lexists(path)
                or _has_sync_sidecar(path)
            ):
                raise ValueError("A user filament preset already uses this name.")
            if not preview:
                _require_studio_closed()
                _ensure_directory(self._local_root)
                _write_preset(path, payload, create=True)
        return {"name": name, "base": base, "revision": _revision(payload), "preview": preview}

    def update(
        self,
        printer: str,
        nozzle: float,
        name: str,
        revision: str,
        settings: dict,
        preview: bool = True,
    ) -> dict:
        _validate_preview(preview)
        if not settings:
            raise ValueError("Supply at least one filament setting to update.")
        with _lock_edits():
            path, preset, _, details = self._editable_preset(printer, nozzle, name, revision)
            overrides = _overrides(settings, details["settings"])
            payload = _encode({**preset, **overrides})
            if not preview:
                _require_studio_closed()
                _check_revision(path, revision)
                _write_preset(path, payload, create=False)
        return {
            "name": path.stem,
            "revision": _revision(payload),
            "preview": preview,
            "overrides": overrides,
        }

    def delete(
        self, printer: str, nozzle: float, name: str, revision: str, preview: bool = True
    ) -> dict:
        _validate_preview(preview)
        with _lock_edits():
            path, _, original, _ = self._editable_preset(printer, nozzle, name, revision)
            _check_dependents(path)
            result = {"name": path.stem, "revision": revision, "preview": preview}
            if not preview:
                _require_studio_closed()
                self._prepare_backup_directory()
                backup = self._backup_root / f"{uuid4().hex}.json"
                _write_preset(backup, original, create=True)
                _check_revision(path, revision)
                path.unlink()
                result["backup"] = backup.name
        return result

    def _describe_path(self, printer: str, nozzle: float, path: Path) -> dict:
        preset, original = _read_preset(path)
        effective = self._settings_for(printer, nozzle, path, preset, frozenset())
        return {
            "name": path.stem,
            "base": preset["inherits"],
            "settings": effective,
            "revision": _revision(original),
            "editable": path.parent == self._local_root and not _has_sync_sidecar(path),
        }

    def _settings_for(
        self,
        printer: str,
        nozzle: float,
        path: Path,
        preset: dict,
        ancestors: frozenset[Path],
    ) -> dict:
        self._catalog.list_presets(printer, nozzle, "filament")
        if path in ancestors or len(ancestors) >= 16:
            raise ValueError("The filament preset inheritance chain is invalid.")
        base = preset.get("inherits")
        machine = f"{printer} {nozzle:g} nozzle"
        compatible = preset.get("compatible_printers")
        if (compatible is not None or base == "") and (
            not isinstance(compatible, list) or machine not in compatible
        ):
            raise ValueError(
                "The filament preset is incompatible with the selected printer and nozzle."
            )
        settings = {key: preset[key] for key in PRESET_FIELDS if _is_studio_value(preset.get(key))}
        if base == "":
            return settings
        _validate_name(base)
        # Installed base presets take precedence over user filenames with the same name.
        try:
            inherited = self._catalog.describe(printer, nozzle, "filament", base)["settings"]
        except ValueError:
            base_path = path.with_name(f"{base}.json")
            if not base_path.is_file() and path.parent.name != "base":
                base_path = path.parent / "base" / base_path.name
            base_preset, _ = _read_preset(base_path)
            inherited = self._settings_for(
                printer, nozzle, base_path, base_preset, ancestors | {path}
            )
        return {**inherited, **settings}

    def _editable_preset(self, printer: str, nozzle: float, name: str, revision: str) -> tuple:
        path = self._find_path(name)
        details = self._describe_path(printer, nozzle, path)
        if not details["editable"]:
            raise ValueError(
                "This preset is managed by a Studio account or saved by Studio as a base preset. Use Studio to edit it."
            )
        preset, original = _check_revision(path, revision)
        if details["revision"] != revision:
            raise ValueError("The filament preset changed. Read it again before editing.")
        return path, preset, original, details

    def _find_path(self, name: str) -> Path:
        _validate_name(name)
        matches = self._paths_by_name().get(name.casefold(), [])
        if len(matches) != 1:
            raise ValueError("Expected one user filament preset with this name.")
        return matches[0]

    def _paths_by_name(self) -> dict[str, list[Path]]:
        roots = [self._local_root]
        if self._discover_accounts and self._studio_user_root.is_dir():
            roots.extend(
                path / "filament"
                for path in self._studio_user_root.iterdir()
                if path.name.isdecimal() and path.is_dir() and path.resolve() == path.absolute()
            )
        # Studio keeps fully resolved user material definitions under filament/base.
        names = {}
        for root in roots + [root / "base" for root in roots]:
            if not root.is_dir() or root.resolve() != root.absolute():
                continue
            for path in root.glob("*.json"):
                names.setdefault(path.stem.casefold(), []).append(path)
        return names

    def _prepare_backup_directory(self):
        backup = self._backup_root.resolve()
        studio_root = self._studio_user_root.parent.resolve()
        if backup.is_relative_to(studio_root) or backup.is_relative_to(self._local_root.resolve()):
            raise ValueError("The filament backup folder must be outside Bambu Studio.")
        _ensure_directory(self._backup_root)


def _validate_name(name: object):
    if (
        not isinstance(name, str)
        or not name
        or len(name.encode("utf-16-le", errors="surrogatepass")) > 240
        or name != name.strip()
        or name.endswith(".")
        or os.path.isreserved(name)
        or any(character in name for character in "/\\")
        or any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in name)
    ):
        raise ValueError("Use a valid Windows filename for the filament preset name.")


def _validate_preview(preview: bool):
    if type(preview) is not bool:
        raise ValueError("Preview must be true or false.")


def _overrides(changes: dict, current: dict) -> dict[str, list[str]]:
    if not isinstance(changes, dict):
        raise ValueError("Filament settings must be an object.")
    overrides = {}
    for key, value in changes.items():
        if key not in NUMERIC_SETTINGS:
            raise ValueError(f"{key!r} is not an editable filament setting.")
        low, high, decimals = NUMERIC_SETTINGS[key]
        original = current.get(key)
        count = len(original) if isinstance(original, list) and original else 1
        values = value if isinstance(value, list) else [value] * count
        if len(values) != count:
            raise ValueError(f"{key!r} requires {count} value(s).")
        if any(
            type(item) not in (int, float)
            or not low <= item <= high
            or round(item, decimals) != item
            for item in values
        ):
            raise ValueError(
                f"{key!r} requires numbers from {low} to {high}, with up to {decimals} decimal places."
            )
        if key.startswith("nozzle_temperature"):
            _validate_nozzle_temperatures(values, current)
        overrides[key] = [str(int(item)) if decimals == 0 else str(item) for item in values]
    return overrides


def _validate_nozzle_temperatures(values: list[float], current: dict):
    lows = current.get("nozzle_temperature_range_low", [])
    highs = current.get("nozzle_temperature_range_high", [])
    if not isinstance(lows, list) or not isinstance(highs, list) or not lows or not highs:
        return
    try:
        limits = [
            (float(lows[min(index, len(lows) - 1)]), float(highs[min(index, len(highs) - 1)]))
            for index in range(len(values))
        ]
    except (ValueError, TypeError, OverflowError):
        raise ValueError("The inherited filament nozzle temperature range is invalid.") from None
    if any(not low <= value <= high for value, (low, high) in zip(values, limits)):
        raise ValueError("Nozzle temperature is outside the inherited filament temperature range.")


def _is_studio_value(value: object) -> bool:
    values = value if isinstance(value, list) else [value]
    return all(
        isinstance(item, (str, bool, int)) or (isinstance(item, float) and isfinite(item))
        for item in values
    )


def _read_preset(path: Path) -> tuple[dict, bytes]:
    try:
        if (
            not path.is_file()
            or path.resolve() != path.absolute()
            or path.stat().st_size > 1_000_000
        ):
            raise ValueError
        original = path.read_bytes()
        preset = json.loads(original.decode("utf-8-sig"))
        if (
            not isinstance(preset, dict)
            or preset.get("from") != "User"
            or preset.get("name") != path.stem
        ):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise ValueError("The user filament preset is unavailable or malformed.") from None
    return preset, original


def _check_dependents(path: Path):
    for sibling in path.parent.glob("*.json"):
        if sibling == path:
            continue
        try:
            preset, _ = _read_preset(sibling)
        except ValueError:
            continue
        base = preset.get("inherits")
        if isinstance(base, str) and base.casefold() == path.stem.casefold():
            raise ValueError("Another user filament preset inherits from this preset.")


def _revision(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _check_revision(path: Path, revision: str) -> tuple[dict, bytes]:
    preset, original = _read_preset(path)
    if revision != _revision(original):
        raise ValueError("The filament preset changed. Read it again before editing.")
    if _has_sync_sidecar(path):
        raise ValueError("This preset is managed by a Studio account. Use Studio to edit it.")
    return preset, original


def _has_sync_sidecar(path: Path) -> bool:
    return os.path.lexists(path.with_suffix(".info"))


def _encode(preset: dict) -> bytes:
    return (json.dumps(preset, ensure_ascii=False, allow_nan=False, indent=4) + "\n").encode(
        "utf-8"
    )


def _ensure_directory(path: Path):
    if path.resolve() != path.absolute():
        raise ValueError("The filament preset folder cannot use a filesystem redirect.")
    path.mkdir(parents=True, exist_ok=True)


def _write_preset(path: Path, payload: bytes, *, create: bool):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if create:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    except FileExistsError:
        raise ValueError("A user filament preset already uses this name.") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def _lock_edits():
    # Separate MCP clients can start separate server processes in the same Windows session.
    mutex = win32event.CreateMutex(None, False, r"Local\BambuStudioMCPFilamentEdits")
    try:
        result = win32event.WaitForSingleObject(mutex, 5000)
        if result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise ValueError("Another filament preset edit is in progress. Try again shortly.")
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def _require_studio_closed():
    tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
    try:
        result = subprocess.run(
            [str(tasklist), "/FI", "IMAGENAME eq bambu-studio.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Could not verify that Bambu Studio is closed.") from None
    if any(
        row and row[0].casefold() == "bambu-studio.exe"
        for row in csv.reader(result.stdout.splitlines())
    ):
        raise ValueError("Close Bambu Studio before modifying its local filament presets.")
