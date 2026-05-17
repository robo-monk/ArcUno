"""Detect ArUco markers (DICT_4X4_50) in an image. Supports HEIC via pillow-heif."""
import argparse
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from pillow_heif import register_heif_opener

register_heif_opener()


def load_image(path: Path) -> np.ndarray:
    img = Image.open(path).convert("RGB")
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def detect(image: np.ndarray):
    aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    params = cv2.aruco.DetectorParameters()
    detector = cv2.aruco.ArucoDetector(aruco_dict, params)
    corners, ids, rejected = detector.detectMarkers(image)
    return corners, ids, rejected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("image", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("detected.png"))
    args = ap.parse_args()

    img = load_image(args.image)
    corners, ids, rejected = detect(img)

    if ids is None:
        print("No markers detected.")
        return 1

    ids_flat = ids.flatten().tolist()
    print(f"Detected {len(ids_flat)} marker(s): {ids_flat}")
    for mid, c in zip(ids_flat, corners):
        pts = c.reshape(4, 2)
        cx, cy = pts.mean(axis=0)
        print(f"  id={mid:3d}  center=({cx:.1f}, {cy:.1f})  corners={pts.tolist()}")

    annotated = img.copy()
    cv2.aruco.drawDetectedMarkers(annotated, corners, ids)
    cv2.imwrite(str(args.out), annotated)
    print(f"Annotated image saved to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
