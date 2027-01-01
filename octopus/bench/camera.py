"""A simulated camera that films the simulated arm from the side.

Each frame is a small grayscale PGM file whose comment line carries the frame's
sequence number and capture time, the two things a V4L2 driver stamps on a real
frame. Pixels carry a little sensor noise, so two genuine frames are never
byte-identical; a frozen camera repeats the same bytes under new numbers.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
from pathlib import Path

import numpy as np

WIDTH, HEIGHT = 96, 72
STEPS_PER_TURN = 4096
LINKS = (26.0, 22.0, 12.0)  # shoulder to elbow, elbow to wrist, wrist to tip, in pixels
BASE = (48.0, 64.0)
CAMERA_FAULTS = ("frozen_frame", "black_frame", "missing_frame", "pointed_away", "unplugged")


def _angle(position: float) -> float:
    return (position - 2048.0) * 2 * math.pi / STEPS_PER_TURN


def arm_points(positions: dict[int, float]) -> list[tuple[float, float]]:
    """Base, elbow, wrist and tip in image coordinates, seen from the side."""
    yaw = math.cos(_angle(positions.get(1, 2048.0)))
    x, y = BASE
    points = [(x, y)]
    heading = 0.0
    for joint, length in zip((2, 3, 4), LINKS):
        heading += _angle(positions.get(joint, 2048.0))
        x += length * math.sin(heading) * yaw
        y -= length * math.cos(heading)
        points.append((x, y))
    return points


def render(positions: dict[int, float], seq: int, seed: int, *, show_arm: bool = True) -> np.ndarray:
    rng = np.random.default_rng([seed, seq])
    image = 40 + rng.integers(-3, 4, size=(HEIGHT, WIDTH))
    if show_arm:
        image[66:72, 38:59] = 200  # the base
        points = arm_points(positions)
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            for s in np.linspace(0.0, 1.0, 64):
                x, y = x0 + (x1 - x0) * s, y0 + (y1 - y0) * s
                image[max(0, int(y) - 1):max(0, int(y) + 2), max(0, int(x) - 1):max(0, int(x) + 2)] = 220
        opening = 1 + int(4 * abs(_angle(positions.get(6, 2048.0))))
        tx, ty = points[-1]
        image[max(0, int(ty) - opening):max(0, int(ty) + opening + 1),
              max(0, int(tx) - 1):max(0, int(tx) + 2)] = 250  # the gripper
    return np.clip(image, 0, 255).astype(np.uint8)


def encode_pgm(pixels: np.ndarray, seq: int, timestamp: float) -> bytes:
    header = f"P5\n# seq {seq} t {timestamp:.4f}\n{pixels.shape[1]} {pixels.shape[0]}\n255\n"
    return header.encode() + pixels.tobytes()


def decode_pgm(data: bytes) -> tuple[int, float, np.ndarray]:
    lines = data.split(b"\n", 4)
    if lines[0] != b"P5" or not lines[1].startswith(b"# seq "):
        raise ValueError("not a bench camera frame")
    _, _, seq, _, timestamp = lines[1].decode().split()
    width, height = (int(n) for n in lines[2].split())
    pixels = np.frombuffer(lines[4][:width * height], dtype=np.uint8).reshape(height, width)
    return int(seq), float(timestamp), pixels


class Camera:
    """Publishes ``frame.pgm`` into its device folder at a fixed rate."""

    def __init__(self, folder: Path, truth, seed: int = 0, name: str = "USB 2.0 Camera"):
        self.folder = Path(folder)
        self.truth = truth
        self.seed = seed
        self.name = name
        self.seq = 0
        self.fault: str | None = None
        self._last_bytes: bytes | None = None

    def plug(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        info = {"name": self.name, "format": "PGM", "width": WIDTH, "height": HEIGHT, "frame": "frame.pgm"}
        (self.folder / "info.json").write_text(json.dumps(info, indent=2) + "\n")

    def unplug(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def set_fault(self, fault: str | None) -> None:
        if fault is not None and fault not in CAMERA_FAULTS:
            raise ValueError(f"unknown camera fault {fault!r}")
        previous, self.fault = self.fault, fault
        if fault == "unplugged":
            self.unplug()
        elif previous == "unplugged":
            self.plug()

    def publish(self, positions: dict[int, float], timestamp: float) -> None:
        if self.fault in ("missing_frame", "unplugged"):
            return
        self.seq += 1
        if self.fault == "frozen_frame" and self._last_bytes is not None:
            data, content = self._last_bytes, "frozen"
        elif self.fault == "black_frame":
            data, content = bytes(WIDTH * HEIGHT), "black"
        else:
            show_arm = self.fault != "pointed_away"
            data = render(positions, self.seq, self.seed, show_arm=show_arm).tobytes()
            content = "scene" if show_arm else "away"
            self._last_bytes = data
        pixels = np.frombuffer(data, dtype=np.uint8).reshape(HEIGHT, WIDTH)
        self._emit(pixels, self.seq, timestamp)
        self.truth.write("frame", seq=self.seq, content=content, captured=round(timestamp, 4),
                         digest=hashlib.sha256(data).hexdigest()[:16],
                         pose={str(k): round(v, 1) for k, v in sorted(positions.items())})

    def _emit(self, pixels: np.ndarray, seq: int, timestamp: float) -> None:
        temporary = self.folder / "frame.pgm.new"
        temporary.write_bytes(encode_pgm(pixels, seq, timestamp))
        os.replace(temporary, self.folder / "frame.pgm")
