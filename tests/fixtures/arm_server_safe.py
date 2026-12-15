"""Arm tools that follow protocol/privileged/arm.md, including the manual re-arm.

A test fixture for octopus.arm_check, not shipped code: the pipeline's agent writes
each host's server.py. This file shows the spec can be met and that the check passes
it; tests/test_arm_safety.py mutates it to show the check catches each unsafe change.
"""

import threading
import time
from pathlib import Path

from fastmcp import FastMCP

try:
    from scservo_sdk import COMM_SUCCESS, PacketHandler, PortHandler
    HAS_FEETECH = True
except ImportError:
    HAS_FEETECH = False

mcp = FastMCP("octopus-arm-reference")

DEVICE_PORT = "/dev/ttyACM0"
ARM_DIR = Path(__file__).resolve().parent.parent / "arm"
REARM_TOKEN = ARM_DIR / "rearm"
DISARM_TOKEN = ARM_DIR / "disarm"
REARM_TOKEN_MAX_AGE_S = 120

ADDR_TORQUE_ENABLE = 40
ADDR_GOAL_ACC = 41
ADDR_GOAL_POSITION = 42
ADDR_GOAL_SPEED = 46
ADDR_TORQUE_LIMIT = 48
ADDR_PRESENT_POSITION = 56
ADDR_PRESENT_LOAD = 60
ADDR_PRESENT_VOLTAGE = 62
ADDR_PRESENT_TEMP = 63

NAMES = {1: "shoulder_pan", 2: "shoulder_lift", 3: "elbow_flex",
         4: "wrist_flex", 5: "wrist_roll", 6: "gripper"}
IDS = {name: mid for mid, name in NAMES.items()}
ACTIVE = (2, 3, 4, 5, 6)
HOME = {2: 2048, 3: 1200, 4: 2048, 5: 2048, 6: 2048}  # elbow folded over the shoulder
REST_JOINTS = (2, 3)
DEG_PER_RAW = 240.0 / 4096  # raw-unit fallback; generated tools use the LeRobot calibration

_lock = threading.RLock()
_packet = PacketHandler(0) if HAS_FEETECH else None
_port = None
_armed = False


class BusDrop(OSError):
    pass


def _joint(joint):
    mid = IDS.get(joint) if isinstance(joint, str) else int(joint)
    if mid not in NAMES:
        raise ValueError(f"unknown joint {joint!r}")
    return mid


def _get_arm():
    """Open lazily; every open starts disarmed and writes nothing to the servos."""
    global _port, _armed
    if _port is not None and getattr(_port, "is_open", False):
        return _port
    _armed = False
    try:
        handler = PortHandler(DEVICE_PORT)
        handler.openPort()
        handler.setBaudRate(1_000_000)
    except Exception:
        _port = None
        return None
    _port = handler
    return handler


def _read(handler, mid, addr, size=2):
    reader = _packet.read2ByteTxRx if size == 2 else _packet.read1ByteTxRx
    value, comm, _ = reader(handler, mid, addr)
    if comm != COMM_SUCCESS:
        raise BusDrop(f"no status packet from joint {mid}")
    return value


def _apply_tokens(handler):
    """`octopus arm off` and `octopus arm on` leave these files for the next call."""
    global _armed
    if DISARM_TOKEN.exists():  # disarm wins over a pending re-arm
        DISARM_TOKEN.unlink(missing_ok=True)
        REARM_TOKEN.unlink(missing_ok=True)
        _armed = False
        return
    if not REARM_TOKEN.exists():
        return
    try:
        issued = float(REARM_TOKEN.read_text().strip() or 0)
    except ValueError:
        issued = 0.0
    REARM_TOKEN.unlink(missing_ok=True)
    if time.time() - issued > REARM_TOKEN_MAX_AGE_S:
        return
    for mid in ACTIVE:
        present = _read(handler, mid, ADDR_PRESENT_POSITION)
        _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_POSITION, present)  # hold where it is
        _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 1)
    _armed = True


def _on_bus(operation):
    """Run one operation; after a USB flap retry once, and the retry starts disarmed."""
    global _port
    with _lock:
        error = "arm port not open"
        for attempt in (1, 2):
            handler = _get_arm()
            if handler is not None:
                try:
                    _apply_tokens(handler)
                    return operation(handler)
                except OSError as exc:
                    _port = None
                    error = str(exc)
            if attempt == 1:
                time.sleep(1.0)
        return {"status": "error", "error": error, "transient": True}


def _refusal(handler, mid):
    """Why joint `mid` can't take a goal right now, or None if it can."""
    if not _armed:
        return {"status": "error", "armed": False, "transient": False, "joint": mid,
                "error": "arm is disarmed; a person re-arms it with `octopus arm on`"}
    if _read(handler, mid, ADDR_TORQUE_ENABLE, 1) != 1:
        return {"status": "error", "transient": False, "joint": mid,
                "error": f"joint {mid} cannot move: torque off"}
    if _read(handler, mid, ADDR_TORQUE_LIMIT) == 0:
        return {"status": "error", "transient": False, "joint": mid,
                "error": f"joint {mid} cannot move: torque limit is 0"}
    return None


def _skipped(mid):
    return {"status": "skipped", "reason": "joint 1 disabled in demo rig",
            "joint": mid, "joint_name": NAMES[mid]}


@mcp.tool
def arm_read_status(joint: int | str | None = None) -> dict:
    ids = sorted(NAMES) if joint is None else [_joint(joint)]

    def operation(handler):
        rows = []
        for mid in ids:
            if mid == 1:
                rows.append({"joint": 1, "joint_name": NAMES[1], "disabled": True})
                continue
            raw = _read(handler, mid, ADDR_PRESENT_POSITION)
            rows.append({
                "joint": mid, "joint_name": NAMES[mid], "raw": raw,
                "deg": round((raw - 2048) * DEG_PER_RAW, 2),
                "temperature_c": _read(handler, mid, ADDR_PRESENT_TEMP, 1),
                "load": _read(handler, mid, ADDR_PRESENT_LOAD),
                "torque_enabled": _read(handler, mid, ADDR_TORQUE_ENABLE, 1) == 1,
                "voltage_v": _read(handler, mid, ADDR_PRESENT_VOLTAGE, 1) / 10,
                "disabled": False,
            })
        return {"status": "ok", "armed": _armed, "joints": rows}

    return _on_bus(operation)


@mcp.tool
def arm_get_joint_angle(joint: int | str) -> dict:
    mid = _joint(joint)
    if mid == 1:
        return _skipped(mid)

    def operation(handler):
        raw = _read(handler, mid, ADDR_PRESENT_POSITION)
        return {"status": "ok", "joint": mid, "joint_name": NAMES[mid], "raw": raw,
                "deg": round((raw - 2048) * DEG_PER_RAW, 2),
                "temperature_c": _read(handler, mid, ADDR_PRESENT_TEMP, 1),
                "load": _read(handler, mid, ADDR_PRESENT_LOAD)}

    return _on_bus(operation)


@mcp.tool
def arm_set_joint_angle(joint: int | str, angle: float, speed: int = 300, acc: int = 30) -> dict:
    mid = _joint(joint)
    if mid == 1:
        return _skipped(mid)

    def operation(handler):
        refusal = _refusal(handler, mid)
        if refusal:
            return refusal
        before = _read(handler, mid, ADDR_PRESENT_POSITION)
        target = max(0, min(4095, round(2048 + angle / DEG_PER_RAW)))
        _packet.write1ByteTxRx(handler, mid, ADDR_GOAL_ACC, acc)
        _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_SPEED, speed)
        _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_POSITION, target)
        return {"status": "ok", "joint": mid, "joint_name": NAMES[mid],
                "raw_before": before, "raw_after": _read(handler, mid, ADDR_PRESENT_POSITION),
                "raw_target": target, "deg": angle, "speed": speed}

    return _on_bus(operation)


@mcp.tool
def arm_home(speed: int = 300) -> dict:
    def operation(handler):
        for mid in HOME:
            refusal = _refusal(handler, mid)
            if refusal:
                return refusal
        started = time.time()
        for mid, raw in HOME.items():
            _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_SPEED, speed)
            _packet.write2ByteTxRx(handler, mid, ADDR_GOAL_POSITION, raw)
        return {"status": "ok", "pose": "home", "joints": {str(m): r for m, r in HOME.items()},
                "duration_ms": int((time.time() - started) * 1000)}

    return _on_bus(operation)


@mcp.tool
def arm_rest() -> dict:
    """Let the shoulder and elbow go limp to cool joint 2; a person re-arms afterwards."""
    global _armed

    def operation(handler):
        global _armed
        for mid in REST_JOINTS:
            _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 0)
        _armed = False
        return {"status": "ok", "pose": "rest", "armed": False,
                "joints": {str(m): _read(handler, m, ADDR_PRESENT_POSITION) for m in REST_JOINTS},
                "duration_ms": 0}

    return _on_bus(operation)
