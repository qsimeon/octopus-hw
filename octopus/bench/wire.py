"""The Feetech STS servo protocol on the wire, answered from a ``SimBus``.

An instruction packet is ``FF FF id length instruction params checksum``, where
``length`` is ``len(params) + 2`` and the checksum is the inverted low byte of
the sum of every byte after the header. A servo answers with ``FF FF id length
error data checksum``. Two-byte registers are little-endian, as on the STS3215
with ``PacketHandler(0)``. A servo stays silent when a packet is corrupt, when
it is addressed by the broadcast id (except ping and sync read), or when it is
unplugged, so the client sees a timeout exactly where a real bus gives one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from octopus import simbus

PING, READ, WRITE, REG_WRITE, ACTION, SYNC_READ, SYNC_WRITE = 0x01, 0x02, 0x03, 0x04, 0x05, 0x82, 0x83
BROADCAST_ID = 0xFE
INSTRUCTION_NAMES = {PING: "ping", READ: "read", WRITE: "write", REG_WRITE: "reg_write",
                     ACTION: "action", SYNC_READ: "sync_read", SYNC_WRITE: "sync_write"}

ADDR_MODEL_NUMBER = 3
ADDR_ID = 5
ADDR_BAUD_RATE = 6
ADDR_MIN_ANGLE = 9
ADDR_MAX_ANGLE = 11

# Registers two bytes wide: the low byte sits at the address, the high byte after it.
WORD_REGISTERS = frozenset({
    ADDR_MODEL_NUMBER, ADDR_MIN_ANGLE, ADDR_MAX_ANGLE, 31,
    simbus.ADDR_GOAL_POSITION, 44, simbus.ADDR_GOAL_SPEED, simbus.ADDR_TORQUE_LIMIT,
    simbus.ADDR_PRESENT_POSITION, 58, simbus.ADDR_PRESENT_LOAD,
})


def checksum(body: bytes) -> int:
    return ~sum(body) & 0xFF


def instruction_packet(servo_id: int, instruction: int, params: bytes = b"") -> bytes:
    body = bytes([servo_id, len(params) + 2, instruction]) + bytes(params)
    return b"\xff\xff" + body + bytes([checksum(body)])


def status_packet(servo_id: int, data: bytes = b"", error: int = 0) -> bytes:
    body = bytes([servo_id, len(data) + 2, error]) + bytes(data)
    return b"\xff\xff" + body + bytes([checksum(body)])


@dataclass(frozen=True)
class Packet:
    id: int
    instruction: int
    params: bytes


class PacketReader:
    """Splits a byte stream into instruction packets and drops corrupt ones."""

    def __init__(self):
        self.buffer = bytearray()
        self.corrupt = 0

    def feed(self, data: bytes) -> list[Packet]:
        self.buffer += data
        packets = []
        while True:
            start = self.buffer.find(b"\xff\xff")
            if start < 0:
                keep = 1 if self.buffer[-1:] == b"\xff" else 0
                del self.buffer[:len(self.buffer) - keep]
                return packets
            del self.buffer[:start]
            if len(self.buffer) < 4:
                return packets
            if self.buffer[2] == 0xFF:  # a run of header bytes; slide by one
                del self.buffer[0]
                continue
            length = self.buffer[3]
            if length < 2:
                del self.buffer[:2]
                self.corrupt += 1
                continue
            total = length + 4
            if len(self.buffer) < total:
                return packets
            frame = bytes(self.buffer[:total])
            del self.buffer[:total]
            if checksum(frame[2:-1]) != frame[-1]:
                self.corrupt += 1
                continue
            packets.append(Packet(frame[2], frame[4], frame[5:-1]))


def seed_registers(bus: simbus.SimBus) -> None:
    """Give every simulated servo the identity registers a real STS3215 reports."""
    for servo_id, servo in bus.servos.items():
        servo.regs.setdefault(ADDR_MODEL_NUMBER, simbus.STS3215_MODEL_NUMBER)
        servo.regs.setdefault(ADDR_ID, servo_id)
        servo.regs.setdefault(ADDR_BAUD_RATE, 0)  # 0 means 1,000,000 baud on Feetech servos
        servo.regs.setdefault(ADDR_MIN_ANGLE, 0)
        servo.regs.setdefault(ADDR_MAX_ANGLE, 4095)


WriteHook = Callable[[int, int, int, bool], None]


class BusResponder:
    """Answers instruction packets the way the servos on ``bus`` would."""

    def __init__(self, bus: simbus.SimBus, on_write: WriteHook | None = None, open_number: int = 0):
        self.bus = bus
        self.on_write = on_write or (lambda servo_id, address, value, accepted: None)
        self.open_number = open_number
        self.pending: dict[int, tuple[int, bytes]] = {}
        self.reads: dict[int, int] = {}
        seed_registers(bus)

    def read_bytes(self, servo_id: int, address: int, length: int) -> bytes:
        servo = self.bus.servos[servo_id]
        out = bytearray()
        for addr in range(address, address + length):
            if addr in WORD_REGISTERS:
                out.append(servo.read(addr) & 0xFF)
            elif addr - 1 in WORD_REGISTERS:
                out.append((servo.read(addr - 1) >> 8) & 0xFF)
            else:
                out.append(servo.read(addr) & 0xFF)
        return bytes(out)

    def apply_write(self, servo_id: int, address: int, data: bytes) -> bool:
        if not self.bus.responds(servo_id):
            return False
        servo = self.bus.servos[servo_id]
        accepted = True
        index = 0
        while index < len(data):
            addr = address + index
            if addr in WORD_REGISTERS and index + 1 < len(data):
                value, width = data[index] | (data[index + 1] << 8), 2
            elif addr in WORD_REGISTERS:
                addr, value, width = addr, (servo.regs.get(addr, 0) & 0xFF00) | data[index], 1
            elif addr - 1 in WORD_REGISTERS:
                addr, value, width = addr - 1, (servo.regs.get(addr - 1, 0) & 0x00FF) | (data[index] << 8), 1
            else:
                value, width = data[index], 1
            ok = self.bus.write(servo_id, addr, value, self.open_number)
            self.on_write(servo_id, addr, value, ok)
            accepted = accepted and ok
            index += width
        return accepted

    def _status(self, servo_id: int, data: bytes = b"") -> bytes:
        return status_packet(servo_id, data) if self.bus.responds(servo_id) else b""

    def respond(self, packet: Packet) -> bytes:
        sid, params = packet.id, packet.params
        ids = sorted(self.bus.servos) if sid == BROADCAST_ID else [sid]
        if packet.instruction == PING:
            return b"".join(self._status(i) for i in ids if i in self.bus.servos)
        if sid != BROADCAST_ID and sid not in self.bus.servos:
            return b""
        if packet.instruction == READ and sid != BROADCAST_ID and len(params) == 2:
            if not self.bus.responds(sid):
                return b""
            self.reads[sid] = self.reads.get(sid, 0) + 1
            return status_packet(sid, self.read_bytes(sid, params[0], params[1]))
        if packet.instruction == WRITE and params:
            for i in ids:
                self.apply_write(i, params[0], params[1:])
            return b"" if sid == BROADCAST_ID else self._status(sid)
        if packet.instruction == REG_WRITE and params:
            for i in ids:
                if self.bus.responds(i):
                    self.pending[i] = (params[0], bytes(params[1:]))
            return b"" if sid == BROADCAST_ID else self._status(sid)
        if packet.instruction == ACTION:
            for i in ids:
                if i in self.pending:
                    address, data = self.pending.pop(i)
                    self.apply_write(i, address, data)
            return b"" if sid == BROADCAST_ID else self._status(sid)
        if packet.instruction == SYNC_WRITE and len(params) >= 2:
            address, length = params[0], params[1]
            body = params[2:]
            for offset in range(0, len(body) - length, length + 1):
                target = body[offset]
                if target in self.bus.servos:
                    self.apply_write(target, address, body[offset + 1:offset + 1 + length])
            return b""
        if packet.instruction == SYNC_READ and len(params) >= 2:
            address, length = params[0], params[1]
            replies = []
            for target in params[2:]:
                if target in self.bus.servos and self.bus.responds(target):
                    self.reads[target] = self.reads.get(target, 0) + 1
                    replies.append(status_packet(target, self.read_bytes(target, address, length)))
            return b"".join(replies)
        return b""
