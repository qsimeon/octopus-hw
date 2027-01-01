"""The demo's two clients, run inside the VM against its kernel devices.

``KernelClient`` is the demo's ``BenchClient`` pointed at what the VM shows: the
arm's ``/dev/ttyACM*`` found by its USB IDs, the camera's ``/dev/video*`` found
by its name and read through V4L2, the speaker and microphone as ALSA devices
played and recorded with ``aplay`` and ``arecord``, and the speaker's status
file. Its arm code is the first version's, byte for byte.

The host drives both clients through ``GuestClients``: one JSON line per call
over the stdin and stdout of a ``limactl shell``, so the fault injector and
the truth record never enter the VM. The clients run as the VM's ``octopus``
user, as Octopus would on a Pi: the device groups and no sudo.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from octopus.bench import audio, guest
from octopus.bench.demo import BenchClient

FRAME_TIMEOUT = 1.0
GUEST_REPO = "octopus"  # the checkout's folder in the client user's home
CALLS = ("torque_on", "position", "move_trusting", "move_checked", "play_trusting", "play_checked",
         "capture_trusting", "capture_checked", "close")


class KernelClient(BenchClient):
    LISTEN_SECONDS = 1.5  # the VM's sound path adds about a third of a second each way

    def __init__(self, joints=(1, 2, 3, 4, 5, 6)):
        name = guest.find_arm_tty()
        if name is None:
            raise OSError("no serial adapter with the arm's USB IDs")
        super().__init__(Path("/dev"), joints, port=f"/dev/{name}")
        self.frames = 0

    def speaker_status(self) -> dict:
        return json.loads((guest.STATUS_DIR / "speaker0.json").read_text())

    def _play(self, sound: bytes) -> None:
        result = subprocess.run(["aplay", "-q", "-D", guest.SPEAKER_PCM, *guest.PCM], input=sound,
                                capture_output=True, timeout=15)
        if result.returncode:
            raise OSError(result.stderr.decode().strip())

    def record(self, seconds: float) -> np.ndarray:
        count = int(audio.RATE * seconds)
        result = subprocess.run(["arecord", "-q", "-D", guest.MIC_PCM, *guest.PCM, "-s", str(count)],
                                capture_output=True, timeout=seconds + 10)
        if result.returncode:
            raise OSError(result.stderr.decode().strip())
        return np.frombuffer(result.stdout[:len(result.stdout) // 2 * 2], dtype="<i2")

    def frame(self) -> tuple[int, float, np.ndarray]:
        device = guest.find_video()
        if device is None:
            raise OSError("no camera")
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
        try:
            _, width, height, _, _, _, size, *_ = guest.get_format(fd, guest.CAPTURE)
            deadline = time.monotonic() + FRAME_TIMEOUT
            while True:  # v4l2loopback wakes poll() only for a reader that has read once, so try reading
                try:
                    data = os.read(fd, size)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("the camera sent no frame") from None
                    time.sleep(0.005)
        finally:
            os.close(fd)
        self.frames += 1
        pixels = np.frombuffer(guest.luma(data), dtype=np.uint8).reshape(height, width)
        return self.frames, time.time(), pixels

    def frame_ref(self, seq: int, pixels: np.ndarray) -> dict:
        return {"digest": hashlib.sha256(pixels.tobytes()).hexdigest()[:16]}


def serve(stdin=sys.stdin, stdout=sys.stdout) -> None:
    """Answer the host's calls, one JSON line each, until it asks to quit."""
    clients: dict[str, KernelClient] = {}
    print(json.dumps({"ready": True}), file=stdout, flush=True)
    for line in stdin:
        request = json.loads(line)
        call, name = request.get("call"), request.get("client")
        try:
            if call == "quit":
                for client in clients.values():
                    client.close()
                print(json.dumps({"result": None}), file=stdout, flush=True)
                return
            if call == "open":
                clients[name] = KernelClient()
                result = {"joints": list(clients[name].joints), "port": clients[name].port.port_name}
            elif call == "claims":
                result = clients[name].claims
            elif call in CALLS:
                result = getattr(clients[name], call)(*request.get("args", []))
            else:
                raise ValueError(f"unknown call {call!r}")
            reply = {"result": result}
        except Exception as error:  # the host shows it and stops the run
            reply = {"error": f"{type(error).__name__}: {error}"}
        print(json.dumps(reply), file=stdout, flush=True)


class GuestClients:
    """The host's handle on the client process in the VM."""

    def __init__(self, vm: str):
        from octopus.bench.vm import VirtualMachine

        self.process = VirtualMachine(vm).popen(
            "bash", "-c", f"cd ~/{GUEST_REPO} && exec .venv/bin/python -m octopus.bench.vmclient", client=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        if not json.loads(self._line()).get("ready"):
            raise RuntimeError("the client in the VM did not start")

    def _line(self) -> str:
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("the client in the VM stopped")
        return line

    def call(self, name: str | None, call: str, *args):
        self.process.stdin.write(json.dumps({"client": name, "call": call, "args": list(args)}) + "\n")
        self.process.stdin.flush()
        reply = json.loads(self._line())
        if "error" in reply:
            raise RuntimeError(f"{name} client in the VM: {reply['error']}")
        return reply["result"]

    def client(self, name: str) -> "RemoteClient":
        return RemoteClient(self, name, self.call(name, "open"))

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                self.call(None, "quit")
            except (RuntimeError, OSError):
                pass
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()


class RemoteClient:
    """A client in the VM, with the same methods the demo's step loop calls."""

    def __init__(self, guests: GuestClients, name: str, opened: dict):
        self.guests = guests
        self.name = name
        self.joints = tuple(opened["joints"])
        self.port = opened["port"]

    @property
    def claims(self) -> list[dict]:
        return self.guests.call(self.name, "claims")

    def __getattr__(self, call: str):
        if call not in CALLS:
            raise AttributeError(call)
        return lambda *args: self.guests.call(self.name, call, *args)


if __name__ == "__main__":
    serve()
