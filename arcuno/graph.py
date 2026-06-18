from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Mapping, Sequence

from .profile import (
    CalibrationProfile,
    DICTIONARY_NAME,
    EdgeDefinition,
    NodeDefinition,
    endpoint_acceptance_margin,
)


Point = tuple[float, float]
NODE_TAG_EFFECTIVE_AXIS_ANGLE_DEG = 75.0
MIN_ENDPOINT_RADIAL_TOLERANCE = 40.56
MIN_ENDPOINT_ACCEPTANCE_RADIUS = 300.0
RADIAL_TOLERANCE_SIGMA_MULTIPLIER = 10.14
ENDPOINT_ANGULAR_TOLERANCE_DEG = 30.42


@dataclass(frozen=True)
class TagDetection:
    tag_id: int
    center: Point
    corners: tuple[Point, Point, Point, Point]
    angle_rad: float


@dataclass(frozen=True)
class CalibrationRoles:
    tag_a: int
    tag_b: int
    tag_c: int
    tag_d: int
    tag_e: int

    def as_tuple(self) -> tuple[int, int, int, int, int]:
        return (self.tag_a, self.tag_b, self.tag_c, self.tag_d, self.tag_e)


@dataclass(frozen=True)
class CalibrationResult:
    calibration: CalibrationProfile
    roles: CalibrationRoles
    node_center: Point
    role_centers: dict[str, Point]
    left_axis_angle_rad: float


@dataclass(frozen=True)
class NodeInstance:
    tag_id: int
    label: str
    center: Point
    angle_rad: float
    slots: tuple[Point, ...]


@dataclass(frozen=True)
class EdgePairCandidate:
    tag_id_a: int
    tag_id_b: int
    distance: float
    error: float


@dataclass(frozen=True)
class EdgePairingResult:
    pairs: tuple[EdgePairCandidate, ...]
    unmatched_tag_ids: tuple[int, ...]
    ambiguous: bool


@dataclass(frozen=True)
class EndpointMatch:
    status: str
    anchor: Point
    node_tag_id: int | None = None
    node_label: str | None = None
    slot_index: int | None = None
    distance: float | None = None
    radial_error: float | None = None
    angular_error_rad: float | None = None
    acceptance_radius: float | None = None
    candidate_count: int = 0


@dataclass(frozen=True)
class EdgeState:
    edge: EdgeDefinition
    status: str
    anchor_a: Point | None
    anchor_b: Point | None
    match_a: EndpointMatch | None
    match_b: EndpointMatch | None


@dataclass(frozen=True)
class Triple:
    source: str
    predicate: str
    target: str

    def as_dict(self) -> dict[str, str]:
        return {"source": self.source, "predicate": self.predicate, "target": self.target}


@dataclass(frozen=True)
class GraphState:
    nodes: tuple[NodeInstance, ...]
    edges: tuple[EdgeState, ...]
    triples: tuple[Triple, ...]
    unknown_tag_ids: tuple[int, ...]


def detection_from_corners(tag_id: int, corners: Sequence[Sequence[float]]) -> TagDetection:
    points = tuple((float(point[0]), float(point[1])) for point in corners)
    if len(points) != 4:
        raise ValueError(f"expected four marker corners for tag {tag_id}")
    center = (
        sum(point[0] for point in points) / 4.0,
        sum(point[1] for point in points) / 4.0,
    )
    angle_rad = math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0])
    return TagDetection(tag_id=int(tag_id), center=center, corners=points, angle_rad=angle_rad)


def average_detections(samples: Sequence[Mapping[int, TagDetection]]) -> dict[int, TagDetection]:
    grouped: dict[int, list[TagDetection]] = {}
    for sample in samples:
        for tag_id, detection in sample.items():
            grouped.setdefault(tag_id, []).append(detection)

    averaged: dict[int, TagDetection] = {}
    for tag_id, detections in grouped.items():
        center = (
            sum(item.center[0] for item in detections) / len(detections),
            sum(item.center[1] for item in detections) / len(detections),
        )
        angle = circular_mean(item.angle_rad for item in detections)
        averaged[tag_id] = TagDetection(
            tag_id=tag_id,
            center=center,
            corners=tuple(center for _ in range(4)),  # averaged corners are not used by geometry.
            angle_rad=angle,
        )
    return averaged


def measured_position_sigma(
    samples: Sequence[Mapping[int, TagDetection]], tag_ids: Sequence[int]
) -> float:
    if not samples or not tag_ids:
        return 0.0
    means = average_detections(samples)
    squared_errors: list[float] = []
    for sample in samples:
        for tag_id in tag_ids:
            detection = sample.get(tag_id)
            mean = means.get(tag_id)
            if detection is None or mean is None:
                continue
            squared_errors.append(distance_squared(detection.center, mean.center))
    if not squared_errors:
        return 0.0
    return math.sqrt(sum(squared_errors) / len(squared_errors))


def guess_calibration_roles(detections: Mapping[int, TagDetection]) -> CalibrationRoles:
    if len(detections) < 5:
        raise ValueError("calibration requires at least five visible tags")

    best_combo: tuple[int, ...] | None = None
    best_score: float | None = None
    for combo in itertools.combinations(sorted(detections), 5):
        centers = [detections[tag_id].center for tag_id in combo]
        axis_a, axis_b = _farthest_points(centers)
        axis = sub(axis_b, axis_a)
        axis_len = length(axis)
        if axis_len <= 1e-6:
            continue
        unit_axis = mul(axis, 1.0 / axis_len)
        residual = sum(abs(cross(sub(point, axis_a), unit_axis)) for point in centers) / len(centers)
        projections = sorted(dot(sub(point, axis_a), unit_axis) for point in centers)
        span = max(1.0, projections[-1] - projections[0])
        score = residual / span
        if best_score is None or score < best_score:
            best_score = score
            best_combo = combo

    if best_combo is None:
        raise ValueError("could not find a usable five-tag calibration line")

    centers = [detections[tag_id].center for tag_id in best_combo]
    axis_a, axis_b = _farthest_points(centers)
    unit_axis = normalize(sub(axis_b, axis_a))
    sorted_ids = sorted(
        best_combo,
        key=lambda tag_id: dot(sub(detections[tag_id].center, axis_a), unit_axis),
    )
    roles = CalibrationRoles(*sorted_ids)
    reversed_roles = reverse_calibration_roles(roles)
    if (
        calibration_node_tag_axis_distance(detections, roles) <= 0.0
        and calibration_node_tag_axis_distance(detections, reversed_roles) > 0.0
    ):
        return reversed_roles
    return roles


def calibrate_from_samples(
    samples: Sequence[Mapping[int, TagDetection]],
    roles: CalibrationRoles | None,
    source_width: int,
    source_height: int,
) -> CalibrationResult:
    if len(samples) < 1:
        raise ValueError("calibration requires at least one sample")
    averaged = average_detections(samples)
    if roles is None:
        roles = guess_calibration_roles(averaged)

    missing = [tag_id for tag_id in roles.as_tuple() if tag_id not in averaged]
    if missing:
        raise ValueError(f"calibration samples are missing role tag ids: {missing}")

    a = averaged[roles.tag_a]
    b = averaged[roles.tag_b]
    c = averaged[roles.tag_c]
    d = averaged[roles.tag_d]
    e = averaged[roles.tag_e]

    node_center = midpoint(b.center, d.center)
    left_axis_angle = angle_between(node_center, b.center)
    calibration_tag_angle = snap_calibration_tag_angle(left_axis_angle, c.angle_rad)
    node_tag_axis_distance = calibration_node_tag_axis_distance(averaged, roles)
    if node_tag_axis_distance <= 0.0:
        raise ValueError(
            "calibration tag C must sit between the node center and port 0; "
            f"roles A B C D E were {roles.as_tuple()}"
        )
    node_radius = node_tag_axis_distance / node_tag_axis_fraction(10)
    tag_offset = rotate(sub(node_center, c.center), -left_axis_angle)
    slot_zero_angle = normalize_angle(left_axis_angle - calibration_tag_angle)
    left_endpoint_radius = distance(node_center, b.center)
    right_endpoint_radius = distance(node_center, d.center)
    connection_radius = (left_endpoint_radius + right_endpoint_radius) / 2.0
    full_edge_tag_distance = (distance(a.center, b.center) + distance(d.center, e.center)) / 2.0
    sigma = measured_position_sigma(samples, roles.as_tuple())
    radial_tolerance = max(
        MIN_ENDPOINT_RADIAL_TOLERANCE,
        MIN_ENDPOINT_ACCEPTANCE_RADIUS - connection_radius,
        RADIAL_TOLERANCE_SIGMA_MULTIPLIER * sigma,
    )
    endpoint_acceptance_radius = connection_radius + endpoint_acceptance_margin(
        radial_tolerance,
        full_edge_tag_distance,
    )

    calibration = CalibrationProfile(
        node_tag_local_offset=tag_offset,
        node_tag_reference_angle_rad=calibration_tag_angle,
        slot_zero_angle_rad=slot_zero_angle,
        slot_count=10,
        node_radius=node_radius,
        connection_radius=connection_radius,
        radial_tolerance=radial_tolerance,
        endpoint_acceptance_radius=endpoint_acceptance_radius,
        angular_tolerance_rad=math.radians(ENDPOINT_ANGULAR_TOLERANCE_DEG),
        full_edge_tag_distance=full_edge_tag_distance,
        edge_pairing_tolerance=max(24.0, full_edge_tag_distance * 0.12, 4.0 * sigma),
        source_width=int(source_width),
        source_height=int(source_height),
        dictionary_name=DICTIONARY_NAME,
        measured_position_sigma=sigma,
        calibration_node_tag_id=roles.tag_c,
        registration_slot_zero_angle_rad=normalize_angle(left_axis_angle),
    )
    return CalibrationResult(
        calibration=calibration,
        roles=roles,
        node_center=node_center,
        role_centers={
            "A": a.center,
            "B": b.center,
            "C": c.center,
            "D": d.center,
            "E": e.center,
        },
        left_axis_angle_rad=left_axis_angle,
    )


def reverse_calibration_roles(roles: CalibrationRoles) -> CalibrationRoles:
    return CalibrationRoles(*reversed(roles.as_tuple()))


def calibration_node_tag_axis_distance(
    detections: Mapping[int, TagDetection],
    roles: CalibrationRoles,
) -> float:
    b = detections[roles.tag_b]
    c = detections[roles.tag_c]
    d = detections[roles.tag_d]
    node_center = midpoint(b.center, d.center)
    left_axis = normalize(sub(b.center, node_center))
    return dot(sub(c.center, node_center), left_axis)


def derive_node_instance(
    calibration: CalibrationProfile,
    definition: NodeDefinition,
    detection: TagDetection,
) -> NodeInstance:
    return _derive_node_instance_with_slot_zero(
        calibration,
        definition,
        detection,
        node_slot_zero_angle(definition, detection.angle_rad),
    )


def derive_calibration_node_instance(
    calibration: CalibrationProfile,
    definition: NodeDefinition,
    detection: TagDetection,
) -> NodeInstance:
    return _derive_node_instance_with_slot_zero(
        calibration,
        definition,
        detection,
        calibration.registration_slot_zero_angle_rad,
    )


def _derive_node_instance_with_slot_zero(
    calibration: CalibrationProfile,
    definition: NodeDefinition,
    detection: TagDetection,
    slot_zero_angle: float,
) -> NodeInstance:
    center = add(detection.center, rotate(calibration.node_tag_local_offset, slot_zero_angle))
    step = (2.0 * math.pi) / calibration.slot_count
    slots = tuple(
        add(
            center,
            mul(
                unit_from_angle(slot_zero_angle + step * index),
                calibration.node_radius,
            ),
        )
        for index in range(calibration.slot_count)
    )
    return NodeInstance(
        tag_id=definition.tag_id,
        label=definition.label,
        center=center,
        angle_rad=slot_zero_angle,
        slots=slots,
    )


def pair_edge_tags(
    detections: Mapping[int, TagDetection],
    calibration: CalibrationProfile,
    excluded_tag_ids: set[int] | frozenset[int],
) -> EdgePairingResult:
    candidates: list[EdgePairCandidate] = []
    tag_ids = sorted(tag_id for tag_id in detections if tag_id not in excluded_tag_ids)
    for tag_a, tag_b in itertools.combinations(tag_ids, 2):
        candidate_distance = distance(detections[tag_a].center, detections[tag_b].center)
        error = abs(candidate_distance - calibration.full_edge_tag_distance)
        if error <= calibration.edge_pairing_tolerance:
            candidates.append(
                EdgePairCandidate(
                    tag_id_a=tag_a,
                    tag_id_b=tag_b,
                    distance=candidate_distance,
                    error=error,
                )
            )
    candidates.sort(key=lambda item: item.error)

    used: set[int] = set()
    pairs: list[EdgePairCandidate] = []
    for candidate in candidates:
        if candidate.tag_id_a in used or candidate.tag_id_b in used:
            continue
        pairs.append(candidate)
        used.add(candidate.tag_id_a)
        used.add(candidate.tag_id_b)

    candidate_counts = {tag_id: 0 for tag_id in tag_ids}
    for candidate in candidates:
        candidate_counts[candidate.tag_id_a] += 1
        candidate_counts[candidate.tag_id_b] += 1

    unmatched = tuple(tag_id for tag_id in tag_ids if tag_id not in used)
    ambiguous = any(count > 1 for count in candidate_counts.values())
    return EdgePairingResult(pairs=tuple(pairs), unmatched_tag_ids=unmatched, ambiguous=ambiguous)


def match_endpoint(
    anchor: Point,
    nodes: Sequence[NodeInstance],
    calibration: CalibrationProfile,
) -> EndpointMatch:
    candidates: list[EndpointMatch] = []
    acceptance_radius = connection_acceptance_radius(calibration)
    nearest: EndpointMatch | None = None

    for node in nodes:
        radial_distance = distance(anchor, node.center)
        radial_error = radial_distance - calibration.connection_radius
        slot_index, angular_error = nearest_slot(anchor, node, calibration)
        status = endpoint_status(radial_error, angular_error, calibration)
        match = EndpointMatch(
            status=status,
            anchor=anchor,
            node_tag_id=node.tag_id,
            node_label=node.label,
            slot_index=slot_index,
            distance=radial_distance,
            radial_error=radial_error,
            angular_error_rad=angular_error,
            acceptance_radius=acceptance_radius,
        )
        if nearest is None or endpoint_match_score(match) < endpoint_match_score(nearest):
            nearest = match
        if status == "connected":
            candidates.append(
                match
            )

    if candidates:
        best = min(candidates, key=endpoint_match_score)
        return EndpointMatch(
            status=best.status,
            anchor=best.anchor,
            node_tag_id=best.node_tag_id,
            node_label=best.node_label,
            slot_index=best.slot_index,
            distance=best.distance,
            radial_error=best.radial_error,
            angular_error_rad=best.angular_error_rad,
            acceptance_radius=best.acceptance_radius,
            candidate_count=len(candidates),
        )

    if nearest is None:
        return EndpointMatch(status="floating", anchor=anchor, acceptance_radius=acceptance_radius)

    return EndpointMatch(
        status=nearest.status,
        anchor=nearest.anchor,
        node_tag_id=nearest.node_tag_id,
        node_label=nearest.node_label,
        slot_index=nearest.slot_index,
        distance=nearest.distance,
        radial_error=nearest.radial_error,
        angular_error_rad=nearest.angular_error_rad,
        acceptance_radius=nearest.acceptance_radius,
    )


def connection_acceptance_radius(calibration: CalibrationProfile) -> float:
    return calibration.connection_radius + calibration.radial_tolerance


def resolve_graph(
    calibration: CalibrationProfile,
    nodes: Sequence[NodeDefinition],
    edges: Sequence[EdgeDefinition],
    detections: Mapping[int, TagDetection],
) -> GraphState:
    node_instances = tuple(
        derive_node_instance(calibration, node, detections[node.tag_id])
        for node in nodes
        if node.tag_id in detections
    )

    edge_states: list[EdgeState] = []
    triples: list[Triple] = []
    known_tag_ids = {node.tag_id for node in nodes}
    for edge in edges:
        known_tag_ids.add(edge.tag_id_a)
        known_tag_ids.add(edge.tag_id_b)
        tag_a = detections.get(edge.tag_id_a)
        tag_b = detections.get(edge.tag_id_b)
        if tag_a is None or tag_b is None:
            edge_states.append(
                EdgeState(
                    edge=edge,
                    status="partial edge",
                    anchor_a=tag_a.center if tag_a is not None else None,
                    anchor_b=tag_b.center if tag_b is not None else None,
                    match_a=None,
                    match_b=None,
                )
            )
            continue

        match_a = match_endpoint(tag_a.center, node_instances, calibration)
        match_b = match_endpoint(tag_b.center, node_instances, calibration)
        status = "connected" if match_a.status == "connected" and match_b.status == "connected" else "floating"
        if match_a.status != "connected" or match_b.status != "connected":
            status = f"{match_a.status}/{match_b.status}"

        edge_states.append(
            EdgeState(
                edge=edge,
                status=status,
                anchor_a=tag_a.center,
                anchor_b=tag_b.center,
                match_a=match_a,
                match_b=match_b,
            )
        )
        if match_a.status == "connected" and match_b.status == "connected":
            if edge.direction == "a_to_b":
                triples.append(Triple(match_a.node_label or "", edge.label, match_b.node_label or ""))
            else:
                triples.append(Triple(match_b.node_label or "", edge.label, match_a.node_label or ""))

    unique_triples = tuple(sorted(set(triples), key=lambda item: (item.source, item.predicate, item.target)))
    unknown = tuple(sorted(tag_id for tag_id in detections if tag_id not in known_tag_ids))
    return GraphState(
        nodes=node_instances,
        edges=tuple(edge_states),
        triples=unique_triples,
        unknown_tag_ids=unknown,
    )


def nearest_slot(
    anchor: Point,
    node: NodeInstance,
    calibration: CalibrationProfile,
) -> tuple[int, float]:
    angle = angle_between(node.center, anchor)
    base = node.angle_rad
    step = (2.0 * math.pi) / calibration.slot_count
    raw_index = round(normalize_angle(angle - base) / step)
    index = raw_index % calibration.slot_count
    slot_angle = base + step * index
    return index, abs(shortest_angle_delta(angle, slot_angle))


def endpoint_status(radial_error: float, angular_error_rad: float, calibration: CalibrationProfile) -> str:
    if abs(radial_error) > calibration.radial_tolerance:
        return "too close" if radial_error < 0.0 else "too far"
    if angular_error_rad > calibration.angular_tolerance_rad:
        return "wrong slot angle"
    return "connected"


def endpoint_match_score(match: EndpointMatch) -> float:
    radial = abs(match.radial_error or 0.0)
    angular = match.angular_error_rad or 0.0
    return radial + angular * 1000.0


def node_slot_zero_angle(definition: NodeDefinition, tag_angle_rad: float) -> float:
    delta = shortest_angle_delta(tag_angle_rad, definition.reference_tag_angle_rad)
    return normalize_angle(definition.reference_slot_zero_angle_rad + delta)


def node_tag_axis_fraction(slot_count: int) -> float:
    if slot_count != 10:
        raise ValueError("node tag axis fraction is calibrated for 10-slot nodes")
    return math.cos(math.radians(NODE_TAG_EFFECTIVE_AXIS_ANGLE_DEG))


def snap_calibration_tag_angle(node_axis_angle_rad: float, tag_angle_rad: float) -> float:
    quarter_turn = math.pi / 2.0
    delta = shortest_angle_delta(tag_angle_rad, node_axis_angle_rad)
    turns = round(delta / quarter_turn)
    return normalize_angle(node_axis_angle_rad + turns * quarter_turn)


def add(a: Point, b: Point) -> Point:
    return (a[0] + b[0], a[1] + b[1])


def sub(a: Point, b: Point) -> Point:
    return (a[0] - b[0], a[1] - b[1])


def mul(a: Point, scalar: float) -> Point:
    return (a[0] * scalar, a[1] * scalar)


def dot(a: Point, b: Point) -> float:
    return a[0] * b[0] + a[1] * b[1]


def cross(a: Point, b: Point) -> float:
    return a[0] * b[1] - a[1] * b[0]


def length(a: Point) -> float:
    return math.hypot(a[0], a[1])


def distance(a: Point, b: Point) -> float:
    return length(sub(a, b))


def distance_squared(a: Point, b: Point) -> float:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy


def midpoint(a: Point, b: Point) -> Point:
    return ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)


def normalize(a: Point) -> Point:
    size = length(a)
    if size <= 1e-9:
        return (1.0, 0.0)
    return (a[0] / size, a[1] / size)


def rotate(a: Point, angle_rad: float) -> Point:
    cos_value = math.cos(angle_rad)
    sin_value = math.sin(angle_rad)
    return (
        a[0] * cos_value - a[1] * sin_value,
        a[0] * sin_value + a[1] * cos_value,
    )


def unit_from_angle(angle_rad: float) -> Point:
    return (math.cos(angle_rad), math.sin(angle_rad))


def angle_between(a: Point, b: Point) -> float:
    return math.atan2(b[1] - a[1], b[0] - a[0])


def normalize_angle(angle_rad: float) -> float:
    value = angle_rad % (2.0 * math.pi)
    if value < 0.0:
        value += 2.0 * math.pi
    return value


def shortest_angle_delta(a: float, b: float) -> float:
    return (a - b + math.pi) % (2.0 * math.pi) - math.pi


def circular_mean(values: Sequence[float]) -> float:
    items = list(values)
    if not items:
        return 0.0
    return math.atan2(
        sum(math.sin(value) for value in items),
        sum(math.cos(value) for value in items),
    )


def _farthest_points(points: Sequence[Point]) -> tuple[Point, Point]:
    best: tuple[Point, Point] | None = None
    best_distance = -1.0
    for point_a, point_b in itertools.combinations(points, 2):
        current = distance_squared(point_a, point_b)
        if current > best_distance:
            best_distance = current
            best = (point_a, point_b)
    if best is None:
        raise ValueError("need at least two points")
    return best
