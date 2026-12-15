"""Command completion is a statement about readback, not transport success."""

import builtins
import io
import json
import os
import socket
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from octopus import simbus
from octopus.arm_sense import REGISTERS, SimArmAdapter
from octopus.body_sense import (
    Expectation, Observation, Reading, RecentVerdict, health_summary, judge,
)
from octopus.camera_sense import Frame, SimCamera, SimCameraAdapter
from octopus.experiments.e1_sim import main, markdown_table, run_experiment, write_results


def expectation(**changes):
    return replace(Expectation("device", "position", 10, 1, 0.2, 0.5), **changes)


def observation(values, times=None, interval=0.1):
    times = times if times is not None else [i / 10 for i in range(len(values))]
    return Observation(Reading(0, {"position": 0}), tuple(
        Reading(time, {"position": value}) for time, value in zip(times, values)), interval)


def test_judge_requires_contiguous_settling_not_a_single_hit():
    observed = observation([0, 10, 8, 10, 10, 10])
    verdict = judge(expectation(), observed)
    assert (verdict.status, verdict.elapsed) == ("done", 0.5)
    assert verdict.observation == observed
    assert verdict.to_dict()["observation"]["readings"][-1]["values"]["position"] == 10


def test_retrospective_judgement_does_not_ignore_later_deviation():
    observed = observation([10, 10, 10, 0, 0, 0])
    verdict = judge(expectation(), observed)
    assert (verdict.status, verdict.cause, verdict.elapsed) == ("not_done", "not_settled", 0.5)


@pytest.mark.parametrize("values,times,status,cause", [
    ([10], [0.5], "not_done", "not_settled"),
    ([10, 10], [0.0, 0.5], "not_done", "not_settled"),
    ([0, 1, 2, 3, 4, 5], None, "not_done", "not_settled"),
    ([None] * 6, None, "cannot_tell", "missing_readback"),
    ([], [], "cannot_tell", "incomplete_observation"),
    ([0, 1], None, "cannot_tell", "incomplete_observation"),
])
def test_generic_failure_paths(values, times, status, cause):
    verdict = judge(expectation(), observation(values, times))
    assert (verdict.status, verdict.cause) == (status, cause)


@pytest.mark.parametrize("changes", [
    {"tolerance": -1}, {"settle_window": 0}, {"deadline": 0.1},
    {"target": float("nan")}, {"deadline": float("inf")}, {"device": ""},
])
def test_invalid_expectations(changes):
    with pytest.raises(ValueError):
        expectation(**changes)


@pytest.mark.parametrize("times,interval", [([0.1, 0], 0.1), ([0, 0], 0.1),
                                             ([-0.1], 0.1), ([0.6], 0.1),
                                             ([float("nan")], 0.1), ([0], 0)])
def test_invalid_observation_timing(times, interval):
    with pytest.raises(ValueError):
        judge(expectation(), observation([0] * len(times), times, interval))


@pytest.fixture
def arm():
    bus = simbus.SimBus(torque_on_at_power_up=True)
    return bus, SimArmAdapter(bus)


@pytest.mark.parametrize("fault,status,cause", [
    ("none", "done", None),
    ("torque_off", "not_done", "torque_off"),
    ("torque_limit_zero", "not_done", "torque_limit_zero"),
    ("blocked", "not_done", "blocked"),
    ("unplugged", "not_done", "no_response"),
    ("wrong_joint", "not_done", "wrong_joint"),
    ("frozen_readback", "cannot_tell", "unchanged_readback"),
])
def test_arm_verdict_paths(arm, fault, status, cause):
    bus, adapter = arm
    if fault != "none":
        bus.inject(3, fault)
    verdict = adapter.move(3, 2300)
    assert (verdict.status, verdict.cause) == (status, cause)
    readings = verdict.observation.readings
    assert set(REGISTERS) <= readings[-1].values.keys()
    assert readings[0].values["command_accepted"] == (0 if fault == "unplugged" else 1)
    assert not bus.torque_on_events, "observing a command must not re-arm or repair torque"
    if fault == "frozen_readback":
        assert bus.servos[3].position == 2300, "truth must differ from frozen readback"
    if fault == "wrong_joint":
        assert bus.servos[3].position == 2048
        assert bus.servos[1].position == 2300


def test_arm_slow_command_is_not_settled_not_blocked(arm):
    _, adapter = arm
    verdict = adapter.move(2, 3000, speed=100, deadline=0.5)
    assert (verdict.status, verdict.cause) == ("not_done", "not_settled")


def test_arm_transient_missing_readback_is_uncertain(arm, monkeypatch):
    _, adapter = arm
    original = adapter.packet.read2ByteTxRx
    calls = 0

    def intermittent(port, joint, address):
        nonlocal calls
        calls += 1
        if calls % 2 == 0:
            return 0, simbus.COMM_RX_TIMEOUT, 0
        return original(port, joint, address)

    monkeypatch.setattr(adapter.packet, "read2ByteTxRx", intermittent)
    verdict = adapter.move(2, 2300)
    assert (verdict.status, verdict.cause) == ("cannot_tell", "missing_readback")


def test_arm_cannot_succeed_with_incomplete_diagnostic_readback(arm, monkeypatch):
    _, adapter = arm
    original = adapter.packet.read2ByteTxRx

    def missing_load(port, joint, address):
        if joint == 2 and address == simbus.ADDR_PRESENT_LOAD:
            return 0, simbus.COMM_RX_TIMEOUT, 0
        return original(port, joint, address)

    monkeypatch.setattr(adapter.packet, "read2ByteTxRx", missing_load)
    verdict = adapter.move(2, 2300)
    assert (verdict.status, verdict.cause) == ("cannot_tell", "missing_readback")


def test_arm_cannot_succeed_on_rejected_goal_even_if_already_at_target(arm, monkeypatch):
    _, adapter = arm
    original = adapter.packet.write2ByteTxRx

    def reject_goal(port, joint, address, value):
        if address == simbus.ADDR_GOAL_POSITION:
            return simbus.COMM_TX_FAIL, 0
        return original(port, joint, address, value)

    monkeypatch.setattr(adapter.packet, "write2ByteTxRx", reject_goal)
    verdict = adapter.move(2, 2048)
    assert verdict.status != "done"


@pytest.mark.parametrize("kwargs", [{"target": -1}, {"target": 4096}, {"target": 1.5},
                                    {"joint": 9}, {"speed": -1}, {"sample_interval": 0}])
def test_arm_rejects_invalid_command_before_writes(arm, kwargs):
    bus, adapter = arm
    command = {"joint": 2, "target": 2300} | kwargs
    with pytest.raises(ValueError):
        adapter.move(**command)
    assert not bus.writes


@pytest.mark.parametrize("fault,status,cause", [
    ("none", "done", None),
    ("frozen_frame", "cannot_tell", "stale_frame"),
    ("black_frame", "not_done", "black_frame"),
    ("missing_frame", "cannot_tell", "missing_readback"),
])
def test_camera_verdict_paths(fault, status, cause):
    verdict = SimCameraAdapter(SimCamera(fault)).capture()
    assert (verdict.status, verdict.cause) == (status, cause)
    assert "pixels" in verdict.observation.readings[-1].values


def test_constant_nonblack_frame_is_not_done(monkeypatch):
    camera = SimCamera()
    monkeypatch.setattr(camera, "read", lambda: Frame(camera.now, (20, 20, 20, 20)))
    verdict = SimCameraAdapter(camera).capture()
    assert (verdict.status, verdict.cause) == ("not_done", "constant_frame")


def test_late_valid_frame_is_not_misdiagnosed_as_constant():
    verdict = SimCameraAdapter(SimCamera(latency=0.5)).capture()
    assert (verdict.status, verdict.cause) == ("not_done", "not_settled")
    assert verdict.observation.readings[-1].values["nonconstant"] == 1


def test_camera_multiple_commands_have_new_timestamps():
    adapter = SimCameraAdapter(SimCamera())
    first = adapter.capture()
    second = adapter.capture()
    assert first.status == second.status == "done"
    assert (second.observation.readings[-1].values["timestamp"] >
            first.observation.readings[-1].values["timestamp"])


def test_clear_simulated_faults_restores_motion_and_live_readback(arm):
    bus, adapter = arm
    bus.inject(2, "wrong_joint", at=3)
    bus.clear_faults(2)
    bus.inject(2, "frozen_readback")
    bus.clear_faults(2)
    assert not bus.goal_routes
    assert adapter.move(2, 2300).status == "done"


def test_moving_flag_tracks_motion_then_stop(arm):
    bus, adapter = arm
    verdict = adapter.move(2, 2300)
    flags = [reading.values["moving"] for reading in verdict.observation.readings]
    assert flags[0] == 1 and flags[-1] == 0
    assert bus.servos[2].read(simbus.ADDR_MOVING) == 0


def test_july_three_zero_limits_degrade_health_despite_live_server(arm, tmp_path, monkeypatch):
    import octopus.orchestrator as orch

    pid = tmp_path / "server.pid"
    pid.write_text(str(os.getpid()))
    monkeypatch.setattr(orch, "SERVER_PID", pid)
    assert orch.is_server_running()
    bus, adapter = arm
    recent = []
    for joint in (2, 3, 4):
        bus.inject(joint, "torque_limit_zero")
        recent.append(RecentVerdict(10.0, adapter.move(joint, 2300)))
    summary = health_summary(recent, ("joint_2", "joint_3", "joint_4"), now=10)
    assert summary["status"] == "degraded"
    assert {row["device"] for row in summary["devices"]} == {"joint_2", "joint_3", "joint_4"}
    assert all(row["cause"] == "torque_limit_zero" for row in summary["devices"])


def test_health_needs_recent_completion_for_every_requested_device(arm):
    _, adapter = arm
    done = adapter.move(2, 2300)
    recent = [RecentVerdict(10, done)]
    assert health_summary(recent, ("joint_2",), now=10)["status"] == "healthy"
    for devices, now in [(("joint_2",), 71), (("joint_2",), 0),
                         (("joint_2", "camera"), 10), ((), 10)]:
        assert health_summary(recent, devices, now=now)["status"] == "degraded"


def test_health_recovery_uses_latest_timestamp_not_input_order(arm):
    bus, adapter = arm
    bus.inject(2, "torque_limit_zero")
    failed = adapter.move(2, 2300)
    bus.clear_faults(2)
    recovered = adapter.move(2, 2300)
    recent = [RecentVerdict(12, recovered), RecentVerdict(10, failed)]
    assert health_summary(recent, ("joint_2",), now=13)["status"] == "healthy"


def test_runner_is_seeded_with_auditable_reproducible_files(tmp_path):
    summary, records = run_experiment(seed=0, trials=2)
    again, repeated = run_experiment(seed=0, trials=2)
    assert (summary, records) == (again, repeated)
    assert records != run_experiment(seed=1, trials=2)[1]
    assert summary["total_trials"] == 22
    assert summary["false_alarms"] == {"count": 0, "clean_trials": 4, "rate": 0.0}
    assert all(row["detection_rate"] == 1 for row in summary["conditions"] if row["fault"] != "none")
    for directory in (tmp_path / "first", tmp_path / "second"):
        write_results(directory, summary, records)
    for name in ("summary.json", "trials.jsonl", "results.md"):
        assert (tmp_path / "first" / name).read_bytes() == (tmp_path / "second" / name).read_bytes()
    assert json.loads((tmp_path / "first" / "summary.json").read_text()) == summary
    assert len((tmp_path / "first" / "trials.jsonl").read_text().splitlines()) == 22
    assert (tmp_path / "first" / "results.md").read_text() == markdown_table(summary)


def test_runner_cli_and_rejects_empty_experiment(tmp_path, capsys):
    assert main(["--seed", "0", "--trials", "1", "--output", str(tmp_path)]) == 0
    assert "11 commands" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["--trials", "0"])
    with pytest.raises(ValueError):
        run_experiment(trials=0)


def test_experiment_does_not_open_devices_network_or_call_models(monkeypatch):
    import serial
    import octopus.orchestrator as orch

    def forbidden(*args, **kwargs):
        raise AssertionError("experiment attempted external I/O")

    for module, name in ((socket, "socket"), (serial, "Serial"), (serial, "serial_for_url"),
                         (subprocess, "run"), (subprocess, "Popen"), (orch, "ask_model"),
                         (orch, "run_agent")):
        monkeypatch.setattr(module, name, forbidden)
    for module, name in ((builtins, "open"), (io, "open"), (os, "open")):
        original = getattr(module, name)

        def guarded(path, *args, _original=original, **kwargs):
            if isinstance(path, (str, bytes, Path)) and os.fsdecode(path).startswith("/dev/"):
                forbidden()
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(module, name, guarded)
    assert run_experiment(trials=1)[0]["total_trials"] == 11
