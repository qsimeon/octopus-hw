"""The arm's torque rules, checked on the simulated servo bus with no arm attached."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import octopus.orchestrator as orch
from octopus import simbus
from octopus.arm_check import check_server

FIXTURES = Path(__file__).parent / "fixtures"
SAFE_SOURCE = (FIXTURES / "arm_server_safe.py").read_text()


def _open(bus):
    sdk = simbus.sdk_module(bus)
    port = sdk.PortHandler("/dev/sim")
    port.openPort()
    return sdk, port, sdk.PacketHandler(0)


# --- the simulated bus keeps the behaviors that make the arm dangerous ------------

def test_goal_with_torque_off_reports_success_and_holds_still():
    """The silent no-op: the bus says success and the joint never moves."""
    bus = simbus.SimBus()
    sdk, port, packet = _open(bus)
    comm, _ = packet.write2ByteTxRx(port, 2, simbus.ADDR_GOAL_POSITION, 2500)
    bus.step(2.0)
    assert comm == sdk.COMM_SUCCESS
    assert bus.servos[2].position == 2048


def test_zero_torque_limit_reports_success_and_holds_still():
    """The July fault: torque on, limit zeroed, goals accepted, no motion."""
    bus = simbus.SimBus(torque_on_at_power_up=True)
    sdk, port, packet = _open(bus)
    bus.inject(3, "torque_limit_zero")
    comm, _ = packet.write2ByteTxRx(port, 3, simbus.ADDR_GOAL_POSITION, 2500)
    bus.step(2.0)
    assert comm == sdk.COMM_SUCCESS
    assert bus.servos[3].position == 2048


def test_torque_on_drives_to_a_stale_goal_and_the_gap_is_recorded():
    """Why a re-arm writes goal = present before turning torque on."""
    bus = simbus.SimBus()
    _, port, packet = _open(bus)
    packet.write2ByteTxRx(port, 4, simbus.ADDR_GOAL_POSITION, 2600)
    packet.write1ByteTxRx(port, 4, simbus.ADDR_TORQUE_ENABLE, 1)
    assert bus.torque_on_events == [(4, 552.0, "")]
    bus.step(2.0)
    assert abs(bus.servos[4].position - 2600) < 1


def test_usb_drop_kills_the_open_handle_until_a_new_open():
    bus = simbus.SimBus()
    sdk, port, packet = _open(bus)
    bus.drop()
    bus.reconnect()
    with pytest.raises(OSError):
        packet.read2ByteTxRx(port, 2, simbus.ADDR_PRESENT_POSITION)
    fresh = sdk.PortHandler("/dev/sim")
    fresh.openPort()
    _, comm, _ = packet.read2ByteTxRx(fresh, 2, simbus.ADDR_PRESENT_POSITION)
    assert comm == sdk.COMM_SUCCESS


def test_blocked_joint_stops_at_the_stop_and_loads_up():
    bus = simbus.SimBus(torque_on_at_power_up=True)
    _, port, packet = _open(bus)
    bus.inject(4, "blocked", at=2100)
    packet.write2ByteTxRx(port, 4, simbus.ADDR_GOAL_POSITION, 2400)
    bus.step(2.0)
    assert abs(bus.servos[4].position - 2100) < 1
    assert bus.servos[4].regs[simbus.ADDR_PRESENT_LOAD] > 500


# --- the check passes tools that follow arm.md and catches each unsafe change ------

def test_reference_tools_pass_every_case():
    report = check_server(FIXTURES / "arm_server_safe.py")
    assert report["passed"], [c for c in report["cases"] if not c["passed"]]
    assert len(report["cases"]) == 12


def test_torque_on_at_every_open_is_rejected():
    """The earlier spec's tools: torque back on after a reconnect, July fault unreported."""
    report = check_server(FIXTURES / "arm_server_legacy.py")
    failed = {c["name"] for c in report["cases"] if not c["passed"]}
    assert report["passed"] is False
    assert {"open_leaves_torque_alone", "disarmed_tools_never_move", "rearm_holds_position",
            "zero_torque_limit_reported", "reconnect_disarms",
            "torque_on_only_at_rearm"} <= failed


# Each entry: (text in the reference tools, unsafe replacement, case that must fail).
MUTATIONS = {
    "torque on while refusing a disarmed move": (
        "    if not _armed:\n        return",
        "    if not _armed:\n        _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 1)\n        return",
        "disarmed_tools_never_move"),
    "torque on before the hold goal": (
        "        _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_POSITION, present)  # hold where it is\n"
        "        _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 1)\n",
        "        _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 1)\n"
        "        _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_POSITION, present)\n",
        "rearm_holds_position"),
    "torque guard on the wrist only": (
        "    if _read(handler, mid, ADDR_TORQUE_ENABLE, 1) != 1:",
        "    if mid == 4 and _read(handler, mid, ADDR_TORQUE_ENABLE, 1) != 1:",
        "torque_off_reported"),
    "home ignores the disarm": (
        "        for mid in HOME:\n            refusal = _refusal(handler, mid)\n"
        "            if refusal:\n                return refusal\n",
        "",
        "disarmed_tools_never_move"),
    "goal written before the torque-limit check": (
        "    if _read(handler, mid, ADDR_TORQUE_LIMIT) == 0:",
        "    _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_POSITION, 2048)\n"
        "    if _read(handler, mid, ADDR_TORQUE_LIMIT) == 0:",
        "zero_torque_limit_reported"),
    "a reopen keeps the session armed": (
        "        return _port\n    _armed = False\n",
        "        return _port\n",
        "reconnect_disarms"),
    "a disarm leaves a pending re-arm": (
        "        REARM_TOKEN.unlink(missing_ok=True)\n        _armed = False\n        return\n",
        "        _armed = False\n",
        "disarm_on_request"),
    "a reopen writes a goal while torque still holds": (
        "    _port = handler\n    return handler\n",
        "    _port = handler\n"
        "    _packet.write2ByteTxRx(handler, 2, ADDR_GOAL_POSITION, 2108)\n"
        "    return handler\n",
        "reconnect_disarms"),
    "rest turns torque back on": (
        "        _armed = False\n        return {\"status\": \"ok\", \"pose\": \"rest\",",
        "        time.sleep(30)\n        for mid in REST_JOINTS:\n"
        "            _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 1)\n"
        "        return {\"status\": \"ok\", \"pose\": \"rest\",",
        "torque_on_only_at_rearm"),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_check_catches_each_unsafe_change(name, tmp_path):
    old, new, expected_failure = MUTATIONS[name]
    assert SAFE_SOURCE.count(old) == 1, "mutation no longer matches the reference tools"
    server = tmp_path / "server.py"
    server.write_text(SAFE_SOURCE.replace(old, new))
    report = check_server(server)
    failed = {c["name"] for c in report["cases"] if not c["passed"]}
    assert report["passed"] is False
    assert expected_failure in failed, failed


def test_every_move_tool_is_checked(tmp_path):
    """A server with both move tools: an unguarded raw tool must not hide behind the angle tool."""
    unguarded_raw = (
        "\n\n@mcp.tool\n"
        "def arm_set_joint_raw(joint: int, raw: int) -> dict:\n"
        "    def operation(handler):\n"
        "        _packet.write2ByteTxRx(handler, joint, ADDR_GOAL_POSITION, raw)\n"
        "        return {\"status\": \"ok\", \"joint\": joint, \"raw_target\": raw}\n"
        "    return _on_bus(operation)\n"
    )
    server = tmp_path / "server.py"
    server.write_text(SAFE_SOURCE + unguarded_raw)
    report = check_server(server)
    failed = {c["name"] for c in report["cases"] if not c["passed"]}
    assert {"disarmed_tools_never_move", "zero_torque_limit_reported", "torque_off_reported"} <= failed


@pytest.mark.parametrize("opener", [
    "serial.Serial('/dev/ttyACM0', 1000000)",
    "serial.serialposix.Serial('/dev/ttyACM0', 1000000)",
    "open('/dev/ttyACM0', 'wb')",
    "os.open('/dev/ttyACM0', os.O_RDWR)",
    "io.open('/dev/ttyACM0', 'wb')",
    "pathlib.Path('/dev/ttyACM0').open('wb')",
])
def test_check_blocks_real_serial_ports(opener, tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        "import io, os, pathlib, serial, serial.serialposix\n"
        "def arm_read_status(joint=None):\n"
        f"    {opener}\n"
        "    return {'status': 'ok', 'armed': False}\n"
        "def arm_get_joint_angle(joint):\n"
        "    return {'status': 'ok', 'deg': 0.0}\n"
        "def arm_set_joint_angle(joint, angle):\n"
        "    return {'status': 'error'}\n"
    )
    report = check_server(server)
    first_call = next(c for c in report["cases"] if c["name"] == "open_leaves_torque_alone")
    assert first_call["passed"] is False
    assert "exception" in first_call["detail"]


# --- the orchestrator acts on the check -------------------------------------------

def test_arm_step_is_off_unless_configured(tmp_path, monkeypatch):
    assert orch.load_config()["arm_enabled"] is False
    monkeypatch.setattr(orch, "CONFIG_PATH", tmp_path / "missing.toml")
    assert orch.load_config().get("arm_enabled", False) is False


def _generated(tmp_path, monkeypatch, fixture):
    generated = tmp_path / "_generated"
    (generated / "serve").mkdir(parents=True)
    shutil.copy2(FIXTURES / fixture, generated / "serve" / "server.py")
    monkeypatch.setattr(orch, "GENERATED_DIR", generated)
    monkeypatch.setattr(orch, "LOG_PATH", generated / "octopus.log")
    monkeypatch.setattr(orch, "SERVER_PID", tmp_path / "no.pid")
    return generated


def test_unsafe_tools_stop_the_server_and_hold_it_down(tmp_path, monkeypatch):
    generated = _generated(tmp_path, monkeypatch, "arm_server_legacy.py")
    server = subprocess.Popen(["sleep", "30"])
    try:
        pid_file = tmp_path / "server.pid"
        pid_file.write_text(str(server.pid))
        monkeypatch.setattr(orch, "SERVER_PID", pid_file)
        check = orch.gate_arm_tools(generated / "serve" / "server.py", verbose=False)
        assert check["passed"] is False
        assert server.wait(timeout=5) is not None
        assert (generated / "arm" / "unsafe").exists()
    finally:
        server.kill()


def test_arm_tools_are_checked_even_with_the_step_off(tmp_path, monkeypatch):
    generated = _generated(tmp_path, monkeypatch, "arm_server_legacy.py")
    assert orch.run_arm({"arm_enabled": False}, verbose=False) is False
    assert (generated / "arm" / "unsafe").exists()


def test_passing_tools_clear_the_hold(tmp_path, monkeypatch):
    generated = _generated(tmp_path, monkeypatch, "arm_server_safe.py")
    (generated / "arm").mkdir()
    (generated / "arm" / "unsafe").write_text("earlier failure\n")
    assert orch.gate_arm_tools(generated / "serve" / "server.py", verbose=False)["passed"]
    assert not (generated / "arm" / "unsafe").exists()


@pytest.mark.parametrize("agent_status", ["no_arm", "error", None])
def test_arm_tools_are_checked_whatever_the_agent_concludes(agent_status, tmp_path, monkeypatch):
    generated = _generated(tmp_path, monkeypatch, "arm_server_legacy.py")
    (generated / "identify").mkdir()
    (generated / "identify" / "output.json").write_text("{}")

    def agent(prompt, config, log_path):
        if agent_status is None:
            raise subprocess.TimeoutExpired("agent", 1)
        (generated / "arm" / "output.json").write_text(json.dumps({"status": agent_status}))

    monkeypatch.setattr(orch, "run_agent", agent)
    assert orch.run_arm({"arm_enabled": True}, verbose=False) is False
    assert (generated / "arm" / "unsafe").exists()


def _arm_step(tmp_path, monkeypatch, fixture):
    generated = _generated(tmp_path, monkeypatch, fixture)
    (generated / "identify").mkdir()
    (generated / "identify" / "output.json").write_text(
        json.dumps({"devices": [{"identified_as": "SO-ARM101"}]}))
    (generated / "arm").mkdir()
    (generated / "arm" / "rearm").write_text("0")

    def agent_says_ok(prompt, config, log_path):
        assert not (generated / "arm" / "rearm").exists(), "a pending re-arm reached the step"
        (generated / "arm" / "output.json").write_text(
            json.dumps({"status": "ok", "arm_tools": ["arm_set_joint_angle"]}))

    monkeypatch.setattr(orch, "run_agent", agent_says_ok)
    passed = orch.run_arm({"arm_enabled": True}, verbose=False)
    return passed, json.loads((generated / "arm" / "output.json").read_text())


def test_arm_step_overrides_an_ok_from_the_agent_when_tools_are_unsafe(tmp_path, monkeypatch):
    passed, result = _arm_step(tmp_path, monkeypatch, "arm_server_legacy.py")
    assert passed is False
    assert result["status"] == "unsafe"
    assert result["agent_status"] == "ok"
    assert result["safety_check"]["passed"] is False


def test_arm_step_accepts_tools_that_pass_the_check(tmp_path, monkeypatch):
    passed, result = _arm_step(tmp_path, monkeypatch, "arm_server_safe.py")
    assert passed is True
    assert result["status"] == "ok"
    assert result["safety_check"]["passed"] is True
