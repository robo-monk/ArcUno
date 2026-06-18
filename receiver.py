#!/usr/bin/env python3
"""Receive full-resolution JPEG frames from the Android Camera2 sender.

The Android app connects to 127.0.0.1:27183 on the device. With
`adb reverse tcp:27183 tcp:27183`, that connection lands on this script.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from arcuno.graph import (
    CalibrationResult,
    CalibrationRoles,
    EdgePairCandidate,
    EndpointMatch,
    GraphState,
    TagDetection,
    Triple,
    calibrate_from_samples,
    connection_acceptance_radius,
    detection_from_corners,
    derive_calibration_node_instance,
    derive_node_instance,
    pair_edge_tags,
    resolve_graph,
    snap_calibration_tag_angle,
)
from arcuno.profile import (
    EdgeDefinition,
    NodeDefinition,
    load_profile,
    profile_to_dict,
    save_profile,
)


HEADER = struct.Struct(">4sQQQIII")
MAGIC = b"ARC1"
DEFAULT_PORT = 27183
WINDOW_NAME = "Arcuno Camera Link"
DEFAULT_SETTINGS_PATH = Path(".arcuno_receiver_settings.json")
DEFAULT_TRACE_DIR = Path("arcuno_runs")
PREVIEW_VIDEO_OPACITY = 0.42
DISPLAY_BACKGROUND_COLOR = (4, 4, 4)
PREVIEW_EDGE_CONNECTED_COLOR = (36, 205, 255)
PREVIEW_EDGE_INCOMPLETE_COLOR = (255, 150, 110)
PREVIEW_EDGE_LABEL_COLOR = (245, 248, 255)
TRACE_SCHEMA_VERSION = 1
TRACE_MIN_SNAPSHOT_INTERVAL_S = 0.1
TRACE_FLUSH_EVERY_LINES = 30

DisplayViewport = tuple[int, int, int, int]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Receive Arcuno Camera Link JPEG frames")
    parser.add_argument("--bind", default="127.0.0.1", help="Host address to bind")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP port")
    parser.add_argument("--dir", default="captures", help="Directory for received JPEGs")
    parser.add_argument("--save", action="store_true", help="Write every received frame to --dir (off by default)")
    parser.add_argument("--max-frames", type=int, default=0, help="Stop after this many frames")
    parser.add_argument("--no-adb-reverse", action="store_true", help="Do not run adb reverse")
    parser.add_argument("--quiet", action="store_true", help="Only print summary lines")
    parser.add_argument("--no-window", action="store_true", help="Disable OpenCV display/detection")
    parser.add_argument("--windowed", action="store_true", help="Do not make the OpenCV display fullscreen")
    parser.add_argument(
        "--decode-reduction",
        type=int,
        choices=(1, 2, 4, 8),
        default=2,
        help="JPEG decode reduction for live display/detection; 2 is faster than full size",
    )
    parser.add_argument(
        "--window-width",
        type=int,
        default=1400,
        help="Resize displayed frame to this width; use 0 for full size",
    )
    parser.add_argument(
        "--arcuno",
        action="store_true",
        help="Enable the Arcuno calibration, definition, and graph debug workflow",
    )
    parser.add_argument(
        "--profile",
        type=Path,
        default=Path("arcuno_profile.json"),
        help="Arcuno JSON profile path",
    )
    parser.add_argument(
        "--settings",
        type=Path,
        default=DEFAULT_SETTINGS_PATH,
        help="Receiver display settings path",
    )
    parser.add_argument(
        "--trace-dir",
        type=Path,
        default=DEFAULT_TRACE_DIR,
        help="Directory for per-run Arcuno arrangement JSONL traces",
    )
    parser.add_argument(
        "--no-trace",
        action="store_true",
        help="Disable the default Arcuno arrangement JSONL trace",
    )
    return parser.parse_args()


def semantic_triples_to_turtle(triples: tuple[Triple, ...]) -> str:
    lines: list[str] = []
    for triple in triples:
        lines.append(
            f"{_turtle_iri(triple.source)} "
            f"{_turtle_iri(triple.predicate)} "
            f"{_turtle_iri(triple.target)} ."
        )
    return "\n".join(lines) + ("\n" if lines else "")


def _turtle_iri(value: str) -> str:
    return f"<{quote(value, safe='-._~')}>"


@dataclass
class ReceiverSettings:
    display_rotation_steps: int = 0


def load_receiver_settings(path: Path) -> ReceiverSettings:
    if not path.exists():
        return ReceiverSettings()
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        degrees = int(raw.get("display_rotation_degrees", 0))
        if degrees % 90 != 0:
            raise ValueError("display_rotation_degrees must be a multiple of 90")
        return ReceiverSettings(display_rotation_steps=(degrees // 90) % 4)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"Could not load receiver settings from {path}: {exc}", file=sys.stderr)
        return ReceiverSettings()


def save_receiver_settings(path: Path, settings: ReceiverSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "schema_version": 1,
                "display_rotation_degrees": (settings.display_rotation_steps % 4) * 90,
            },
            handle,
            indent=2,
            sort_keys=True,
        )
        handle.write("\n")
    os.replace(temp_path, path)


def unrotated_display_size(display_shape: tuple[int, ...], rotation_steps: int) -> tuple[int, int]:
    height, width = display_shape[:2]
    if rotation_steps % 2:
        return height, width
    return width, height


def source_point_to_display_point(
    display_shape: tuple[int, ...],
    source_size: tuple[int, int],
    point: tuple[float, float],
    rotation_steps: int,
    viewport: DisplayViewport | None = None,
) -> tuple[int, int]:
    source_width, source_height = source_size
    if source_width <= 0 or source_height <= 0:
        return (int(round(point[0])), int(round(point[1])))

    viewport_x, viewport_y, viewport_width, viewport_height = display_viewport(display_shape, viewport)
    unrotated_width, unrotated_height = unrotated_display_size(
        (viewport_height, viewport_width),
        rotation_steps,
    )
    x = point[0] * unrotated_width / float(source_width)
    y = point[1] * unrotated_height / float(source_height)
    steps = rotation_steps % 4
    if steps == 1:
        x, y = unrotated_height - y, x
    elif steps == 2:
        x, y = unrotated_width - x, unrotated_height - y
    elif steps == 3:
        x, y = y, unrotated_width - x

    x += viewport_x
    y += viewport_y
    return (
        max(viewport_x, min(viewport_x + viewport_width - 1, int(round(x)))),
        max(viewport_y, min(viewport_y + viewport_height - 1, int(round(y)))),
    )


def source_length_to_display_length(
    display_shape: tuple[int, ...],
    source_size: tuple[int, int],
    value: float,
    rotation_steps: int,
    viewport: DisplayViewport | None = None,
) -> int:
    source_width, source_height = source_size
    if source_width <= 0 or source_height <= 0:
        return int(round(value))
    _viewport_x, _viewport_y, viewport_width, viewport_height = display_viewport(display_shape, viewport)
    unrotated_width, unrotated_height = unrotated_display_size(
        (viewport_height, viewport_width),
        rotation_steps,
    )
    scale = ((unrotated_width / float(source_width)) + (unrotated_height / float(source_height))) / 2.0
    return int(round(value * scale))


def display_viewport(
    display_shape: tuple[int, ...],
    viewport: DisplayViewport | None,
) -> DisplayViewport:
    height, width = display_shape[:2]
    if viewport is None:
        return (0, 0, width, height)
    x, y, viewport_width, viewport_height = viewport
    x = max(0, min(width - 1, x))
    y = max(0, min(height - 1, y))
    viewport_width = max(1, min(width - x, viewport_width))
    viewport_height = max(1, min(height - y, viewport_height))
    return (x, y, viewport_width, viewport_height)


def configure_adb_reverse(port: int) -> None:
    cmd = ["adb", "reverse", f"tcp:{port}", f"tcp:{port}"]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        print(f"adb reverse ready: device tcp:{port} -> Mac tcp:{port}")
    except FileNotFoundError:
        print("adb not found; run adb reverse manually or pass --no-adb-reverse", file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip()
        print(f"adb reverse failed: {stderr}", file=sys.stderr)


def recv_exact(conn: socket.socket, size: int) -> bytes:
    data = bytearray(size)
    view = memoryview(data)
    offset = 0
    while offset < size:
        received = conn.recv_into(view[offset:])
        if received == 0:
            raise EOFError("connection closed")
        offset += received
    return bytes(data)


def save_frame(output_dir: Path, sequence: int, sensor_ns: int, payload: bytes) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    final_path = output_dir / f"frame_{sequence:08d}_{sensor_ns}.jpg"
    temp_path = final_path.with_suffix(".tmp")
    with temp_path.open("wb") as handle:
        handle.write(payload)
    os.replace(temp_path, final_path)
    return final_path


def make_trace_path(trace_dir: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"arcuno_run_{stamp}_{os.getpid()}"
    for index in range(1000):
        suffix = "" if index == 0 else f"_{index:03d}"
        path = trace_dir / f"{stem}{suffix}.jsonl"
        if not path.exists():
            return path
    raise RuntimeError(f"could not create a unique trace path in {trace_dir}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class JsonlTraceWriter:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._started_at = time.monotonic()
        self._closed = False
        self._failed = False
        self._lines_since_flush = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = path.open("w", encoding="utf-8", buffering=1)

    def write(self, event_type: str, payload: dict[str, Any] | None = None, *, flush: bool = False) -> None:
        if self._closed or self._failed:
            return
        record: dict[str, Any] = {
            "schema_version": TRACE_SCHEMA_VERSION,
            "type": event_type,
            "wall_time": utc_now_iso(),
            "elapsed_s": round(time.monotonic() - self._started_at, 3),
        }
        if payload is not None:
            record.update(payload)
        try:
            self._handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._lines_since_flush += 1
            if flush or self._lines_since_flush >= TRACE_FLUSH_EVERY_LINES:
                self._handle.flush()
                self._lines_since_flush = 0
        except OSError as exc:
            self._failed = True
            print(f"Arcuno trace disabled after write failure: {exc}", file=sys.stderr)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._handle.flush()
            self._handle.close()
        except OSError as exc:
            print(f"Could not close Arcuno trace {self.path}: {exc}", file=sys.stderr)


def arrangement_trace_payload(
    phase: str,
    sequence: int,
    source_size: tuple[int, int],
    detections: dict[int, TagDetection],
    graph: GraphState,
    profile_revision: int,
    display_rotation_steps: int,
    display_viewport: DisplayViewport | None,
) -> dict[str, Any]:
    return {
        "profile_revision": profile_revision,
        "phase": phase,
        "frame": {
            "sequence": int(sequence),
            "source_size": [int(source_size[0]), int(source_size[1])],
        },
        "display": {
            "rotation_degrees": int((display_rotation_steps % 4) * 90),
            "viewport": list(display_viewport) if display_viewport is not None else None,
        },
        "detections": [_tag_detection_payload(detection) for detection in sorted(detections.values(), key=lambda item: item.tag_id)],
        "nodes": [_node_trace_payload(node) for node in graph.nodes],
        "edges": [_edge_trace_payload(edge_state, detections) for edge_state in graph.edges],
        "triples": [triple.as_dict() for triple in graph.triples],
        "unknown_tag_ids": list(graph.unknown_tag_ids),
    }


def arrangement_trace_signature(payload: dict[str, Any]) -> str:
    stable_payload = {
        key: value
        for key, value in payload.items()
        if key not in ("frame", "display")
    }
    return json.dumps(stable_payload, sort_keys=True, separators=(",", ":"))


def _tag_detection_payload(detection: TagDetection) -> dict[str, Any]:
    return {
        "tag_id": detection.tag_id,
        "center": _point_payload(detection.center),
        "angle_rad": _angle_payload(detection.angle_rad),
        "angle_deg": _number_payload(math.degrees(detection.angle_rad), 3),
        "corners": [_point_payload(point) for point in detection.corners],
    }


def _node_trace_payload(node) -> dict[str, Any]:
    return {
        "tag_id": node.tag_id,
        "label": node.label,
        "center": _point_payload(node.center),
        "angle_rad": _angle_payload(node.angle_rad),
        "angle_deg": _number_payload(math.degrees(node.angle_rad), 3),
    }


def _edge_trace_payload(edge_state, detections: dict[int, TagDetection]) -> dict[str, Any]:
    edge = edge_state.edge
    center = _edge_center(edge_state.anchor_a, edge_state.anchor_b)
    angle = _edge_angle(edge_state.anchor_a, edge_state.anchor_b)
    payload: dict[str, Any] = {
        "tag_ids": [edge.tag_id_a, edge.tag_id_b],
        "label": edge.label,
        "direction": edge.direction,
        "status": edge_state.status,
        "center": _point_payload(center) if center is not None else None,
        "angle_rad": _angle_payload(angle) if angle is not None else None,
        "angle_deg": _number_payload(math.degrees(angle), 3) if angle is not None else None,
        "endpoints": {
            "a": _edge_endpoint_payload(edge.tag_id_a, edge_state.anchor_a, detections, edge_state.match_a),
            "b": _edge_endpoint_payload(edge.tag_id_b, edge_state.anchor_b, detections, edge_state.match_b),
        },
    }
    return payload


def _edge_endpoint_payload(
    tag_id: int,
    anchor: tuple[float, float] | None,
    detections: dict[int, TagDetection],
    match: EndpointMatch | None,
) -> dict[str, Any]:
    detection = detections.get(tag_id)
    return {
        "tag_id": tag_id,
        "anchor": _point_payload(anchor) if anchor is not None else None,
        "tag_angle_rad": _angle_payload(detection.angle_rad) if detection is not None else None,
        "tag_angle_deg": _number_payload(math.degrees(detection.angle_rad), 3) if detection is not None else None,
        "match": _endpoint_match_payload(match),
    }


def _endpoint_match_payload(match: EndpointMatch | None) -> dict[str, Any] | None:
    if match is None:
        return None
    return {
        "status": match.status,
        "anchor": _point_payload(match.anchor),
        "node_tag_id": match.node_tag_id,
        "node_label": match.node_label,
        "slot_index": match.slot_index,
        "distance": _number_payload(match.distance),
        "radial_error": _number_payload(match.radial_error),
        "angular_error_rad": _angle_payload(match.angular_error_rad),
        "acceptance_radius": _number_payload(match.acceptance_radius),
        "candidate_count": match.candidate_count,
    }


def _edge_center(
    anchor_a: tuple[float, float] | None,
    anchor_b: tuple[float, float] | None,
) -> tuple[float, float] | None:
    if anchor_a is None:
        return anchor_b
    if anchor_b is None:
        return anchor_a
    return ((anchor_a[0] + anchor_b[0]) / 2.0, (anchor_a[1] + anchor_b[1]) / 2.0)


def _edge_angle(
    anchor_a: tuple[float, float] | None,
    anchor_b: tuple[float, float] | None,
) -> float | None:
    if anchor_a is None or anchor_b is None:
        return None
    return math.atan2(anchor_b[1] - anchor_a[1], anchor_b[0] - anchor_a[0])


def _point_payload(point: tuple[float, float]) -> list[float]:
    return [_number_payload(point[0]), _number_payload(point[1])]


def _angle_payload(value: float | None) -> float | None:
    return None if value is None else _number_payload(value, 6)


def _number_payload(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(float(value), digits)


def format_stats(window: deque[tuple[float, int]]) -> tuple[float, float]:
    if len(window) < 2:
        return 0.0, 0.0
    elapsed = max(0.001, window[-1][0] - window[0][0])
    byte_count = sum(item[1] for item in window)
    return (len(window) - 1) / elapsed, (byte_count / 1_000_000.0) / elapsed


@dataclass(frozen=True)
class ReceivedFrame:
    sequence: int
    sensor_ns: int
    app_ns: int
    width: int
    height: int
    payload: bytes
    payload_size: int
    received_at: float
    recv_ms: float
    received_count: int
    receive_fps: float
    receive_mbps: float


class LatestFrameStore:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._latest: ReceivedFrame | None = None
        self._closed = False
        self._error: BaseException | None = None

    def put(self, frame: ReceivedFrame) -> None:
        with self._condition:
            self._latest = frame
            self._condition.notify_all()

    def close(self, error: BaseException | None = None) -> None:
        with self._condition:
            self._closed = True
            self._error = error
            self._condition.notify_all()

    def wait_next(self, last_sequence: int, timeout: float) -> ReceivedFrame | None:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                if self._latest is not None and self._latest.sequence != last_sequence:
                    return self._latest
                if self._closed:
                    if self._error is not None:
                        raise self._error
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)


@dataclass(frozen=True)
class ArcunoButton:
    action: str
    label: str
    rect: tuple[int, int, int, int]


class ArcunoController:
    def __init__(self, profile_path: Path, trace_writer: JsonlTraceWriter | None = None) -> None:
        self.profile_path = profile_path
        self.profile = load_profile(profile_path)
        self.trace_writer = trace_writer
        self.profile_revision = 0
        self.phase = self._initial_phase()
        self.buttons: list[ArcunoButton] = []
        self.pending_actions: deque[str] = deque()
        self.last_live_frame = None
        self.last_live_detections: dict[int, TagDetection] = {}
        self.last_source_size: tuple[int, int] = (0, 0)
        self.frozen_frame = None
        self.frozen_detections: dict[int, TagDetection] = {}
        self.frozen_source_size: tuple[int, int] = (0, 0)
        self.calibration_samples: list[dict[int, TagDetection]] = []
        self.calibration_started_at: float | None = None
        self.calibration_review: CalibrationResult | None = None
        self.edge_pair_preview: tuple[EdgePairCandidate, ...] = ()
        self.last_triples_json = ""
        self.last_edge_debug_json = ""
        self.current_debug_triples = ()
        self.display_rotation_steps = 0
        self.display_viewport: DisplayViewport | None = None
        self.last_trace_signature = ""
        self.last_trace_snapshot_at = 0.0
        print(f"Arcuno profile: {self.profile_path.resolve()}")
        self._trace_event(
            "controller_started",
            {
                "phase": self.phase,
                "profile_path": str(self.profile_path.resolve()),
                "profile_revision": self.profile_revision,
                "profile": profile_to_dict(self.profile),
            },
            flush=True,
        )

    def _initial_phase(self) -> str:
        if self.profile.calibration is None:
            return "calibration"
        if not self.profile.nodes:
            return "nodes"
        if not self.profile.edges:
            return "edges"
        return "preview"

    def observe_live(
        self,
        frame,
        detections: dict[int, TagDetection],
        source_size: tuple[int, int],
    ) -> None:
        self.last_live_frame = frame.copy()
        self.last_live_detections = dict(detections)
        self.last_source_size = source_size

        if self.phase != "calibration_collecting" or self.calibration_started_at is None:
            return

        if len(detections) >= 5:
            self.calibration_samples.append(dict(detections))

        elapsed = time.monotonic() - self.calibration_started_at
        enough_samples = len(self.calibration_samples) >= 10
        reached_frame_limit = len(self.calibration_samples) >= 60
        reached_time_limit = elapsed >= 3.0 and enough_samples
        if reached_frame_limit or reached_time_limit:
            self._finish_calibration_capture(source_size)

    def render_context(
        self,
        live_frame,
        live_detections: dict[int, TagDetection],
        live_source_size: tuple[int, int],
    ):
        if self.frozen_frame is not None:
            return self.frozen_frame.copy(), dict(self.frozen_detections), self.frozen_source_size
        return live_frame, live_detections, live_source_size

    def set_display_rotation(self, steps: int) -> None:
        self.display_rotation_steps = steps % 4

    def set_display_viewport(self, viewport: DisplayViewport | None) -> None:
        self.display_viewport = viewport

    def handle_key(self, key: int) -> None:
        if key in (255, -1):
            return
        mapping = {
            ord("c"): "capture",
            ord("y"): "confirm",
            ord("n"): "next",
            ord("b"): "back",
            ord("r"): "redo",
            ord("s"): "save",
            ord("e"): "export",
            ord("M"): "mode",
        }
        action = mapping.get(key)
        if action is not None:
            self.handle_action(action)

    def handle_mouse(self, event: int, x: int, y: int, flags: int, param) -> None:
        cv2 = param
        if event != cv2.EVENT_LBUTTONDOWN:
            return
        for button in self.buttons:
            x1, y1, x2, y2 = button.rect
            if x1 <= x <= x2 and y1 <= y <= y2:
                self.pending_actions.append(button.action)
                return

    def handle_pending_actions(self) -> None:
        while self.pending_actions:
            self.handle_action(self.pending_actions.popleft())

    def handle_action(self, action: str) -> None:
        phase_before = self.phase
        self._trace_event(
            "action",
            {
                "action": action,
                "phase_before": phase_before,
                "profile_revision": self.profile_revision,
            },
        )
        self._handle_action(action)
        if self.phase != phase_before:
            self._trace_event(
                "phase_changed",
                {
                    "phase_before": phase_before,
                    "phase": self.phase,
                    "profile_revision": self.profile_revision,
                },
                flush=True,
            )

    def _handle_action(self, action: str) -> None:
        if action == "capture":
            if self.phase == "calibration":
                self._start_calibration_capture()
            elif self.phase == "nodes":
                self._capture_nodes()
            elif self.phase == "edges":
                self._capture_edges()
            return

        if action == "confirm":
            if self.phase == "calibration_review" and self.calibration_review is not None:
                self._accept_calibration()
            return

        if action == "next":
            if self.phase == "calibration_review":
                self._prompt_manual_calibration_roles()
            elif self.phase == "calibration" and self.profile.calibration is not None:
                self._clear_freeze()
                self.phase = "nodes"
            elif self.phase == "nodes" and self.profile.calibration is not None:
                self._clear_freeze()
                self.phase = "edges"
            elif self.phase == "edges" and self.profile.calibration is not None:
                self._clear_freeze()
                self.phase = "preview"
            return

        if action == "back":
            self._clear_freeze()
            if self.phase in ("preview", "debug"):
                self.phase = "edges"
            elif self.phase == "edges":
                self.phase = "nodes"
            elif self.phase == "nodes":
                self.phase = "calibration"
            elif self.phase == "calibration_review":
                self.phase = "calibration"
            return

        if action == "redo":
            self._redo_phase()
            return

        if action == "save":
            self._save_profile()
            return

        if action == "export":
            if self.phase == "debug":
                self._export_semantic_triples()
            return

        if action == "mode":
            self._toggle_live_mode()
            return

    def draw(
        self,
        cv2,
        np,
        frame,
        detections: dict[int, TagDetection],
        source_size: tuple[int, int],
        sequence: int,
        fps: float,
        mbps: float,
    ) -> list[str]:
        if self.phase == "debug":
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR, dst=frame)
        elif self.phase == "preview":
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR, dst=frame)
            cv2.addWeighted(
                frame,
                PREVIEW_VIDEO_OPACITY,
                np.zeros_like(frame),
                1.0 - PREVIEW_VIDEO_OPACITY,
                0.0,
                dst=frame,
            )
        self._draw_detected_tags(cv2, np, frame, detections, source_size)
        self._draw_phase_geometry(cv2, frame, detections, source_size, sequence)
        if self.phase == "preview":
            return []
        ids = sorted(detections)
        hud_lines = [
            f"phase: {self._phase_title()}",
            self._instruction_line(),
            f"frame {sequence:08d}  {source_size[0]}x{source_size[1]}",
            "tags: "
            + str(len(ids))
            + (f"  ids: {', '.join(str(value) for value in ids)}" if ids else ""),
            f"{fps:.2f} fps  {mbps:.1f} MB/s",
        ]
        warning = self._source_size_warning(source_size)
        if warning is not None:
            hud_lines.insert(2, warning)
        return hud_lines

    def draw_controls(self, cv2, display) -> None:
        actions = self._button_actions()
        self.buttons = []
        if not actions:
            return

        height, width = display.shape[:2]
        x = 16
        y = max(16, height - 50)
        button_height = 34
        gap = 8
        for action, label in actions:
            text_size, _baseline = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1)
            button_width = max(86, text_size[0] + 24)
            if x + button_width + 16 > width:
                break
            rect = (x, y, x + button_width, y + button_height)
            self.buttons.append(ArcunoButton(action=action, label=label, rect=rect))
            cv2.rectangle(display, (rect[0], rect[1]), (rect[2], rect[3]), (34, 34, 34), -1)
            cv2.rectangle(display, (rect[0], rect[1]), (rect[2], rect[3]), (220, 220, 220), 1)
            cv2.putText(
                display,
                label,
                (rect[0] + 12, rect[1] + 23),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 255, 255),
                1,
                cv2.LINE_AA,
            )
            x += button_width + gap

    def _button_actions(self) -> list[tuple[str, str]]:
        if self.phase == "calibration":
            return [("capture", "Capture c"), ("redo", "Redo r"), ("save", "Save s")]
        if self.phase == "calibration_collecting":
            return [("redo", "Cancel r")]
        if self.phase == "calibration_review":
            if self.calibration_review is None:
                return [("next", "Manual n"), ("redo", "Redo r"), ("save", "Save s")]
            return [("confirm", "Confirm y"), ("next", "Manual n"), ("redo", "Redo r"), ("save", "Save s")]
        if self.phase == "nodes":
            return [("capture", "Capture c"), ("next", "Next n"), ("back", "Back b"), ("redo", "Redo r"), ("save", "Save s")]
        if self.phase == "edges":
            return [("capture", "Capture c"), ("next", "Preview n"), ("back", "Back b"), ("redo", "Redo r"), ("save", "Save s")]
        if self.phase == "debug":
            return [("mode", "Preview M"), ("export", "Export e"), ("back", "Back b"), ("save", "Save s")]
        return []

    def _start_calibration_capture(self) -> None:
        self._clear_freeze()
        self.calibration_samples = []
        self.calibration_review = None
        self.calibration_started_at = time.monotonic()
        self.phase = "calibration_collecting"
        print("Calibration capture started: hold the five-tag fixture still.")

    def _finish_calibration_capture(self, source_size: tuple[int, int]) -> None:
        self.calibration_started_at = None
        if len(self.calibration_samples) < 10:
            print("Calibration failed: fewer than 10 valid five-tag samples were captured.")
            self.phase = "calibration"
            return
        try:
            self.calibration_review = calibrate_from_samples(
                self.calibration_samples,
                roles=None,
                source_width=source_size[0],
                source_height=source_size[1],
            )
        except Exception as exc:
            print(f"Calibration guess failed: {exc}")
            self._freeze_current()
            print("Press n to enter calibration tag ids manually, or r to retry.")
            self.phase = "calibration_review"
            return
        self._freeze_current()
        roles = self.calibration_review.roles.as_tuple()
        print(f"Calibration guess A B C D E: {roles}. Press y to accept, n to enter ids manually.")
        self.phase = "calibration_review"

    def _prompt_manual_calibration_roles(self) -> None:
        if not self.calibration_samples:
            print("No calibration samples are available. Capture calibration again.")
            self.phase = "calibration"
            return
        while True:
            raw = input("Enter calibration tag ids as A B C D E: ").strip()
            parts = raw.replace(",", " ").split()
            if len(parts) != 5:
                print("Expected exactly five ids.")
                continue
            try:
                ids = [int(part) for part in parts]
            except ValueError:
                print("Ids must be integers.")
                continue
            try:
                self.calibration_review = calibrate_from_samples(
                    self.calibration_samples,
                    roles=CalibrationRoles(*ids),
                    source_width=self.last_source_size[0],
                    source_height=self.last_source_size[1],
                )
            except Exception as exc:
                print(f"Manual calibration failed: {exc}")
                continue
            self._freeze_current()
            print("Manual calibration roles loaded. Press y to confirm.")
            self.phase = "calibration_review"
            return

    def _accept_calibration(self) -> None:
        if self.calibration_review is None:
            return
        self.profile.calibration = self.calibration_review.calibration
        self.profile.nodes = []
        self.profile.edges = []
        self._save_profile()
        self._clear_freeze()
        self.phase = "nodes"
        print("Calibration accepted. Register node tags next.")

    def _capture_nodes(self) -> None:
        if self.profile.calibration is None:
            print("Calibrate before registering nodes.")
            self.phase = "calibration"
            return
        self._freeze_current()
        existing = self.profile.node_tag_ids()
        candidates = sorted(tag_id for tag_id in self.frozen_detections if tag_id not in existing)
        if not candidates:
            print("No unregistered node tags found in the captured frame.")
            return
        print(f"Node candidates: {candidates}")
        for tag_id in candidates:
            label = self._prompt_non_empty(f"Label for node tag {tag_id}: ")
            self.profile.replace_node(
                NodeDefinition(
                    tag_id=tag_id,
                    label=label,
                    reference_tag_angle_rad=snap_calibration_tag_angle(
                        self.profile.calibration.registration_slot_zero_angle_rad,
                        self.frozen_detections[tag_id].angle_rad,
                    ),
                    reference_slot_zero_angle_rad=self.profile.calibration.registration_slot_zero_angle_rad,
                )
            )
        self._save_profile()
        print("Node registration updated. Press n for edge registration or c to capture more nodes.")

    def _capture_edges(self) -> None:
        if self.profile.calibration is None:
            print("Calibrate before registering edges.")
            self.phase = "calibration"
            return
        self._freeze_current()
        result = pair_edge_tags(
            self.frozen_detections,
            self.profile.calibration,
            self.profile.node_tag_ids(),
        )
        self.edge_pair_preview = result.pairs
        pairs = list(result.pairs)
        if result.ambiguous or result.unmatched_tag_ids or not pairs:
            print(f"Suggested edge pairs: {[(pair.tag_id_a, pair.tag_id_b) for pair in pairs]}")
            if result.unmatched_tag_ids:
                print(f"Unmatched edge tags: {list(result.unmatched_tag_ids)}")
            pairs = self._prompt_manual_edge_pairs(pairs)
        if not pairs:
            print("No edge pairs registered from this capture.")
            return
        for pair in pairs:
            label = self._prompt_non_empty(f"Label for edge {pair.tag_id_a}-{pair.tag_id_b}: ")
            direction = self._prompt_edge_direction(pair)
            self.profile.replace_edge(
                EdgeDefinition(
                    tag_id_a=pair.tag_id_a,
                    tag_id_b=pair.tag_id_b,
                    label=label,
                    direction=direction,
                )
            )
        self._save_profile()
        print("Edge registration updated. Press n for preview or c to capture more edges.")

    def _prompt_manual_edge_pairs(self, default_pairs: list[EdgePairCandidate]) -> list[EdgePairCandidate]:
        default_text = ",".join(f"{pair.tag_id_a}-{pair.tag_id_b}" for pair in default_pairs)
        prompt = "Enter edge pairs as A-B,C-D"
        if default_text:
            prompt += f" or blank for suggestions ({default_text})"
        prompt += ": "
        while True:
            raw = input(prompt).strip()
            if not raw and default_pairs:
                return default_pairs
            if not raw:
                return []
            pairs: list[EdgePairCandidate] = []
            try:
                for chunk in raw.replace(" ", "").split(","):
                    tag_a_text, tag_b_text = chunk.split("-", 1)
                    tag_a = int(tag_a_text)
                    tag_b = int(tag_b_text)
                    if tag_a not in self.frozen_detections or tag_b not in self.frozen_detections:
                        raise ValueError(f"{tag_a}-{tag_b} is not visible in the captured frame")
                    distance = math.dist(
                        self.frozen_detections[tag_a].center,
                        self.frozen_detections[tag_b].center,
                    )
                    pairs.append(
                        EdgePairCandidate(
                            tag_id_a=tag_a,
                            tag_id_b=tag_b,
                            distance=distance,
                            error=abs(distance - self.profile.calibration.full_edge_tag_distance),
                        )
                    )
            except ValueError as exc:
                print(f"Invalid edge pair list: {exc}")
                continue
            return pairs

    def _prompt_edge_direction(self, pair: EdgePairCandidate) -> str:
        while True:
            raw = input(
                f"Direction for {pair.tag_id_a}-{pair.tag_id_b}: "
                f"[a] {pair.tag_id_a}->{pair.tag_id_b}, [b] {pair.tag_id_b}->{pair.tag_id_a}: "
            ).strip().lower()
            if raw in ("a", "a_to_b", "->"):
                return "a_to_b"
            if raw in ("b", "b_to_a", "<-"):
                return "b_to_a"
            print("Enter 'a' or 'b'.")

    def _prompt_non_empty(self, prompt: str) -> str:
        while True:
            value = input(prompt).strip()
            if value:
                return value
            print("Label cannot be empty.")

    def _export_semantic_triples(self) -> None:
        print()
        print("SEMANTIC_TRIPLES_TTL_BEGIN")
        print(semantic_triples_to_turtle(self.current_debug_triples), end="")
        print("SEMANTIC_TRIPLES_TTL_END")
        input("Press Enter after copying the Turtle export to acknowledge export.")
        print("Turtle export acknowledged.")

    def _redo_phase(self) -> None:
        self._clear_freeze()
        self.calibration_samples = []
        self.calibration_started_at = None
        self.calibration_review = None
        self.edge_pair_preview = ()
        if self.phase in ("calibration", "calibration_collecting", "calibration_review"):
            self.profile.calibration = None
            self.profile.nodes = []
            self.profile.edges = []
            self.phase = "calibration"
        elif self.phase == "nodes":
            self.profile.nodes = []
        elif self.phase == "edges":
            self.profile.edges = []
        elif self.phase in ("preview", "debug"):
            self.phase = "edges"
            self.current_debug_triples = ()
        self._save_profile()
        print(f"Redo current phase: {self._phase_title()}")

    def _toggle_live_mode(self) -> None:
        if self.phase == "preview":
            self.phase = "debug"
            print("Live mode: debug")
        elif self.phase == "debug":
            self.phase = "preview"
            print("Live mode: preview")

    def shows_operator_overlay(self) -> bool:
        return self.phase != "preview"

    def _freeze_current(self) -> None:
        if self.last_live_frame is None:
            return
        self.frozen_frame = self.last_live_frame.copy()
        self.frozen_detections = dict(self.last_live_detections)
        self.frozen_source_size = self.last_source_size

    def _clear_freeze(self) -> None:
        self.frozen_frame = None
        self.frozen_detections = {}
        self.frozen_source_size = (0, 0)
        self.edge_pair_preview = ()

    def _save_profile(self) -> None:
        save_profile(self.profile_path, self.profile)
        self.profile_revision += 1
        self._trace_event(
            "profile_saved",
            {
                "profile_path": str(self.profile_path.resolve()),
                "profile_revision": self.profile_revision,
                "profile": profile_to_dict(self.profile),
            },
            flush=True,
        )
        print(f"Saved Arcuno profile to {self.profile_path.resolve()}")

    def _trace_event(self, event_type: str, payload: dict[str, Any], *, flush: bool = False) -> None:
        if self.trace_writer is not None:
            self.trace_writer.write(event_type, payload, flush=flush)

    def _trace_arrangement(
        self,
        sequence: int,
        source_size: tuple[int, int],
        detections: dict[int, TagDetection],
        graph: GraphState,
    ) -> None:
        if self.trace_writer is None:
            return
        payload = arrangement_trace_payload(
            self.phase,
            sequence,
            source_size,
            detections,
            graph,
            self.profile_revision,
            self.display_rotation_steps,
            self.display_viewport,
        )
        signature = arrangement_trace_signature(payload)
        if signature == self.last_trace_signature:
            return
        now = time.monotonic()
        if self.last_trace_snapshot_at and now - self.last_trace_snapshot_at < TRACE_MIN_SNAPSHOT_INTERVAL_S:
            return
        self.last_trace_signature = signature
        self.last_trace_snapshot_at = now
        self._trace_event("arrangement", payload)

    def _draw_detected_tags(
        self,
        cv2,
        np,
        frame,
        detections: dict[int, TagDetection],
        source_size: tuple[int, int],
    ) -> None:
        if self.phase == "preview":
            return
        for detection in detections.values():
            center = self._frame_point(frame, source_size, detection.center)
            if self.phase != "debug":
                points = np.array(
                    [self._frame_point(frame, source_size, point) for point in detection.corners],
                    dtype=np.int32,
                )
                cv2.polylines(frame, [points], True, (0, 255, 255), 2, cv2.LINE_AA)
                cv2.circle(frame, center, 4, (0, 0, 255), -1, cv2.LINE_AA)
                self._draw_text(cv2, frame, f"ID {detection.tag_id}", (center[0] + 14, center[1] - 12), (0, 255, 255))
            else:
                cv2.circle(frame, center, 5, (255, 255, 0), -1, cv2.LINE_AA)

    def _draw_phase_geometry(
        self,
        cv2,
        frame,
        detections: dict[int, TagDetection],
        source_size: tuple[int, int],
        sequence: int,
    ) -> None:
        if self.phase in ("calibration", "calibration_collecting"):
            self._draw_calibration_setup_guide(cv2, frame)
            return
        if self.phase == "calibration_review" and self.calibration_review is not None:
            self._draw_calibration_review(cv2, frame, detections, source_size)
            return
        if self.profile.calibration is None:
            return
        if self._source_size_warning(source_size) is not None:
            return

        graph = resolve_graph(
            self.profile.calibration,
            self.profile.nodes,
            self.profile.edges,
            detections,
        )
        node_by_id = {node.tag_id: node for node in graph.nodes}
        for node in graph.nodes:
            self._draw_node(cv2, frame, source_size, node)

        if self.phase == "nodes":
            self._draw_node_registration_guide(cv2, frame)
            registered_node_tags = self.profile.node_tag_ids()
            for tag_id, detection in sorted(detections.items()):
                if tag_id in registered_node_tags:
                    continue
                candidate = derive_node_instance(
                    self.profile.calibration,
                    NodeDefinition(
                        tag_id=tag_id,
                        label=f"id {tag_id}",
                        reference_tag_angle_rad=detection.angle_rad,
                        reference_slot_zero_angle_rad=self.profile.calibration.registration_slot_zero_angle_rad,
                    ),
                    detection,
                )
                self._draw_node(cv2, frame, source_size, candidate)

        if self.phase != "preview":
            for tag_id in graph.unknown_tag_ids:
                detection = detections.get(tag_id)
                if detection is None:
                    continue
                position = self._frame_point(frame, source_size, detection.center)
                self._draw_text(cv2, frame, "unknown tag", (position[0] + 10, position[1] + 32), (80, 80, 255))

        if self.phase == "edges":
            self._draw_edge_pair_preview(cv2, frame, source_size, detections)

        for edge_state in graph.edges:
            self._draw_edge_state(cv2, frame, source_size, edge_state, node_by_id)

        self._trace_arrangement(sequence, source_size, detections, graph)

        if self.phase == "debug":
            self.current_debug_triples = graph.triples
            triples_json = json.dumps([triple.as_dict() for triple in graph.triples], sort_keys=True)
            if triples_json != self.last_triples_json:
                print(f"TRIPLES {triples_json}")
                self.last_triples_json = triples_json
            edge_debug = self._edge_debug_payload(graph.edges)
            edge_debug_json = json.dumps(edge_debug, sort_keys=True)
            if edge_debug_json != self.last_edge_debug_json:
                if edge_debug:
                    print(f"EDGE_DEBUG {edge_debug_json}")
                self.last_edge_debug_json = edge_debug_json

    def _draw_calibration_review(
        self,
        cv2,
        frame,
        detections: dict[int, TagDetection],
        source_size: tuple[int, int],
    ) -> None:
        result = self.calibration_review
        if result is None:
            return
        role_items = list(result.role_centers.items())
        for role, point in role_items:
            position = self._frame_point(frame, source_size, point)
            cv2.circle(frame, position, 8, (255, 0, 255), -1, cv2.LINE_AA)
            self._draw_text(cv2, frame, f"{role} {getattr(result.roles, 'tag_' + role.lower())}", (position[0] + 12, position[1] + 8), (255, 0, 255))
        for left, right in (("A", "B"), ("B", "C"), ("C", "D"), ("D", "E")):
            cv2.line(
                frame,
                self._frame_point(frame, source_size, result.role_centers[left]),
                self._frame_point(frame, source_size, result.role_centers[right]),
                (255, 0, 255),
                2,
                cv2.LINE_AA,
            )
        center = self._frame_point(frame, source_size, result.node_center)
        cv2.circle(frame, center, 7, (0, 255, 0), -1, cv2.LINE_AA)
        overlay = frame.copy()
        self._draw_radius_circle(cv2, overlay, source_size, result.node_center, result.calibration.node_radius, (0, 255, 0), -1)
        cv2.addWeighted(overlay, 0.07, frame, 0.93, 0, frame)
        self._draw_radius_circle(cv2, frame, source_size, result.node_center, connection_acceptance_radius(result.calibration), (0, 180, 255), 1)
        self._draw_radius_circle(cv2, frame, source_size, result.node_center, result.calibration.connection_radius - result.calibration.radial_tolerance, (0, 120, 255), 1)
        self._draw_radius_circle(cv2, frame, source_size, result.node_center, result.calibration.connection_radius, (0, 220, 255), 1)
        self._draw_radius_circle(cv2, frame, source_size, result.node_center, result.calibration.node_radius, (0, 180, 0), 2)
        central_detection = detections.get(result.roles.tag_c)
        if central_detection is not None:
            node = derive_calibration_node_instance(
                result.calibration,
                NodeDefinition(tag_id=result.roles.tag_c, label="CAL"),
                central_detection,
            )
            self._draw_node(cv2, frame, source_size, node)
            tag_center = self._frame_point(frame, source_size, central_detection.center)
            node_center = self._frame_point(frame, source_size, node.center)
            slot_zero = self._frame_point(frame, source_size, node.slots[0])
            cv2.arrowedLine(frame, tag_center, node_center, (255, 255, 0), 3, cv2.LINE_AA, tipLength=0.15)
            cv2.arrowedLine(frame, node_center, slot_zero, (0, 255, 255), 3, cv2.LINE_AA, tipLength=0.12)
            self._draw_text(cv2, frame, "tag -> center", (tag_center[0] + 12, tag_center[1] + 34), (255, 255, 0))
            self._draw_text(cv2, frame, "slot 0", (slot_zero[0] + 12, slot_zero[1] + 8), (0, 255, 255))
            self._draw_calibration_axes(cv2, frame, source_size, result, central_detection)

    def _draw_calibration_setup_guide(self, cv2, frame) -> None:
        height, width = frame.shape[:2]
        panel_width = min(620, max(420, width // 3))
        panel_height = 230
        margin = 22
        x1 = max(margin, width - panel_width - margin)
        y1 = max(margin, height - panel_height - margin)
        x2 = x1 + panel_width
        y2 = y1 + panel_height

        overlay = frame.copy()
        cv2.rectangle(overlay, (x1, y1), (x2, y2), (0, 0, 0), -1)
        cv2.addWeighted(overlay, 0.62, frame, 0.38, 0, frame)
        cv2.rectangle(frame, (x1, y1), (x2, y2), (220, 220, 220), 1)

        self._draw_text(cv2, frame, "Calibration layout", (x1 + 18, y1 + 34), (255, 255, 255), scale=0.72)
        self._draw_text(cv2, frame, "C tag must sit on the LEFT side of the node", (x1 + 18, y1 + 62), (200, 200, 200), scale=0.55, thickness=1)

        center_y = y1 + 136
        usable_width = panel_width - 96
        start_x = x1 + 48
        step = usable_width / 4.0
        points = [(int(round(start_x + step * index)), center_y) for index in range(5)]

        cv2.line(frame, points[0], points[-1], (255, 0, 255), 2, cv2.LINE_AA)
        for index, (label, point) in enumerate(zip(("A", "B", "C", "D", "E"), points)):
            if label == "C":
                radius = 44
                cv2.circle(frame, point, radius, (0, 255, 0), 2, cv2.LINE_AA)
                tag_center = (point[0], point[1] - 18)
                cv2.rectangle(frame, (tag_center[0] - 15, tag_center[1] - 15), (tag_center[0] + 15, tag_center[1] + 15), (255, 255, 255), 2)
                cv2.arrowedLine(frame, (tag_center[0] + 54, tag_center[1]), (tag_center[0] - 54, tag_center[1]), (255, 255, 0), 2, cv2.LINE_AA, tipLength=0.24)
                self._draw_text(cv2, frame, "tag on left side", (tag_center[0] - 62, tag_center[1] - 28), (255, 255, 0), scale=0.48, thickness=1)
            else:
                cv2.rectangle(frame, (point[0] - 16, point[1] - 16), (point[0] + 16, point[1] + 16), (255, 255, 255), 2)
            color = (0, 255, 0) if label == "C" else (255, 0, 255)
            self._draw_text(cv2, frame, label, (point[0] - 8, point[1] + 56), color, scale=0.66)
            if index == 1:
                self._draw_text(cv2, frame, "slot 0", (point[0] - 24, point[1] - 34), (0, 255, 255), scale=0.48, thickness=1)

        self._draw_text(cv2, frame, "Register nodes with their tags on the left side", (x1 + 18, y2 - 24), (0, 255, 255), scale=0.54, thickness=1)

    def _draw_node_registration_guide(self, cv2, frame) -> None:
        height, width = frame.shape[:2]
        panel_width = min(560, max(390, width // 3))
        panel_height = 178
        margin = 22
        x1 = max(margin, width - panel_width - margin)
        y1 = margin + 150
        x2 = x1 + panel_width
        y2 = y1 + panel_height

        overlay = frame.copy()
        cv2.rectangle(overlay, (x1, y1), (x2, y2), (0, 0, 0), -1)
        cv2.addWeighted(overlay, 0.58, frame, 0.42, 0, frame)
        cv2.rectangle(frame, (x1, y1), (x2, y2), (220, 220, 220), 1)

        self._draw_text(cv2, frame, "Register nodes", (x1 + 18, y1 + 32), (255, 255, 255), scale=0.72)
        self._draw_text(cv2, frame, "Place every node with its tag on the LEFT side", (x1 + 18, y1 + 60), (0, 255, 255), scale=0.55, thickness=1)
        self._draw_text(cv2, frame, "Live pose uses the measured tag rotation", (x1 + 18, y1 + 84), (200, 200, 200), scale=0.5, thickness=1)

        center = (x1 + 92, y1 + 124)
        cv2.circle(frame, center, 38, (0, 255, 0), 2, cv2.LINE_AA)
        tag_center = (center[0], center[1] + 2)
        cv2.rectangle(frame, (tag_center[0] - 15, tag_center[1] - 15), (tag_center[0] + 15, tag_center[1] + 15), (255, 255, 255), 2)
        cv2.arrowedLine(frame, (tag_center[0] + 48, tag_center[1]), (tag_center[0] - 48, tag_center[1]), (255, 255, 0), 2, cv2.LINE_AA, tipLength=0.28)
        self._draw_text(cv2, frame, "left side", (tag_center[0] - 86, tag_center[1] + 6), (255, 255, 0), scale=0.5, thickness=1)
        self._draw_text(cv2, frame, "Capture after alignment", (x1 + 152, y1 + 132), (255, 255, 255), scale=0.56, thickness=1)

    def _draw_calibration_axes(
        self,
        cv2,
        frame,
        source_size: tuple[int, int],
        result: CalibrationResult,
        central_detection: TagDetection,
    ) -> None:
        center = self._frame_point(frame, source_size, result.node_center)
        axis_len = self._frame_length(frame, source_size, result.calibration.node_radius * 0.88)
        left_axis = (math.cos(result.left_axis_angle_rad), math.sin(result.left_axis_angle_rad))

        self._draw_direction_arrow(cv2, frame, center, left_axis, axis_len, (255, 0, 255), "node left / slot 0")
        self._draw_text(cv2, frame, "C tag relation captured from this pose", (center[0] + 18, center[1] + 62), (0, 255, 255), scale=0.7, thickness=2)

    def _edge_debug_payload(self, edge_states) -> list[dict[str, object]]:
        payload: list[dict[str, object]] = []
        for edge_state in edge_states:
            if edge_state.status == "connected":
                continue
            payload.append(
                {
                    "edge": edge_state.edge.label,
                    "status": edge_state.status,
                    "a": self._match_debug_payload(edge_state.edge.tag_id_a, edge_state.match_a),
                    "b": self._match_debug_payload(edge_state.edge.tag_id_b, edge_state.match_b),
                }
            )
        return payload

    def _match_debug_payload(self, tag_id: int, match) -> dict[str, object]:
        if match is None:
            return {"tag_id": tag_id, "status": "missing"}
        payload: dict[str, object] = {"tag_id": tag_id, "status": match.status}
        if match.node_label is not None:
            payload["nearest_node"] = match.node_label
        if match.distance is not None:
            payload["distance"] = round(match.distance, 1)
        if match.acceptance_radius is not None:
            payload["acceptance_radius"] = round(match.acceptance_radius, 1)
        if match.candidate_count:
            payload["candidate_count"] = match.candidate_count
        return payload

    def _draw_direction_arrow(
        self,
        cv2,
        frame,
        center: tuple[int, int],
        axis: tuple[float, float],
        axis_len: int,
        color: tuple[int, int, int],
        label: str,
    ) -> None:
        end = (int(round(center[0] + axis[0] * axis_len)), int(round(center[1] + axis[1] * axis_len)))
        cv2.arrowedLine(frame, center, end, color, 3, cv2.LINE_AA, tipLength=0.16)
        cv2.circle(frame, center, 5, color, -1, cv2.LINE_AA)
        cv2.circle(frame, end, 5, color, -1, cv2.LINE_AA)
        self._draw_text(cv2, frame, label, (end[0] + 10, end[1] + 6), color, scale=0.55, thickness=2)

    def _draw_node(self, cv2, frame, source_size: tuple[int, int], node) -> None:
        center = self._frame_point(frame, source_size, node.center)
        if self.phase == "preview":
            label_color = (160, 255, 190)
            ring_color = (34, 118, 72)
            self._draw_radius_circle(cv2, frame, source_size, node.center, self.profile.calibration.node_radius, ring_color, 1)
            self._draw_text(
                cv2,
                frame,
                node.label,
                (center[0] + 8, center[1] + 6),
                label_color,
                scale=0.54,
                thickness=1,
            )
            return

        if self.phase in ("debug", "nodes"):
            if self.phase == "debug":
                self._draw_radius_circle(cv2, frame, source_size, node.center, connection_acceptance_radius(self.profile.calibration), (0, 180, 255), 1)
                self._draw_radius_circle(cv2, frame, source_size, node.center, self.profile.calibration.connection_radius - self.profile.calibration.radial_tolerance, (0, 120, 255), 1)
                self._draw_radius_circle(cv2, frame, source_size, node.center, self.profile.calibration.connection_radius, (0, 220, 255), 1)
            self._draw_radius_circle(cv2, frame, source_size, node.center, self.profile.calibration.node_radius, (0, 255, 0), 2)
        cv2.circle(frame, center, 8, (0, 255, 0), -1, cv2.LINE_AA)
        label_scale = 1.15 if self.phase == "debug" else 0.62
        label_thickness = 3 if self.phase == "debug" else 2
        self._draw_text(
            cv2,
            frame,
            node.label,
            (center[0] + 14, center[1] - 14),
            (0, 255, 0),
            scale=label_scale,
            thickness=label_thickness,
        )
        if self.phase != "debug":
            for index, slot in enumerate(node.slots):
                position = self._frame_point(frame, source_size, slot)
                cv2.circle(frame, position, 5, (0, 180, 255), 1, cv2.LINE_AA)
                if index == 0:
                    cv2.circle(frame, position, 7, (0, 255, 255), 2, cv2.LINE_AA)

    def _draw_edge_pair_preview(
        self,
        cv2,
        frame,
        source_size: tuple[int, int],
        detections: dict[int, TagDetection],
    ) -> None:
        for pair in self.edge_pair_preview:
            detection_a = detections.get(pair.tag_id_a)
            detection_b = detections.get(pair.tag_id_b)
            if detection_a is None or detection_b is None:
                continue
            point_a = self._frame_point(frame, source_size, detection_a.center)
            point_b = self._frame_point(frame, source_size, detection_b.center)
            cv2.line(frame, point_a, point_b, (255, 255, 0), 2, cv2.LINE_AA)
            midpoint = ((point_a[0] + point_b[0]) // 2, (point_a[1] + point_b[1]) // 2)
            self._draw_text(cv2, frame, f"suggest {pair.tag_id_a}-{pair.tag_id_b}", midpoint, (255, 255, 0))

    def _draw_edge_state(self, cv2, frame, source_size: tuple[int, int], edge_state, node_by_id) -> None:
        preview_mode = self.phase == "preview"
        if edge_state.anchor_a is None or edge_state.anchor_b is None:
            anchor = edge_state.anchor_a or edge_state.anchor_b
            if anchor is not None and not preview_mode:
                position = self._frame_point(frame, source_size, anchor)
                self._draw_text(cv2, frame, f"{edge_state.edge.label}: partial edge", (position[0] + 10, position[1] + 10), (0, 160, 255))
            return

        point_a = self._frame_point(frame, source_size, edge_state.anchor_a)
        point_b = self._frame_point(frame, source_size, edge_state.anchor_b)
        if preview_mode:
            color = PREVIEW_EDGE_CONNECTED_COLOR if edge_state.status == "connected" else PREVIEW_EDGE_INCOMPLETE_COLOR
            thickness = 2
        else:
            color = (0, 255, 255) if edge_state.status == "connected" else (0, 90, 255)
            thickness = 4
        if edge_state.edge.direction == "a_to_b":
            source_node = self._connected_node_for_match(edge_state.match_a, node_by_id)
            target_node = self._connected_node_for_match(edge_state.match_b, node_by_id)
            label_position = self._draw_curved_arrow(
                cv2,
                frame,
                point_a,
                point_b,
                color,
                thickness,
                self._node_center_point(frame, source_size, source_node),
                self._node_center_point(frame, source_size, target_node),
            )
        else:
            source_node = self._connected_node_for_match(edge_state.match_b, node_by_id)
            target_node = self._connected_node_for_match(edge_state.match_a, node_by_id)
            label_position = self._draw_curved_arrow(
                cv2,
                frame,
                point_b,
                point_a,
                color,
                thickness,
                self._node_center_point(frame, source_size, source_node),
                self._node_center_point(frame, source_size, target_node),
            )
        if not preview_mode:
            cv2.circle(frame, point_a, 8, self._match_color(edge_state.match_a, color), 3, cv2.LINE_AA)
            cv2.circle(frame, point_b, 8, self._match_color(edge_state.match_b, color), 3, cv2.LINE_AA)
        if self.phase == "debug" and edge_state.status != "connected":
            self._draw_endpoint_debug(
                cv2,
                frame,
                point_a,
                "A",
                edge_state.edge.tag_id_a,
                edge_state.match_a,
                (-132, -18),
            )
            self._draw_endpoint_debug(
                cv2,
                frame,
                point_b,
                "B",
                edge_state.edge.tag_id_b,
                edge_state.match_b,
                (16, 24),
            )
        if preview_mode:
            self._draw_text(
                cv2,
                frame,
                edge_state.edge.label,
                (label_position[0] + 8, label_position[1] - 8),
                PREVIEW_EDGE_LABEL_COLOR,
                scale=0.56,
                thickness=1,
            )
        else:
            self._draw_label_box(
                cv2,
                frame,
                edge_state.edge.label,
                label_position,
                color,
            )

    def _draw_endpoint_debug(
        self,
        cv2,
        frame,
        point: tuple[int, int],
        endpoint_name: str,
        tag_id: int,
        match,
        offset: tuple[int, int],
    ) -> None:
        self._draw_text(
            cv2,
            frame,
            self._endpoint_debug_text(endpoint_name, tag_id, match),
            (point[0] + offset[0], point[1] + offset[1]),
            self._match_color(match, (0, 90, 255)),
            scale=0.46,
            thickness=1,
        )

    def _endpoint_debug_text(self, endpoint_name: str, tag_id: int, match) -> str:
        prefix = f"{endpoint_name}{tag_id}"
        if match is None:
            return f"{prefix} missing"
        if match.distance is None or match.acceptance_radius is None:
            return f"{prefix} {match.status}"

        distance_text = f"{match.distance:.0f}/{match.acceptance_radius:.0f}"
        if match.status == "connected":
            target = match.node_label or "node"
            extra = f" x{match.candidate_count}" if match.candidate_count > 1 else ""
            return f"{prefix} -> {target} {distance_text}{extra}"
        if match.node_label:
            relation = "from" if match.status in ("too close", "too far") else "near"
            return f"{prefix} {match.status} {relation} {match.node_label} {distance_text}"
        return f"{prefix} {match.status} {distance_text}"

    def _match_color(self, match, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
        if match is None:
            return fallback
        return {
            "connected": (0, 255, 0),
            "too close": (0, 0, 255),
            "too far": (0, 160, 255),
            "wrong slot angle": (255, 0, 255),
            "ambiguous": (180, 0, 255),
            "floating": (160, 160, 160),
        }.get(match.status, fallback)

    def _draw_curved_arrow(
        self,
        cv2,
        frame,
        start: tuple[int, int],
        end: tuple[int, int],
        color: tuple[int, int, int],
        thickness: int,
        source_node_center: tuple[int, int] | None = None,
        target_node_center: tuple[int, int] | None = None,
    ) -> tuple[int, int]:
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        length = max(1.0, math.hypot(dx, dy))
        handle = min(180.0, max(45.0, length * 0.34))

        if source_node_center is not None or target_node_center is not None:
            if source_node_center is None:
                source_direction = (dx / length, dy / length)
            else:
                source_direction = self._unit_vector(
                    (start[0] - source_node_center[0], start[1] - source_node_center[1]),
                    fallback=(dx / length, dy / length),
                )
            if target_node_center is None:
                target_direction = (-dx / length, -dy / length)
            else:
                target_direction = self._unit_vector(
                    (end[0] - target_node_center[0], end[1] - target_node_center[1]),
                    fallback=(-dx / length, -dy / length),
                )
            control_a = (start[0] + source_direction[0] * handle, start[1] + source_direction[1] * handle)
            control_b = (end[0] + target_direction[0] * handle, end[1] + target_direction[1] * handle)
        else:
            normal = (-dy / length, dx / length)
            curve_offset = min(120.0, max(38.0, length * 0.20))
            control = (
                (start[0] + end[0]) / 2.0 + normal[0] * curve_offset,
                (start[1] + end[1]) / 2.0 + normal[1] * curve_offset,
            )
            control_a = (
                start[0] + (2.0 / 3.0) * (control[0] - start[0]),
                start[1] + (2.0 / 3.0) * (control[1] - start[1]),
            )
            control_b = (
                end[0] + (2.0 / 3.0) * (control[0] - end[0]),
                end[1] + (2.0 / 3.0) * (control[1] - end[1]),
            )

        points: list[tuple[int, int]] = []
        for index in range(33):
            t = index / 32.0
            inv = 1.0 - t
            x = (
                inv * inv * inv * start[0]
                + 3.0 * inv * inv * t * control_a[0]
                + 3.0 * inv * t * t * control_b[0]
                + t * t * t * end[0]
            )
            y = (
                inv * inv * inv * start[1]
                + 3.0 * inv * inv * t * control_a[1]
                + 3.0 * inv * t * t * control_b[1]
                + t * t * t * end[1]
            )
            points.append((int(round(x)), int(round(y))))

        for first, second in zip(points, points[1:]):
            cv2.line(frame, first, second, color, thickness, cv2.LINE_AA)

        tangent = (end[0] - points[-3][0], end[1] - points[-3][1])
        tangent_len = max(1.0, math.hypot(tangent[0], tangent[1]))
        unit = (tangent[0] / tangent_len, tangent[1] / tangent_len)
        side = (-unit[1], unit[0])
        head_len = 24.0
        head_width = 13.0
        tip = end
        base = (end[0] - unit[0] * head_len, end[1] - unit[1] * head_len)
        left = (int(round(base[0] + side[0] * head_width)), int(round(base[1] + side[1] * head_width)))
        right = (int(round(base[0] - side[0] * head_width)), int(round(base[1] - side[1] * head_width)))
        import numpy as np

        cv2.fillConvexPoly(frame, np.array([tip, left, right], dtype=np.int32), color, cv2.LINE_AA)
        middle = points[len(points) // 2]
        return middle

    def _connected_node_for_match(self, match, node_by_id):
        if match is None or match.status != "connected" or match.node_tag_id is None:
            return None
        return node_by_id.get(match.node_tag_id)

    def _node_center_point(self, frame, source_size: tuple[int, int], node) -> tuple[int, int] | None:
        if node is None:
            return None
        return self._frame_point(frame, source_size, node.center)

    def _unit_vector(
        self,
        vector: tuple[float, float],
        fallback: tuple[float, float],
    ) -> tuple[float, float]:
        size = math.hypot(vector[0], vector[1])
        if size <= 1e-6:
            return fallback
        return (vector[0] / size, vector[1] / size)

    def _draw_label_box(
        self,
        cv2,
        frame,
        text: str,
        center: tuple[int, int],
        color: tuple[int, int, int],
    ) -> None:
        scale = 0.82
        thickness = 2
        (text_width, text_height), baseline = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thickness)
        pad_x = 10
        pad_y = 7
        x1 = int(center[0] - text_width / 2 - pad_x)
        y1 = int(center[1] - text_height / 2 - pad_y)
        x2 = x1 + text_width + 2 * pad_x
        y2 = y1 + text_height + baseline + 2 * pad_y
        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 0), -1)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        cv2.putText(
            frame,
            text,
            (x1 + pad_x, y2 - pad_y - baseline),
            cv2.FONT_HERSHEY_SIMPLEX,
            scale,
            color,
            thickness,
            cv2.LINE_AA,
        )

    def _draw_text(
        self,
        cv2,
        frame,
        text: str,
        origin: tuple[int, int],
        color: tuple[int, int, int],
        scale: float = 0.62,
        thickness: int = 2,
    ) -> None:
        cv2.putText(frame, text, origin, cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), thickness + 3, cv2.LINE_AA)
        cv2.putText(frame, text, origin, cv2.FONT_HERSHEY_SIMPLEX, scale, color, thickness, cv2.LINE_AA)

    def _frame_point(self, frame, source_size: tuple[int, int], point: tuple[float, float]) -> tuple[int, int]:
        return source_point_to_display_point(
            frame.shape,
            source_size,
            point,
            self.display_rotation_steps,
            self.display_viewport,
        )

    def _frame_length(self, frame, source_size: tuple[int, int], value: float) -> int:
        return source_length_to_display_length(
            frame.shape,
            source_size,
            value,
            self.display_rotation_steps,
            self.display_viewport,
        )

    def _draw_radius_circle(
        self,
        cv2,
        frame,
        source_size: tuple[int, int],
        center: tuple[float, float],
        radius: float,
        color: tuple[int, int, int],
        thickness: int,
    ) -> None:
        if radius <= 0.0:
            return
        cv2.circle(
            frame,
            self._frame_point(frame, source_size, center),
            max(1, self._frame_length(frame, source_size, radius)),
            color,
            thickness,
            cv2.LINE_AA,
        )

    def _phase_title(self) -> str:
        return {
            "calibration": "0 calibration",
            "calibration_collecting": "0 calibration capture",
            "calibration_review": "0 calibration review",
            "nodes": "1 register nodes",
            "edges": "1 register edges",
            "preview": "2 preview graph",
            "debug": "2 debug graph",
        }.get(self.phase, self.phase)

    def _instruction_line(self) -> str:
        if self.phase == "calibration":
            return "place A-B-C-D-E in one line; C tag sits on node's left side; press c"
        if self.phase == "calibration_collecting":
            elapsed = 0.0 if self.calibration_started_at is None else time.monotonic() - self.calibration_started_at
            return f"hold still: {len(self.calibration_samples)}/60 valid samples, {elapsed:.1f}s"
        if self.phase == "calibration_review":
            return "confirm when C tag is on the left side and circle/slot overlay matches"
        if self.phase == "nodes":
            return "place nodes in calibration orientation; press c; label in terminal"
        if self.phase == "edges":
            return "place fully extended edges, press c; label/direction in terminal; n for preview"
        if self.phase == "preview":
            return "live preview; Shift+M opens debug mode"
        if self.phase == "debug":
            return "debug topology; Shift+M returns to preview; e exports semantic triples"
        return ""

    def _source_size_warning(self, source_size: tuple[int, int]) -> str | None:
        calibration = self.profile.calibration
        if calibration is None:
            return None
        if (calibration.source_width, calibration.source_height) != source_size:
            return (
                "profile frame size mismatch: "
                f"{calibration.source_width}x{calibration.source_height} != {source_size[0]}x{source_size[1]}"
            )
        return None


class TagViewer:
    def __init__(
        self,
        window_width: int,
        decode_reduction: int,
        arcuno: bool,
        profile_path: Path,
        settings_path: Path,
        fullscreen: bool,
        trace_writer: JsonlTraceWriter | None = None,
    ) -> None:
        import cv2
        import numpy as np

        self.cv2 = cv2
        self.np = np
        self.window_width = window_width
        self.decode_reduction = decode_reduction
        self.settings_path = settings_path
        self.settings = load_receiver_settings(settings_path)
        self.trace_writer = trace_writer
        self.rotation_button_rect: tuple[int, int, int, int] | None = None
        self.camera_viewport: DisplayViewport | None = None
        self.fullscreen = fullscreen
        self.fullscreen_canvas_size = self._detect_fullscreen_canvas_size() if fullscreen else None
        decode_flags = {
            1: cv2.IMREAD_COLOR,
            2: cv2.IMREAD_REDUCED_COLOR_2,
            4: cv2.IMREAD_REDUCED_COLOR_4,
            8: cv2.IMREAD_REDUCED_COLOR_8,
        }
        self.decode_flag = decode_flags[decode_reduction] | getattr(cv2, "IMREAD_IGNORE_ORIENTATION", 0)
        if hasattr(cv2, "setUseOptimized"):
            cv2.setUseOptimized(True)
        dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_100)
        parameters = cv2.aruco.DetectorParameters()
        self.detector = cv2.aruco.ArucoDetector(dictionary, parameters)
        self.arcuno = ArcunoController(profile_path, trace_writer) if arcuno else None
        cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
        if fullscreen:
            cv2.setWindowProperty(WINDOW_NAME, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)
        cv2.setMouseCallback(WINDOW_NAME, self.handle_mouse)

    def annotate_and_show(
        self,
        payload: bytes,
        sequence: int,
        width: int,
        height: int,
        fps: float,
        mbps: float,
    ) -> list[int]:
        cv2 = self.cv2
        np = self.np

        jpeg = np.frombuffer(payload, dtype=np.uint8)
        frame = cv2.imdecode(jpeg, self.decode_flag)
        if frame is None:
            raise ValueError("OpenCV could not decode JPEG payload")

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        corners, ids, _rejected = self.detector.detectMarkers(gray)
        detected_ids: list[int] = []
        source_size = (width, height)

        if ids is not None and len(ids) > 0:
            detected_ids = [int(value) for value in ids.flatten()]

        if self.arcuno is None:
            display = self._prepare_camera_display(frame)
            self._draw_detected_markers(display, corners, detected_ids, frame.shape, source_size)
            hud_lines = [
                f"frame {sequence:08d}  {width}x{height}",
                f"tags: {len(detected_ids)}"
                + (f"  ids: {', '.join(str(value) for value in detected_ids)}" if detected_ids else ""),
                f"{fps:.2f} fps  {mbps:.1f} MB/s",
            ]
            self._draw_hud(display, hud_lines)
            self._draw_view_controls(display)
            cv2.imshow(WINDOW_NAME, display)
            key = cv2.waitKey(1) & 0xFF
            self._handle_display_key(key)

            return detected_ids

        detections = self._build_source_detections(corners, detected_ids, frame, source_size)
        self.arcuno.observe_live(frame, detections, source_size)
        render_frame, render_detections, render_source_size = self.arcuno.render_context(
            frame,
            detections,
            source_size,
        )
        display = self._prepare_camera_display(render_frame)
        self.arcuno.set_display_rotation(self.settings.display_rotation_steps)
        self.arcuno.set_display_viewport(self.camera_viewport)
        hud_lines = self.arcuno.draw(
            cv2,
            np,
            display,
            render_detections,
            render_source_size,
            sequence,
            fps,
            mbps,
        )
        if hud_lines:
            self._draw_hud(display, hud_lines)
        self.arcuno.draw_controls(cv2, display)
        if self.arcuno.shows_operator_overlay():
            self._draw_view_controls(display)
        else:
            self.rotation_button_rect = None
        cv2.imshow(WINDOW_NAME, display)
        key = cv2.waitKey(1) & 0xFF
        if not self._handle_display_key(key):
            self.arcuno.handle_key(key)
        self.arcuno.handle_pending_actions()

        return detected_ids

    def _build_source_detections(
        self,
        corners,
        detected_ids: list[int],
        frame,
        source_size: tuple[int, int],
    ) -> dict[int, TagDetection]:
        if not detected_ids:
            return {}
        scale_x = source_size[0] / float(frame.shape[1])
        scale_y = source_size[1] / float(frame.shape[0])
        detections: dict[int, TagDetection] = {}
        for marker_corners, marker_id in zip(corners, detected_ids):
            points = marker_corners.reshape((4, 2))
            source_corners = [
                (float(point[0]) * scale_x, float(point[1]) * scale_y)
                for point in points
            ]
            detections[marker_id] = detection_from_corners(marker_id, source_corners)
        return detections

    def pump_events(self) -> None:
        key = self.cv2.waitKey(1) & 0xFF
        handled = self._handle_display_key(key)
        if self.arcuno is not None:
            if not handled:
                self.arcuno.handle_key(key)
            self.arcuno.handle_pending_actions()

    def close(self) -> None:
        self.cv2.destroyWindow(WINDOW_NAME)

    def handle_mouse(self, event: int, x: int, y: int, flags: int, param) -> None:
        cv2 = self.cv2
        if event == cv2.EVENT_LBUTTONDOWN and self.rotation_button_rect is not None:
            x1, y1, x2, y2 = self.rotation_button_rect
            if x1 <= x <= x2 and y1 <= y <= y2:
                self._rotate_display_clockwise()
                return
        if self.arcuno is not None:
            self.arcuno.handle_mouse(event, x, y, flags, cv2)

    def _handle_display_key(self, key: int) -> bool:
        if key in (255, -1):
            return False
        if key == ord("q") or key == 27:
            raise KeyboardInterrupt
        if key == ord("R"):
            self._rotate_display_clockwise()
            return True
        return False

    def _rotate_display_clockwise(self) -> None:
        self.settings.display_rotation_steps = (self.settings.display_rotation_steps + 1) % 4
        save_receiver_settings(self.settings_path, self.settings)
        if self.trace_writer is not None:
            self.trace_writer.write(
                "display_rotated",
                {
                    "display_rotation_degrees": self.settings.display_rotation_steps * 90,
                    "settings_path": str(self.settings_path.resolve()),
                },
                flush=True,
            )
        print(f"Display rotation: {self.settings.display_rotation_steps * 90} degrees")

    def _prepare_camera_display(self, frame):
        camera = self._rotate_for_display(frame)
        target_width, target_height = self._target_display_size(camera)
        display, viewport = self._center_on_dark_canvas(camera, target_width, target_height)
        self.camera_viewport = viewport
        return display

    def _draw_detected_markers(
        self,
        display,
        corners,
        detected_ids: list[int],
        decoded_shape: tuple[int, ...],
        source_size: tuple[int, int],
    ) -> None:
        if not detected_ids:
            return
        scale_x = source_size[0] / float(decoded_shape[1])
        scale_y = source_size[1] / float(decoded_shape[0])
        font_scale = max(0.65, min(1.45, display.shape[1] / 1600.0))
        thickness = max(2, int(round(font_scale * 2.0)))
        for marker_corners, marker_id in zip(corners, detected_ids):
            points = marker_corners.reshape((4, 2))
            display_points = [
                source_point_to_display_point(
                    display.shape,
                    source_size,
                    (float(point[0]) * scale_x, float(point[1]) * scale_y),
                    self.settings.display_rotation_steps,
                    self.camera_viewport,
                )
                for point in points
            ]
            self.cv2.polylines(
                display,
                [self.np.array(display_points, dtype=self.np.int32)],
                True,
                (0, 255, 255),
                2,
                self.cv2.LINE_AA,
            )
            center_x = int(round(sum(point[0] for point in display_points) / len(display_points)))
            center_y = int(round(sum(point[1] for point in display_points) / len(display_points)))
            label = f"ID {marker_id}"
            self.cv2.putText(
                display,
                label,
                (center_x + 18, center_y - 18),
                self.cv2.FONT_HERSHEY_SIMPLEX,
                font_scale,
                (0, 0, 0),
                thickness + 4,
                self.cv2.LINE_AA,
            )
            self.cv2.putText(
                display,
                label,
                (center_x + 18, center_y - 18),
                self.cv2.FONT_HERSHEY_SIMPLEX,
                font_scale,
                (0, 255, 255),
                thickness,
                self.cv2.LINE_AA,
            )

    def _rotate_for_display(self, frame):
        steps = self.settings.display_rotation_steps % 4
        if steps == 1:
            return self.cv2.rotate(frame, self.cv2.ROTATE_90_CLOCKWISE)
        if steps == 2:
            return self.cv2.rotate(frame, self.cv2.ROTATE_180)
        if steps == 3:
            return self.cv2.rotate(frame, self.cv2.ROTATE_90_COUNTERCLOCKWISE)
        return frame

    def _target_display_size(self, camera) -> tuple[int, int]:
        if self.fullscreen_canvas_size is not None:
            return self.fullscreen_canvas_size

        if hasattr(self.cv2, "getWindowImageRect"):
            try:
                _x, _y, width, height = self.cv2.getWindowImageRect(WINDOW_NAME)
            except self.cv2.error:
                width = 0
                height = 0
            if width >= 64 and height >= 64:
                return (int(width), int(height))

        camera_height, camera_width = camera.shape[:2]
        if self.window_width <= 0 or camera_width <= self.window_width:
            return (camera_width, camera_height)
        scale = self.window_width / float(camera_width)
        return (self.window_width, max(1, int(round(camera_height * scale))))

    def _center_on_dark_canvas(
        self,
        camera,
        target_width: int,
        target_height: int,
    ) -> tuple[object, DisplayViewport]:
        camera_height, camera_width = camera.shape[:2]
        target_width = max(1, int(target_width))
        target_height = max(1, int(target_height))
        scale = min(target_width / float(camera_width), target_height / float(camera_height))
        viewport_width = max(1, int(round(camera_width * scale)))
        viewport_height = max(1, int(round(camera_height * scale)))
        interpolation = self.cv2.INTER_AREA if scale < 1.0 else self.cv2.INTER_LINEAR
        resized = self.cv2.resize(camera, (viewport_width, viewport_height), interpolation=interpolation)
        canvas = self.np.full(
            (target_height, target_width, 3),
            DISPLAY_BACKGROUND_COLOR,
            dtype=camera.dtype,
        )
        x = (target_width - viewport_width) // 2
        y = (target_height - viewport_height) // 2
        canvas[y : y + viewport_height, x : x + viewport_width] = resized
        return canvas, (x, y, viewport_width, viewport_height)

    def _detect_fullscreen_canvas_size(self) -> tuple[int, int] | None:
        try:
            result = subprocess.run(
                ["osascript", "-e", 'tell application "Finder" to get bounds of window of desktop'],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=1.0,
            )
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None
        try:
            left, top, right, bottom = [int(value.strip()) for value in result.stdout.split(",")]
        except ValueError:
            return None
        width = right - left
        height = bottom - top
        if width <= 0 or height <= 0:
            return None
        return (width, height)

    def _draw_view_controls(self, display) -> None:
        cv2 = self.cv2
        _height, width = display.shape[:2]
        label = f"Rotate {self.settings.display_rotation_steps * 90} deg"
        text_size, baseline = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.46, 1)
        pad_x = 10
        pad_y = 7
        button_width = text_size[0] + 2 * pad_x
        button_height = text_size[1] + baseline + 2 * pad_y
        x2 = width - 14
        y1 = 14
        x1 = max(8, x2 - button_width)
        x2 = min(width - 8, x1 + button_width)
        y2 = y1 + button_height
        self.rotation_button_rect = (x1, y1, x2, y2)
        cv2.rectangle(display, (x1, y1), (x2, y2), (24, 24, 24), -1)
        cv2.rectangle(display, (x1, y1), (x2, y2), (175, 175, 175), 1)
        cv2.putText(
            display,
            label,
            (x1 + pad_x, y2 - pad_y - baseline),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (235, 235, 235),
            1,
            cv2.LINE_AA,
        )

    def _draw_hud(self, frame, lines: list[str]) -> None:
        cv2 = self.cv2
        ui_scale = max(0.6, min(1.1, frame.shape[1] / 1400.0))
        pad = int(round(18 * ui_scale))
        line_height = int(round(38 * ui_scale))
        box_height = pad * 2 + line_height * len(lines)
        box_width = min(frame.shape[1] - 2 * pad, int(round(1000 * ui_scale)))
        overlay = frame.copy()
        cv2.rectangle(
            overlay,
            (pad, pad),
            (pad + box_width, pad + box_height),
            (0, 0, 0),
            -1,
        )
        cv2.addWeighted(overlay, 0.55, frame, 0.45, 0, frame)
        y = pad + int(round(32 * ui_scale))
        for line in lines:
            cv2.putText(
                frame,
                line,
                (pad + 18, y),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.9 * ui_scale,
                (255, 255, 255),
                max(1, int(round(2 * ui_scale))),
                cv2.LINE_AA,
            )
            y += line_height


def read_frame_from_socket(
    conn: socket.socket,
    count: int,
    total_bytes: int,
    window: deque[tuple[float, int]],
) -> tuple[ReceivedFrame, int, int]:
    header_started = time.monotonic()
    header = recv_exact(conn, HEADER.size)
    magic, sequence, sensor_ns, app_ns, width, height, payload_size = HEADER.unpack(header)
    if magic != MAGIC:
        raise ValueError(f"bad frame magic {magic!r}")

    payload = recv_exact(conn, payload_size)
    received_at = time.monotonic()

    count += 1
    total_bytes += payload_size
    window.append((received_at, payload_size))
    while window and received_at - window[0][0] > 5.0:
        window.popleft()
    fps, mbps = format_stats(window)

    return (
        ReceivedFrame(
            sequence=sequence,
            sensor_ns=sensor_ns,
            app_ns=app_ns,
            width=width,
            height=height,
            payload=payload,
            payload_size=payload_size,
            received_at=received_at,
            recv_ms=(received_at - header_started) * 1000.0,
            received_count=count,
            receive_fps=fps,
            receive_mbps=mbps,
        ),
        count,
        total_bytes,
    )


def handle_sequential_connection(conn: socket.socket, output_dir: Path, args: argparse.Namespace) -> int:
    count = 0
    total_bytes = 0
    first_at = time.monotonic()
    window: deque[tuple[float, int]] = deque()

    while True:
        frame, count, total_bytes = read_frame_from_socket(conn, count, total_bytes, window)

        path = None
        save_started = time.monotonic()
        if args.save:
            path = save_frame(output_dir, frame.sequence, frame.sensor_ns, frame.payload)
        saved_at = time.monotonic()

        if not args.quiet or count % 10 == 0:
            save_ms = (saved_at - save_started) * 1000.0
            target = "" if path is None else f" {path.name}"
            print(
                f"frame {frame.sequence:08d} {frame.width}x{frame.height} "
                f"{frame.payload_size / 1_000_000.0:.2f} MB "
                f"recv={frame.recv_ms:.1f}ms save={save_ms:.1f}ms "
                f"window={frame.receive_fps:.2f} fps {frame.receive_mbps:.1f} MB/s{target}",
                flush=True,
            )

        if args.max_frames and count >= args.max_frames:
            elapsed = max(0.001, time.monotonic() - first_at)
            print(
                f"received {count} frames, {total_bytes / 1_000_000.0:.1f} MB, "
                f"{count / elapsed:.2f} fps, "
                f"{(total_bytes / 1_000_000.0) / elapsed:.1f} MB/s"
            )
            return count


def handle_live_connection(
    conn: socket.socket,
    output_dir: Path,
    args: argparse.Namespace,
    trace_writer: JsonlTraceWriter | None,
) -> int:
    store = LatestFrameStore()
    stop_event = threading.Event()
    viewer = TagViewer(
        args.window_width,
        args.decode_reduction,
        args.arcuno,
        args.profile,
        args.settings,
        not args.windowed,
        trace_writer,
    )

    def reader_loop() -> None:
        count = 0
        total_bytes = 0
        window: deque[tuple[float, int]] = deque()
        try:
            while not stop_event.is_set():
                frame, count, total_bytes = read_frame_from_socket(conn, count, total_bytes, window)
                store.put(frame)
        except EOFError:
            store.close()
        except BaseException as exc:
            store.close(exc)

    reader = threading.Thread(target=reader_loop, name="ArcunoReceiverReader", daemon=True)
    reader.start()

    displayed = 0
    last_sequence = -1
    first_at = time.monotonic()

    try:
        while True:
            frame = store.wait_next(last_sequence, timeout=0.05)
            if frame is None:
                if not reader.is_alive():
                    return displayed
                viewer.pump_events()
                continue

            last_sequence = frame.sequence
            detect_started = time.monotonic()
            detected_ids = viewer.annotate_and_show(
                frame.payload,
                frame.sequence,
                frame.width,
                frame.height,
                frame.receive_fps,
                frame.receive_mbps,
            )
            detect_ms = (time.monotonic() - detect_started) * 1000.0

            path = None
            save_started = time.monotonic()
            if args.save:
                path = save_frame(output_dir, frame.sequence, frame.sensor_ns, frame.payload)
            save_ms = (time.monotonic() - save_started) * 1000.0

            displayed += 1
            skipped = max(0, frame.received_count - displayed)
            if not args.quiet or displayed % 10 == 0:
                target = "" if path is None else f" {path.name}"
                print(
                    f"frame {frame.sequence:08d} {frame.width}x{frame.height} "
                    f"{frame.payload_size / 1_000_000.0:.2f} MB "
                    f"recv={frame.recv_ms:.1f}ms save={save_ms:.1f}ms detect={detect_ms:.1f}ms "
                    f"window={frame.receive_fps:.2f} fps {frame.receive_mbps:.1f} MB/s "
                    f"displayed={displayed} skipped={skipped} "
                    f"tags={len(detected_ids)} ids={detected_ids}{target}",
                    flush=True,
                )

            if args.max_frames and displayed >= args.max_frames:
                elapsed = max(0.001, time.monotonic() - first_at)
                print(f"displayed {displayed} frames in {elapsed:.2f}s ({displayed / elapsed:.2f} fps)")
                return displayed
    finally:
        stop_event.set()
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        reader.join(timeout=0.5)
        viewer.close()


def handle_connection(
    conn: socket.socket,
    output_dir: Path,
    args: argparse.Namespace,
    trace_writer: JsonlTraceWriter | None,
) -> int:
    if args.no_window:
        return handle_sequential_connection(conn, output_dir, args)
    return handle_live_connection(conn, output_dir, args, trace_writer)


def main() -> int:
    args = parse_args()
    output_dir = Path(args.dir)
    trace_writer: JsonlTraceWriter | None = None

    if args.arcuno and args.no_window:
        raise SystemExit("--arcuno requires the OpenCV window; remove --no-window")

    if not args.no_window:
        try:
            import cv2  # noqa: F401
        except ImportError as exc:
            raise SystemExit(
                "OpenCV is required for tag display. Run this script with the project env, "
                "for example: uv run python receiver.py"
            ) from exc

    if not args.no_adb_reverse:
        configure_adb_reverse(args.port)

    if args.arcuno and not args.no_trace:
        try:
            trace_path = make_trace_path(args.trace_dir)
            trace_writer = JsonlTraceWriter(trace_path)
            trace_writer.write(
                "run_started",
                {
                    "argv": sys.argv,
                    "profile_path": str(args.profile.resolve()),
                    "settings_path": str(args.settings.resolve()),
                    "trace_path": str(trace_path.resolve()),
                    "decode_reduction": args.decode_reduction,
                    "window_width": args.window_width,
                    "windowed": args.windowed,
                },
                flush=True,
            )
            print(f"Arcuno trace: {trace_path.resolve()}")
        except (OSError, RuntimeError) as exc:
            print(f"Could not create Arcuno trace in {args.trace_dir}: {exc}", file=sys.stderr)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((args.bind, args.port))
            server.listen(1)
            print(f"listening on {args.bind}:{args.port}")
            if args.save:
                print(f"saving JPEGs to {output_dir.resolve()}")

            total = 0
            while True:
                conn, address = server.accept()
                with conn:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    print(f"connected from {address[0]}:{address[1]}")
                    try:
                        total += handle_connection(conn, output_dir, args, trace_writer)
                    except EOFError:
                        print("connection closed; waiting for reconnect")
                    except KeyboardInterrupt:
                        raise
                    except Exception as exc:
                        print(f"connection error: {exc}", file=sys.stderr)
                        print("waiting for reconnect")

                if args.max_frames and total >= args.max_frames:
                    return 0
    finally:
        if trace_writer is not None:
            trace_writer.write("run_finished", flush=True)
            trace_writer.close()


def cli() -> None:
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nstopped")
        raise SystemExit(130)


if __name__ == "__main__":
    cli()
