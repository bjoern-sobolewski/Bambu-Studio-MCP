"""Exercise the same typed JSON contracts as the stdio tools, using small 3MF files."""

import hashlib
import json
import os
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from bambu_studio_mcp.cli import invoke
from bambu_studio_mcp.geometry import CORE, MODEL, MODEL_SETTINGS, PRODUCTION, PROJECT_SETTINGS
from bambu_studio_mcp.operations import inspect_objects

MESH = "3D/Objects/part.model"
VERTICES = (
    (0, 0, 0),
    (10, 0, 0),
    (10, 10, 0),
    (0, 10, 0),
    (0, 0, 10),
    (10, 0, 10),
    (10, 10, 10),
    (0, 10, 10),
)
FACES = (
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


def write_cube(path, *, locked=False, assembly="", shells=1):
    points = "".join(
        f'<vertex x="{x + offset * 20}" y="{y}" z="{z}"/>'
        for offset in range(shells)
        for x, y, z in VERTICES
    )
    triangles = "".join(
        f'<triangle v1="{a + offset * 8}" v2="{b + offset * 8}" v3="{c + offset * 8}"/>'
        for offset in range(shells)
        for a, b, c in FACES
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("_rels/.rels", "<Relationships/>")
        archive.writestr(
            MODEL,
            f"""<model xmlns="{CORE}" xmlns:p="{PRODUCTION}"><resources>
            <object id="2"><components><component objectid="1" p:path="/{MESH}"/></components></object></resources>
            <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 10 20 0"/></build></model>""",
        )
        archive.writestr(
            MESH,
            f"""<model xmlns="{CORE}"><resources><object id="1"><mesh>
            <vertices>{points}</vertices><triangles>{triangles}</triangles>
            </mesh></object></resources><build/></model>""",
        )
        archive.writestr(
            MODEL_SETTINGS,
            f"""<config><object id="2">
          <metadata key="name" value="Test cube"/><metadata key="extruder" value="1"/>
          <metadata face_count="{12 * shells}"/><part id="1" subtype="normal_part"><metadata key="name" value="Cube"/>
          <mesh_stat face_count="{12 * shells}"/></part></object>
          <plate><metadata key="plater_id" value="1"/><metadata key="locked" value="{str(locked).lower()}"/>
          <model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/>
          <metadata key="identify_id" value="5"/></model_instance></plate><assemble>{assembly}</assemble></config>""",
        )
        archive.writestr(
            PROJECT_SETTINGS,
            json.dumps(
                {
                    "filament_type": ["PLA"],
                    "filament_colour": ["#FFFFFF"],
                    "filament_settings_id": ["Generic PLA"],
                    "filament_self_index": ["1", "1"],
                    "nozzle_temperature": ["215", "220"],
                    "machine_start_gcode": "preserve",
                    "filament_start_gcode": ["template"],
                    "inherits_group": ["process", "base", "machine"],
                    "enable_prime_tower": "1",
                    "wipe_tower_x": ["10"],
                    "wipe_tower_y": ["20"],
                    "prime_tower_width": "35",
                    "printable_area": ["0x0", "250x0", "250x250", "0x250"],
                }
            ),
        )
        archive.writestr("Metadata/plate_1.gcode", "stale")


class ObjectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BAMBU_PROJECTS=str(self.root)))
        self.source = self.root / "cube.3mf"
        write_cube(self.source)

    def edit(self, *edits, output="out.3mf", source="cube.3mf", revision=None):
        return invoke(
            "edit_objects",
            {
                "source": source,
                "revision": revision or inspect_objects(source)["revision"],
                "output": output,
                "edits": list(edits),
            },
        )

    def test_preview_commit_and_local_override_reset(self):
        edits = [
            {
                "op": "set",
                "instance": 0,
                "name": "Body",
                "settings": {"wall_loops": 4, "sparse_infill_density": 100},
            },
            {"op": "transform", "instance": 0, "offset": [1, 2, 3]},
            {"op": "tower", "plate": 1, "x": 90, "y": 110},
        ]
        original = self.source.read_bytes()
        preview = self.edit(*edits, output=None)
        self.assertTrue(preview["preview"])
        self.assertEqual(preview["results"][1]["origin"], [11, 22, 3])
        self.assertEqual(list(self.root.iterdir()), [self.source])
        result = self.edit(*edits)
        self.assertEqual(result["results"], preview["results"])
        self.assertEqual(self.source.read_bytes(), original)
        report = inspect_objects("out.3mf")
        self.assertEqual(result["revision"], report["revision"])
        self.assertEqual(report["instances"][0]["settings"]["sparse_infill_density"], "100%")
        self.assertEqual(report["towers"][0]["anchor"], [90, 110])
        with ZipFile(self.root / "out.3mf") as archive:
            self.assertNotIn("Metadata/plate_1.gcode", archive.namelist())
        self.edit(
            {"op": "set", "instance": 0, "settings": {"wall_loops": None}},
            source="out.3mf",
            output="reset.3mf",
            revision=result["revision"],
        )
        self.assertNotIn("wall_loops", inspect_objects("reset.3mf")["instances"][0]["settings"])

    def test_cut_two_colors_and_paint_world_top_with_third(self):
        self.edit(
            {"op": "palette", "slot": 1, "color": "#121212", "add_colors": ["#00ffff", "#ff00ff"]},
            {"op": "split", "instance": 0, "part_id": 1, "normal": [0, 0, 1], "distance": 6},
            {"op": "set", "instance": 0, "part_id": 3, "filament": 2},
            {
                "op": "paint",
                "instance": 0,
                "part_id": 1,
                "channel": "color",
                "value": 3,
                "normal": [0, 0, 1],
            },
        )
        report = inspect_objects("out.3mf", instance=0, bounds=True)
        top, bottom = report["parts"]
        self.assertEqual(top["bounds"], ([10, 20, 6], [20, 30, 10]))
        self.assertEqual(bottom["bounds"], ([10, 20, 0], [20, 30, 6]))
        self.assertEqual(bottom["effective_filament"], 2)
        self.assertEqual(report["palette"][2]["color"], "#FF00FF")
        with ZipFile(self.root / "out.3mf") as archive:
            settings = json.loads(archive.read(PROJECT_SETTINGS))
            self.assertEqual(settings["filament_self_index"], ["1", "1", "2", "2", "3", "3"])
            self.assertEqual(settings["nozzle_temperature"], ["215", "220"] * 3)
            self.assertEqual(settings["machine_start_gcode"], "preserve")
            self.assertEqual(
                settings["inherits_group"], ["process", "base", "base", "base", "machine"]
            )
            self.assertEqual(archive.read(MESH).count(b'paint_color="0C"'), 2)

    def test_shell_split_preserves_annotations_and_paged_world_placement(self):
        write_cube(self.source, shells=2)
        original = inspect_objects("cube.3mf", instance=0, analyze_mesh=True)
        self.assertEqual(original["parts"][0]["mesh"]["shells"], 2)
        self.edit(
            {
                "op": "paint",
                "instance": 0,
                "part_id": 1,
                "channel": "supports",
                "value": 2,
                "box": [[30, 20, 0], [40, 30, 10]],
            },
            {"op": "split", "instance": 0, "part_id": 1, "into": "objects"},
        )
        first = inspect_objects("out.3mf", limit=1)
        self.assertEqual(first["next_offset"], 1)
        second = inspect_objects("out.3mf", instance=1, analyze_mesh=True)["parts"][0]["mesh"]
        self.assertEqual(second["painted_faces"], {"supports": 12})
        self.assertEqual(second["shells"], 1)
        last = inspect_objects("out.3mf", limit=1, offset=1, bounds=True)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["instances"][0]["bounds"], ([30, 20, 0], [40, 30, 10]))
        with ZipFile(self.root / "out.3mf") as archive:
            self.assertNotIn(b"paint_supports", archive.read(MESH))
            self.assertEqual(
                archive.read("3D/Objects/mcp_3.model").count(b'paint_supports="8"'), 12
            )

    def test_paint_on_duplicate_is_independent_and_erasable(self):
        self.edit(
            {"op": "duplicate", "instance": 0, "offset": [20, 0, 0]},
            {
                "op": "paint",
                "instance": 1,
                "part_id": 1,
                "channel": "seam",
                "value": 1,
                "faces": [1, 2],
            },
            {
                "op": "paint",
                "instance": 1,
                "part_id": 4,
                "channel": "seam",
                "value": 0,
                "faces": [1],
            },
        )
        with ZipFile(self.root / "out.3mf") as archive:
            self.assertNotIn(b"paint_seam", archive.read(MESH))
            self.assertEqual(archive.read("3D/Objects/mcp_4.model").count(b'paint_seam="4"'), 1)

    def test_merge_and_separate_preserve_rotated_world_bounds(self):
        self.edit(
            {"op": "duplicate", "instance": 0, "offset": [30, 0, 0]},
            {"op": "transform", "instance": 1, "rotation": [0, 0, 90], "scale": [2, 1, 1]},
            {"op": "merge", "instances": [0, 1]},
            {"op": "separate", "instance": 0},
        )
        report = inspect_objects("out.3mf", bounds=True)
        self.assertEqual(report["total"], 2)
        self.assertEqual(report["instances"][1]["bounds"], ([30, 20, 0], [40, 40, 10]))

    def test_mirror_align_and_drop_object(self):
        self.edit(
            {"op": "transform", "instance": 0, "mirror": "z", "drop_to_bed": True},
            {"op": "align", "instance": 0, "anchor": "center", "xyz": [80, None, None]},
        )
        bounds = inspect_objects("out.3mf", bounds=True)["instances"][0]["bounds"]
        self.assertEqual(bounds, ([75, 20, 0], [85, 30, 10]))

    def test_boolean_solids_consume_tool(self):
        for op, expected in [("subtract", 20), ("union", 25), ("intersect", 20)]:
            with self.subTest(op=op):
                self.edit(
                    {
                        "op": "shape",
                        "instance": 0,
                        "shape": "box",
                        "center": [20, 25, 5],
                        "size": [10, 4, 4],
                    },
                    {"op": op, "instance": 0, "part_id": 1, "other_part_id": 3},
                    output=op + ".3mf",
                )
                report = inspect_objects(op + ".3mf", instance=0, bounds=True)
                self.assertEqual(report["total"], 1)
                self.assertEqual(report["parts"][0]["bounds"][1][0], expected)
                if op == "intersect":
                    self.assertEqual(report["parts"][0]["bounds"][0], [15, 23, 3])

    def test_import_binary_stl_cutter_at_world_origin_and_remove_it(self):
        with (self.root / "cut.stl").open("wb") as stream:
            stream.write(struct.pack("<80sI", b"cube", len(FACES)))
            for face in FACES:
                stream.write(
                    struct.pack("<12fH", 0, 0, 0, *(v for i in face for v in VERTICES[i]), 0)
                )
        self.edit(
            {
                "op": "import_part",
                "instance": 0,
                "stl": "cut.stl",
                "role": "negative_part",
                "position": [15, 20, 0],
            }
        )
        parts = inspect_objects("out.3mf", instance=0, bounds=True)["parts"]
        self.assertEqual(parts[1]["bounds"], ([15, 20, 0], [25, 30, 10]))
        self.assertEqual(
            inspect_objects("out.3mf", bounds=True)["instances"][0]["bounds"][1][0], 20
        )
        self.edit(
            {"op": "delete", "instance": 0, "part_id": 3}, source="out.3mf", output="deleted.3mf"
        )
        self.assertEqual(inspect_objects("deleted.3mf", instance=0)["total"], 1)

    def test_assembly_rows_track_new_and_deleted_objects(self):
        write_cube(
            self.source, assembly='<assemble_item object_id="2" instance_id="0" offset="1 2 3"/>'
        )
        self.edit(
            {"op": "duplicate", "instance": 0, "offset": [20, 0, 0]},
            {"op": "delete", "instance": 0},
        )
        with ZipFile(self.root / "out.3mf") as archive:
            entries = ET.fromstring(archive.read(MODEL_SETTINGS)).findall("assemble/assemble_item")
            self.assertEqual([entry.get("object_id") for entry in entries], ["3"])

    def test_simplifying_a_generated_sphere_reduces_its_face_count(self):
        create = {
            "op": "shape",
            "instance": 0,
            "shape": "sphere",
            "size": [8, 8, 8],
            "center": [15, 25, 5],
        }
        self.edit(create)
        original = inspect_objects("out.3mf", instance=0)["parts"][1]
        self.edit(
            {"op": "simplify", "instance": 0, "part_id": original["part_id"], "tolerance_mm": 0.1},
            source="out.3mf",
            output="simple.3mf",
        )
        reduced = inspect_objects("simple.3mf", instance=0)["parts"][1]
        self.assertLess(reduced["faces"], original["faces"])

    def test_duplicate_part_as_modifier_preserves_original_and_purges_unused_mesh(self):
        self.edit(
            {"op": "duplicate", "instance": 0, "part_id": 1, "offset": [1, 2, 0]},
            {
                "op": "set",
                "instance": 0,
                "part_id": 3,
                "role": "modifier_part",
                "settings": {"wall_loops": 5},
            },
        )
        first, second = inspect_objects("out.3mf", instance=0)["parts"]
        self.assertEqual(first["role"], "normal_part")
        self.assertEqual(second["role"], "modifier_part")
        self.assertEqual(second["settings"]["wall_loops"], "5")
        self.edit(
            {"op": "delete", "instance": 0, "part_id": 3}, source="out.3mf", output="clean.3mf"
        )
        with ZipFile(self.root / "clean.3mf") as archive:
            self.assertNotIn("3D/Objects/mcp_3.model", archive.namelist())
            self.assertNotIn(b"mcp_3.model", archive.read("3D/_rels/3dmodel.model.rels"))

    def test_painted_boolean_and_invalid_batches_do_not_publish(self):
        revision = hashlib.sha256(self.source.read_bytes()).hexdigest()
        paint = {"op": "paint", "instance": 0, "part_id": 1, "channel": "color", "value": 1}
        for invalid in [
            {"op": "set", "instance": 0, "settings": {"machine_start_gcode": "unsafe"}},
            {"op": "set", "instance": 0, "filament": 2},
            {"op": "delete", "instance": 0, "part_id": 1},
            {"op": "split", "instance": 0, "part_id": 1, "distance": 4, "normal": [0, 0, 1]},
            {"op": "transform", "instance": 0, "position": [1, 2, 3], "offset": [1, 2, 3]},
            {**paint, "faces": [12]},
            {**paint, "value": 2},
            {**paint, "extra": True},
            {"op": "tower", "plate": 1, "x": 240, "y": 10},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.edit(paint, invalid)
            self.assertFalse((self.root / "out.3mf").exists())
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), revision)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.edit(paint, revision="stale")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.edit(paint, output="cube.3mf")
        write_cube(self.source, locked=True)
        with self.assertRaisesRegex(ValueError, "locked"):
            self.edit(paint)
