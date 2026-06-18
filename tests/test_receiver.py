from __future__ import annotations

import math
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from arcuno.graph import TagDetection, detection_from_corners
from arcuno.profile import (
    ArcunoProfile,
    CalibrationProfile,
    EdgeDefinition,
    NodeDefinition,
    save_profile,
)
from receiver import ArcunoController, source_length_to_display_length, source_point_to_display_point


def tag(tag_id: int, x: float, y: float, angle: float = 0.0, size: float = 10.0) -> TagDetection:
    local = [(-size / 2, -size / 2), (size / 2, -size / 2), (size / 2, size / 2), (-size / 2, size / 2)]
    cos_value = math.cos(angle)
    sin_value = math.sin(angle)
    corners = []
    for px, py in local:
        corners.append((x + px * cos_value - py * sin_value, y + px * sin_value + py * cos_value))
    return detection_from_corners(tag_id, corners)


def calibration() -> CalibrationProfile:
    return CalibrationProfile(
        node_tag_local_offset=(0.0, 0.0),
        node_tag_reference_angle_rad=0.0,
        slot_zero_angle_rad=0.0,
        slot_count=10,
        node_radius=80.0,
        connection_radius=100.0,
        radial_tolerance=10.0,
        endpoint_acceptance_radius=110.0,
        angular_tolerance_rad=math.radians(12.0),
        full_edge_tag_distance=100.0,
        edge_pairing_tolerance=15.0,
        source_width=1000,
        source_height=1000,
    )


class ArcunoControllerPhaseTests(unittest.TestCase):
    def _write_profile(self, profile: ArcunoProfile) -> Path:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / "profile.json"
        save_profile(path, profile)
        return path

    def _complete_controller(self) -> ArcunoController:
        path = self._write_profile(
            ArcunoProfile(
                calibration=calibration(),
                nodes=[NodeDefinition(1, "A")],
                edges=[EdgeDefinition(10, 11, "connects", "a_to_b")],
            )
        )
        with redirect_stdout(StringIO()):
            return ArcunoController(path)

    def test_complete_profile_starts_in_preview_mode(self) -> None:
        controller = self._complete_controller()

        self.assertEqual(controller.phase, "preview")
        self.assertFalse(controller.shows_operator_overlay())
        self.assertEqual(controller._button_actions(), [])

    def test_edge_next_enters_preview_instead_of_debug(self) -> None:
        controller = self._complete_controller()
        controller.phase = "edges"

        controller.handle_action("next")

        self.assertEqual(controller.phase, "preview")

    def test_shift_m_toggles_preview_and_debug(self) -> None:
        controller = self._complete_controller()

        with redirect_stdout(StringIO()):
            controller.handle_key(ord("M"))
        self.assertEqual(controller.phase, "debug")
        self.assertTrue(controller.shows_operator_overlay())

        with redirect_stdout(StringIO()):
            controller.handle_key(ord("M"))
        self.assertEqual(controller.phase, "preview")

    def test_failed_calibration_guess_keeps_manual_role_entry_available(self) -> None:
        controller = self._complete_controller()
        controller.phase = "calibration_collecting"
        controller.calibration_samples = [
            {
                1: tag(1, 0, 0),
                2: tag(2, 100, 0),
                3: tag(3, 150, 0),
                4: tag(4, 200, 0),
                5: tag(5, 300, 0),
            }
            for _ in range(10)
        ]

        with redirect_stdout(StringIO()):
            controller._finish_calibration_capture((1000, 1000))

        self.assertEqual(controller.phase, "calibration_review")
        self.assertIsNone(controller.calibration_review)
        self.assertEqual(controller._button_actions()[0], ("next", "Manual n"))

    def test_source_mapping_respects_centered_camera_viewport(self) -> None:
        display_shape = (100, 200, 3)
        source_size = (1000, 800)
        viewport = (50, 10, 100, 80)

        self.assertEqual(
            source_point_to_display_point(display_shape, source_size, (500, 400), 0, viewport),
            (100, 50),
        )
        self.assertEqual(
            source_length_to_display_length(display_shape, source_size, 100, 0, viewport),
            10,
        )
        self.assertEqual(
            source_point_to_display_point(display_shape, source_size, (1000, 800), 0, viewport),
            (149, 89),
        )


if __name__ == "__main__":
    unittest.main()
