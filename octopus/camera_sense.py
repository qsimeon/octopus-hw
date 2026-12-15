"""A virtual capture device and an adapter judging its frames, without camera I/O."""

from __future__ import annotations

from dataclasses import dataclass

from octopus.body_sense import Expectation, Observation, Reading, Verdict, observe, sample_times

CAMERA_FAULTS = ("none", "frozen_frame", "black_frame", "missing_frame")


@dataclass(frozen=True)
class Frame:
    timestamp: float
    pixels: tuple[int, ...]


class SimCamera:
    def __init__(self, fault: str = "none", scene: int = 1, latency: float = 0.1):
        if fault not in CAMERA_FAULTS:
            raise ValueError(f"unknown camera fault {fault!r}")
        if not 0 <= latency <= 1 or not isinstance(scene, int):
            raise ValueError("need latency in 0..1 and an integer scene")
        self.fault = fault
        self.scene = scene
        self.latency = latency
        self.now = 0.0
        self.capture_at = None
        self.frame = Frame(0.0, (10, 20, 30, 40))

    def capture(self):
        self.capture_at = self.now + self.latency

    def step(self, seconds: float):
        self.now += seconds
        if self.capture_at is not None and self.now >= self.capture_at - 1e-9:
            if self.fault == "missing_frame":
                self.frame = None
            elif self.fault != "frozen_frame":
                pixels = ((0,) * 4 if self.fault == "black_frame" else
                          tuple((self.scene + i * 31) % 256 for i in range(4)))
                self.frame = Frame(self.capture_at, pixels)
            self.capture_at = None

    def read(self) -> Frame | None:
        return self.frame


def _diagnose(expectation: Expectation, observation: Observation):
    last = observation.readings[-1].values
    if last["timestamp"] is None:
        return "cannot_tell", "missing_readback"
    if last["fresh_frame"] == 0:
        return "cannot_tell", "stale_frame"
    if last["nonconstant"] == 0:
        if all(pixel == 0 for pixel in last["pixels"]):
            return "not_done", "black_frame"
        return "not_done", "constant_frame"
    return "not_done", "not_settled"


class SimCameraAdapter:
    def __init__(self, camera: SimCamera, device: str = "camera"):
        self.camera = camera
        self.device = device

    def _read(self, elapsed: float, previous_timestamp: float) -> Reading:
        frame = self.camera.read()
        return Reading(elapsed, {
            "timestamp": frame.timestamp if frame else None,
            "pixels": frame.pixels if frame else (),
            "fresh_frame": int(frame is not None and frame.timestamp > previous_timestamp),
            "nonconstant": int(frame is not None and len(set(frame.pixels)) > 1),
        })

    def capture(self, *, deadline: float = 0.5, settle_window: float = 0.1,
                sample_interval: float = 0.05) -> Verdict:
        expectation = Expectation(self.device, "fresh_frame", 1, 0, settle_window,
                                  deadline, (("nonconstant", 1),))
        tuple(sample_times(deadline, sample_interval))
        frame = self.camera.read()
        timestamp = frame.timestamp if frame else self.camera.now
        before = self._read(0.0, timestamp)
        self.camera.capture()
        return observe(expectation, before, sample=lambda elapsed: self._read(elapsed, timestamp),
                       advance=self.camera.step, sample_interval=sample_interval, diagnose=_diagnose)
