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
import subprocess
import sys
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


def test_a_hello_that_is_not_an_object_is_refused_and_the_link_keeps_serving(link):
    for payload in (b"[]", b'{"token": 7}', "{\"token\": \"\u00e9\"}".encode(), b"not json"):
        stranger = socket.create_connection(("127.0.0.1", link.port), timeout=5)
        guest.send_frame(stranger, threading.Lock(), guest.CONTROL, payload)
        assert stranger.recv(1) == b""
        stranger.close()
    assert link.refused == 4 and not link.ready.is_set()
    right = _bridge(link, link.token)
    assert link.ready.wait(2)
    right.close()


def test_a_request_gives_up_in_time_when_the_vm_stops_reading(link):
    sock = _bridge(link, link.token)
    assert link.ready.wait(2)
    link._send_lock.acquire()  # a send stuck on a full connection holds the lock
    begun = time.monotonic()
    with pytest.raises(OSError):
        link.request("ping", timeout=0.5)
    assert time.monotonic() - begun < 0.8
    link._send_lock.release()
    sock.close()


def test_a_vm_that_stops_reading_is_dropped_rather_than_waited_on(link, monkeypatch):
    monkeypatch.setattr(vm.Link, "SEND_SECONDS", 0.3)
    sock = socket.create_connection(("127.0.0.1", link.port), timeout=5)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    guest.send_frame(sock, threading.Lock(), guest.CONTROL, json.dumps({"op": "hello", "token": link.token}).encode())
    assert link.ready.wait(2)
    begun, sent = time.monotonic(), 0
    while link.send(guest.FRAME, bytes(1 << 16)) and time.monotonic() - begun < 30:
        sent += 1
    assert time.monotonic() - begun < 30 and not link.ready.is_set()
    with pytest.raises(OSError):
        link.request("ping", timeout=0.5)
    sock.close()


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


def test_a_sound_whose_chunks_arrive_in_one_burst_plays_back_whole_and_in_order(monkeypatch):
    link, room, record = FakeLink(), audio.Room(), Record()
    speaker = vm.StreamSpeaker(link, room, record)
    tone = np.frombuffer(audio.tone(1000.0, 0.3), dtype="<i2")
    monkeypatch.setattr(vm.time, "time", lambda: 1000.0)
    for chunk in _chunks(tone) + _chunks(np.zeros(int(audio.RATE * 0.2))):
        speaker._receive(chunk)
    sounds = [e for e in record.events if e["event"] == "speaker"]
    assert len(sounds) == 1 and abs(sounds[0]["seconds"] - 0.3) < 0.001
    starts = [start for start, _ in room.sounds]
    assert len(starts) == 15 and len(set(starts)) == 15
    assert np.allclose(np.diff(starts), 0.02) and abs(starts[-1] + 0.02 - starts[0] - 0.3) < 1e-9
    assert starts[0] == 1000.0 - 0.02  # dated by its first chunk's arrival
    again = np.concatenate([samples for _, samples in room.sounds])
    assert np.array_equal(again, tone[:again.size])
    monkeypatch.setattr(vm.time, "time", lambda: 1000.1)  # the next sound arrives before the last one's place ends
    for chunk in _chunks(tone[:640]) + _chunks(np.zeros(int(audio.RATE * 0.2))):
        speaker._receive(chunk)
    assert room.sounds[-1][0] >= starts[-1] + 0.02  # it follows the last sound instead of landing on top of it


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


def test_the_scorer_looks_up_the_clock_by_the_vm_time_a_claim_carries():
    truth = _truth((100.0, "clock", {"offset": 10.0, "rtt": 0.001}), (110.0, "clock", {"offset": 11.0, "rtt": 0.001}),
                   (100.0, "joints", {"positions": {"2": 2048.0}, "torque": {"2": 1}}))
    clock = score._Clock(sorted(truth, key=lambda e: e["t"]))
    assert clock.move({"t": 99.0})["t"] == 110.0  # VM time 99 is the second measurement, taken at bench time 110
    assert clock.move({"t": 90.0})["t"] == 100.0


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


# ---- the bridge's cleanup, without a VM ------------------------------------------------

USBIP_PORTS = """Imported USB devices
====================
Port 00: <Port in Use> at High Speed(480Mbps)
       QinHeng Electronics : unknown product (1a86:55d3)
       3-1 -> unknown host, remote port and remote busid
           -> remote bus/dev 000/000
Port 01: <Port in Use> at Full Speed(12Mbps)
       Logitech, Inc. : Unifying Receiver (046d:c52b)
       3-2 -> usbip://10.0.0.5:3240/1-1
           -> remote bus/dev 001/002
"""


def test_the_bridge_detaches_only_the_arm_and_stops_only_its_own_daemon(monkeypatch, tmp_path):
    assert guest.arm_ports(USBIP_PORTS) == [0]
    assert guest.arm_ports("Imported USB devices\n====================\n") == []
    monkeypatch.setattr(guest, "USBIPD_PID", tmp_path / "usbipd.pid")
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (tmp_path / "usbipd.pid").write_text(f"{stranger.pid}\n")
        guest.stop_old_usbipd()  # not a usbipd, so left alone
        assert stranger.poll() is None and not (tmp_path / "usbipd.pid").exists()
    finally:
        stranger.kill()
        stranger.wait()


def test_the_bridge_detaches_the_ports_it_attached_and_no_others(monkeypatch):
    unrelated_arm = USBIP_PORTS.replace("Logitech, Inc. : Unifying Receiver (046d:c52b)", "QinHeng Electronics (1a86:55d3)")
    attached = unrelated_arm.replace("Imported USB devices\n====================\n", "Imported USB devices\n"
                                     "====================\nPort 03: <Port in Use> at High Speed(480Mbps)\n"
                                     "       QinHeng Electronics : unknown product (1a86:55d3)\n")
    calls = []
    monkeypatch.setattr(guest, "_ports", lambda: attached if ("usbip", "attach") in [c[:2] for c in calls]
                        else unrelated_arm)
    monkeypatch.setattr(guest, "_run", lambda *command: calls.append(command))
    monkeypatch.setattr(guest, "find_arm_tty", lambda: None)
    monkeypatch.setattr(guest, "wait_for_arm", lambda: "ttyACM2")
    bridge = guest.Bridge("127.0.0.1", 9, "token")
    assert bridge.plug_usb(True) == {"tty": "ttyACM2"}
    assert bridge.attached == [3]  # not ports 00 and 01, another copy of the same adapter already imported
    bridge.plug_usb(False)
    bridge.plug_usb(False)  # a second unplug, as cleanup makes, finds nothing of its own to detach
    assert [c for c in calls if c[1] == "detach"] == [("usbip", "detach", "-p", "3")]


def test_a_helper_with_a_full_pipe_still_stops():
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.PIPE)
    writer = threading.Thread(target=lambda: _fill(helper.stdin), daemon=True)
    writer.start()
    time.sleep(0.3)  # the writer is now stuck on the full pipe, holding its buffer
    ended = threading.Thread(target=guest._end, args=(helper,), daemon=True)
    ended.start()
    ended.join(5)
    assert not ended.is_alive() and helper.poll() is not None


def _fill(stream):
    try:
        while True:
            stream.write(bytes(1 << 16))
            stream.flush()
    except (OSError, ValueError):
        pass


def test_the_bridge_cleans_up_when_its_setup_fails(monkeypatch):
    bridge = guest.Bridge("127.0.0.1", 9, "token")
    done = []
    for step in ("load_modules", "make_gadget", "start_audio"):
        monkeypatch.setattr(bridge, step, lambda: None)
    monkeypatch.setattr(guest, "open_bench_port", lambda port, addresses: None)
    monkeypatch.setattr(guest, "close_bench_port", lambda port: None)
    monkeypatch.setattr(guest.socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(ConnectionRefusedError()))
    monkeypatch.setattr(bridge, "close", lambda: done.append(True))
    with pytest.raises(ConnectionRefusedError):
        bridge.run()
    assert done == [True]


def test_the_bridge_refuses_a_vm_without_the_bench_firewall_or_the_macs_addresses(monkeypatch, tmp_path):
    scripts = []

    def nft(command, input, **kwargs):
        scripts.append(input)
        return subprocess.CompletedProcess(command, 1, "", "No such file or directory")

    monkeypatch.setattr(guest.subprocess, "run", nft)
    monkeypatch.setattr(guest, "MAC_ADDRESSES_FILE", tmp_path / "mac.nft")
    with pytest.raises(OSError, match="no bench firewall"):
        guest.open_bench_port(50000, ["192.168.1.20"])
    assert scripts[0].splitlines() == ["flush set inet octobench bench_ports", "flush set inet octobench mac_addresses",
                                       "add element inet octobench mac_addresses { 192.168.1.20 }",
                                       "add element inet octobench bench_ports { 50000 }"]  # one transaction
    assert not (tmp_path / "mac.nft").exists()
    with pytest.raises(OSError, match="no addresses"):
        guest.open_bench_port(50000, [])
    with pytest.raises(ValueError):
        guest.open_bench_port(50000, ["192.168.1.20 }; flush ruleset"])
    assert len(scripts) == 1


def test_a_failed_vm_start_closes_the_link_and_the_truth_record(monkeypatch, vm_root):
    from octopus.bench.bench import Bench

    links = []
    real_link = vm.Link

    def recording_link(*args, **kwargs):
        links.append(real_link(*args, **kwargs))
        return links[-1]

    def no_vm(self):
        raise OSError("no such VM")

    monkeypatch.setattr(vm, "Link", recording_link)
    monkeypatch.setattr(vm.VirtualMachine, "install_bridge", no_vm)
    with pytest.raises(OSError):
        Bench(vm_root / "bench", vm="missing").start()
    assert links and links[0].closed.is_set()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", links[0].port), timeout=1)
    events = [json.loads(line)["event"] for line in (vm_root / "bench" / "hidden" / "truth.jsonl").read_text().splitlines()]
    assert events[-1] == "bench_down"


def test_only_the_tracked_package_goes_into_the_vm(tmp_path):
    repo = tmp_path / "repo"
    (repo / "octopus" / "bench").mkdir(parents=True)
    (repo / "docs").mkdir()
    for name in ("pyproject.toml", "uv.lock", "octopus/__init__.py", "octopus/bench/guest.py", "docs/bench.md"):
        (repo / name).write_text("x\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "files"], check=True)
    (repo / "octopus" / "rig" / "hidden").mkdir(parents=True)  # a bench folder kept in the checkout
    (repo / "octopus" / "rig" / "hidden" / "truth.jsonl").write_text("{}\n")
    assert sorted(vm.client_files(repo)) == ["octopus/__init__.py", "octopus/bench/guest.py", "pyproject.toml",
                                               "uv.lock"]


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


KNOCK = """
import socket, sys
host, ports = sys.argv[1], map(int, sys.argv[2:])
for port in ports:
    s = socket.socket()
    s.settimeout(2)
    try:
        s.connect((host, port))
        print(port, "reached")
    except socket.timeout:
        print(port, "timed out")
    except OSError as error:
        print(port, "errno", error.errno)
    finally:
        s.close()
"""


def _dropped(machine) -> int:
    """How many packets the VM's firewall has dropped so far."""
    chain = json.loads(machine.run("nft", "-j", "list", "chain", "inet", "octobench", "output", root=True).stdout)
    return sum(part["counter"]["packets"] for item in chain["nftables"] if "rule" in item
               for part in item["rule"]["expr"] if "counter" in part)


@needs_vm
def test_in_the_vm_only_the_bridge_reaches_the_mac_and_only_on_the_bench_port(vm_root):
    from octopus.bench.bench import BenchProcess

    machine = vm.VirtualMachine(VM)
    service = socket.create_server(("127.0.0.1", 0))  # stands in for the other services on the Mac's loopback
    service.settimeout(0)
    other = service.getsockname()[1]
    lan = (vm.mac_addresses() or ["10.0.0.1"])[0]
    try:
        with BenchProcess(vm_root / "bench", vm=VM):  # it started, so the bridge reached the bench's port
            listed = machine.run("nft", "-j", "list", "set", "inet", "octobench", "bench_ports", root=True).stdout
            (bench_port,) = json.loads(listed)["nftables"][1]["set"]["elem"]
            closed = machine.run("nft", "-j", "list", "set", "inet", "octobench", "mac_addresses", root=True).stdout
            before = _dropped(machine)
            as_client = machine.run("python3", "-c", KNOCK, "host.lima.internal", str(other), str(bench_port),
                                    client=True).stdout
            as_root = machine.run("python3", "-c", KNOCK, "host.lima.internal", str(other), root=True).stdout
            to_lan = machine.run("python3", "-c", KNOCK, lan, "5000", client=True).stdout
            dropped = _dropped(machine) - before
        assert as_client.split("\n")[:2] == [f"{other} timed out", f"{bench_port} timed out"]
        assert as_root.strip() == f"{other} timed out" and to_lan.strip() == "5000 timed out"
        assert dropped >= 4  # each timed out because the firewall dropped it, not for want of a listener
        with pytest.raises(BlockingIOError):
            service.accept()  # nothing from the VM got through
        assert sorted(json.loads(closed)["nftables"][1]["set"].get("elem", [])) == vm.mac_addresses()
    finally:
        service.close()
    left = machine.run("nft", "-j", "list", "set", "inet", "octobench", "bench_ports", root=True).stdout
    assert "elem" not in json.loads(left)["nftables"][1]["set"]  # the bench's port closes with the bench


HOLD_THE_ARM = """
import os, sys
fd = os.open("/dev/ttyACM0", os.O_RDWR | os.O_NOCTTY)
print("held", flush=True)
sys.stdin.readline()
try:
    os.write(fd, b"\\xff")
    print("old handle works")
except OSError as error:
    print("old handle errno", error.errno)
print("by-id", os.path.realpath("/dev/serial/by-id/usb-QinHeng_Electronics_USB_Single_Serial_5A7B004821-if00"))
"""


@needs_vm
def test_in_the_vm_an_arm_replugged_while_held_comes_back_under_a_new_name(vm_root):
    from octopus.bench.bench import BenchProcess

    machine = vm.VirtualMachine(VM)
    with BenchProcess(vm_root / "bench", vm=VM) as bench:
        holder = machine.popen("python3", "-c", HOLD_THE_ARM, client=True, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
        assert holder.stdout.readline().strip() == "held"
        bench.inject("arm", "usb_drop")
        time.sleep(0.5)
        bench.clear()
        out, _ = holder.communicate("\n", timeout=30)
    assert "old handle errno 5" in out and "by-id /dev/ttyACM1" in out  # EIO, and only the by-id name follows
    replugged = [json.loads(line) for line in (vm_root / "bench" / "hidden" / "truth.jsonl").read_text().splitlines()]
    assert [e["tty"] for e in replugged if e["event"] == "arm_replugged"] == ["ttyACM1"]
    left = machine.run("bash", "-c", "ls /dev/ttyACM* 2>/dev/null; usbip port | grep -c 1a86:55d3", check=False)
    assert left.stdout.split() == ["0"]  # after the bench, no arm and no attached port


@needs_vm
def test_in_the_vm_the_devices_look_like_hardware_and_the_truth_stays_out(vm_root):
    from octopus.bench.bench import BenchProcess

    machine = vm.VirtualMachine(VM)
    machine.install_client(Path(__file__).resolve().parents[1])
    with BenchProcess(vm_root / "bench", vm=VM):
        seen = machine.run("bash", "-c", "lsusb -d 1a86:55d3; cat /sys/class/video4linux/video0/name; "
                           "arecord -l; ls /dev/ttyACM0 /dev/video0", client=True).stdout
        assert "QinHeng Electronics USB Single Serial" in seen
        assert guest.CAMERA_NAME in seen and "Loopback" in seen
        barred = machine.run("bash", "-c", "id -un; sudo -n true && echo ROOT; "
                             "python3 -c 'open(\"/dev/ttyGS0\", \"rb\")' 2>&1 | tail -1; "
                             "python3 -c 'open(\"/dev/ttyACM0\", \"rb\").close(); print(\"ARM OK\")'",
                             client=True, check=False).stdout
        assert barred.startswith(vm.CLIENT_USER) and "ROOT" not in barred
        assert "PermissionError" in barred and "ARM OK" in barred  # the arm, but not its far end
        forge = ("import os; from octopus.bench import guest; fd = os.open('/dev/video0', os.O_RDWR)\n"
                 "try:\n    guest.set_format(fd, guest.OUTPUT, 96, 72); os.write(fd, bytes(96 * 72 * 2)); print('FRAME')\n"
                 "except OSError:\n    print('no second writer')")
        camera = machine.run("bash", "-c", f"cd ~/octopus && .venv/bin/python -c \"{forge}\"", client=True, check=False)
        assert "no second writer" in camera.stdout, camera.stdout + camera.stderr
        feed = machine.run("aplay", "-q", "-D", guest.MIC_FEED, *guest.PCM, input="\0" * 3200, client=True,
                           check=False)
        tap = machine.run("arecord", "-q", "-D", guest.SPEAKER_TAP, *guest.PCM, "-s", "320", client=True, check=False)
        for held in (feed, tap):  # the bridge holds what the microphone hears and what the speaker plays
            assert held.returncode != 0 and "busy" in held.stderr
        looked = machine.run("bash", "-c", f"ls {vm_root} /Users 2>&1; mount | grep -cE 'virtiofs|9p|sshfs'",
                             check=False).stdout
        assert "No such file or directory" in looked and looked.strip().endswith("0")
    left = machine.run("bash", "-c", "ls /dev/ttyACM* /dev/video* 2>/dev/null; pgrep -x usbipd", check=False)
    assert left.stdout.strip() == ""  # the bridge leaves the VM as it found it
