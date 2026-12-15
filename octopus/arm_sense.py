"""STS3215 command checks on the simulated SDK; never opens a real serial port."""

from __future__ import annotations

from octopus import simbus
from octopus.body_sense import Expectation, Observation, Reading, Verdict, observe, sample_times

REGISTERS = {
    "goal": (simbus.ADDR_GOAL_POSITION, 2),
    "position": (simbus.ADDR_PRESENT_POSITION, 2),
    "torque_enable": (simbus.ADDR_TORQUE_ENABLE, 1),
    "torque_limit": (simbus.ADDR_TORQUE_LIMIT, 2),
    "load": (simbus.ADDR_PRESENT_LOAD, 2),
    "voltage": (simbus.ADDR_PRESENT_VOLTAGE, 1),
    "temperature": (simbus.ADDR_PRESENT_TEMPERATURE, 1),
    "moving": (simbus.ADDR_MOVING, 1),
}


def _diagnose(expectation: Expectation, observation: Observation):
    readings = observation.readings
    last = readings[-1].values
    if all(r.values.get("response") == 0 for r in readings):
        return "not_done", "no_response"
    if any(r.values.get("response") != 1 for r in readings):
        return "cannot_tell", "missing_readback"
    if last["torque_enable"] == 0:
        return "not_done", "torque_off"
    if last["torque_limit"] == 0:
        return "not_done", "torque_limit_zero"
    before = observation.before.values
    if (last["goal"] != expectation.target
            and before.get("position") is not None
            and abs(last["position"] - before["position"]) <= expectation.tolerance):
        others = [key for key in last if key.startswith("joint_")]
        if any(before.get(key) is not None and last[key] is not None
               and abs(last[key] - before[key]) > expectation.tolerance for key in others):
            return "not_done", "wrong_joint"
    tail = [r.values for r in readings
            if r.elapsed >= readings[-1].elapsed - expectation.settle_window - 1e-9]
    stopped_short = all(abs(r["position"] - expectation.target) > expectation.tolerance
                        and r["load"] >= 700 and r["moving"] == 0 for r in tail)
    if stopped_short and max(r["position"] for r in tail) - min(r["position"] for r in tail) <= 1:
        return "not_done", "blocked"
    if all(r.values["position"] == readings[0].values["position"] for r in readings):
        return "cannot_tell", "unchanged_readback"
    return "not_done", "not_settled"


class SimArmAdapter:
    def __init__(self, bus: simbus.SimBus):
        self.bus = bus
        sdk = simbus.sdk_module(bus)
        self.port = sdk.PortHandler("simulated")
        self.port.openPort()
        self.packet = sdk.PacketHandler(0)

    def _read(self, joint: int, elapsed: float) -> Reading:
        values = {}
        for name, (address, size) in REGISTERS.items():
            reader = self.packet.read1ByteTxRx if size == 1 else self.packet.read2ByteTxRx
            value, comm, error = reader(self.port, joint, address)
            values[name] = value if comm == simbus.COMM_SUCCESS and error == 0 else None
        values["response"] = (1 if all(value is not None for value in values.values()) else
                              -1 if any(value is not None for value in values.values()) else 0)
        for other in self.bus.servos:
            if other != joint:
                value, comm, error = self.packet.read2ByteTxRx(
                    self.port, other, simbus.ADDR_PRESENT_POSITION)
                values[f"joint_{other}_position"] = value if comm == simbus.COMM_SUCCESS and error == 0 else None
        return Reading(elapsed, values)

    def move(self, joint: int, target: int, *, speed: int = 300,
             tolerance: float = 5.0, settle_window: float = 0.2,
             deadline: float = 2.0, sample_interval: float = 0.05) -> Verdict:
        if joint not in self.bus.servos or not isinstance(target, int) or not 0 <= target <= 4095:
            raise ValueError("need a known joint and integer target in 0..4095")
        if not isinstance(speed, int) or not 0 <= speed <= 32767:
            raise ValueError("speed must be an integer in 0..32767")
        expectation = Expectation(f"joint_{joint}", "position", target, tolerance,
                                  settle_window, deadline, (("goal", target), ("moving", 0),
                                                            ("response", 1), ("command_accepted", 1)))
        tuple(sample_times(deadline, sample_interval))
        before = self._read(joint, 0.0)
        self.packet.write2ByteTxRx(self.port, joint, simbus.ADDR_GOAL_SPEED, speed)
        comm, error = self.packet.write2ByteTxRx(self.port, joint, simbus.ADDR_GOAL_POSITION, target)

        def sample(elapsed):
            reading = self._read(joint, elapsed)
            reading.values["command_accepted"] = int(comm == simbus.COMM_SUCCESS and error == 0)
            return reading

        return observe(expectation, before, sample=sample, advance=self.bus.step,
                       sample_interval=sample_interval, diagnose=_diagnose)
