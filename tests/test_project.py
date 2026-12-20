import _winapi
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path

from bambu_studio_mcp.project import inspect_project


class ProjectInspectionTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)
        self.project = self.root / "Test project.3mf"

    def write_project(self, entries=(), *, compression=zipfile.ZIP_DEFLATED):
        with zipfile.ZipFile(self.project, "w", compression=compression) as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("_rels/.rels", "<Relationships/>")
            archive.writestr("3D/3dmodel.model", "<model/>")
            for name, content in entries:
                archive.writestr(name, content)

    def test_sliced_project_returns_only_supported_settings_and_estimates(self):
        self.write_project(
            [
                (
                    "Metadata/project_settings.config",
                    """
                {
                    "printer_model": "Bambu Lab P1S",
                    "layer_height": "0.2",
                    "nozzle_diameter": ["0.4"],
                    "filament_type": ["PETG", "PLA"],
                    "nozzle_temperature": ["250", "220"],
                    "wall_loops": "3",
                    "retraction_length": ["0.8", "0.6"],
                    "bridge_speed": ["20", "25"],
                    "support_interface_speed": ["20", "20"],
                    "filament_retraction_length": ["nil"],
                    "sparse_infill_density": "15%",
                    "project_name": "Private job name",
                    "machine_start_gcode": "PRIVATE PROJECT GCODE",
                    "filament_vendor": ["Private supplier"]
                }
            """,
                ),
                ("Metadata/plate_3.gcode", "PRIVATE PLATE GCODE"),
                ("Metadata/plate_1.gcode", "PRIVATE PLATE GCODE"),
                ("Metadata/plate_2.gcode", ""),
                ("Metadata/plate_4.gcode.md5", "checksum"),
                (
                    "Metadata/slice_info.config",
                    """
                <config>
                    <plate>
                        <metadata key="index" value="3"/>
                        <metadata key="prediction" value="132"/>
                        <metadata key="weight" value="2.45"/>
                        <metadata key="label" value="Private plate label"/>
                    </plate>
                    <plate>
                        <metadata key="index" value="1"/>
                        <metadata key="prediction" value="27"/>
                    </plate>
                    <plate>
                        <metadata key="index" value="2"/>
                        <metadata key="prediction" value="99"/>
                    </plate>
                </config>
            """,
                ),
            ]
        )
        self.assertEqual(
            inspect_project(self.root, self.project.name),
            {
                "settings": {
                    "printer_model": "Bambu Lab P1S",
                    "layer_height": 0.2,
                    "nozzle_diameter": [0.4],
                    "filament_type": ["PETG", "PLA"],
                    "nozzle_temperature": [250, 220],
                    "wall_loops": 3,
                    "retraction_length": [0.8, 0.6],
                    "bridge_speed": [20, 25],
                    "support_interface_speed": [20, 20],
                    "sparse_infill_density_percent": 15,
                },
                "sliced_plates": 2,
                "plate_estimates": [
                    {"plate": 1, "estimated_print_seconds": 27},
                    {"plate": 3, "estimated_print_seconds": 132, "estimated_filament_grams": 2.45},
                ],
            },
        )

    def test_geometry_only_project_is_supported(self):
        self.write_project()
        self.assertEqual(
            inspect_project(self.root, self.project.name),
            {
                "settings": {},
                "sliced_plates": 0,
            },
        )

    def test_unsupported_values_are_omitted(self):
        self.write_project(
            [
                (
                    "Metadata/project_settings.config",
                    r"""
            {
                "printer_model": "C:\\Private\\printer",
                "filament_type": ["PLA", "Private material"],
                "layer_height": true,
                "wall_loops": {},
                "sparse_infill_density": "101%",
                "nozzle_diameter": ["0.4", "NaN"],
                "initial_layer_print_height": "0.28"
            }
        """,
                )
            ]
        )
        self.assertEqual(
            inspect_project(self.root, self.project.name),
            {
                "settings": {"initial_layer_print_height": 0.28},
                "sliced_plates": 0,
            },
        )

    def test_paths_and_device_names_are_rejected(self):
        filenames = (
            "../Test project.3mf",
            r"..\Test project.3mf",
            r"folder\Test project.3mf",
            str(self.project),
            "Test.3mf:secret.3mf",
            "NUL.3mf",
            "COM1.3mf",
            "\0.3mf",
            "Test project.zip",
        )
        self.write_project()
        for filename in filenames:
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "single"):
                inspect_project(self.root, filename)

    def make_file_symlink(self, link, target):
        try:
            link.symlink_to(target)
        except OSError as error:
            if error.winerror != 1314:
                raise
            self.skipTest("Windows does not grant this process symbolic link creation.")

    def test_file_symlink_is_rejected(self):
        self.write_project()
        link = self.root / "Link.3mf"
        self.make_file_symlink(link, self.project)
        with self.assertRaisesRegex(ValueError, "reparse point"):
            inspect_project(self.root, link.name)

    def test_junction_in_directory_ancestry_is_rejected(self):
        real_directory = self.root / "Real"
        real_directory.mkdir()
        (real_directory / "Projects").mkdir()
        self.project = real_directory / "Projects" / "Project.3mf"
        self.write_project()
        link = self.root / "Link"
        _winapi.CreateJunction(str(real_directory), str(link))
        with self.assertRaisesRegex(ValueError, "reparse point"):
            inspect_project(link / "Projects", self.project.name)

    def test_hard_link_is_rejected(self):
        self.write_project()
        link = self.root / "Hard link.3mf"
        link.hardlink_to(self.project)
        with self.assertRaisesRegex(ValueError, "multiple filesystem links"):
            inspect_project(self.root, link.name)

    def test_case_insensitive_duplicate_entries_are_rejected(self):
        self.write_project(
            [
                ("Metadata/project_settings.config", "{}"),
                ("metadata/PROJECT_SETTINGS.config", "{}"),
            ]
        )
        with self.assertRaisesRegex(ValueError, "duplicate entry"):
            inspect_project(self.root, self.project.name)

    def test_exact_duplicate_entries_are_rejected(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.write_project([("3D/3dmodel.model", "duplicate")])
        with self.assertRaisesRegex(ValueError, "duplicate entry"):
            inspect_project(self.root, self.project.name)

    def test_archive_entry_with_traversal_is_rejected(self):
        self.write_project([("Metadata/../project_settings.config", "{}")])
        with self.assertRaisesRegex(ValueError, "invalid"):
            inspect_project(self.root, self.project.name)

    def test_excessively_compressed_metadata_is_rejected(self):
        self.write_project([("Metadata/project_settings.config", "{}" + " " * 200_000)])
        with self.assertRaisesRegex(ValueError, "metadata exceeds"):
            inspect_project(self.root, self.project.name)

    def test_oversized_metadata_is_rejected(self):
        self.write_project(
            [("Metadata/project_settings.config", "{}" + " " * 600_000)],
            compression=zipfile.ZIP_STORED,
        )
        with self.assertRaisesRegex(ValueError, "metadata exceeds"):
            inspect_project(self.root, self.project.name)

    def test_oversized_directory_entry_count_is_rejected(self):
        self.write_project((f"Other/model-{index}", "") for index in range(4097))
        with self.assertRaisesRegex(ValueError, "directory"):
            inspect_project(self.root, self.project.name)

    def test_unsupported_member_compression_is_rejected(self):
        self.write_project(compression=zipfile.ZIP_BZIP2)
        with self.assertRaisesRegex(ValueError, "invalid"):
            inspect_project(self.root, self.project.name)

    def test_malformed_settings_are_rejected(self):
        self.write_project([("Metadata/project_settings.config", "{")])
        with self.assertRaisesRegex(ValueError, "could not be read"):
            inspect_project(self.root, self.project.name)

    def test_malformed_zip_is_rejected(self):
        self.project.write_bytes(b"not an archive")
        with self.assertRaises(ValueError):
            inspect_project(self.root, self.project.name)

    def test_non_3mf_zip_is_rejected(self):
        with zipfile.ZipFile(self.project, "w") as archive:
            archive.writestr("other.txt", "content")
        with self.assertRaisesRegex(ValueError, "package entries"):
            inspect_project(self.root, self.project.name)

    def test_xml_document_type_is_rejected(self):
        self.write_project(
            [
                ("Metadata/plate_1.gcode", "G-code"),
                (
                    "Metadata/slice_info.config",
                    '<!DOCTYPE config SYSTEM "file:///secret"><config/>',
                ),
            ]
        )
        with self.assertRaisesRegex(ValueError, "document type"):
            inspect_project(self.root, self.project.name)


if __name__ == "__main__":
    unittest.main()
