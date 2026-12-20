"""Verify new Studio project exports from a named local STL."""

import json
import os
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bambu_studio_mcp.builder import _DEFAULT_EXECUTABLE, ProjectBuilder
from bambu_studio_mcp.catalog import Catalog
from bambu_studio_mcp.filaments import UserFilaments

_PRINTER = "Bambu Lab H2C"
_MACHINE = f"{_PRINTER} 0.4 nozzle"
_PROCESS = "Example High Quality"
_FILAMENT = "Generic PLA @Example"
_USER_FILAMENT = "Example PLA Black"


class ProjectBuilderTests(unittest.TestCase):
    def setUp(self):
        location = TemporaryDirectory()
        self.addCleanup(location.cleanup)
        self.root = Path(location.name)
        self.catalog = Catalog(self.root / "installed")
        self.user_directory = self.root / "user-presets"
        filaments = UserFilaments(self.catalog, user_root=self.user_directory)
        self.builder = ProjectBuilder(self.root, self.catalog, filaments)
        (self.root / "cube.stl").write_text(_cube_stl(), encoding="ascii")
        self._preset("machine", "Factory Startup", machine_start_gcode="; factory template")
        self._preset(
            "machine",
            _MACHINE,
            min_layer_height=["0.08"],
            max_layer_height=["0.28"],
            printer_model=_PRINTER,
            nozzle_diameter=["0.4", "0.4"],
            include=["Factory Startup"],
        )
        self._preset("process", "Base Process", layer_height="0.12", sparse_infill_pattern="gyroid")
        self._preset(
            "process",
            _PROCESS,
            inherits="Base Process",
            compatible_printers=[_MACHINE],
            inner_wall_speed=["120", "120"],
        )
        self._preset(
            "filament",
            _FILAMENT,
            compatible_printers=[_MACHINE],
            filament_type=["PLA"],
            nozzle_temperature=["210", "205"],
            nozzle_temperature_range_low=["190"],
            nozzle_temperature_range_high=["230"],
            filament_start_gcode=["; factory filament"],
        )
        self.user_directory.mkdir()
        (self.user_directory / f"{_USER_FILAMENT}.json").write_text(
            json.dumps(
                {
                    "name": _USER_FILAMENT,
                    "from": "User",
                    "inherits": _FILAMENT,
                    "filament_type": ["PLA"],
                    "nozzle_temperature": ["215", "210"],
                    "filament_start_gcode": ["; user code"],
                }
            ),
            encoding="utf-8",
        )

    def _preset(self, kind, name, **settings):
        path = self.root / "installed" / kind / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"name": name, "type": kind, "instantiation": "true", **settings}),
            encoding="utf-8",
        )

    def test_build_uses_resolved_stock_templates_and_only_user_material_settings(self):
        with patch("bambu_studio_mcp.builder._export", side_effect=_fake_export):
            result = self.builder.build(
                "cube.stl",
                "new.3mf",
                _PRINTER,
                0.4,
                _PROCESS,
                _USER_FILAMENT,
                filament_origin="user",
                filament_color="#202020",
                process_settings={
                    "wall_loops": 4,
                    "sparse_infill_density": 100,
                    "inner_wall_speed": 80,
                    "enable_support": False,
                },
                filament_settings={"chamber_temperatures": 0, "textured_plate_temp": 50},
            )
        self.assertEqual(result["sliced_plates"], 0)
        self.assertFalse(any(self.root.glob("studio-build-*")))
        settings = _project_settings(self.root / result["filename"])
        self.assertEqual(settings["machine_start_gcode"], "; factory template")
        self.assertEqual(settings["filament_start_gcode"], ["; factory filament"])
        self.assertEqual(settings["nozzle_temperature"], ["215", "210"])
        self.assertEqual(settings["filament_colour"], ["#202020"])
        process_changes, filament_changes, machine_changes = settings[
            "different_settings_to_system"
        ]
        self.assertIn("wall_loops", process_changes.split(";"))
        self.assertIn("sparse_infill_pattern", process_changes.split(";"))
        self.assertIn("textured_plate_temp", filament_changes.split(";"))
        self.assertEqual(machine_changes, "")
        self.assertEqual(settings["inherits_group"][0], _PROCESS)
        self.assertEqual(settings["wall_loops"], "4")
        self.assertEqual(settings["sparse_infill_density"], "100%")
        self.assertEqual(settings["sparse_infill_pattern"], "alignedrectilinear")
        self.assertEqual(settings["inner_wall_speed"], ["80", "80"])
        self.assertEqual(settings["textured_plate_temp"], ["50"])
        self.assertEqual(settings["chamber_temperatures"], ["0"])

    def test_rejects_unsafe_filenames_and_settings_before_export(self):
        cases = (
            {"source": "../cube.stl"},
            {"source": "cube.3mf"},
            {"source": "NUL.stl"},
            {"output": "C:new.3mf"},
            {"output": "new/gone.3mf"},
            {"process_settings": {"machine_start_gcode": "M84"}},
            {"process_settings": {"wall_loops": True}},
            {"process_settings": {"top_surface_speed": float("nan")}},
            {"process_settings": {"layer_height": 0.3}},
            {"process_settings": {"sparse_infill_density": 100, "sparse_infill_pattern": "gyroid"}},
            {"filament_settings": {"filament_end_gcode": "M84"}},
            {"filament_settings": {"nozzle_temperature": 300}},
            {"filament_color": "green"},
        )
        parameters = {
            "source": "cube.stl",
            "output": "new.3mf",
            "printer": _PRINTER,
            "nozzle": 0.4,
            "process": _PROCESS,
            "filament": _FILAMENT,
        }
        with patch("bambu_studio_mcp.builder._export") as export:
            for case in cases:
                with self.subTest(case=case), self.assertRaises(ValueError):
                    self.builder.build(**(parameters | case))
        export.assert_not_called()

    def test_existing_output_remains_unchanged(self):
        destination = self.root / "new.3mf"
        destination.write_bytes(b"existing project")
        with (
            patch("bambu_studio_mcp.builder._export") as export,
            self.assertRaisesRegex(ValueError, "already uses"),
        ):
            self.builder.build("cube.stl", destination.name, _PRINTER, 0.4, _PROCESS, _FILAMENT)
        export.assert_not_called()
        self.assertEqual(destination.read_bytes(), b"existing project")

    def test_existing_output_created_during_export_remains_unchanged(self):
        destination = self.root / "new.3mf"

        def concurrent_export(executable, staging):
            artifact = _fake_export(executable, staging)
            destination.write_bytes(b"other export")
            return artifact

        with (
            patch("bambu_studio_mcp.builder._export", side_effect=concurrent_export),
            self.assertRaisesRegex(ValueError, "already uses"),
        ):
            self.builder.build("cube.stl", destination.name, _PRINTER, 0.4, _PROCESS, _FILAMENT)
        self.assertEqual(destination.read_bytes(), b"other export")

    def test_rejects_source_with_multiple_filesystem_links(self):
        os.link(self.root / "cube.stl", self.root / "second-link.stl")
        with (
            patch("bambu_studio_mcp.builder._export") as export,
            self.assertRaisesRegex(ValueError, "one filesystem link"),
        ):
            self.builder.build("cube.stl", "new.3mf", _PRINTER, 0.4, _PROCESS, _FILAMENT)
        export.assert_not_called()

    def test_failed_or_changed_export_never_publishes_output(self):
        def incorrect_export(executable, staging):
            artifact = _fake_export(executable, staging)
            settings = _project_settings(artifact)
            settings["wall_loops"] = "2"
            return _write_archive(staging / "incorrect.3mf", settings)

        with (
            patch("bambu_studio_mcp.builder._export", side_effect=incorrect_export),
            self.assertRaisesRegex(ValueError, "retain the selected"),
        ):
            self.builder.build(
                "cube.stl",
                "new.3mf",
                _PRINTER,
                0.4,
                _PROCESS,
                _FILAMENT,
                process_settings={"wall_loops": 4},
            )
        self.assertFalse((self.root / "new.3mf").exists())
        self.assertFalse(any(self.root.glob("studio-build-*")))


@unittest.skipUnless(_DEFAULT_EXECUTABLE.is_file(), "Bambu Studio CLI is unavailable")
class InstalledBuilderTests(unittest.TestCase):
    def test_builds_gcode_free_cube_projects_for_both_supported_printers(self):
        catalog = Catalog()
        with TemporaryDirectory() as location:
            root = Path(location)
            filaments = UserFilaments(catalog, user_root=root / "user-presets")
            builder = ProjectBuilder(root, catalog, filaments)
            (root / "cube.stl").write_text(_cube_stl(), encoding="ascii")
            for model in ("H2C", "A2L"):
                with self.subTest(model=model):
                    printer = f"Bambu Lab {model}"
                    filament = catalog.list_presets(printer, 0.4, "filament", "Generic PLA @")[0]
                    result = builder.build(
                        "cube.stl",
                        f"{model}.3mf",
                        printer,
                        0.4,
                        f"0.12mm High Quality @BBL {model}",
                        filament,
                        process_settings={"wall_loops": 4, "sparse_infill_density": 100},
                        filament_color="#101010",
                    )
                    with zipfile.ZipFile(root / result["filename"]) as project:
                        self.assertIsNone(project.testzip())
                        self.assertFalse(
                            any(name.endswith(".gcode") for name in project.namelist())
                        )
                    settings = _project_settings(root / result["filename"])
                    self.assertEqual(settings["layer_height"], "0.12")
                    self.assertEqual(settings["sparse_infill_density"], "100%")
                    self.assertEqual(settings["filament_colour"], ["#101010"])

    def test_builds_with_a_standalone_user_filament_preset(self):
        catalog = Catalog()
        with TemporaryDirectory() as location:
            root = Path(location)
            user_directory = root / "synthetic-filaments"
            base_directory = user_directory / "base"
            base_directory.mkdir(parents=True)
            (base_directory / f"{_USER_FILAMENT}.json").write_text(
                json.dumps(
                    {
                        "name": _USER_FILAMENT,
                        "from": "User",
                        "inherits": "",
                        "compatible_printers": [_MACHINE],
                        "filament_type": ["PLA"],
                        "nozzle_temperature": ["215", "210", "210"],
                        "textured_plate_temp": ["51"],
                        "filament_start_gcode": ["; never copied from the user profile"],
                    }
                ),
                encoding="utf-8",
            )
            builder = ProjectBuilder(
                root, catalog, UserFilaments(catalog, user_root=user_directory)
            )
            (root / "cube.stl").write_text(_cube_stl(), encoding="ascii")
            result = builder.build(
                "cube.stl",
                "user.3mf",
                _PRINTER,
                0.4,
                "0.12mm High Quality @BBL H2C",
                _USER_FILAMENT,
                filament_origin="user",
                filament_settings={"chamber_temperatures": 0},
            )
            settings = _project_settings(root / result["filename"])
            self.assertEqual(settings["filament_settings_id"], [_USER_FILAMENT])
            self.assertEqual(settings["nozzle_temperature"], ["215", "210", "210"])
            self.assertEqual(settings["textured_plate_temp"], ["51"])
            self.assertEqual(settings["chamber_temperatures"], ["0"])
            self.assertNotIn("never copied", " ".join(settings["filament_start_gcode"]))


def _fake_export(executable, staging):
    machine, process, filament = [
        json.loads((staging / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("machine", "process", "filament")
    ]
    settings = (
        machine
        | process
        | filament
        | {
            "printer_settings_id": machine["name"],
            "print_settings_id": process["name"],
            "filament_settings_id": [filament["name"]],
            "filament_colour": ["#00FF00"],
        }
    )
    return _write_archive(staging / "project.3mf", settings)


def _write_archive(path, settings):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as project:
        project.writestr("[Content_Types].xml", "<Types/>")
        project.writestr("_rels/.rels", "<Relationships/>")
        project.writestr("3D/3dmodel.model", "<model/>")
        project.writestr("Metadata/project_settings.config", json.dumps(settings))
    return path


def _project_settings(path):
    with zipfile.ZipFile(path) as project:
        return json.loads(project.read("Metadata/project_settings.config"))


def _cube_stl():
    vertices = (
        (0, 0, 0),
        (10, 0, 0),
        (10, 10, 0),
        (0, 10, 0),
        (0, 0, 10),
        (10, 0, 10),
        (10, 10, 10),
        (0, 10, 10),
    )
    triangles = (
        (0, 2, 1),
        (0, 3, 2),
        (4, 5, 6),
        (4, 6, 7),
        (0, 1, 5),
        (0, 5, 4),
        (1, 2, 6),
        (1, 6, 5),
        (2, 3, 7),
        (2, 7, 6),
        (3, 0, 4),
        (3, 4, 7),
    )
    facets = []
    for triangle in triangles:
        coordinates = ["    vertex {} {} {}".format(*vertices[vertex]) for vertex in triangle]
        facets.extend(("facet normal 0 0 0", "  outer loop", *coordinates, "  endloop", "endfacet"))
    return "\n".join(("solid cube", *facets, "endsolid cube", ""))
