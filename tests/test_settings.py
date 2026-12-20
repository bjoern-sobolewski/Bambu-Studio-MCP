import unittest

from bambu_studio_mcp.settings import editable_ranges, plan_changes


class SettingsTest(unittest.TestCase):
    layer_limits = (0.08, 0.28)

    def test_editable_ranges_use_supplied_layer_limits(self):
        ranges = editable_ranges((0.06, 0.24))

        for name in ("layer_height", "initial_layer_print_height"):
            with self.subTest(name=name):
                self.assertEqual(
                    ranges[name],
                    {"min": 0.06, "max": 0.24, "decimals": 3, "unit": "mm"},
                )
        self.assertEqual(
            ranges["wall_loops"], {"min": 1, "max": 15, "decimals": 0, "unit": "loops"}
        )
        self.assertEqual(ranges["sparse_infill_density"]["unit"], "%")

    def test_editable_ranges_are_independent(self):
        ranges = editable_ranges(self.layer_limits)
        ranges["wall_loops"]["max"] = 99

        self.assertEqual(editable_ranges(self.layer_limits)["wall_loops"]["max"], 15)

    def test_invalid_layer_limits_are_rejected(self):
        for limits in ((0.3, 0.2), (-0.1, 0.3), (0.1, float("inf"))):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                editable_ranges(limits)

    def test_plan_keeps_only_changed_settings(self):
        current = {"layer_height": 0.2, "wall_loops": 2, "sparse_infill_density": 15.0}
        changes = {"layer_height": 0.28, "wall_loops": 2.0, "sparse_infill_density": 0}

        self.assertEqual(
            plan_changes(current, changes, self.layer_limits),
            {
                "layer_height": {"before": 0.2, "after": 0.28},
                "sparse_infill_density": {"before": 15.0, "after": 0},
            },
        )
        self.assertEqual(
            current, {"layer_height": 0.2, "wall_loops": 2, "sparse_infill_density": 15.0}
        )

    def test_empty_changes_return_an_empty_plan(self):
        self.assertEqual(plan_changes({}, {}, self.layer_limits), {})

    def test_hidden_and_unsupported_settings_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "not visible"):
            plan_changes({}, {"ironing_flow": 20}, self.layer_limits)
        with self.assertRaisesRegex(ValueError, "not an editable setting"):
            plan_changes({"print_speed": 50}, {"print_speed": 100}, self.layer_limits)

    def test_values_must_be_finite_numbers(self):
        for value in ("2", True, None, float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "finite"):
                plan_changes({"wall_loops": 2}, {"wall_loops": value}, self.layer_limits)

    def test_values_must_fit_the_setting_range_and_precision(self):
        invalid_values = (
            ("wall_loops", 2.5, "decimal places"),
            ("wall_loops", 10**400, "between"),
            ("sparse_infill_density", 100.1, "between"),
            ("sparse_infill_density", 12.34, "decimal places"),
            ("outer_wall_speed", 0, "between"),
            ("initial_layer_print_height", 0.3, "between"),
            ("layer_height", 0.2011, "decimal places"),
        )
        for name, value, message in invalid_values:
            with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, message):
                plan_changes({name: 0.2}, {name: value}, self.layer_limits)

    def test_invalid_request_leaves_current_settings_untouched(self):
        current = {"wall_loops": 2, "top_shell_layers": 4}
        changes = {"wall_loops": 3, "top_shell_layers": -1}

        with self.assertRaisesRegex(ValueError, "top_shell_layers"):
            plan_changes(current, changes, self.layer_limits)

        self.assertEqual(current, {"wall_loops": 2, "top_shell_layers": 4})
