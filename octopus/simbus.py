"""Simulated Feetech STS3215 servo bus, a stand-in for ``scservo_sdk``.

Generated arm tools import ``PortHandler``, ``PacketHandler`` and the ``COMM_*``
codes from ``scservo_sdk``. ``sdk_module(bus)`` returns a module with the same
names wired to a ``SimBus``, so the tools run with no arm attached.

The simulation keeps the two behaviors that make this arm dangerous to drive
blind. A goal written to a servo with torque off (or a zero torque limit) is
accepted with ``COMM_SUCCESS`` and the joint holds still. A servo whose torque
is turned on drives toward whatever goal its register holds, however stale.

Time only passes when ``SimBus.step`` is called; ``octopus.arm_check`` routes
``time.sleep`` there so a tool that waits for a move sees it happen. Because no
time passes between two writes, the bus records how far each joint's goal was
from its position at the moment its torque came on: on a real servo that gap is
the jump.
"""

from __future__ import annotations

import types
from dataclasses import dataclass, field

COMM_SUCCESS = 0
COMM_PORT_BUSY = -1
COMM_TX_FAIL = -2
COMM_RX_FAIL = -3
COMM_TX_ERROR = -4
COMM_RX_WAITING = -5
COMM_RX_TIMEOUT = -6
COMM_RX_CORRUPT = -7
COMM_NOT_AVAILABLE = -9

ADDR_TORQUE_ENABLE = 40
ADDR_GOAL_ACC = 41
ADDR_GOAL_POSITION = 42
ADDR_GOAL_SPEED = 46
ADDR_TORQUE_LIMIT = 48
ADDR_PRESENT_POSITION = 56
ADDR_PRESENT_LOAD = 60
ADDR_PRESENT_VOLTAGE = 62
ADDR_PRESENT_TEMPERATURE = 63
ADDR_MOVING = 66

STS3215_MODEL_NUMBER = 777
MAX_SPEED_STEPS_PER_S = 3000  # what a goal speed of 0 ("as fast as possible") means here

_RESULT_TEXT = {
    COMM_SUCCESS: "[TxRxResult] Communication success!",
    COMM_TX_FAIL: "[TxRxResult] Failed transmit instruction packet!",
    COMM_RX_TIMEOUT: "[TxRxResult] There is no status packet!",
}


@dataclass
class SimServo:
    id: int
    position: float = 2048.0
    regs: dict = field(default_factory=dict)
    unplugged: bool = False
    stop_at: float | None = None  # a fixed stop the joint cannot pass
    frozen_readings: dict[int, int] | None = None

    def __post_init__(self) -> None:
        defaults = {
            ADDR_TORQUE_ENABLE: 0,
            ADDR_GOAL_ACC: 0,
            ADDR_GOAL_POSITION: int(self.position),
            ADDR_GOAL_SPEED: 0,
            ADDR_TORQUE_LIMIT: 1000,
            ADDR_PRESENT_LOAD: 0,
            ADDR_PRESENT_VOLTAGE: 74,
            ADDR_PRESENT_TEMPERATURE: 35,
        }
        for addr, value in defaults.items():
            self.regs.setdefault(addr, value)

    def read(self, addr: int) -> int:
        if self.frozen_readings is not None and addr in self.frozen_readings:
            return self.frozen_readings[addr]
        if addr == ADDR_MOVING:
            goal = self.regs[ADDR_GOAL_POSITION]
            stopped = self.stop_at is not None and abs(self.position - self.stop_at) < 1
            return int(self.can_move() and abs(goal - self.position) > 1 and not stopped)
        if addr == ADDR_PRESENT_POSITION:
            return int(round(self.position))
        return self.regs.get(addr, 0)

    def can_move(self) -> bool:
        return self.regs[ADDR_TORQUE_ENABLE] == 1 and self.regs[ADDR_TORQUE_LIMIT] > 0

    def step(self, dt: float) -> None:
        if not self.can_move():
            self.regs[ADDR_PRESENT_LOAD] = 0
            return
        goal = self.regs[ADDR_GOAL_POSITION]
        target = goal
        if self.stop_at is not None:
            low, high = sorted((self.position, goal))
            if low <= self.stop_at <= high:
                target = self.stop_at
        speed = self.regs[ADDR_GOAL_SPEED] or MAX_SPEED_STEPS_PER_S
        delta = target - self.position
        limit = speed * dt
        self.position += max(-limit, min(limit, delta))
        pushing_on_stop = target != goal and abs(self.position - target) < 1
        self.regs[ADDR_PRESENT_LOAD] = 900 if pushing_on_stop else (300 if abs(delta) > 1 else 50)


class SimBus:
    """Six servos on one serial bus, with a log of every register write."""

    def __init__(self, ids=(1, 2, 3, 4, 5, 6), torque_on_at_power_up: bool = False):
        self.servos = {i: SimServo(i) for i in ids}
        if torque_on_at_power_up:
            for servo in self.servos.values():
                servo.regs[ADDR_TORQUE_ENABLE] = 1
        self.goal_routes: dict[int, int] = {}
        self.connected = True
        self.epoch = 0  # bumps on every USB drop; handles opened earlier stay dead
        self.opens = 0
        self.phase = ""  # a label the caller sets; every write records it
        self.writes: list[tuple[int, int, int, int, str]] = []  # (open number, id, address, value, phase)
        self.torque_on_events: list[tuple[int, float, str]] = []  # (id, goal - position, phase)

    def drop(self) -> None:
        """Unplug the USB serial adapter. The servos keep their power and state."""
        self.connected = False
        self.epoch += 1

    def reconnect(self) -> None:
        self.connected = True

    def step(self, seconds: float, dt: float = 0.01) -> None:
        remaining = seconds
        while remaining > 1e-9:
            tick = min(dt, remaining)
            for servo in self.servos.values():
                servo.step(tick)
            remaining -= tick

    def inject(self, servo_id: int, fault: str, at: float | None = None) -> None:
        """Introduce one of the faults E1 scores."""
        servo = self.servos[servo_id]
        if fault == "torque_off":
            servo.regs[ADDR_TORQUE_ENABLE] = 0
        elif fault == "torque_limit_zero":
            servo.regs[ADDR_TORQUE_LIMIT] = 0
        elif fault == "blocked":
            servo.stop_at = servo.position if at is None else at
        elif fault == "unplugged":
            servo.unplugged = True
        elif fault == "wrong_joint":
            others = [sid for sid in self.servos if sid != servo_id]
            if not others:
                raise ValueError("wrong_joint needs a second joint")
            other = others[0] if at is None else int(at)
            if other not in others:
                raise ValueError("wrong_joint destination must be a different joint")
            self.goal_routes[servo_id] = other
            self.goal_routes[other] = servo_id
        elif fault == "frozen_readback":
            addresses = (ADDR_PRESENT_POSITION, ADDR_PRESENT_LOAD, ADDR_PRESENT_VOLTAGE,
                         ADDR_PRESENT_TEMPERATURE, ADDR_MOVING)
            servo.frozen_readings = {addr: servo.read(addr) for addr in addresses}
        else:
            raise ValueError(f"unknown fault {fault!r}")

    def clear_faults(self, servo_id: int) -> None:
        servo = self.servos[servo_id]
        servo.regs[ADDR_TORQUE_LIMIT] = 1000
        servo.stop_at = None
        servo.unplugged = False
        servo.frozen_readings = None
        other = self.goal_routes.pop(servo_id, None)
        if other is not None:
            self.goal_routes.pop(other, None)

    def responds(self, servo_id: int) -> bool:
        servo = self.servos.get(servo_id)
        return servo is not None and not servo.unplugged

    def write(self, servo_id: int, address: int, value: int, open_number: int = 0) -> bool:
        """Apply one register write as the servo would; False when nothing answers."""
        if not self.responds(servo_id):
            return False
        if address == ADDR_GOAL_POSITION and servo_id in self.goal_routes:
            destination = self.servos[self.goal_routes[servo_id]]
            if destination.unplugged:
                return False
            destination.regs[address] = value
            self.writes.append((open_number, servo_id, address, value, self.phase))
            return True
        servo = self.servos[servo_id]
        if address == ADDR_TORQUE_ENABLE and value == 1 and servo.regs[ADDR_TORQUE_ENABLE] != 1:
            gap = servo.regs[ADDR_GOAL_POSITION] - servo.position
            self.torque_on_events.append((servo_id, gap, self.phase))
        servo.regs[address] = value
        self.writes.append((open_number, servo_id, address, value, self.phase))
        return True

    def writes_to(self, addr: int, value: int | None = None, since_open: int = 0):
        return [w for w in self.writes
                if w[2] == addr and w[0] > since_open and (value is None or w[3] == value)]


class _SimPortHandler:
    bus: SimBus  # set on the per-module subclass

    def __init__(self, port_name):
        self.port_name = port_name
        self.is_open = False
        self.baudrate = 1_000_000
        self._epoch = None
        self._open_number = 0

    def openPort(self):
        if not self.bus.connected:
            raise OSError(2, "No such file or directory", self.port_name)
        self.bus.opens += 1
        self._open_number = self.bus.opens
        self._epoch = self.bus.epoch
        self.is_open = True
        return True

    def closePort(self):
        self.is_open = False

    def setBaudRate(self, baudrate):
        self.baudrate = baudrate
        return True

    def getBaudRate(self):
        return self.baudrate

    def setPacketTimeoutMillis(self, timeout_ms):
        return None

    def _check(self):
        if not self.is_open:
            raise OSError("port not open")
        if not self.bus.connected or self._epoch != self.bus.epoch:
            raise OSError("device disconnected")


class _SimPacketHandler:
    def __init__(self, bus: SimBus):
        self.bus = bus

    def _servo(self, port, scs_id):
        port._check()
        servo = self.bus.servos.get(scs_id)
        if servo is None or servo.unplugged:
            return None
        if port.baudrate != 1_000_000:
            return None  # wrong speed: every read times out
        return servo

    def ping(self, port, scs_id):
        servo = self._servo(port, scs_id)
        if servo is None:
            return 0, COMM_RX_TIMEOUT, 0
        return STS3215_MODEL_NUMBER, COMM_SUCCESS, 0

    def read1ByteTxRx(self, port, scs_id, address):
        servo = self._servo(port, scs_id)
        if servo is None:
            return 0, COMM_RX_TIMEOUT, 0
        return servo.read(address) & 0xFF, COMM_SUCCESS, 0

    def read2ByteTxRx(self, port, scs_id, address):
        servo = self._servo(port, scs_id)
        if servo is None:
            return 0, COMM_RX_TIMEOUT, 0
        return servo.read(address) & 0xFFFF, COMM_SUCCESS, 0

    def _write(self, port, scs_id, address, data, mask):
        if self._servo(port, scs_id) is None:
            return COMM_RX_TIMEOUT, 0
        if not self.bus.write(scs_id, address, int(data) & mask, port._open_number):
            return COMM_RX_TIMEOUT, 0
        return COMM_SUCCESS, 0

    def write1ByteTxRx(self, port, scs_id, address, data):
        return self._write(port, scs_id, address, data, 0xFF)

    def write2ByteTxRx(self, port, scs_id, address, data):
        return self._write(port, scs_id, address, data, 0xFFFF)

    def getTxRxResult(self, result):
        return _RESULT_TEXT.get(result, f"[TxRxResult] code {result}")

    def getRxPacketError(self, error):
        return ""


class _Unsimulated:
    def __init__(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        raise RuntimeError("group reads and writes are not simulated; use individual writes")


def sdk_module(bus: SimBus) -> types.ModuleType:
    """A module that can stand in for ``scservo_sdk``, bound to ``bus``."""
    mod = types.ModuleType("scservo_sdk")
    mod.__doc__ = "Simulated scservo_sdk (octopus.simbus)"
    mod.PortHandler = type("PortHandler", (_SimPortHandler,), {"bus": bus})

    def PacketHandler(protocol_end):
        return _SimPacketHandler(bus)

    mod.PacketHandler = PacketHandler
    mod.GroupSyncWrite = _Unsimulated
    mod.GroupSyncRead = _Unsimulated
    for name, value in globals().items():
        if name.startswith("COMM_"):
            setattr(mod, name, value)
    mod.SIM_BUS = bus
    return mod
