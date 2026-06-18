from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from arcuno.graph import (
    CalibrationRoles,
    TagDetection,
    calibrate_from_samples,
    connection_acceptance_radius,
    detection_from_corners,
    derive_calibration_node_instance,
    derive_node_instance,
    guess_calibration_roles,
    match_endpoint,
    node_tag_axis_fraction,
    pair_edge_tags,
    resolve_graph,
    snap_calibration_tag_angle,
)
from arcuno.profile import (
    ArcunoProfile,
    CalibrationProfile,
    EdgeDefinition,
    NodeDefinition,
    load_profile,
    save_profile,
)


def tag(tag_id: int, x: float, y: float, angle: float = 0.0, size: float = 10.0) -> TagDetection:
    local = [(-size / 2, -size / 2), (size / 2, -size / 2), (size / 2, size / 2), (-size / 2, size / 2)]
    cos_value = math.cos(angle)
    sin_value = math.sin(angle)
    corners = []
    for px, py in local:
        corners.append((x + px * cos_value - py * sin_value, y + px * sin_value + py * cos_value))
    return detection_from_corners(tag_id, corners)


def simple_calibration() -> CalibrationProfile:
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


class ArcunoGraphTests(unittest.TestCase):
    def test_calibration_from_synthetic_fixture(self) -> None:
        samples = []
        for jitter in (0.0, 1.0, -1.0):
            samples.append(
                {
                    1: tag(1, 0 + jitter, 0),
                    2: tag(2, 100 + jitter, 0),
                    3: tag(3, 140 + jitter, 0, math.pi + math.radians(4.0)),
                    4: tag(4, 200 + jitter, 0),
                    5: tag(5, 300 + jitter, 0),
                }
            )

        result = calibrate_from_samples(
            samples,
            CalibrationRoles(1, 2, 3, 4, 5),
            source_width=1000,
            source_height=1000,
        )

        self.assertEqual(result.roles.as_tuple(), (1, 2, 3, 4, 5))
        self.assertAlmostEqual(result.node_center[0], 150.0)
        self.assertAlmostEqual(result.node_center[1], 0.0)
        self.assertAlmostEqual(result.calibration.node_tag_local_offset[0], -10.0, places=5)
        self.assertAlmostEqual(result.calibration.node_tag_local_offset[1], 0.0, places=5)
        self.assertAlmostEqual(result.calibration.node_tag_reference_angle_rad, math.pi)
        self.assertAlmostEqual(result.calibration.registration_slot_zero_angle_rad, math.pi)
        self.assertAlmostEqual(result.calibration.node_radius, 10.0 / node_tag_axis_fraction(10))
        self.assertAlmostEqual(result.calibration.connection_radius, 50.0)
        self.assertAlmostEqual(result.calibration.endpoint_acceptance_radius, 300.0)
        self.assertAlmostEqual(connection_acceptance_radius(result.calibration), 300.0)
        self.assertAlmostEqual(result.calibration.full_edge_tag_distance, 100.0)
        self.assertGreaterEqual(result.calibration.radial_tolerance, 250.0)
        self.assertAlmostEqual(result.calibration.angular_tolerance_rad, math.radians(30.42))

    def test_calibration_captures_tag_relation_without_requiring_corner_direction(self) -> None:
        result = calibrate_from_samples(
            [
                {
                    1: tag(1, 0, 0),
                    2: tag(2, 100, 0),
                    3: tag(3, 140, 0, 0.0),
                    4: tag(4, 200, 0),
                    5: tag(5, 300, 0),
                }
            ],
            CalibrationRoles(1, 2, 3, 4, 5),
            source_width=1000,
            source_height=1000,
        )

        self.assertAlmostEqual(result.calibration.node_tag_reference_angle_rad, 0.0)
        self.assertAlmostEqual(result.calibration.node_tag_local_offset[0], -10.0)
        self.assertAlmostEqual(result.calibration.node_tag_local_offset[1], 0.0)

    def test_guess_calibration_roles_by_collinear_order(self) -> None:
        detections = {
            8: tag(8, 0, 0),
            9: tag(9, 100, 0),
            10: tag(10, 150, 0),
            11: tag(11, 200, 0),
            12: tag(12, 300, 0),
            30: tag(30, 20, 200),
        }

        self.assertEqual(guess_calibration_roles(detections).as_tuple(), (8, 9, 10, 11, 12))

    def test_auto_calibration_flips_reversed_marker_id_order(self) -> None:
        detections = {
            50: tag(50, 0, 0),
            40: tag(40, 100, 0),
            30: tag(30, 140, 0),
            20: tag(20, 200, 0),
            10: tag(10, 300, 0),
        }

        self.assertEqual(guess_calibration_roles(detections).as_tuple(), (50, 40, 30, 20, 10))
        result = calibrate_from_samples(
            [detections],
            roles=None,
            source_width=1000,
            source_height=1000,
        )

        self.assertEqual(result.roles.as_tuple(), (50, 40, 30, 20, 10))
        self.assertAlmostEqual(result.node_center[0], 150.0)
        self.assertAlmostEqual(result.calibration.node_radius, 10.0 / node_tag_axis_fraction(10))

    def test_node_center_and_slots_follow_tag_orientation(self) -> None:
        calibration = CalibrationProfile(
            node_tag_local_offset=(-20.0, 0.0),
            node_tag_reference_angle_rad=0.0,
            slot_zero_angle_rad=0.0,
            slot_count=10,
            node_radius=60.0,
            connection_radius=80.0,
            radial_tolerance=10.0,
            endpoint_acceptance_radius=90.0,
            angular_tolerance_rad=math.radians(12.0),
            full_edge_tag_distance=100.0,
            edge_pairing_tolerance=15.0,
            source_width=1000,
            source_height=1000,
        )

        node = derive_node_instance(
            calibration,
            NodeDefinition(
                tag_id=3,
                label="Person",
                reference_tag_angle_rad=0.0,
                reference_slot_zero_angle_rad=0.0,
            ),
            tag(3, 500, 500, math.pi / 2),
        )

        self.assertAlmostEqual(node.center[0], 500.0, places=5)
        self.assertAlmostEqual(node.center[1], 480.0, places=5)
        self.assertAlmostEqual(node.slots[0][0], 500.0, places=5)
        self.assertAlmostEqual(node.slots[0][1], 540.0, places=5)
        self.assertAlmostEqual(node.slots[2][0], 442.9366090223, places=5)
        self.assertAlmostEqual(node.slots[2][1], 498.5410196625, places=5)

    def test_registration_reference_snaps_but_runtime_pose_remains_continuous(self) -> None:
        calibration = CalibrationProfile(
            node_tag_local_offset=(-20.0, 0.0),
            node_tag_reference_angle_rad=math.radians(3.0),
            slot_zero_angle_rad=0.0,
            slot_count=10,
            node_radius=60.0,
            connection_radius=80.0,
            radial_tolerance=10.0,
            endpoint_acceptance_radius=90.0,
            angular_tolerance_rad=math.radians(12.0),
            full_edge_tag_distance=100.0,
            edge_pairing_tolerance=15.0,
            source_width=1000,
            source_height=1000,
            registration_slot_zero_angle_rad=math.radians(3.0),
        )

        snapped = snap_calibration_tag_angle(math.radians(3.0), math.radians(96.0))
        self.assertAlmostEqual(snapped, math.radians(93.0))

        registered_reference = snap_calibration_tag_angle(0.0, math.radians(23.0))
        self.assertAlmostEqual(registered_reference, 0.0)

        node = derive_node_instance(
            calibration,
            NodeDefinition(
                tag_id=3,
                label="Person",
                reference_tag_angle_rad=registered_reference,
                reference_slot_zero_angle_rad=0.0,
            ),
            tag(3, 500, 500, math.radians(96.0)),
        )
        self.assertAlmostEqual(node.angle_rad, math.radians(96.0))
        self.assertAlmostEqual(node.center[0], 500.0 - 20.0 * math.cos(math.radians(96.0)), places=5)
        self.assertAlmostEqual(node.center[1], 500.0 - 20.0 * math.sin(math.radians(96.0)), places=5)

        calibration_preview = derive_calibration_node_instance(
            calibration,
            NodeDefinition(tag_id=3, label="Person"),
            tag(3, 500, 500, math.radians(96.0)),
        )
        self.assertAlmostEqual(calibration_preview.angle_rad, math.radians(3.0))

    def test_edge_pairing_clean_ambiguous_and_unmatched(self) -> None:
        calibration = simple_calibration()
        clean = pair_edge_tags(
            {
                1: tag(1, 0, 0),
                2: tag(2, 100, 0),
                3: tag(3, 300, 0),
                4: tag(4, 400, 0),
            },
            calibration,
            excluded_tag_ids=set(),
        )
        self.assertEqual([(pair.tag_id_a, pair.tag_id_b) for pair in clean.pairs], [(1, 2), (3, 4)])
        self.assertFalse(clean.ambiguous)
        self.assertEqual(clean.unmatched_tag_ids, ())

        ambiguous = pair_edge_tags(
            {
                1: tag(1, 0, 0),
                2: tag(2, 100, 0),
                3: tag(3, 0, 100),
            },
            calibration,
            excluded_tag_ids=set(),
        )
        self.assertTrue(ambiguous.ambiguous)
        self.assertEqual(ambiguous.unmatched_tag_ids, (3,))

    def test_endpoint_matching_uses_endpoint_radius_and_nearest_slot(self) -> None:
        calibration = simple_calibration()
        node = derive_node_instance(calibration, NodeDefinition(1, "A"), tag(1, 0, 0))

        connected = match_endpoint((100, 0), [node], calibration)
        self.assertEqual(connected.status, "connected")
        self.assertEqual(connected.node_label, "A")
        self.assertAlmostEqual(connected.distance, 100.0)
        self.assertAlmostEqual(connected.acceptance_radius, 110.0)
        self.assertEqual(connected.candidate_count, 1)
        self.assertEqual(connected.slot_index, 0)

        self.assertEqual(match_endpoint((80, 0), [node], calibration).status, "too close")
        floating = match_endpoint((111, 0), [node], calibration)
        self.assertEqual(floating.status, "too far")
        self.assertEqual(floating.node_label, "A")
        self.assertAlmostEqual(floating.distance, 111.0)
        self.assertAlmostEqual(floating.acceptance_radius, 110.0)
        off_angle = (100 * math.cos(math.radians(14)), 100 * math.sin(math.radians(14)))
        self.assertEqual(match_endpoint(off_angle, [node], calibration).status, "wrong slot angle")

        other = derive_node_instance(calibration, NodeDefinition(2, "B"), tag(2, 200, 0))
        tie = match_endpoint((100, 0), [node, other], calibration)
        self.assertEqual(tie.status, "connected")
        self.assertEqual(tie.node_label, "A")

    def test_triple_direction(self) -> None:
        calibration = simple_calibration()
        detections = {
            1: tag(1, 0, 0),
            2: tag(2, 300, 0),
            10: tag(10, 100, 0),
            11: tag(11, 200, 0),
        }
        nodes = [NodeDefinition(1, "left"), NodeDefinition(2, "right")]

        forward = resolve_graph(
            calibration,
            nodes,
            [EdgeDefinition(10, 11, "likes", "a_to_b")],
            detections,
        )
        self.assertEqual([triple.as_dict() for triple in forward.triples], [{"source": "left", "predicate": "likes", "target": "right"}])

        reverse = resolve_graph(
            calibration,
            nodes,
            [EdgeDefinition(10, 11, "likes", "b_to_a")],
            detections,
        )
        self.assertEqual([triple.as_dict() for triple in reverse.triples], [{"source": "right", "predicate": "likes", "target": "left"}])

    def test_profile_round_trip(self) -> None:
        profile = ArcunoProfile(
            calibration=simple_calibration(),
            nodes=[NodeDefinition(1, "A")],
            edges=[EdgeDefinition(10, 11, "relates", "a_to_b")],
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "profile.json"
            save_profile(path, profile)
            loaded = load_profile(path)

        self.assertEqual(loaded.calibration, profile.calibration)
        self.assertEqual(loaded.nodes, profile.nodes)
        self.assertEqual(loaded.edges, profile.edges)

    def test_profile_loads_legacy_calibration_without_endpoint_acceptance_radius(self) -> None:
        legacy = {
            "schema_version": 1,
            "calibration": {
                "node_tag_local_offset": [0.0, 0.0],
                "node_tag_reference_angle_rad": 0.0,
                "slot_zero_angle_rad": 0.0,
                "slot_count": 10,
                "connection_radius": 100.0,
                "radial_tolerance": 10.0,
                "angular_tolerance_rad": math.radians(12.0),
                "full_edge_tag_distance": 200.0,
                "edge_pairing_tolerance": 20.0,
                "source_width": 1000,
                "source_height": 1000,
            },
            "nodes": [],
            "edges": [],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "legacy_profile.json"
            path.write_text(json.dumps(legacy), encoding="utf-8")
            loaded = load_profile(path)

        self.assertIsNotNone(loaded.calibration)
        self.assertEqual(loaded.schema_version, 2)
        self.assertAlmostEqual(loaded.calibration.node_radius, 100.0)
        self.assertAlmostEqual(loaded.calibration.endpoint_acceptance_radius, 110.0)


if __name__ == "__main__":
    unittest.main()
