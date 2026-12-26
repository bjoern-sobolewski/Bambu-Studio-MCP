import os
import tempfile
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from bambu_studio_mcp.slices import export_slice, read_slice

_PID = 123
_SLICE = b"""; HEADER_BLOCK_START
; model printing time: 6m 3s; total estimated time: 11m 28s
; total layer number: 16
; total filament weight [g] : 0.87
; HEADER_BLOCK_END
; CONFIG_BLOCK_START
; filament_type = PLA;PETG
; layer_height = 0.2
; nozzle_temperature = 230,250
; outer_wall_speed = 55,60
; retraction_speed = 30,35
; bridge_speed = 20,25
; support_interface_speed = 20,20
; filament_retraction_length = 1.2
; filament_retraction_speed = nil
; private_label = private metadata
; CONFIG_BLOCK_END
; EXECUTABLE_BLOCK_START
; FEATURE: Support
; FEATURE: Support interface
; FEATURE: Prime tower
; FEATURE: Private label
T1000
T0
T0
T1
G1 X12.3 Y4 F1200
G1 F24000
M104 S230 T0
M109 S250
M140 S60
M190 S55
; EXECUTABLE_BLOCK_END
"""


class StudioSliceTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.archive = self.root / "bamboo_model" / "session" / f"cache#{_PID}#slice"
        self.metadata = self.archive / "Metadata"
        self.metadata.mkdir(parents=True)
        self.source = self.metadata / f".{_PID}.0.gcode"
        self.source.write_bytes(_SLICE)
        self.digest = sha256(_SLICE).hexdigest()
        self.find_studio = self.enterContext(
            patch("bambu_studio_mcp.slices.windows.find_studio", return_value=456)
        )
        self.enterContext(patch("bambu_studio_mcp.slices._process_start", return_value=1))
        self.enterContext(
            patch("bambu_studio_mcp.slices.tempfile.gettempdir", return_value=temporary)
        )

    def test_multicolour_slice_reports_actual_grouping_and_material_totals(self):
        self.source.write_bytes(
            _SLICE.replace(b"0.87", b"71.78,2.67,5.28,6.43").replace(
                b"; layer_height",
                b"; filament_map = 2,2,1,2\n; filament_colour = #FFFFFF;#0086D6;#EC008C;#F4EE2A\n; layer_height",
            )
        )
        result = read_slice(_PID)
        self.assertEqual(result["settings"]["filament_map"], [2, 2, 1, 2])
        self.assertEqual(result["settings"]["filament_colour"][2], "#EC008C")
        self.assertEqual(result["filament_weight_g"], 86.16)
        self.assertEqual(result["filament_weight_g_by_filament"], [71.78, 2.67, 5.28, 6.43])

    def test_summary_contains_typed_fields_and_checksum(self):
        result = read_slice(_PID)
        self.assertEqual(result["pid"], _PID)
        self.assertEqual(result["plate"], 1)
        self.assertEqual(result["sha256"], self.digest)
        self.assertEqual(result["bytes"], len(_SLICE))
        self.assertEqual(result["estimated_print_seconds"], 688)
        self.assertEqual(result["model_print_seconds"], 363)
        self.assertEqual(result["total_layers"], 16)
        self.assertEqual(result["filament_weight_g"], 0.87)
        self.assertEqual(
            result["settings"],
            {
                "filament_type": ["PLA", "PETG"],
                "layer_height": 0.2,
                "nozzle_temperature": [230, 250],
                "outer_wall_speed": [55, 60],
                "retraction_speed": [30, 35],
                "bridge_speed": [20, 25],
                "support_interface_speed": [20, 20],
                "filament_retraction_length": 1.2,
            },
        )
        self.assertEqual(
            result["feature_sections"], {"support": 1, "support interface": 1, "prime tower": 1}
        )
        self.assertEqual(result["tools"], [0, 1])
        self.assertEqual(result["tool_commands"], 3)
        self.assertEqual(result["tool_changes"], 1)
        self.assertEqual(result["max_feed_mm_per_min"], 24000)
        self.assertEqual(
            result["temperature_commands"],
            {
                "nozzle": {"max_c": 250, "count": 2},
                "bed": {"max_c": 60, "count": 2},
            },
        )

    def test_feature_heights_count_distinct_layers_and_ignore_missing_heights(self):
        layers = b"""; CHANGE_LAYER
; Z_HEIGHT: 0.32
; FEATURE: Support interface
; FEATURE: Support interface
; CHANGE_LAYER
; Z_HEIGHT: 0.68
; FEATURE: Support interface
; CHANGE_LAYER
; FEATURE: Overhang wall
; Z_HEIGHT: invalid
; FEATURE: Bridge
; CHANGE_LAYER
; Z_HEIGHT: 1.04
; FEATURE: Bridge
; FEATURE: Private label
"""
        self.source.write_bytes(_SLICE.replace(b"T1000", layers + b"T1000"))
        self.assertEqual(
            read_slice(_PID)["feature_layer_z_mm"],
            {
                "support interface": {"first": 0.32, "last": 0.68, "count": 2},
                "bridge": {"first": 1.04, "last": 1.04, "count": 1},
            },
        )

    def test_second_plate_uses_zero_based_cache_name(self):
        content = _SLICE.replace(b"layer_height = 0.2", b"layer_height = 0.3")
        (self.metadata / f".{_PID}.1.gcode").write_bytes(content)
        self.assertEqual(read_slice(_PID, 2)["settings"]["layer_height"], 0.3)

    def test_presliced_3mf_checks_launch_and_content_despite_preserved_zip_time(self):
        path = self.projects / "example.gcode.3mf"
        with zipfile.ZipFile(path, "w") as archive:
            for name in ("[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"):
                archive.writestr(name, "<model/>")
            archive.writestr("Metadata/plate_1.gcode", _SLICE)
        (self.archive / "origin.txt").write_text(str(path), encoding="utf-8")
        extracted = self.source.rename(self.metadata / "plate_1.gcode")
        os.utime(extracted, (0, 0))
        with (
            patch.dict(os.environ, BAMBU_PROJECTS=str(self.projects)),
            patch("bambu_studio_mcp.dialogs._launched_with", return_value=False) as launched,
        ):
            with self.assertRaisesRegex(ValueError, "Reopen"):
                read_slice(_PID)
            launched.return_value = True
            self.assertEqual(read_slice(_PID)["sha256"], self.digest)
            launched.assert_called_with(_PID, path)
            extracted.write_bytes(_SLICE.replace(b"T0", b"T2"))
            with self.assertRaisesRegex(ValueError, "differs"):
                read_slice(_PID)

    def test_rejects_ambiguous_cache(self):
        (self.archive.parent / f"older#{_PID}#slice").mkdir()
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            read_slice(_PID)

    def test_rejects_slice_older_than_process(self):
        os.utime(self.source, (0, 0))
        with self.assertRaisesRegex(ValueError, "predates"):
            read_slice(_PID)

    def test_rejects_incomplete_slice(self):
        self.source.write_bytes(_SLICE.removesuffix(b"; EXECUTABLE_BLOCK_END\n"))
        with self.assertRaisesRegex(ValueError, "complete"):
            read_slice(_PID)

    def test_rejects_oversized_line(self):
        self.source.write_bytes(b";" + b"x" * 140_000 + b"\n" + _SLICE)
        with self.assertRaisesRegex(ValueError, "unsupported content"):
            read_slice(_PID)

    def test_read_validates_studio_before_discovering_the_slice(self):
        self.find_studio.side_effect = ValueError("No matching Studio")
        with self.assertRaisesRegex(ValueError, "No matching Studio"):
            read_slice(_PID)

    def test_export_preserves_original_bytes(self):
        output = "Plate 1.gcode"
        result = export_slice(self.projects, _PID, 1, self.digest, output)
        self.assertEqual(result, {"output": output, "sha256": self.digest, "bytes": len(_SLICE)})
        self.assertEqual((self.projects / output).read_bytes(), _SLICE)
        self.assertEqual(list(self.projects.iterdir()), [self.projects / output])

    def test_export_never_overwrites_or_leaves_temporary_files(self):
        target = self.projects / "existing.gcode"
        target.write_bytes(b"keep")
        with self.assertRaisesRegex(ValueError, "already exists"):
            export_slice(self.projects, _PID, 1, self.digest, target.name)
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertEqual(list(self.projects.iterdir()), [target])

    def test_export_checks_hash_before_writing(self):
        with self.assertRaisesRegex(ValueError, "slice changed"):
            export_slice(self.projects, _PID, 1, "0" * 64, "out.gcode")
        self.assertEqual(list(self.projects.iterdir()), [])

    def test_export_accepts_only_a_plain_gcode_basename(self):
        for name in (
            "../out.gcode",
            r"folder\out.gcode",
            "NUL.gcode",
            "out.3mf",
            "out.gcode:bad.gcode",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "output filename"):
                export_slice(self.projects, _PID, 1, self.digest, name)
        self.assertEqual(list(self.projects.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
