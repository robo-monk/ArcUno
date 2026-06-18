from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal


SCHEMA_VERSION = 2
DICTIONARY_NAME = "DICT_4X4_100"
EdgeDirection = Literal["a_to_b", "b_to_a"]


def endpoint_acceptance_margin(radial_tolerance: float, full_edge_tag_distance: float) -> float:
    return radial_tolerance


def default_endpoint_acceptance_radius(
    connection_radius: float,
    radial_tolerance: float,
    full_edge_tag_distance: float,
) -> float:
    return connection_radius + endpoint_acceptance_margin(radial_tolerance, full_edge_tag_distance)


@dataclass(frozen=True)
class CalibrationProfile:
    node_tag_local_offset: tuple[float, float]
    node_tag_reference_angle_rad: float
    slot_zero_angle_rad: float
    slot_count: int
    node_radius: float
    connection_radius: float
    radial_tolerance: float
    endpoint_acceptance_radius: float
    angular_tolerance_rad: float
    full_edge_tag_distance: float
    edge_pairing_tolerance: float
    source_width: int
    source_height: int
    dictionary_name: str = DICTIONARY_NAME
    measured_position_sigma: float = 0.0
    calibration_node_tag_id: int | None = None
    registration_slot_zero_angle_rad: float = 0.0


@dataclass(frozen=True)
class NodeDefinition:
    tag_id: int
    label: str
    reference_tag_angle_rad: float = 0.0
    reference_slot_zero_angle_rad: float = 0.0


@dataclass(frozen=True)
class EdgeDefinition:
    tag_id_a: int
    tag_id_b: int
    label: str
    direction: EdgeDirection


@dataclass
class ArcunoProfile:
    calibration: CalibrationProfile | None = None
    nodes: list[NodeDefinition] = field(default_factory=list)
    edges: list[EdgeDefinition] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    def node_tag_ids(self) -> set[int]:
        return {node.tag_id for node in self.nodes}

    def edge_tag_ids(self) -> set[int]:
        ids: set[int] = set()
        for edge in self.edges:
            ids.add(edge.tag_id_a)
            ids.add(edge.tag_id_b)
        return ids

    def replace_node(self, node: NodeDefinition) -> None:
        self.nodes = [existing for existing in self.nodes if existing.tag_id != node.tag_id]
        self.nodes.append(node)
        self.nodes.sort(key=lambda item: item.tag_id)

    def replace_edge(self, edge: EdgeDefinition) -> None:
        tags = {edge.tag_id_a, edge.tag_id_b}
        self.edges = [
            existing
            for existing in self.edges
            if {existing.tag_id_a, existing.tag_id_b} != tags
        ]
        self.edges.append(edge)
        self.edges.sort(key=lambda item: (min(item.tag_id_a, item.tag_id_b), max(item.tag_id_a, item.tag_id_b)))


def load_profile(path: Path) -> ArcunoProfile:
    if not path.exists():
        return ArcunoProfile()
    with path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)
    return profile_from_dict(raw)


def save_profile(path: Path, profile: ArcunoProfile) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(profile_to_dict(profile), handle, indent=2, sort_keys=True)
        handle.write("\n")
    temp_path.replace(path)


def profile_to_dict(profile: ArcunoProfile) -> dict[str, Any]:
    return {
        "schema_version": profile.schema_version,
        "calibration": _calibration_to_dict(profile.calibration),
        "nodes": [asdict(node) for node in profile.nodes],
        "edges": [asdict(edge) for edge in profile.edges],
    }


def profile_from_dict(raw: dict[str, Any]) -> ArcunoProfile:
    version = int(raw.get("schema_version", 0))
    if version not in (1, SCHEMA_VERSION):
        raise ValueError(f"unsupported Arcuno profile schema_version {version}")

    calibration_raw = raw.get("calibration")
    calibration = None
    if calibration_raw is not None:
        connection_radius = float(calibration_raw["connection_radius"])
        radial_tolerance = float(calibration_raw["radial_tolerance"])
        full_edge_tag_distance = float(calibration_raw["full_edge_tag_distance"])
        calibration = CalibrationProfile(
            node_tag_local_offset=_float_pair(calibration_raw["node_tag_local_offset"]),
            node_tag_reference_angle_rad=_normalize_angle(float(calibration_raw.get("node_tag_reference_angle_rad", 0.0))),
            slot_zero_angle_rad=_normalize_angle(float(calibration_raw["slot_zero_angle_rad"])),
            slot_count=int(calibration_raw["slot_count"]),
            node_radius=float(calibration_raw.get("node_radius", connection_radius)),
            connection_radius=connection_radius,
            radial_tolerance=radial_tolerance,
            endpoint_acceptance_radius=float(
                calibration_raw.get(
                    "endpoint_acceptance_radius",
                    default_endpoint_acceptance_radius(
                        connection_radius,
                        radial_tolerance,
                        full_edge_tag_distance,
                    ),
                )
            ),
            angular_tolerance_rad=float(calibration_raw["angular_tolerance_rad"]),
            full_edge_tag_distance=full_edge_tag_distance,
            edge_pairing_tolerance=float(calibration_raw["edge_pairing_tolerance"]),
            source_width=int(calibration_raw["source_width"]),
            source_height=int(calibration_raw["source_height"]),
            dictionary_name=str(calibration_raw.get("dictionary_name", DICTIONARY_NAME)),
            measured_position_sigma=float(calibration_raw.get("measured_position_sigma", 0.0)),
            calibration_node_tag_id=_optional_int(calibration_raw.get("calibration_node_tag_id")),
            registration_slot_zero_angle_rad=_normalize_angle(
                float(
                    calibration_raw.get(
                        "registration_slot_zero_angle_rad",
                        float(calibration_raw.get("node_tag_reference_angle_rad", 0.0))
                        + float(calibration_raw.get("slot_zero_angle_rad", 0.0)),
                    )
                )
            ),
        )

    nodes = [
        NodeDefinition(
            tag_id=int(item["tag_id"]),
            label=str(item["label"]),
            reference_tag_angle_rad=_normalize_angle(float(item.get("reference_tag_angle_rad", 0.0))),
            reference_slot_zero_angle_rad=_normalize_angle(
                float(
                    item.get(
                        "reference_slot_zero_angle_rad",
                        0.0 if calibration is None else calibration.registration_slot_zero_angle_rad,
                    )
                )
            ),
        )
        for item in raw.get("nodes", [])
    ]
    edges = [
        EdgeDefinition(
            tag_id_a=int(item["tag_id_a"]),
            tag_id_b=int(item["tag_id_b"]),
            label=str(item["label"]),
            direction=_edge_direction(item["direction"]),
        )
        for item in raw.get("edges", [])
    ]
    return ArcunoProfile(calibration=calibration, nodes=nodes, edges=edges, schema_version=SCHEMA_VERSION)


def _calibration_to_dict(calibration: CalibrationProfile | None) -> dict[str, Any] | None:
    if calibration is None:
        return None
    data = asdict(calibration)
    data["node_tag_local_offset"] = list(calibration.node_tag_local_offset)
    return data


def _float_pair(value: Any) -> tuple[float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"expected float pair, got {value!r}")
    return (float(value[0]), float(value[1]))


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _normalize_angle(value: float) -> float:
    return value % 6.283185307179586


def _edge_direction(value: Any) -> EdgeDirection:
    if value not in ("a_to_b", "b_to_a"):
        raise ValueError(f"unsupported edge direction {value!r}")
    return value
