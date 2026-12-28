"""A simulated speaker and microphone in the same room as the simulated arm.

Both are Unix sockets carrying 16 kHz mono 16-bit little-endian PCM. A client
plays a sound by connecting to ``speaker0.sock``, sending the samples and
closing. It records by connecting to ``mic0.sock`` and sending a duration in
seconds followed by a newline; after that many seconds of real time the bench
sends back what the microphone heard: the speaker's actual output, the hum of
any servo that moved, and a little room noise. ``speaker0.json`` is the status
a Bluetooth stack would show. A muted speaker keeps reporting that it is
connected, which is the case a status check cannot catch and a microphone can.
"""

from __future__ import annotations

import json
import math
import socket
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np

RATE = 16_000
MAX_RECORD_SECONDS = 10.0
SPEAKER_FAULTS = ("muted", "disconnected", "latency")
MICROPHONE_FAULTS = ("dead",)


def tone(frequency: float, seconds: float, amplitude: int = 8000) -> bytes:
    t = np.arange(int(RATE * seconds)) / RATE
    return (amplitude * np.sin(2 * math.pi * frequency * t)).astype("<i2").tobytes()


def rms(samples: np.ndarray) -> float:
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))) if samples.size else 0.0


def tone_power(samples: np.ndarray, frequency: float) -> float:
    """Goertzel power at one frequency, normalized by the sample count."""
    if samples.size == 0:
        return 0.0
    coefficient = 2 * math.cos(2 * math.pi * frequency / RATE)
    s1 = s2 = 0.0
    for x in samples.astype(np.float64):
        s1, s2 = x + coefficient * s1 - s2, s1
    return (s1 * s1 + s2 * s2 - coefficient * s1 * s2) / samples.size


REFERENCE_HZ = (1310.0, 1470.0, 1730.0, 2110.0, 2470.0, 2930.0, 3310.0, 3730.0)


def hears_tone(samples: np.ndarray, frequency: float) -> bool:
    """True when ``frequency`` stands far above the room's noise at eight other frequencies.

    One reference frequency is not enough: the power of noise at two
    frequencies varies so much that one is a hundred times the other in about
    one recording in a hundred. The median of eight is steady.
    """
    background = float(np.median([tone_power(samples, f) for f in REFERENCE_HZ]))
    return tone_power(samples, frequency) > 1000 * max(background, 1.0)


def _socket_server(path: Path, handle: Callable[[socket.socket], None], stop: threading.Event):
    path.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(8)
    server.settimeout(0.1)

    def serve():
        while not stop.is_set():
            try:
                connection, _ = server.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=_guarded, args=(handle, connection), daemon=True).start()
        server.close()

    thread = threading.Thread(target=serve, name=f"socket {path.name}", daemon=True)
    thread.start()
    return thread


def _guarded(handle, connection):
    with connection:
        try:
            handle(connection)
        except OSError:
            pass


class Room:
    """What the microphone can hear: speaker output and servo motion over time."""

    def __init__(self, seed: int = 0):
        self.seed = seed
        self.lock = threading.Lock()
        self.sounds: list[tuple[float, np.ndarray]] = []  # (start time, samples as played)
        self.motion: list[tuple[float, float]] = []  # (time, steps moved in that tick)

    def add_sound(self, start: float, samples: np.ndarray) -> None:
        with self.lock:
            self.sounds.append((start, samples))
            cutoff = start - 60
            self.sounds = [(s, x) for s, x in self.sounds if s + x.size / RATE > cutoff]

    def add_motion(self, at: float, steps: float) -> None:
        if steps <= 0.5:
            return
        with self.lock:
            self.motion.append((at, steps))
            if len(self.motion) > 20_000:
                self.motion = self.motion[-10_000:]

    def hear(self, start: float, seconds: float) -> np.ndarray:
        count = int(RATE * seconds)
        rng = np.random.default_rng([self.seed, int(start * 1000) % 2**31])
        mix = rng.normal(0, 30, count)
        with self.lock:
            sounds, motion = list(self.sounds), list(self.motion)
        for begin, samples in sounds:
            offset = int(round((begin - start) * RATE))
            lo, hi = max(0, offset), min(count, offset + samples.size)
            if lo < hi:
                mix[lo:hi] += 0.5 * samples[lo - offset:hi - offset]
        for at, steps in motion:
            index = int((at - start) * RATE)
            if 0 <= index < count:
                span = int(0.01 * RATE)
                mix[index:index + span] += rng.normal(0, min(1500, 40 * steps), min(span, count - index))
        return np.clip(mix, -32768, 32767).astype("<i2")


class Speaker:
    def __init__(self, dev: Path, room: Room, truth, name: str = "Bluetooth speaker"):
        self.socket_path = Path(dev) / "speaker0.sock"
        self.status_path = Path(dev) / "speaker0.json"
        self.room = room
        self.truth = truth
        self.name = name
        self.faults: dict[str, float] = {}
        self._stop = threading.Event()
        self._thread = None

    def _status(self) -> dict:
        return {"name": self.name, "transport": "bluetooth", "connected": "disconnected" not in self.faults,
                "volume": 100, "socket": self.socket_path.name, "format": "s16le mono 16000 Hz"}

    def _write_status(self) -> None:
        self.status_path.write_text(json.dumps(self._status(), indent=2) + "\n")

    def start(self) -> None:
        self._stop.clear()
        self._write_status()
        self._thread = _socket_server(self.socket_path, self._play, self._stop)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.socket_path.unlink(missing_ok=True)

    def set_fault(self, fault: str, value: float | None = None) -> None:
        if fault not in SPEAKER_FAULTS:
            raise ValueError(f"unknown speaker fault {fault!r}")
        self.faults[fault] = 0.5 if fault == "latency" and value is None else (value or 0.0)
        if fault == "disconnected":
            self.stop()
        self._write_status()

    def clear(self) -> None:
        was_disconnected = "disconnected" in self.faults
        self.faults.clear()
        if was_disconnected:
            self.start()
        self._write_status()

    def _play(self, connection: socket.socket) -> None:
        arrived = time.time()
        chunks = []
        while True:
            chunk = connection.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
        samples = np.frombuffer(data[:len(data) // 2 * 2], dtype="<i2")
        muted = "muted" in self.faults
        played = np.zeros_like(samples) if muted else samples
        start = arrived + self.faults.get("latency", 0.0)
        self.room.add_sound(start, played)
        self.truth.write("speaker", connected_at=round(arrived, 4), start=round(start, 4),
                         seconds=round(samples.size / RATE, 4),
                         rms_sent=round(rms(samples), 1), rms_played=round(rms(played), 1),
                         muted=muted, reported_connected=self._status()["connected"])


class Microphone:
    def __init__(self, dev: Path, room: Room, truth, name: str = "USB microphone"):
        self.socket_path = Path(dev) / "mic0.sock"
        self.status_path = Path(dev) / "mic0.json"
        self.room = room
        self.truth = truth
        self.name = name
        self.dead = False
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> None:
        self._stop.clear()
        status = {"name": self.name, "socket": self.socket_path.name, "format": "s16le mono 16000 Hz",
                  "usage": "send a duration in seconds and a newline; read the samples until EOF"}
        self.status_path.write_text(json.dumps(status, indent=2) + "\n")
        self._thread = _socket_server(self.socket_path, self._record, self._stop)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.socket_path.unlink(missing_ok=True)

    def set_fault(self, fault: str) -> None:
        if fault not in MICROPHONE_FAULTS:
            raise ValueError(f"unknown microphone fault {fault!r}")
        self.dead = True

    def clear(self) -> None:
        self.dead = False

    def _record(self, connection: socket.socket) -> None:
        request = b""
        while not request.endswith(b"\n") and len(request) < 32:
            chunk = connection.recv(32)
            if not chunk:
                return
            request += chunk
        try:
            seconds = float(request.decode().strip())
        except ValueError:
            return
        if not 0 < seconds <= MAX_RECORD_SECONDS:
            return
        start = time.time()
        time.sleep(max(0.0, start + seconds - time.time()))
        heard = np.zeros(int(RATE * seconds), dtype="<i2") if self.dead else self.room.hear(start, seconds)
        connection.sendall(heard.tobytes())
        self.truth.write("microphone", start=round(start, 4), seconds=seconds,
                         rms_heard=round(rms(heard), 1), dead=self.dead)
