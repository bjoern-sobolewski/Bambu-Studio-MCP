"""Tests for the installed Studio preset catalog."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from bambu_studio_mcp.catalog import DEFAULT_PRESET_ROOT, Catalog

PRINTER = "Bambu Lab H2C"
MACHINE = f"{PRINTER} 0.4 nozzle"


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)
        self.catalog = Catalog(self.root)

    def write_preset(self, kind, name, *, instantiated=False, folder=None, **fields):
        directory = self.root / kind
        if folder:
            directory /= folder
        directory.mkdir(parents=True, exist_ok=True)
        preset = {"type": kind, "name": name, "instantiation": instantiated, **fields}
        (directory / f"{name}.json").write_text(json.dumps(preset), encoding="utf-8")

    def test_lists_compatible_presets_and_searches_case_insensitively(self):
        self.write_preset("filament", "Base PLA", compatible_printers=[MACHINE])
        self.write_preset("filament", "Zebra PLA", instantiated=True, inherits="Base PLA")
        self.write_preset(
            "filament", "Alpha PLA", instantiated="true", inherits="Base PLA", folder="Vendor"
        )
        self.write_preset(
            "filament",
            "Wrong Nozzle PLA",
            instantiated=True,
            compatible_printers=[f"{PRINTER} 0.2 nozzle"],
        )
        self.write_preset(
            "filament",
            "Wrong Printer PLA",
            instantiated=True,
            compatible_printers=["Bambu Lab A2L 0.4 nozzle"],
        )
        self.assertEqual(
            self.catalog.list_presets(PRINTER, 0.4, "filament", " pla "), ["Alpha PLA", "Zebra PLA"]
        )
        self.assertEqual(
            self.catalog.list_presets(PRINTER, 0.4, "filament", "ZEBRA"), ["Zebra PLA"]
        )
        with self.assertRaises(ValueError):
            self.catalog.describe(PRINTER, 0.4, "filament", "Wrong Nozzle PLA")

    def test_describes_inherited_included_and_overridden_settings(self):
        self.write_preset(
            "filament",
            "Base PLA",
            compatible_printers=[MACHINE],
            filament_type=["PLA"],
            filament_density=["1.24"],
            filament_flow_ratio=["1.0"],
            nozzle_temperature=["205"],
            filament_start_gcode="M117 Start",
        )
        self.write_preset(
            "filament",
            "High Flow",
            filament_flow_ratio=["0.98"],
            nozzle_temperature=["220"],
        )
        self.write_preset(
            "filament",
            "PLA",
            instantiated=True,
            inherits="Base PLA",
            include=["High Flow"],
            nozzle_temperature=["225"],
            asset_path=r"C:\Private\secret.txt",
        )
        details = self.catalog.describe(PRINTER, 0.4, "filament", "PLA")
        self.assertEqual(
            details,
            {
                "name": "PLA",
                "kind": "filament",
                "settings": {
                    "filament_type": ["PLA"],
                    "filament_density": ["1.24"],
                    "filament_flow_ratio": ["0.98"],
                    "nozzle_temperature": ["225"],
                },
            },
        )
        details["settings"]["nozzle_temperature"].append("999")
        current = self.catalog.describe(PRINTER, 0.4, "filament", "PLA")
        self.assertEqual(current["settings"]["nozzle_temperature"], ["225"])

    def test_derives_layer_limits_from_all_extruders(self):
        self.write_preset(
            "machine",
            "Common Machine",
            min_layer_height=["0.08", "0.1"],
            max_layer_height=["0.28", "0.25"],
        )
        self.write_preset("machine", MACHINE, instantiated=True, inherits="Common Machine")
        self.assertEqual(self.catalog.list_presets(PRINTER, 0.4, "machine"), [MACHINE])
        self.assertEqual(self.catalog.layer_limits(PRINTER, 0.4), (0.1, 0.25))

    def test_rejects_missing_or_invalid_layer_limits(self):
        for fields in (
            {},
            {"min_layer_height": ["NaN"], "max_layer_height": ["0.25"]},
            {"min_layer_height": ["0.3"], "max_layer_height": ["0.25"]},
        ):
            with self.subTest(fields=fields):
                self.write_preset("machine", MACHINE, instantiated=True, **fields)
                with self.assertRaisesRegex(ValueError, "layer limits"):
                    Catalog(self.root).layer_limits(PRINTER, 0.4)

    def test_skips_bad_files_and_broken_dependencies(self):
        self.write_preset("process", "Valid", instantiated=True, compatible_printers=[MACHINE])
        self.write_preset(
            "process", "Cyclic", instantiated=True, compatible_printers=[MACHINE], inherits="Cyclic"
        )
        self.write_preset(
            "process",
            "Orphan",
            instantiated=True,
            compatible_printers=[MACHINE],
            inherits="Missing",
        )
        (self.root / "process" / "bad.json").write_text("{", encoding="utf-8")
        (self.root / "process" / "array.json").write_text("[]", encoding="utf-8")
        (self.root / "process" / "encoding.json").write_bytes(b"\xff")
        self.assertEqual(self.catalog.list_presets(PRINTER, 0.4, "process"), ["Valid"])
        for name in ("Cyclic", "Orphan", r"..\process\Valid.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.catalog.describe(PRINTER, 0.4, "process", name)

    def test_rejects_invalid_inputs(self):
        calls = (
            ("Other Printer", 0.4, "machine", ""),
            (PRINTER, 0.5, "machine", ""),
            (PRINTER, "0.4", "machine", ""),
            (PRINTER, 0.4, "gcode", ""),
            (PRINTER, 0.4, "machine", None),
        )
        for args in calls:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.catalog.list_presets(*args)


@unittest.skipUnless(
    (DEFAULT_PRESET_ROOT / "machine").is_dir(), "Bambu Studio profiles are unavailable"
)
class InstalledCatalogTests(unittest.TestCase):
    def test_h2c_presets_expose_installed_settings(self):
        catalog = Catalog()
        process = "0.20mm Standard @BBL H2C"
        filament = "Bambu PLA Basic @BBL H2C"
        self.assertIn(process, catalog.list_presets(PRINTER, 0.4, "process"))
        self.assertIn(filament, catalog.list_presets(PRINTER, 0.4, "filament", "pla basic"))
        self.assertEqual(
            float(catalog.describe(PRINTER, 0.4, "process", process)["settings"]["layer_height"]),
            0.2,
        )
        self.assertIn(
            "PLA", catalog.describe(PRINTER, 0.4, "filament", filament)["settings"]["filament_type"]
        )
        self.assertEqual(catalog.layer_limits(PRINTER, 0.4), (0.08, 0.28))


if __name__ == "__main__":
    unittest.main()
