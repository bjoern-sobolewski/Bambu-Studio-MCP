"""Exercise filament preset creation and mutations against temporary storage."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bambu_studio_mcp.catalog import Catalog
from bambu_studio_mcp.filaments import UserFilaments

PRINTER = "Bambu Lab H2C"
MACHINE = f"{PRINTER} 0.4 nozzle"
BASE = "Fixture PLA @BBL H2C"
NAME = "Local Type A"


class UserFilamentTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.user_root = folder / "local" / "filament"
        self.backup_root = folder / "backups"
        self.preset_path = self.user_root / f"{NAME}.json"
        presets = folder / "system" / "filament"
        presets.mkdir(parents=True)
        base = {
            "name": BASE,
            "type": "filament",
            "instantiation": "true",
            "compatible_printers": [MACHINE],
            "filament_type": ["PLA"],
            "filament_extruder_variant": ["Standard", "High Flow"],
            "filament_flow_ratio": ["1", "1"],
            "filament_density": ["1.24"],
            "nozzle_temperature": ["215", "225"],
            "nozzle_temperature_range_low": ["190"],
            "nozzle_temperature_range_high": ["240"],
            "filament_start_gcode": "fixture command",
        }
        (presets / "fixture.json").write_text(json.dumps(base), encoding="utf-8")
        self.filaments = UserFilaments(Catalog(presets.parent), self.user_root, self.backup_root)
        studio_closed = patch("bambu_studio_mcp.filaments._require_studio_closed")
        self.check_studio_closed = studio_closed.start()
        self.addCleanup(studio_closed.stop)

    def test_build_and_preview_do_not_touch_files(self):
        preset = self.filaments.build_preset(
            PRINTER,
            0.4,
            NAME,
            BASE,
            {"nozzle_temperature": 220, "filament_density": 1.25},
        )
        self.assertEqual(preset["from"], "User")
        self.assertEqual(preset["inherits"], BASE)
        self.assertEqual(preset["compatible_printers"], [MACHINE])
        self.assertEqual(preset["filament_settings_id"], [NAME])
        self.assertEqual(preset["filament_extruder_variant"], ["Standard", "High Flow"])
        self.assertEqual(preset["nozzle_temperature"], ["220", "220"])
        self.assertEqual(preset["filament_density"], ["1.25"])
        self.assertNotIn("filament_start_gcode", preset)
        self.assertTrue(self.filaments.create(PRINTER, 0.4, NAME, BASE, {})["preview"])
        self.assertFalse(self.user_root.exists())
        self.assertFalse(self.backup_root.exists())
        self.check_studio_closed.assert_not_called()

    def test_creates_reads_updates_and_backs_up_filament(self):
        created = self.filaments.create(
            PRINTER, 0.4, NAME, BASE, {"nozzle_temperature": 220}, preview=False
        )
        self.assertEqual(self.filaments.list_presets(PRINTER, 0.4, "type a"), [NAME])
        self.assertEqual(self.filaments.list_presets(PRINTER, 0.2), [])
        read = self.filaments.describe(PRINTER, 0.4, NAME)
        self.assertTrue(read["editable"])
        self.assertEqual(read["revision"], created["revision"])
        self.assertEqual(read["settings"]["filament_type"], ["PLA"])
        self.assertEqual(read["settings"]["nozzle_temperature"], ["220", "220"])
        original = self.preset_path.read_bytes()
        changes = {"filament_flow_ratio": [0.98, 1.05]}
        planned = self.filaments.update(PRINTER, 0.4, NAME, read["revision"], changes)
        self.assertEqual(self.preset_path.read_bytes(), original)
        updated = self.filaments.update(
            PRINTER, 0.4, NAME, read["revision"], changes, preview=False
        )
        self.assertEqual(updated["revision"], planned["revision"])
        read = self.filaments.describe(PRINTER, 0.4, NAME)
        self.assertEqual(read["settings"]["filament_flow_ratio"], ["0.98", "1.05"])
        self.assertEqual(read["settings"]["nozzle_temperature"], ["220", "220"])
        most_recent = self.preset_path.read_bytes()
        self.assertTrue(self.filaments.delete(PRINTER, 0.4, NAME, read["revision"])["preview"])
        self.assertFalse(self.backup_root.exists())
        deleted = self.filaments.delete(PRINTER, 0.4, NAME, read["revision"], preview=False)
        self.assertFalse(self.preset_path.exists())
        self.assertEqual((self.backup_root / deleted["backup"]).read_bytes(), most_recent)

    def test_rejects_stale_revision_or_duplicate_and_preserves_bytes(self):
        revision = self.filaments.create(PRINTER, 0.4, NAME, BASE, {}, preview=False)["revision"]
        self.preset_path.write_bytes(self.preset_path.read_bytes() + b"\n")
        original = self.preset_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "changed"):
            self.filaments.update(
                PRINTER, 0.4, NAME, revision, {"nozzle_temperature": 220}, preview=False
            )
        with self.assertRaisesRegex(ValueError, "changed"):
            self.filaments.delete(PRINTER, 0.4, NAME, revision, preview=False)
        with self.assertRaisesRegex(ValueError, "already uses"):
            self.filaments.create(PRINTER, 0.4, NAME.lower(), BASE, {}, preview=False)
        self.assertEqual(self.preset_path.read_bytes(), original)
        self.assertFalse(self.backup_root.exists())

    def test_inherits_from_existing_local_presets_and_protects_the_parent(self):
        revision = self.filaments.create(PRINTER, 0.4, NAME, BASE, {}, preview=False)["revision"]
        child = "Child PLA"
        child_path = self.user_root / f"{child}.json"
        child_path.write_text(
            json.dumps(
                {
                    "from": "User",
                    "name": child,
                    "inherits": NAME,
                    "filament_density": ["1.28"],
                }
            ),
            encoding="utf-8",
        )
        read = self.filaments.describe(PRINTER, 0.4, child)
        self.assertEqual(read["settings"]["filament_type"], ["PLA"])
        self.assertEqual(read["settings"]["filament_density"], ["1.28"])
        with self.assertRaisesRegex(ValueError, "inherits from this preset"):
            self.filaments.delete(PRINTER, 0.4, NAME, revision, preview=False)
        self.assertTrue(self.preset_path.exists())
        self.assertFalse(self.backup_root.exists())

    def test_reads_resolved_account_base_presets_and_their_children(self):
        appdata = self.user_root.parent.parent / "appdata"
        account_filaments = appdata / "BambuStudio" / "user" / "123" / "filament"
        base_directory = account_filaments / "base"
        base_directory.mkdir(parents=True)
        resolved = "Resolved Nylon"
        resolved_path = base_directory / f"{resolved}.json"
        resolved_path.write_text(
            json.dumps(
                {
                    "from": "User",
                    "name": resolved,
                    "inherits": "",
                    "compatible_printers": [MACHINE],
                    "filament_type": ["PA"],
                    "chamber_temperatures": ["60"],
                    "filament_start_gcode": ["fixture"],
                }
            ),
            encoding="utf-8",
        )
        child = "Custom Nylon"
        (account_filaments / f"{child}.json").write_text(
            json.dumps(
                {
                    "from": "User",
                    "name": child,
                    "inherits": resolved,
                    "chamber_temperatures": ["52"],
                }
            ),
            encoding="utf-8",
        )
        with patch.dict("os.environ", {"APPDATA": str(appdata)}):
            filaments = UserFilaments(Catalog(appdata / "unused"), backup_root=self.backup_root)
        self.assertEqual(filaments.list_presets(PRINTER, 0.4), [child, resolved])
        self.assertEqual(filaments.list_presets(PRINTER, 0.2), [])
        details = filaments.describe(PRINTER, 0.4, resolved)
        self.assertEqual(details["base"], "")
        self.assertFalse(details["editable"])
        self.assertEqual(
            details["settings"], {"filament_type": ["PA"], "chamber_temperatures": ["60"]}
        )
        derived = filaments.describe(PRINTER, 0.4, child)
        self.assertEqual(derived["settings"]["filament_type"], ["PA"])
        self.assertEqual(derived["settings"]["chamber_temperatures"], ["52"])
        for name, revision in ((resolved, details["revision"]), (child, derived["revision"])):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "managed by a Studio account"),
            ):
                filaments.delete(PRINTER, 0.4, name, revision, preview=False)
        self.assertTrue(resolved_path.exists())
        self.assertFalse(self.backup_root.exists())

    def test_accepts_integer_chamber_temperatures_from_zero_to_sixty(self):
        for temperature in (0, 60):
            with self.subTest(temperature=temperature):
                preset = self.filaments.build_preset(
                    PRINTER,
                    0.4,
                    NAME,
                    BASE,
                    {"chamber_temperatures": temperature},
                )
                self.assertEqual(preset["chamber_temperatures"], [str(temperature)])
        for temperature in (-1, 25.5, 61):
            with self.subTest(temperature=temperature), self.assertRaises(ValueError):
                self.filaments.build_preset(
                    PRINTER, 0.4, NAME, BASE, {"chamber_temperatures": temperature}
                )

    def test_blocks_editing_sync_managed_files(self):
        revision = self.filaments.create(PRINTER, 0.4, NAME, BASE, {}, preview=False)["revision"]
        self.preset_path.with_suffix(".info").write_bytes(b"not read by this tool")
        self.assertFalse(self.filaments.describe(PRINTER, 0.4, NAME)["editable"])
        with self.assertRaisesRegex(ValueError, "managed by a Studio account"):
            self.filaments.delete(PRINTER, 0.4, NAME, revision, preview=False)
        self.assertTrue(self.preset_path.exists())
        self.assertFalse(self.backup_root.exists())

    def test_studio_must_be_closed_for_writes(self):
        self.check_studio_closed.side_effect = ValueError("Close Bambu Studio")
        with self.assertRaisesRegex(ValueError, "Close Bambu Studio"):
            self.filaments.create(PRINTER, 0.4, NAME, BASE, {}, preview=False)
        self.assertFalse(self.user_root.exists())

    def test_rejects_invalid_names_and_numeric_overrides(self):
        for name in (r"..\escaped", "COM1", "name:stream", "name."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.filaments.build_preset(PRINTER, 0.4, name, BASE, {})
        for changes in (
            {"filament_start_gcode": "bad command"},
            {"filament_retraction_length": -0.1},
            {"filament_retraction_length": 3.1},
            {"nozzle_temperature": [220]},
            {"nozzle_temperature": 280},
            {"nozzle_temperature": 210.5},
            {"filament_flow_ratio": True},
            {"filament_density": float("nan")},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.filaments.build_preset(PRINTER, 0.4, NAME, BASE, changes)
        self.assertFalse(self.user_root.exists())


if __name__ == "__main__":
    unittest.main()
