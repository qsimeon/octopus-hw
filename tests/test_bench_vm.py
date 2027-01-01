"""The bench's second version: devices in a Linux VM, truth record on the host.

Most tests here need no VM: they check the wire to the bridge, the host's
stream devices and the scorer's VM handling. The last group runs the bench
in a real Lima VM and is skipped unless ``OCTOPUS_BENCH_VM`` names a running one:

    OCTOPUS_BENCH_VM=octobench uv run --locked pytest tests/test_bench_vm.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from octopus import simbus
from octopus.bench import audio, guest, score, vm, wire
from octopus.bench.demo import STEPS

VM = os.environ.get("OCTOPUS_BENCH_VM")


class Record:
    """A stand-in truth record that keeps events in memory."""

    def __init__(self):
        self.events = []

    def write(self, event, **fields):
        self.events.append({"t": time.time(), "event": event, **fields})


def _bridge(link: vm.Link, token: str):
    """Connect to ``link`` the way the bridge does and return the socket."""
    sock = socket.create_connection(("127.0.0.1", link.port), timeout=5)
    guest.send_frame(sock, threading.Lock(), guest.CONTROL, json.dumps({"op": "hello", "token": token}).encode())
    return sock


@pytest.fixture
def link():
    connection = vm.Link().start()
    yield connection
    connection.close()


# ---- helpers the bridge and the client share ------------------------------------

def test_v4l2_format_matches_the_kernel_struct_and_yuyv_keeps_the_pixels():
    assert guest.V4L2_FORMAT.size == 208
    assert guest.VIDIOC_S_FMT == (3 << 30) | (208 << 16) | (ord("V") << 8) | 5
    gray = bytes(range(256)) * 3
    assert guest.luma(guest.to_yuyv(gray)) == gray
    assert guest.to_yuyv(b"\x10\x20")[1::2] == b"\x80\x80"


# ---- the link ---------------------------------------------------------------------

def test_the_link_refuses_a_wrong_token_and_serves_the_right_one(link):
    wrong = _bridge(link, "not the token")
    assert wrong.recv(1) == b""  # closed without a word
    wrong.close()
    assert not link.ready.is_set() and link.refused == 1
    right = _bridge(link, link.token)
    assert link.ready.wait(2)

    def answer_pings():
        channel, payload = guest.read_frame(right)
        request = json.loads(payload)
        reply = {"reply": request["id"], "ok": True, "guest": time.time() - 3.0}
        guest.send_frame(right, threading.Lock(), guest.CONTROL, json.dumps(reply).encode())

    threading.Thread(target=answer_pings, daemon=True).start()
    offset, rtt = link.clock()
    assert 2.9 < offset < 3.1 and rtt < 0.5
    right.close()


def test_servo_packets_cross_the_link_and_come_back_answered(link):
    bus = simbus.SimBus()
    responder = wire.BusResponder(bus)
    arm = vm.LinkedSerial(link, responder.respond)
    sock = _bridge(link, link.token)
    assert link.ready.wait(2)
    ping = wire.instruction_packet(3, wire.PING)
    guest.send_frame(sock, threading.Lock(), guest.SERIAL, ping[:3])  # split, as a tty may deliver it
    guest.send_frame(sock, threading.Lock(), guest.SERIAL, ping[3:])
    sock.settimeout(2)
    channel, payload = guest.read_frame(sock)
    assert (channel, payload) == (guest.SERIAL, wire.status_packet(3))
    assert arm.reader.corrupt == 0
    sock.close()


# ---- the stream speaker and microphone ---------------------------------------------

class FakeLink:
    def __init__(self):
        self.sent = []
        self.handlers = {}

    def on(self, channel, handler):
        self.handlers[channel] = handler

    def request(self, op, **fields):
        self.sent.append((op, fields))
        return {"ok": True}

    def send(self, channel, payload):
        self.sent.append((channel, payload))


def _chunks(samples: np.ndarray):
    data = samples.astype("<i2").tobytes()
    return [data[i:i + guest.CHUNK_BYTES] for i in range(0, len(data), guest.CHUNK_BYTES)]


def test_the_speaker_stream_logs_one_sound_per_tone_dated_by_its_arrival():
    link, room, record = FakeLink(), audio.Room(), Record()
    speaker = vm.StreamSpeaker(link, room, record)
    quiet = np.zeros(int(audio.RATE * 0.2))
    tone = np.frombuffer(audio.tone(1000.0, 0.3), dtype="<i2")
    before = time.time()
    for chunk in _chunks(quiet) + _chunks(tone) + _chunks(quiet):
        speaker._receive(chunk)
        time.sleep(0.02)
    sounds = [e for e in record.events if e["event"] == "speaker"]
    assert len(sounds) == 1
    assert sounds[0]["connected_at"] >= before + 0.15  # not before the tone's first chunk arrived
    assert abs(sounds[0]["seconds"] - 0.3) < 0.03 and sounds[0]["rms_played"] > 4000
    speaker.set_fault("muted")
    for chunk in _chunks(tone) + _chunks(quiet):
        speaker._receive(chunk)
        time.sleep(0.02)
    muted = [e for e in record.events if e["event"] == "speaker"][-1]
    assert muted["muted"] and muted["rms_played"] == 0 and muted["rms_sent"] > 4000
    assert ("speaker_status", {"status": speaker._status()}) in link.sent


def test_the_microphone_stream_runs_in_real_time_and_goes_silent_when_dead():
    link, room = FakeLink(), audio.Room()
    microphone = vm.StreamMicrophone(link, room, Record())
    microphone.start()
    time.sleep(0.5)
    microphone.set_fault("dead")
    time.sleep(0.2)
    microphone.stop()
    blocks = [payload for channel, payload in link.sent if channel == guest.MIC]
    assert 30 <= len(blocks) <= 40  # 0.7 s of 20 ms blocks
    assert all(len(b) == guest.CHUNK_BYTES for b in blocks)
    assert audio.rms(np.frombuffer(blocks[5], dtype="<i2")) > 5
    assert audio.rms(np.frombuffer(blocks[-1], dtype="<i2")) == 0


def test_the_room_hears_a_sound_only_inside_its_window():
    room = audio.Room()
    room.add_sound(10.0, np.frombuffer(audio.tone(1000.0, 0.3), dtype="<i2"))
    room.add_sound(50.0, np.frombuffer(audio.tone(1000.0, 0.3), dtype="<i2"))
    assert audio.hears_tone(room.hear(10.1, 0.02), 1000.0)
    assert not audio.hears_tone(room.hear(10.5, 0.02), 1000.0)
    assert audio.hears_tone(room.hear(50.0, 0.1), 1000.0)


# ---- the scorer with a VM client -------------------------------------------------

def _truth(*events):
    return [{"t": t, "event": kind, **fields} for t, kind, fields in events]


def test_the_scorer_moves_vm_claims_onto_the_bench_clock():
    truth = _truth(
        (100.0, "clock", {"offset": 5.0, "rtt": 0.001}),
        (100.0, "joints", {"positions": {"2": 2048.0}, "torque": {"2": 1}}),
        (101.0, "arm_write", {"id": 2, "address": 42, "value": 2300, "accepted": True, "applied_to": 2}),
        (101.3, "joints", {"positions": {"2": 2300.0}, "torque": {"2": 1}}),
    )
    claim = {"sent": 95.9, "t": 96.4, "device": "arm", "joint": 2, "target": 2300, "status": "done"}
    result = score.score(truth, [claim])
    assert result["clock_offset"] == 5.0 and result["rows"][0]["grade"] == "correct"
    unshifted = score.score([e for e in truth if e["event"] != "clock"], [claim])
    assert unshifted["rows"][0]["grade"] == "false_done"  # without the clock, the write looks later than the claim


def test_the_scorer_follows_the_vm_clock_as_it_drifts():
    truth = _truth(*[(t, "clock", {"offset": 0.002 * t, "rtt": 0.001}) for t in range(0, 401, 2)],
                   (0.0, "joints", {"positions": {"2": 2048.0}, "torque": {"2": 1}}),
                   (400.0, "arm_write", {"id": 2, "address": 42, "value": 2300, "accepted": True, "applied_to": 2}),
                   (400.3, "joints", {"positions": {"2": 2300.0}, "torque": {"2": 1}}))
    claim = {"sent": 399.95 - 0.8, "t": 400.05 - 0.8, "device": "arm", "joint": 2, "target": 2300, "status": "done"}
    assert score.score(truth, [claim])["rows"][0]["grade"] == "correct"
    median = [e for e in truth if e["event"] != "clock"] + _truth((0.0, "clock", {"offset": 0.4, "rtt": 0.001}))
    assert score.score(median, [claim])["rows"][0]["grade"] == "false_done"  # one figure for the run misses it


def test_the_scorer_finds_a_vm_camera_frame_by_its_digest():
    truth = _truth(
        (2.0, "frame", {"seq": 7, "captured": 2.0, "content": "scene", "digest": "aaa", "pose": {}}),
        (2.1, "frame", {"seq": 8, "captured": 2.1, "content": "frozen", "digest": "aaa", "pose": {}}),
        (2.2, "frame", {"seq": 9, "captured": 2.2, "content": "scene", "digest": "bbb", "pose": {}}),
    )
    claims = [{"t": 2.15, "device": "camera", "digest": "aaa", "status": "done"},
              {"t": 2.25, "device": "camera", "digest": "bbb", "status": "done"},
              {"t": 2.25, "device": "camera", "digest": "ccc", "status": "done"}]
    assert [r["grade"] for r in score.score(truth, claims)["rows"]] == ["false_done", "correct", "false_done"]


# ---- in a real VM -----------------------------------------------------------------

needs_vm = pytest.mark.skipif(not VM, reason="set OCTOPUS_BENCH_VM to a running Lima VM made from octobench.yaml")


@pytest.fixture
def vm_root():
    path = Path(tempfile.mkdtemp(prefix="obv-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@needs_vm
def test_in_the_vm_the_demo_grades_as_the_first_version_did(vm_root):
    from octopus.bench.demo import run_demo

    results = run_demo(vm_root / "bench", vm=VM)
    trusting, checking = results["trusting"], results["checking"]
    assert trusting["claims"] == checking["claims"] == len(STEPS)
    assert [r["claim"]["label"] for r in trusting["rows"] if r["grade"] == "false_done"] == [
        "arm, torque off", "arm, joint blocked", "arm, wires swapped", "speaker, muted", "camera, frozen"]
    assert checking["passed"] and checking["false_done"] == 0 and checking["abstained"] == 2
    assert abs(checking["clock_offset"]) < 0.5


@needs_vm
def test_in_the_vm_the_devices_look_like_hardware_and_the_truth_stays_out(vm_root):
    from octopus.bench.bench import BenchProcess

    machine = vm.VirtualMachine(VM)
    with BenchProcess(vm_root / "bench", vm=VM):
        seen = machine.run("bash", "-c", "lsusb -d 1a86:55d3; cat /sys/class/video4linux/video0/name; "
                           "arecord -l; ls /dev/ttyACM0 /dev/video0", login=True).stdout
        assert "QinHeng Electronics USB Single Serial" in seen
        assert guest.CAMERA_NAME in seen and "Loopback" in seen
        looked = machine.run("bash", "-c", f"ls {vm_root} /Users 2>&1; mount | grep -cE 'virtiofs|9p|sshfs'",
                             check=False).stdout
        assert "No such file or directory" in looked and looked.strip().endswith("0")
    left = machine.run("bash", "-c", "ls /dev/ttyACM* /dev/video* 2>/dev/null; pgrep -x usbipd", check=False)
    assert left.stdout.strip() == ""  # the bridge leaves the VM as it found it
