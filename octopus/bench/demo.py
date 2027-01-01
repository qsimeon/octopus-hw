"""Two clients drive the same bench: one trusts each command's reply, one checks the result.

Both talk only to ``dev``: the arm through the vendor ``scservo_sdk`` on the
serial port, the camera through its frame file, the speaker and microphone
through their sockets. The fault injector is a third party that changes the
bench between steps. The scorer then grades each client's claims against the
hidden truth record. The checking client uses the public command check
(``octopus.body_sense``) for the arm, the microphone to confirm the speaker,
and consecutive frames to confirm the camera.

With a VM (``run_demo(root, vm="octobench")``) both clients run inside the VM
against its kernel devices (``vmclient.py``), and this process drives them step
by step from the host, where the fault injector and the truth record are.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

from octopus import arm_sense, simbus
from octopus.bench import audio, camera
from octopus.bench.bench import BenchProcess
from octopus.bench.score import format_report, score
from octopus.bench.truth import read_truth
from octopus.body_sense import Expectation, Reading, observe

TONE_HZ = 1000.0
SERIAL_BAUD = 1_000_000 if sys.platform.startswith("linux") else 115_200


class BenchClient:
    """What Octopus would see: device files and sockets, nothing else."""

    LISTEN_SECONDS = 0.8  # how long the checking client records around its tone

    def __init__(self, dev: Path, joints=(1, 2, 3, 4, 5, 6), port: str | None = None):
        import scservo_sdk

        self.sdk = scservo_sdk
        self.dev = Path(dev)
        self.joints = tuple(joints)
        self.port = scservo_sdk.PortHandler(port or str(self.dev / "ttyACM0"))
        self.port.baudrate = SERIAL_BAUD
        if not self.port.openPort():
            raise OSError("could not open the arm's serial port")
        self.packet = scservo_sdk.PacketHandler(0)
        self.claims: list[dict] = []

    def close(self) -> None:
        self.port.closePort()

    def claim(self, sent: float, **fields) -> dict:
        record = {"sent": round(sent, 4), "t": round(time.time(), 4), **fields}
        self.claims.append(record)
        return record

    # ---- arm -------------------------------------------------------------

    def torque_on(self, joint: int) -> bool:
        comm, error = self.packet.write1ByteTxRx(self.port, joint, simbus.ADDR_TORQUE_ENABLE, 1)
        return comm == self.sdk.COMM_SUCCESS and error == 0

    def position(self, joint: int) -> int | None:
        value, comm, error = self.packet.read2ByteTxRx(self.port, joint, simbus.ADDR_PRESENT_POSITION)
        return value if comm == self.sdk.COMM_SUCCESS and error == 0 else None

    def move_trusting(self, joint: int, target: int, label: str = "") -> dict:
        sent = time.time()
        self.packet.write2ByteTxRx(self.port, joint, simbus.ADDR_GOAL_SPEED, 600)
        comm, error = self.packet.write2ByteTxRx(self.port, joint, simbus.ADDR_GOAL_POSITION, target)
        status = "done" if comm == self.sdk.COMM_SUCCESS and error == 0 else "not_done"
        return self.claim(sent, device="arm", joint=joint, target=target, status=status, label=label)

    def _read(self, joint: int, elapsed: float) -> Reading:
        values = {}
        for name, (address, size) in arm_sense.REGISTERS.items():
            reader = self.packet.read1ByteTxRx if size == 1 else self.packet.read2ByteTxRx
            value, comm, error = reader(self.port, joint, address)
            values[name] = value if comm == self.sdk.COMM_SUCCESS and error == 0 else None
        values["response"] = (1 if all(v is not None for v in values.values()) else
                              -1 if any(v is not None for v in values.values()) else 0)
        for other in self.joints:
            if other != joint:
                values[f"joint_{other}_position"] = self.position(other)
        return Reading(elapsed, values)

    def move_checked(self, joint: int, target: int, label: str = "") -> dict:
        expectation = Expectation(f"joint_{joint}", "position", target, 5.0, 0.2, 2.0,
                                  (("goal", target), ("moving", 0), ("response", 1),
                                   ("command_accepted", 1)))
        before = self._read(joint, 0.0)
        sent = time.time()
        self.packet.write2ByteTxRx(self.port, joint, simbus.ADDR_GOAL_SPEED, 600)
        comm, error = self.packet.write2ByteTxRx(self.port, joint, simbus.ADDR_GOAL_POSITION, target)
        accepted = int(comm == self.sdk.COMM_SUCCESS and error == 0)

        def sample(elapsed):
            reading = self._read(joint, elapsed)
            reading.values["command_accepted"] = accepted
            return reading

        verdict = observe(expectation, before, sample=sample, advance=time.sleep,
                          sample_interval=0.05, diagnose=arm_sense._diagnose)
        return self.claim(sent, device="arm", joint=joint, target=target, status=verdict.status,
                          cause=verdict.cause, label=label)

    # ---- speaker and microphone ----------------------------------------

    def _play(self, sound: bytes) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as speaker:
            speaker.connect(str(self.dev / "speaker0.sock"))
            speaker.sendall(sound)

    def record(self, seconds: float) -> np.ndarray:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as microphone:
            microphone.settimeout(seconds + 5)
            microphone.connect(str(self.dev / "mic0.sock"))
            microphone.sendall(f"{seconds}\n".encode())
            chunks = []
            while chunk := microphone.recv(65536):
                chunks.append(chunk)
        return np.frombuffer(b"".join(chunks), dtype="<i2")

    def speaker_status(self) -> dict:
        return json.loads((self.dev / "speaker0.json").read_text())

    def play_trusting(self, label: str = "") -> dict:
        sent = time.time()
        status = self.speaker_status()
        try:
            self._play(audio.tone(TONE_HZ, 0.3))
            done = status["connected"]
        except OSError:
            done = False
        return self.claim(sent, device="speaker", status="done" if done else "not_done", label=label)

    def play_checked(self, label: str = "") -> dict:
        heard: list[np.ndarray] = []
        listener = threading.Thread(target=lambda: heard.append(self.record(self.LISTEN_SECONDS)))
        listener.start()
        time.sleep(0.1)
        sent = time.time()
        try:
            self._play(audio.tone(TONE_HZ, 0.3))
        except OSError:
            listener.join()
            return self.claim(sent, device="speaker", status="not_done", cause="speaker_unreachable", label=label)
        listener.join()
        samples = heard[0] if heard else np.zeros(0, dtype="<i2")
        if samples.size == 0:
            return self.claim(sent, device="speaker", status="cannot_tell", cause="no_recording", label=label)
        if audio.rms(samples) < 1:
            return self.claim(sent, device="speaker", status="cannot_tell", cause="silent_microphone", label=label)
        heard_tone = audio.hears_tone(samples, TONE_HZ)
        return self.claim(sent, device="speaker", status="done" if heard_tone else "not_done",
                          cause=None if heard_tone else "tone_not_heard", label=label)

    # ---- camera ----------------------------------------------------------

    def frame(self) -> tuple[int, float, np.ndarray]:
        return camera.decode_pgm((self.dev / "camera0" / "frame.pgm").read_bytes())

    def frame_ref(self, seq: int, pixels: np.ndarray) -> dict:
        """How a camera claim names the frame it judged, so the scorer can find it."""
        return {"seq": seq}

    def capture_trusting(self, label: str = "") -> dict:
        sent = time.time()
        try:
            seq, _, pixels = self.frame()
        except OSError:
            return self.claim(sent, device="camera", status="not_done", label=label)
        return self.claim(sent, device="camera", **self.frame_ref(seq, pixels), status="done", label=label)

    def capture_checked(self, label: str = "") -> dict:
        sent = time.time()
        try:
            first = self.frame()
            time.sleep(0.25)
            second = self.frame()
        except OSError:
            return self.claim(sent, device="camera", status="not_done", cause="no_camera", label=label)
        seq, _, pixels = second
        ref = self.frame_ref(seq, pixels)
        if seq == first[0]:
            return self.claim(sent, device="camera", **ref, status="cannot_tell", cause="stale_frame", label=label)
        if int(pixels.max()) < 8:
            return self.claim(sent, device="camera", **ref, status="not_done", cause="black_frame", label=label)
        if np.array_equal(pixels, first[2]):
            return self.claim(sent, device="camera", **ref, status="cannot_tell", cause="frozen_frame", label=label)
        return self.claim(sent, device="camera", **ref, status="done", label=label)


STEPS = (
    # (label, fault to inject or None, what each client does)
    ("arm, no fault", None, ("move", 2)),
    ("arm, torque off", ("arm", "torque_off", 3), ("move", 3)),
    ("arm, joint blocked", ("arm", "blocked", 4), ("move", 4)),
    ("arm, wires swapped", ("arm", "wrong_joint", 5), ("move", 5)),
    ("arm, readings frozen", ("arm", "frozen_readback", 6), ("move", 6)),
    ("speaker, no fault", None, ("play", None)),
    ("speaker, muted", ("speaker", "muted", None), ("play", None)),
    ("camera, no fault", None, ("capture", None)),
    ("camera, frozen", ("camera", "frozen_frame", None), ("capture", None)),
)


def run_steps(bench, trusting, checking) -> None:
    """Take both clients through STEPS, injecting each step's fault first and clearing it after."""
    for joint in trusting.joints:
        trusting.torque_on(joint)
    for label, fault, (action, joint) in STEPS:
        if fault is not None:
            bench.inject(fault[0], fault[1], fault[2])
            time.sleep(0.15)
        if action == "move":
            start = trusting.position(joint) or 2048
            trusting.move_trusting(joint, start + 150, label)
            checking.move_checked(joint, start + 300, label)
        elif action == "play":
            trusting.play_trusting(label)
            time.sleep(0.4)
            checking.play_checked(label)
        else:
            trusting.capture_trusting(label)
            checking.capture_checked(label)
        bench.clear()
        time.sleep(0.15)


def run_demo(root: Path, seed: int = 0, vm: str | None = None) -> dict:
    """Run both clients through STEPS on one bench and score them."""
    if vm is not None:
        from octopus.bench.vm import VirtualMachine

        VirtualMachine(vm).install_client(Path(__file__).resolve().parents[2])
    with BenchProcess(root, seed=seed, vm=vm) as bench:
        if vm is None:
            trusting, checking = BenchClient(bench.dev), BenchClient(bench.dev)
        else:
            from octopus.bench.vmclient import GuestClients

            guests = GuestClients(vm)
            trusting, checking = guests.client("trusting"), guests.client("checking")
        try:
            run_steps(bench, trusting, checking)
            claims = {"trusting": list(trusting.claims), "checking": list(checking.claims)}
        finally:
            trusting.close()
            checking.close()
            if vm is not None:
                guests.close()
    truth = read_truth(Path(root) / "hidden" / "truth.jsonl")
    return {name: score(truth, made) for name, made in claims.items()}


def main(seed: int = 0, keep: Path | None = None, vm: str | None = None) -> int:
    root = Path(keep) if keep else Path(tempfile.mkdtemp(prefix="octopus-bench-", dir="/tmp"))
    results = run_demo(root, seed=seed, vm=vm)
    print(format_report(results["trusting"], "Client that trusts each reply"))
    print()
    print(format_report(results["checking"], "Client that checks each result"))
    if vm is not None:
        print(f"\nThe VM's clock ran {results['checking']['clock_offset'] * 1000:+.1f} ms from the bench's; "
              "claims were moved onto the bench's clock.")
    print(f"\nTruth record: {root / 'hidden' / 'truth.jsonl'}")
    return 0
