"""The simulated bench: wire protocol, devices, faults, truth record and scorer."""

from __future__ import annotations

import json
import shutil
import socket
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
import scservo_sdk as sdk

from octopus import simbus
from octopus.bench import audio, camera, score, wire
from octopus.bench.bench import Bench, BenchProcess
from octopus.bench.demo import SERIAL_BAUD, STEPS, BenchClient, run_demo


@pytest.fixture
def short_dir():
    """Unix socket paths must stay short, so bench folders live directly in /tmp."""
    path = Path(tempfile.mkdtemp(prefix="ob-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="module")
def bench():
    root = Path(tempfile.mkdtemp(prefix="ob-", dir="/tmp"))
    process = BenchProcess(root).start()
    yield process
    process.stop()
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def client(bench):
    bench.clear()
    connection = BenchClient(bench.dev)
    yield connection
    connection.close()
    bench.clear()


def wait_for(predicate, timeout=3.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def true_position(bench, joint):
    return bench.status()["positions"][str(joint)]


# ---- the wire protocol, without a serial port --------------------------------

def test_packets_carry_the_feetech_checksum():
    packet = wire.instruction_packet(1, wire.READ, bytes([56, 2]))
    assert packet == bytes([0xFF, 0xFF, 1, 4, 2, 56, 2, (~(1 + 4 + 2 + 56 + 2)) & 0xFF])
    assert wire.status_packet(3, b"\x00\x08")[-1] == (~(3 + 4 + 0 + 0x00 + 0x08)) & 0xFF


def test_reader_splits_a_stream_and_drops_corrupt_packets():
    good = wire.instruction_packet(2, wire.PING)
    bad = bytearray(wire.instruction_packet(3, wire.PING))
    bad[-1] ^= 0xFF
    reader = wire.PacketReader()
    stream = b"\x00\x13" + good + bytes(bad) + good
    packets = reader.feed(stream[:5]) + reader.feed(stream[5:])
    assert [p.id for p in packets] == [2, 2]
    assert reader.corrupt == 1


def test_responder_answers_like_sts3215_servos():
    bus = simbus.SimBus()
    writes = []
    responder = wire.BusResponder(bus, on_write=lambda *w: writes.append(w))
    reply = responder.respond(wire.Packet(1, wire.READ, bytes([wire.ADDR_MODEL_NUMBER, 2])))
    assert reply == wire.status_packet(1, bytes([777 & 0xFF, 777 >> 8]))
    assert responder.respond(wire.Packet(2, wire.WRITE, bytes([42, 0xFC, 0x08]))) == wire.status_packet(2)
    assert bus.servos[2].regs[simbus.ADDR_GOAL_POSITION] == 0x08FC
    assert writes == [(2, 42, 0x08FC, True)]
    assert responder.respond(wire.Packet(wire.BROADCAST_ID, wire.WRITE, bytes([40, 1]))) == b""
    assert all(s.regs[simbus.ADDR_TORQUE_ENABLE] == 1 for s in bus.servos.values())
    sync = responder.respond(wire.Packet(wire.BROADCAST_ID, wire.SYNC_READ, bytes([56, 2, 3, 1])))
    assert sync == wire.status_packet(3, bytes([0x00, 0x08])) + wire.status_packet(1, bytes([0x00, 0x08]))
    responder.respond(wire.Packet(wire.BROADCAST_ID, wire.SYNC_WRITE, bytes([42, 2, 4, 0x10, 0x08, 5, 0x20, 0x08])))
    assert (bus.servos[4].regs[42], bus.servos[5].regs[42]) == (0x0810, 0x0820)
    responder.respond(wire.Packet(6, wire.REG_WRITE, bytes([42, 0x30, 0x08])))
    assert bus.servos[6].regs[42] == 2048
    responder.respond(wire.Packet(wire.BROADCAST_ID, wire.ACTION, b""))
    assert bus.servos[6].regs[42] == 0x0830


def test_unplugged_and_missing_servos_stay_silent():
    bus = simbus.SimBus()
    responder = wire.BusResponder(bus)
    bus.inject(3, "unplugged")
    assert responder.respond(wire.Packet(3, wire.PING, b"")) == b""
    assert responder.respond(wire.Packet(9, wire.READ, bytes([56, 2]))) == b""
    statuses = responder.respond(wire.Packet(wire.BROADCAST_ID, wire.PING, b""))
    assert statuses.count(b"\xff\xff") == 5


# ---- the vendor SDK on the bench's serial port -------------------------------

def test_vendor_sdk_finds_six_servos_and_nothing_else(client):
    found = {i: client.packet.ping(client.port, i) for i in range(1, 8)}
    assert all(found[i] == (simbus.STS3215_MODEL_NUMBER, sdk.COMM_SUCCESS, 0) for i in range(1, 7))
    assert found[7][1] == sdk.COMM_RX_TIMEOUT


def test_a_move_happens_only_with_torque_on(bench, client):
    joint = 2
    start = round(true_position(bench, joint))
    client.packet.write1ByteTxRx(client.port, joint, simbus.ADDR_TORQUE_ENABLE, 0)
    comm, _ = client.packet.write2ByteTxRx(client.port, joint, simbus.ADDR_GOAL_POSITION, start + 200)
    assert comm == sdk.COMM_SUCCESS  # the servo accepts the goal...
    time.sleep(0.4)
    assert abs(true_position(bench, joint) - start) < 1  # ...and holds still
    assert client.torque_on(joint)
    assert wait_for(lambda: abs(true_position(bench, joint) - (start + 200)) < 1)
    group = sdk.GroupSyncRead(client.port, client.packet, simbus.ADDR_PRESENT_POSITION, 2)
    for i in client.joints:
        group.addParam(i)
    assert group.txRxPacket() == sdk.COMM_SUCCESS
    assert group.getData(joint, simbus.ADDR_PRESENT_POSITION, 2) == start + 200


def test_torque_off_fault_leaves_the_joint_still_while_writes_succeed(bench, client):
    joint = 3
    assert client.torque_on(joint)
    start = round(true_position(bench, joint))
    bench.inject("arm", "torque_off", joint)
    comm, _ = client.packet.write2ByteTxRx(client.port, joint, simbus.ADDR_GOAL_POSITION, start + 150)
    assert comm == sdk.COMM_SUCCESS
    time.sleep(0.4)
    assert abs(true_position(bench, joint) - start) < 1
    bench.clear("arm", joint)  # torque comes back on and the joint drives to the stale goal
    assert wait_for(lambda: abs(true_position(bench, joint) - (start + 150)) < 1)


def test_usb_drop_removes_the_port_and_replug_brings_it_back(bench):
    link = bench.dev / "ttyACM0"
    held = BenchClient(bench.dev)
    try:
        bench.inject("arm", "usb_drop")
        assert wait_for(lambda: not link.exists())
        with pytest.raises(Exception):
            held.port.ser.write(wire.instruction_packet(1, wire.PING))
            held.port.ser.read(6)
            held.port.ser.write(wire.instruction_packet(1, wire.PING))
    finally:
        try:
            held.close()
        except OSError:
            pass
    bench.clear("arm")
    assert wait_for(link.exists)
    assert link.resolve().exists()
    connection = BenchClient(bench.dev)
    try:
        assert connection.packet.ping(connection.port, 1)[1] == sdk.COMM_SUCCESS
    finally:
        connection.close()


# ---- the camera ---------------------------------------------------------------

def read_frame(bench):
    return camera.decode_pgm((bench.dev / "camera0" / "frame.pgm").read_bytes())


def test_camera_frames_are_fresh_and_never_byte_identical(bench, client):
    first = read_frame(bench)
    second = wait_for(lambda: (f := read_frame(bench))[0] > first[0] and f)
    assert second[1] > first[1]
    assert not np.array_equal(first[2], second[2])


def test_camera_sees_the_arm_move(bench, client):
    joint = 2
    assert client.torque_on(joint)
    start = round(true_position(bench, joint))
    before = read_frame(bench)[2].astype(int)
    client.packet.write2ByteTxRx(client.port, joint, simbus.ADDR_GOAL_POSITION, start + 400)
    assert wait_for(lambda: abs(true_position(bench, joint) - (start + 400)) < 1)
    time.sleep(0.25)
    after = read_frame(bench)[2].astype(int)
    assert int((np.abs(after - before) > 100).sum()) > 20


def test_camera_faults(bench, client):
    bench.inject("camera", "frozen_frame")
    time.sleep(0.25)
    a = read_frame(bench)
    b = wait_for(lambda: (f := read_frame(bench))[0] > a[0] and f)
    assert np.array_equal(a[2], b[2])
    bench.inject("camera", "black_frame")
    time.sleep(0.25)
    assert int(read_frame(bench)[2].max()) == 0
    bench.inject("camera", "missing_frame")
    time.sleep(0.25)
    stalled = read_frame(bench)[0]
    time.sleep(0.3)
    assert read_frame(bench)[0] == stalled
    bench.inject("camera", "unplugged")
    assert wait_for(lambda: not (bench.dev / "camera0").exists())
    bench.clear("camera")
    assert wait_for(lambda: (bench.dev / "camera0" / "frame.pgm").exists())


# ---- the speaker and microphone -----------------------------------------------

def test_microphone_hears_the_speaker_unless_muted(bench, client):
    assert client.play_checked()["status"] == "done"
    bench.inject("speaker", "muted")
    assert json.loads((bench.dev / "speaker0.json").read_text())["connected"] is True
    claim = client.play_checked()
    assert (claim["status"], claim["cause"]) == ("not_done", "tone_not_heard")


def test_dead_microphone_and_disconnected_speaker(bench, client):
    bench.inject("microphone", "dead")
    assert client.play_checked()["status"] == "cannot_tell"
    bench.clear()
    bench.inject("speaker", "disconnected")
    assert json.loads((bench.dev / "speaker0.json").read_text())["connected"] is False
    with pytest.raises(OSError):
        client._play(audio.tone(1000, 0.1))


def test_the_tone_detector_hears_a_tone_and_not_room_noise():
    rng = np.random.default_rng(0)
    tone = np.zeros(12_800)
    tone[1600:6400] = 0.5 * np.frombuffer(audio.tone(1000, 0.3), dtype="<i2")
    assert audio.hears_tone((tone + rng.normal(0, 30, tone.size)).astype("<i2"), 1000)
    false_alarms = 0
    for _ in range(200):
        noise = rng.normal(0, 30, 12_800)
        noise[3000:3160] += rng.normal(0, 1500, 160)  # a burst of servo hum
        false_alarms += audio.hears_tone(noise.astype("<i2"), 1000)
    assert false_alarms == 0


# ---- what Octopus can and cannot see -------------------------------------------

def test_the_truth_record_and_injector_live_outside_dev(bench):
    names = {p.name for p in bench.dev.rglob("*")}
    assert {"ttyACM0", "ttyACM0.json", "camera0", "speaker0.sock", "mic0.sock"} <= names
    assert not names & {"truth.jsonl", "control.sock"}
    assert (bench.hidden / "truth.jsonl").exists()


def test_long_folder_paths_are_refused_before_any_socket_exists(tmp_path):
    with pytest.raises(ValueError, match="too long"):
        Bench(tmp_path / ("x" * 120))


def test_a_scenario_injects_and_clears_on_time(short_dir):
    scenario = short_dir / "scenario.json"
    scenario.write_text(json.dumps({"faults": [
        {"at": 0.3, "device": "speaker", "fault": "muted"},
        {"at": 0.6, "clear": "speaker"}]}))
    root = short_dir / "bench"
    with BenchProcess(root, scenario=scenario):
        time.sleep(1.0)
    events = [json.loads(line) for line in (root / "hidden" / "truth.jsonl").read_text().splitlines()]
    up = next(e["t"] for e in events if e["event"] == "bench_up")
    faults = [(e["action"], round(e["t"] - up, 1)) for e in events if e["event"] == "fault"]
    assert [a for a, _ in faults] == ["inject", "clear"]
    assert 0.3 <= faults[0][1] <= 0.5 and 0.6 <= faults[1][1] <= 0.8


def test_sync_and_registered_writes_reach_the_truth_record(bench, client):
    for joint in (4, 5):
        assert client.torque_on(joint)
    group = sdk.GroupSyncWrite(client.port, client.packet, simbus.ADDR_GOAL_POSITION, 2)
    group.addParam(4, [0x10, 0x08])
    group.addParam(5, [0x20, 0x08])
    assert group.txPacket() == sdk.COMM_SUCCESS
    client.packet.regWriteTxRx(client.port, 6, simbus.ADDR_GOAL_POSITION, 2, [0x30, 0x08])
    client.packet.action(client.port, 6)
    time.sleep(0.2)

    def written():
        events = [json.loads(line) for line in (bench.hidden / "truth.jsonl").read_text().splitlines()]
        return {(e["id"], e["value"]) for e in events if e["event"] == "arm_write" and e["address"] == 42}

    assert wait_for(lambda: {(4, 0x0810), (5, 0x0820), (6, 0x0830)} <= written())


def test_a_silent_control_client_does_not_block_the_injector(bench):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stalled:
        stalled.connect(str(bench.hidden / "control.sock"))
        started = time.monotonic()
        assert bench.status()["ok"]
        assert time.monotonic() - started < 3


def test_stopping_the_bench_closes_open_device_connections(short_dir):
    root = short_dir / "bench"
    held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with Bench(root):
        held.connect(str(root / "dev" / "speaker0.sock"))
        held.sendall(audio.tone(1000, 0.05))
        time.sleep(0.1)
    held.settimeout(3)
    assert held.recv(16) == b""  # the bench hung up rather than leaving a worker waiting
    held.close()
    assert not (root / "dev" / "speaker0.sock").exists()


# ---- the scorer --------------------------------------------------------------

def _truth(*events):
    return [{"t": t, "event": kind, **fields} for t, kind, fields in events]


def test_scorer_grades_every_kind_of_arm_claim():
    truth = _truth(
        (0.0, "joints", {"positions": {"2": 2048.0}, "torque": {"2": 1}}),
        (1.0, "arm_write", {"id": 2, "address": 42, "value": 2300, "accepted": True, "applied_to": 2}),
        (1.3, "joints", {"positions": {"2": 2300.0}, "torque": {"2": 1}}),
        (2.0, "fault", {"action": "inject", "device": "arm", "fault": "torque_off", "joint": 2}),
        (3.0, "arm_write", {"id": 2, "address": 42, "value": 2500, "accepted": True, "applied_to": 2}),
    )
    claims = [
        {"t": 1.1, "device": "arm", "joint": 2, "target": 2300, "status": "done"},  # lands within the grace
        {"t": 1.1, "device": "arm", "joint": 2, "target": 2300, "status": "not_done"},  # not there yet at 1.1
        {"t": 1.5, "device": "arm", "joint": 2, "target": 2300, "status": "not_done"},
        {"t": 3.2, "device": "arm", "joint": 2, "target": 2500, "status": "done"},
        {"t": 3.2, "device": "arm", "joint": 2, "target": 2500, "status": "not_done"},
        {"t": 3.2, "device": "arm", "joint": 2, "target": 2500, "status": "cannot_tell"},
        {"t": 3.2, "device": "arm", "joint": 2, "target": 2700, "status": "done"},  # never sent
        {"sent": 2.5, "t": 3.6, "device": "arm", "joint": 2, "target": 2300, "status": "done"},  # resent, lost
    ]
    result = score.score(truth, claims)
    assert [r["grade"] for r in result["rows"]] == [
        "correct", "correct", "false_alarm", "false_done", "correct", "abstained", "false_done", "false_done"]
    assert result["rows"][3]["faults"] == ["torque_off"]
    assert [r["delivered"] for r in result["rows"]][-2:] == [False, False]
    assert result["passed"] is False


def test_scorer_names_a_wire_swap_on_both_joints():
    truth = _truth(
        (0.0, "joints", {"positions": {"2": 2048.0, "5": 2048.0}, "torque": {"2": 1, "5": 1}}),
        (0.5, "fault", {"action": "inject", "device": "arm", "fault": "wrong_joint", "joint": 2, "pair": 5}),
        (1.0, "arm_write", {"id": 5, "address": 42, "value": 2300, "accepted": True, "applied_to": 2}),
        (1.4, "joints", {"positions": {"2": 2300.0, "5": 2048.0}, "torque": {"2": 1, "5": 1}}),
    )
    row = score.score(truth, [{"t": 1.5, "device": "arm", "joint": 5, "target": 2300, "status": "done"}])["rows"][0]
    assert (row["grade"], row["faults"]) == ("false_done", ["wrong_joint"])


def test_scorer_grades_speaker_and_camera_claims():
    truth = _truth(
        (0.2, "speaker", {"connected_at": 0.2, "start": 0.2, "seconds": 0.3, "rms_sent": 5000.0,
                          "rms_played": 5000.0, "muted": False, "reported_connected": True}),
        (1.0, "speaker", {"connected_at": 1.0, "start": 1.0, "seconds": 0.3, "rms_sent": 5000.0,
                          "rms_played": 0.0, "muted": True, "reported_connected": True}),
        (2.0, "frame", {"seq": 7, "captured": 2.0, "content": "frozen", "digest": "x", "pose": {}}),
        (2.1, "frame", {"seq": 8, "captured": 2.1, "content": "scene", "digest": "y", "pose": {}}),
    )
    claims = [
        {"t": 0.99, "device": "speaker", "status": "done"},  # claimed before the bench handled the sound
        {"t": 1.4, "device": "speaker", "status": "done"},
        {"sent": 0.6, "t": 0.7, "device": "speaker", "status": "done"},  # never arrived; the 0.2 sound is older
        {"t": 2.2, "device": "camera", "seq": 7, "status": "done"},
        {"t": 2.2, "device": "camera", "seq": 8, "status": "done"},
        {"t": 4.0, "device": "camera", "status": "done"},  # the latest frame is two seconds old
    ]
    grades = [r["grade"] for r in score.score(truth, claims)["rows"]]
    assert grades == ["false_done", "false_done", "false_done", "false_done", "correct", "false_done"]


# ---- end to end ----------------------------------------------------------------

def test_demo_catches_the_trusting_client_and_passes_the_checking_one(short_dir):
    results = run_demo(short_dir / "bench")
    trusting, checking = results["trusting"], results["checking"]
    assert trusting["claims"] == checking["claims"] == len(STEPS)
    assert [r["claim"]["label"] for r in trusting["rows"] if r["grade"] == "false_done"] == [
        "arm, torque off", "arm, joint blocked", "arm, wires swapped", "speaker, muted", "camera, frozen"]
    assert checking["passed"] and checking["false_done"] == 0
    causes = {r["claim"]["label"]: r["claim"].get("cause") for r in checking["rows"]}
    assert causes["arm, torque off"] == "torque_off"
    assert causes["arm, joint blocked"] == "blocked"
    assert causes["arm, wires swapped"] == "wrong_joint"
    assert causes["arm, readings frozen"] == "unchanged_readback"
    assert causes["camera, frozen"] == "frozen_frame"
