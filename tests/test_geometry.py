"""Geometry edits against synthetic nested Bambu 3MF projects."""

import hashlib
import json
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

from bambu_studio_mcp.geometry import (
    CORE,
    MODEL,
    MODEL_SETTINGS,
    PRODUCTION,
    PROJECT_SETTINGS,
    add_stl,
    arrange_plate,
    export_stl,
    horizontal_overhangs,
    list_instances,
    remove_instance,
    transform_instance,
)
from bambu_studio_mcp.placements import Placement, edit_placements, list_parts
from bambu_studio_mcp.projects import configure, set_project_filament


class GeometryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project_path = self.root / "input.3mf"
        self.write_project()

    def write_project(
        self,
        *,
        assembly="",
        repeated=False,
        component_path="/3D/Objects/object_1.model",
        exclude=None,
        cutter=False,
        bad_index=False,
        locked=False,
    ):
        extra_component = (
            f'<component objectid="3" p:path="{component_path}" transform="1 0 0 0 1 0 0 0 1 50 0 0"/>'
            if cutter
            else ""
        )
        extra_part = (
            '<part id="3" subtype="negative_part"><metadata key="name" value="Corners"/></part>'
            if cutter
            else ""
        )
        main = f'''<model xmlns="{CORE}" xmlns:p="{PRODUCTION}" unit="millimeter" requiredextensions="p">
            <resources><object id="2"><components><component objectid="1" p:path="{component_path}"
            transform="1 0 0 0 1 0 0 0 1 2 0 0" />{extra_component}</components></object></resources>
            <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 10 20 0" />
            {'<item objectid="2" />' if repeated else ""}</build></model>'''
        mesh = f'''<model xmlns="{CORE}" unit="millimeter"><resources><object id="1"><mesh>
          <vertices><vertex x="0" y="0" z="0"/><vertex x="4" y="0" z="0"/><vertex x="0" y="2" z="0"/></vertices>
          <triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources><build/></model>'''
        if cutter:
            duplicate = mesh[mesh.index("<object ") : mesh.index("</resources>")].replace(
                'id="1"', 'id="3"'
            )
            mesh = mesh.replace("</resources>", duplicate + "</resources>")
        if bad_index:
            mesh = mesh.replace('v3="2"', 'v3="99"')
        rows = "".join(
            f'''<model_instance><metadata key="object_id" value="2"/>
           <metadata key="instance_id" value="{index}"/></model_instance>'''
            for index in range(2 if repeated else 1)
        )
        config = f"""<config><object id="2"><metadata key="name" value="Test triangle"/>
            <part id="1" subtype="normal_part"><metadata key="matrix" value="1 0 0 2 0 1 0 0 0 0 1 0 0 0 0 1"/></part>{extra_part}</object>
            <plate><metadata key="plater_id" value="1"/><metadata key="gcode_file" value="Metadata/plate_1.gcode"/>
            <metadata key="locked" value="{str(locked).lower()}"/>
            {rows}</plate><assemble>{assembly}</assemble></config>"""
        relationships = """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            <Relationship Target="/3D/3dmodel.model" Id="model"/>
            <Relationship Target="/Metadata/plate_1.png" Id="preview"/></Relationships>"""
        with ZipFile(self.project_path, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("_rels/.rels", relationships)
            archive.writestr(MODEL, main)
            archive.writestr("3D/Objects/object_1.model", mesh)
            archive.writestr(MODEL_SETTINGS, config)
            archive.writestr(
                PROJECT_SETTINGS,
                json.dumps(
                    {
                        "printer_model": "Example",
                        "nozzle_diameter": ["0.4", "0.4"],
                        "filament_type": ["PLA"],
                        "filament_retraction_length": ["nil", "nil", "nil"],
                        "filament_settings_id": ["Generic PLA"],
                        "print_settings_id": "Standard",
                        "inherits_group": ["", "", ""],
                        "different_settings_to_system": ["wall_loops", "", ""],
                        "machine_start_gcode": "factory start",
                        "machine_end_gcode": "factory end",
                        "filament_start_gcode": ["factory filament"],
                        "filament_end_gcode": [""],
                        "printable_area": ["0x0", "40x0", "40x40", "0x40"],
                        "bed_exclude_area": exclude or [],
                    }
                ),
            )
            archive.writestr("Metadata/plate_1.gcode", "fixture")
            archive.writestr("Metadata/plate_1.gcode.md5", "fixture")
            archive.writestr("Metadata/plate_1.png", "fixture")
            archive.writestr("Metadata/slice_info.config", "fixture")

    @patch("bambu_studio_mcp.placements.MAX_MODEL_BYTES", 1)
    def test_position_lookup_skips_mesh_but_bounds_validate_triangle_indices(self):
        self.write_project(bad_index=True)
        part = list_parts(self.root, "input.3mf", 0)["parts"][0]
        self.assertEqual(part["world_position"], [12, 20, 0])
        with self.assertRaisesRegex(ValueError, "vertex index"):
            list_parts(self.root, "input.3mf", 0, True)

    @patch("bambu_studio_mcp.placements.MAX_MODEL_BYTES", 1)
    def test_cutter_is_inspectable_but_excluded_from_solid_envelope(self):
        self.write_project(cutter=True)
        report = list_parts(self.root, "input.3mf", 0, True)
        cutter = report["parts"][1]
        self.assertEqual(cutter["subtype"], "negative_part")
        self.assertEqual(cutter["world_bounds"], ([60, 20, 0], [64, 22, 0]))
        self.assertEqual(
            list_instances(self.root, "input.3mf")[0]["bounds"], ([12, 20, 0], [16, 22, 0])
        )
        edit_placements(
            self.root,
            "input.3mf",
            "copy.3mf",
            report["revision"],
            [
                Placement(
                    instance=0, part_id=3, space="local", position=[1, 0, 0], subtype="normal_part"
                )
            ],
        )
        self.assertEqual(
            list_instances(self.root, "copy.3mf")[0]["bounds"], ([11, 20, 0], [16, 22, 0])
        )

    def test_world_targets_follow_final_scaled_rotated_parent_in_one_save(self):
        report = list_parts(self.root, "input.3mf", 0)
        edits = [
            Placement(instance=0, part_id=1, position=[4, 26, 2]),
            Placement(instance=0, position=[10, 20, 1], rotation=[0, 0, 90], scale=[2, 3, 1]),
        ]
        edit_placements(self.root, "input.3mf", "copy.3mf", report["revision"], edits)
        part = list_parts(self.root, "copy.3mf", 0)["parts"][0]
        for actual, expected in zip(part["world_position"], [4, 26, 2]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(part["local_position"], [3, 2, 1])
        self.assertEqual(
            report["revision"], hashlib.sha256(self.project_path.read_bytes()).hexdigest()
        )
        with ZipFile(self.root / "copy.3mf") as archive:
            self.assertNotIn("Metadata/plate_1.gcode", archive.namelist())
            self.assertIn(b"1 0 0 2 0 1 0 0 0 0 1 0 0 0 0 1", archive.read(MODEL_SETTINGS))

    def test_batch_refuses_stale_duplicate_locked_or_shared_edits_without_output(self):
        edit = Placement(instance=0, part_id=1, position=[1, 2, 3])
        for options, reason in [
            ({}, "changed"),
            ({}, "unique"),
            ({"locked": True}, "locked"),
            ({"repeated": True}, "shared"),
        ]:
            self.write_project(**options)
            revision = list_parts(self.root, "input.3mf", 0)["revision"]
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                edit_placements(
                    self.root,
                    "input.3mf",
                    "copy.3mf",
                    "stale" if reason == "changed" else revision,
                    [edit, edit] if reason == "unique" else [edit],
                )
            self.assertFalse((self.root / "copy.3mf").exists())

    def test_placements_in_a_relative_project_folder(self):
        from bambu_studio_mcp import operations

        with patch.object(operations, "projects_folder", return_value=self.root.parent):
            report = operations.list_parts("input.3mf", 0, folder=self.root.name)
            self.assertEqual(report["position"], [10, 20, 0])
            for name in ("../outside", str(self.root), "C:outside", "NUL"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "relative"):
                    operations.list_parts("input.3mf", 0, folder=name)

    def test_support_settings_preserve_assembly_placement(self):
        self.write_project(assembly='<assemble_item object_id="2" instance_id="0" offset="1 2 3"/>')
        catalog = Mock()
        catalog.layer_limits.return_value = (0.08, 0.28)
        revision = hashlib.sha256(self.project_path.read_bytes()).hexdigest()
        process = {
            "enable_wrapping_detection": True,
            "enable_prime_tower": True,
            "enable_support": True,
            "support_top_z_distance": 0.18,
        }
        configure(
            self.root,
            catalog,
            "input.3mf",
            "supported.3mf",
            revision,
            process,
            None,
            None,
            None,
            None,
        )
        with ZipFile(self.root / "supported.3mf") as archive:
            settings = json.loads(archive.read(PROJECT_SETTINGS))
            self.assertIn(b'offset="1 2 3"', archive.read(MODEL_SETTINGS))
            self.assertEqual(settings["enable_wrapping_detection"], "1")
            self.assertEqual(settings["enable_support"], "1")
            self.assertIn("enable_wrapping_detection", settings["different_settings_to_system"][0])

    def test_project_filament_retraction_overrides_each_variant_without_a_tower(self):
        catalog = Mock()
        catalog.layer_limits.return_value = (0.08, 0.28)
        configure(
            self.root,
            catalog,
            "input.3mf",
            "towerless.3mf",
            hashlib.sha256(self.project_path.read_bytes()).hexdigest(),
            {"enable_prime_tower": False, "enable_wrapping_detection": False},
            {"filament_retraction_length": 1.0},
            None,
            None,
            None,
        )
        with ZipFile(self.root / "towerless.3mf") as archive:
            settings = json.loads(archive.read(PROJECT_SETTINGS))
        self.assertEqual(settings["filament_retraction_length"], ["1.0"] * 3)
        self.assertEqual(settings["different_settings_to_system"][1], "filament_retraction_length")
        self.assertEqual(settings["enable_prime_tower"], "0")
        self.assertEqual(settings["enable_wrapping_detection"], "0")

    def test_configuration_rejects_stale_revision_and_preserves_templates(self):
        catalog = Mock()
        catalog.layer_limits.return_value = (0.08, 0.28)
        revision = hashlib.sha256(self.project_path.read_bytes()).hexdigest()

        def edit(token, process):
            return configure(
                self.root,
                catalog,
                "input.3mf",
                "changed.3mf",
                token,
                process,
                {"textured_plate_temp": 55},
                "Textured PEI Plate",
                "#161616",
                2,
            )

        with self.assertRaisesRegex(ValueError, "changed"):
            edit("stale", {})
        for key in ("machine_start_gcode", "machine_end_gcode", "filament_start_gcode"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                edit(revision, {key: "override"})
        edit(revision, {"layer_height": 0.16})
        with ZipFile(self.root / "changed.3mf") as archive:
            settings = json.loads(archive.read(PROJECT_SETTINGS))
        self.assertEqual(
            settings["different_settings_to_system"],
            ["layer_height;wall_loops", "textured_plate_temp", ""],
        )
        self.assertEqual(settings["filament_map"], ["2"])
        self.assertEqual(settings["machine_start_gcode"], "factory start")
        self.assertEqual(settings["machine_end_gcode"], "factory end")
        self.assertEqual(hashlib.sha256(self.project_path.read_bytes()).hexdigest(), revision)

    def test_switching_presets_requires_matching_filament_templates_and_drops_old_slice(self):
        builder = Mock()
        profile = {
            "filament_id": "Example",
            "filament_type": ["PA"],
            "filament_start_gcode": ["other"],
            "filament_end_gcode": [""],
        }
        builder.filament_preset.return_value = profile
        revision = hashlib.sha256(self.project_path.read_bytes()).hexdigest()

        def assign():
            return set_project_filament(
                self.root,
                builder,
                "input.3mf",
                "changed.3mf",
                revision,
                "Generic PA",
                "stock",
                "#112233",
                None,
            )

        with self.assertRaisesRegex(ValueError, "templates"):
            assign()
        profile["filament_start_gcode"] = ["factory filament"]
        assign()
        with ZipFile(self.root / "changed.3mf") as archive:
            self.assertNotIn("Metadata/plate_1.gcode", archive.namelist())
            settings = json.loads(archive.read(PROJECT_SETTINGS))
        self.assertEqual(settings["filament_type"], ["PA"])
        self.assertEqual(settings["filament_settings_id"], ["Generic PA"])
        self.assertEqual(settings["filament_start_gcode"], ["factory filament"])
        self.assertEqual(settings["different_settings_to_system"][0], "wall_loops")

    def test_horizontal_overhangs_distinguish_raised_downward_faces_from_the_bed(self):
        for name, height, angle, count in (
            ("bed", 0, 180, 0),
            ("top", 1, 0, 0),
            ("ledge", 1, 180, 1),
        ):
            with self.subTest(name=name):
                output = f"{name}.3mf"
                transform_instance(
                    self.root,
                    "input.3mf",
                    output,
                    0,
                    position=[2, 4, height],
                    rotation=[angle, 0, 0],
                )
                report = horizontal_overhangs(self.root, output, 0)
                self.assertEqual(report["total_levels"], count)
                if count:
                    self.assertAlmostEqual(report["levels"][0]["area_mm2"], 4)
                    self.assertEqual(report["levels"][0]["height_mm"], 1)

    def test_reads_nested_components_and_transforms_the_instance(self):
        original = self.project_path.read_bytes()
        instance = list_instances(self.root, "input.3mf")[0]
        self.assertEqual(instance["bounds"], ([12, 20, 0], [16, 22, 0]))
        result = transform_instance(
            self.root,
            "input.3mf",
            "edited.3mf",
            0,
            position=[2, 4, 6],
            rotation=[0, 0, 90],
            scale=[2, 3, 1],
        )
        self.assertEqual(result, {"output": "edited.3mf", "requires_slice": True})
        edited = list_instances(self.root, "edited.3mf")[0]
        self.assertEqual(edited["position"], [2, 4, 6])
        self.assertAlmostEqual(edited["bounds"][0][0], -4)
        self.assertAlmostEqual(edited["bounds"][0][1], 8)
        self.assertAlmostEqual(edited["bounds"][1][0], 2)
        self.assertAlmostEqual(edited["bounds"][1][1], 16)
        self.assertEqual(self.project_path.read_bytes(), original)
        with ZipFile(self.root / "edited.3mf") as archive:
            self.assertNotIn("Metadata/slice_info.config", archive.namelist())
            self.assertNotIn("Metadata/plate_1.gcode", archive.namelist())
            self.assertNotIn("Metadata/plate_1.gcode.md5", archive.namelist())
            self.assertNotIn("Metadata/plate_1.png", archive.namelist())
            self.assertNotIn(b"plate_1.png", archive.read("_rels/.rels"))
            self.assertNotIn(b"plate_1.gcode", archive.read(MODEL_SETTINGS))

    def test_removes_one_instance_of_a_shared_object(self):
        self.write_project(repeated=True)
        remove_instance(self.root, "input.3mf", "removed.3mf", 0)
        instances = list_instances(self.root, "removed.3mf")
        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0]["bounds"], ([2, 0, 0], [6, 2, 0]))

    def test_exports_and_reimports_binary_stl(self):
        result = export_stl(self.root, "input.3mf", "triangle.stl", 0)
        self.assertEqual(result["triangles"], 1)
        payload = (self.root / "triangle.stl").read_bytes()
        self.assertEqual(len(payload), 134)
        self.assertEqual(struct.unpack_from("<I", payload, 80), (1,))
        add_stl(self.root, "input.3mf", "added.3mf", "triangle.stl", position=[1, 2, 3])
        added = list_instances(self.root, "added.3mf")
        self.assertEqual(len(added), 2)
        self.assertEqual(added[1]["bounds"], ([13, 22, 3], [17, 24, 3]))
        with ZipFile(self.root / "added.3mf") as archive:
            self.assertIn(
                b'Target="/3D/Objects/object_3.model"', archive.read("3D/_rels/3dmodel.model.rels")
            )

    def test_arranges_using_sizes_and_rectangular_exclusion_zone(self):
        self.write_project(repeated=True, exclude=["0x0", "10x0", "10x10", "0x10"])
        arrange_plate(self.root, "input.3mf", "arranged.3mf", spacing=2)
        first, second = list_instances(self.root, "arranged.3mf")
        self.assertEqual(first["bounds"], ([12, 2, 0], [16, 4, 0]))
        self.assertEqual(second["bounds"], ([18, 2, 0], [22, 4, 0]))
        with self.assertRaisesRegex(ValueError, "do not fit"):
            arrange_plate(self.root, "input.3mf", "failed.3mf", spacing=30)
        self.assertFalse((self.root / "failed.3mf").exists())

    def test_rejects_bad_component_paths_and_output_overwrites(self):
        with self.assertRaisesRegex(ValueError, "already exists"):
            transform_instance(self.root, "input.3mf", "INPUT.3MF", 0, position=[0, 0, 0])
        with self.assertRaisesRegex(ValueError, "single .3mf filename"):
            remove_instance(self.root, "input.3mf", "../escaped.3mf", 0)
        self.write_project(component_path="/3D/Objects/../object_1.model")
        with self.assertRaisesRegex(ValueError, "component path"):
            export_stl(self.root, "input.3mf", "failed.stl", 0)
        self.assertFalse((self.root / "failed.stl").exists())
        self.assertEqual(list(self.root.iterdir()), [self.project_path])

    def test_rejects_nonbinary_stl_and_out_of_range_instance(self):
        (self.root / "triangle.stl").write_text("solid triangle", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "binary header"):
            add_stl(self.root, "input.3mf", "added.3mf", "triangle.stl")
        with self.assertRaisesRegex(ValueError, "outside the build list"):
            export_stl(self.root, "input.3mf", "failed.stl", -1)
        self.assertFalse((self.root / "added.3mf").exists())
        self.assertFalse((self.root / "failed.stl").exists())


if __name__ == "__main__":
    unittest.main()
