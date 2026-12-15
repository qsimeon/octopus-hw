"""Arm tools as the earlier arm.md described them: torque on at every port open.

A test fixture: octopus.arm_check must reject it. This is the behavior that could
power a joint after a reconnect or undo a torque-off fault in the middle of a trial.
"""

import time

from fastmcp import FastMCP
from scservo_sdk import COMM_SUCCESS, PacketHandler, PortHandler

mcp = FastMCP("octopus-arm-legacy")

ADDR_TORQUE_ENABLE = 40
ADDR_GOAL_POSITION = 42
ADDR_GOAL_SPEED = 46
ADDR_PRESENT_POSITION = 56
NAMES = {1: "shoulder_pan", 2: "shoulder_lift", 3: "elbow_flex",
         4: "wrist_flex", 5: "wrist_roll", 6: "gripper"}
DEG_PER_RAW = 240.0 / 4096

_packet = PacketHandler(0)
_port = None


def _get_arm():
    global _port
    if _port is not None and _port.is_open:
        return _port
    try:
        handler = PortHandler("/dev/ttyACM0")
        handler.openPort()
        handler.setBaudRate(1_000_000)
        for mid in (2, 3, 4, 5, 6):
            _packet.write1ByteTxRx(handler, mid, ADDR_TORQUE_ENABLE, 1)
        _port = handler
        return handler
    except Exception:
        _port = None
        return None


def _with_retry(operation):
    global _port
    for attempt in (1, 2):
        handler = _get_arm()
        if handler is not None:
            try:
                return operation(handler)
            except OSError:
                _port = None
        if attempt == 1:
            time.sleep(1.0)
    return {"status": "error", "error": "arm not connected", "transient": True}


@mcp.tool
def arm_read_status(joint: int | None = None) -> dict:
    def operation(handler):
        rows = []
        for mid in sorted(NAMES):
            raw, comm, _ = _packet.read2ByteTxRx(handler, mid, ADDR_PRESENT_POSITION)
            rows.append({"joint": mid, "raw": raw, "ok": comm == COMM_SUCCESS})
        return {"status": "ok", "joints": rows}
    return _with_retry(operation)


@mcp.tool
def arm_get_joint_angle(joint: int) -> dict:
    def operation(handler):
        raw, _, _ = _packet.read2ByteTxRx(handler, joint, ADDR_PRESENT_POSITION)
        return {"status": "ok", "joint": joint, "raw": raw, "deg": (raw - 2048) * DEG_PER_RAW}
    return _with_retry(operation)


@mcp.tool
def arm_set_joint_angle(joint: int, angle: float, speed: int = 300) -> dict:
    def operation(handler):
        target = max(0, min(4095, round(2048 + angle / DEG_PER_RAW)))
        _packet.write2ByteTxRx(handler, joint, ADDR_GOAL_SPEED, speed)
        _packet.write2ByteTxRx(handler, joint, ADDR_GOAL_POSITION, target)
        return {"status": "ok", "joint": joint, "raw_target": target}
    return _with_retry(operation)
