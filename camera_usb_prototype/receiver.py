#!/usr/bin/env python3
"""Receive full-resolution JPEG frames from the Android Camera2 sender.

The Android app connects to 127.0.0.1:27183 on the device. With
`adb reverse tcp:27183 tcp:27183`, that connection lands on this script.
"""

from __future__ import annotations

import argparse
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path


HEADER = struct.Struct(">4sQQQIII")
MAGIC = b"ARC1"
DEFAULT_PORT = 27183
WINDOW_NAME = "Arcuno Camera Link"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Receive Arcuno Camera Link JPEG frames")
    parser.add_argument("--bind", default="127.0.0.1", help="Host address to bind")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP port")
    parser.add_argument("--dir", default="captures", help="Directory for received JPEGs")
    parser.add_argument("--no-save", action="store_true", help="Receive frames without writing them")
    parser.add_argument("--max-frames", type=int, default=0, help="Stop after this many frames")
    parser.add_argument("--no-adb-reverse", action="store_true", help="Do not run adb reverse")
    parser.add_argument("--quiet", action="store_true", help="Only print summary lines")
    parser.add_argument("--no-window", action="store_true", help="Disable OpenCV display/detection")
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
    return parser.parse_args()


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


class TagViewer:
    def __init__(self, window_width: int, decode_reduction: int) -> None:
        import cv2
        import numpy as np

        self.cv2 = cv2
        self.np = np
        self.window_width = window_width
        self.decode_flag = {
            1: cv2.IMREAD_COLOR,
            2: cv2.IMREAD_REDUCED_COLOR_2,
            4: cv2.IMREAD_REDUCED_COLOR_4,
            8: cv2.IMREAD_REDUCED_COLOR_8,
        }[decode_reduction]
        dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_100)
        parameters = cv2.aruco.DetectorParameters()
        self.detector = cv2.aruco.ArucoDetector(dictionary, parameters)
        cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)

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

        if ids is not None and len(ids) > 0:
            detected_ids = [int(value) for value in ids.flatten()]
            cv2.aruco.drawDetectedMarkers(frame, corners, ids)
            for marker_corners, marker_id in zip(corners, detected_ids):
                points = marker_corners.reshape((4, 2))
                center_x = int(points[:, 0].mean())
                center_y = int(points[:, 1].mean())
                label = f"ID {marker_id}"
                font_scale = max(0.65, min(1.45, frame.shape[1] / 1600.0))
                thickness = max(2, int(round(font_scale * 2.0)))
                cv2.putText(
                    frame,
                    label,
                    (center_x + 18, center_y - 18),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    font_scale,
                    (0, 0, 0),
                    thickness + 4,
                    cv2.LINE_AA,
                )
                cv2.putText(
                    frame,
                    label,
                    (center_x + 18, center_y - 18),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    font_scale,
                    (0, 255, 255),
                    thickness,
                    cv2.LINE_AA,
                )

        hud_lines = [
            f"frame {sequence:08d}  {width}x{height}",
            f"tags: {len(detected_ids)}"
            + (f"  ids: {', '.join(str(value) for value in detected_ids)}" if detected_ids else ""),
            f"{fps:.2f} fps  {mbps:.1f} MB/s",
        ]
        self._draw_hud(frame, hud_lines)

        display = self._resize_for_window(frame)
        cv2.imshow(WINDOW_NAME, display)
        key = cv2.waitKey(1) & 0xFF
        if key == ord("q") or key == 27:
            raise KeyboardInterrupt

        return detected_ids

    def pump_events(self) -> None:
        key = self.cv2.waitKey(1) & 0xFF
        if key == ord("q") or key == 27:
            raise KeyboardInterrupt

    def close(self) -> None:
        self.cv2.destroyWindow(WINDOW_NAME)

    def _resize_for_window(self, frame):
        if self.window_width <= 0 or frame.shape[1] <= self.window_width:
            return frame
        scale = self.window_width / float(frame.shape[1])
        height = max(1, int(frame.shape[0] * scale))
        return self.cv2.resize(frame, (self.window_width, height), interpolation=self.cv2.INTER_AREA)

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
        if not args.no_save:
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


def handle_live_connection(conn: socket.socket, output_dir: Path, args: argparse.Namespace) -> int:
    store = LatestFrameStore()
    stop_event = threading.Event()
    viewer = TagViewer(args.window_width, args.decode_reduction)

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
            if not args.no_save:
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


def handle_connection(conn: socket.socket, output_dir: Path, args: argparse.Namespace) -> int:
    if args.no_window:
        return handle_sequential_connection(conn, output_dir, args)
    return handle_live_connection(conn, output_dir, args)


def main() -> int:
    args = parse_args()
    output_dir = Path(args.dir)

    if not args.no_window:
        try:
            import cv2  # noqa: F401
        except ImportError as exc:
            raise SystemExit(
                "OpenCV is required for tag display. Run this script with the project env, "
                "for example: uv run python camera_usb_prototype/receiver.py"
            ) from exc

    if not args.no_adb_reverse:
        configure_adb_reverse(args.port)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((args.bind, args.port))
        server.listen(1)
        print(f"listening on {args.bind}:{args.port}")
        if not args.no_save:
            print(f"saving JPEGs to {output_dir.resolve()}")

        total = 0
        while True:
            conn, address = server.accept()
            with conn:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                print(f"connected from {address[0]}:{address[1]}")
                try:
                    total += handle_connection(conn, output_dir, args)
                except EOFError:
                    print("connection closed; waiting for reconnect")
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    print(f"connection error: {exc}", file=sys.stderr)
                    print("waiting for reconnect")

            if args.max_frames and total >= args.max_frames:
                return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nstopped")
        raise SystemExit(130)
