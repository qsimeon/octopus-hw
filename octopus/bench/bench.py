"""The simulated bench: an arm, a camera, a speaker and a microphone, with a hidden truth record.

``Bench(root)`` lays out two folders. ``root/dev`` holds what Octopus is given:
the arm's serial port ``ttyACM0`` with its USB identity in ``ttyACM0.json``, the
camera folder ``camera0``, and the speaker and microphone sockets with their
status files. ``root/hidden`` holds what Octopus must not see: the truth record
``truth.jsonl`` and the fault injector's ``control.sock``. Simulated time runs
with the wall clock, so a client talks to the bench as it would to a real rig.

``Bench(root, vm="octobench")`` puts the same devices inside a Linux virtual
machine as kernel devices (``vm.py`` and ``guest.py``); ``root/dev`` stays
empty, and ``root/hidden`` also keeps the bridge's log.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

from octopus import simbus
from octopus.bench.audio import MICROPHONE_FAULTS, SPEAKER_FAULTS, Microphone, Room, Speaker
from octopus.bench.camera import CAMERA_FAULTS, Camera
from octopus.bench.serial_port import SerialEndpoint
from octopus.bench.truth import TruthRecord
from octopus.bench.wire import BusResponder, Packet

ARM_FAULTS = ("torque_off", "torque_limit_zero", "blocked", "unplugged", "wrong_joint",
              "frozen_readback", "usb_drop")
FAULTS = {"arm": ARM_FAULTS, "camera": CAMERA_FAULTS, "speaker": SPEAKER_FAULTS,
          "microphone": MICROPHONE_FAULTS}
ARM_USB_IDENTITY = {"vendor_id": "1a86", "product_id": "55d3", "manufacturer": "QinHeng Electronics",
                    "product": "USB Single Serial", "driver": "cdc_acm",
                    "note": "identity of a CH343 adapter, as on the SO-101 driver board"}
MAX_SOCKET_PATH = 100  # macOS allows 104 bytes for a Unix socket path
CONTROL_READ_SECONDS = 1.0
MAX_CONTROL_BYTES = 4096
CLOCK_SECONDS = 2.0  # how often a VM bench measures the VM's clock against its own
BRIDGE_SECONDS = 120.0


class Bench:
    def __init__(self, root: Path, *, seed: int = 0, joints=(1, 2, 3, 4, 5, 6),
                 scenario: dict | None = None, tick: float = 0.01, fps: float = 10.0, vm: str | None = None):
        self.root = Path(root)
        self.vm = vm
        self.dev = self.root / "dev"
        self.hidden = self.root / "hidden"
        for path in (self.dev / "speaker0.sock", self.hidden / "control.sock"):
            if len(str(path)) > MAX_SOCKET_PATH:
                raise ValueError(f"bench folder path is too long for a socket: {path}")
        self.seed = seed
        self.tick = tick
        self.frame_interval = 1.0 / fps
        self.scenario = sorted((scenario or {}).get("faults", []), key=lambda item: item["at"])
        self.lock = threading.RLock()
        self.bus = simbus.SimBus(ids=tuple(joints))
        self.active: dict[str, dict] = {}
        self.started_at: float | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.truth: TruthRecord | None = None

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> "Bench":
        try:
            return self._start()
        except BaseException:
            self.stop()  # undo whatever part of the start happened, the VM's bridge included
            raise

    def _start(self) -> "Bench":
        self.dev.mkdir(parents=True, exist_ok=True)
        self.hidden.mkdir(parents=True, exist_ok=True)
        self.truth = TruthRecord(self.hidden / "truth.jsonl")
        self.responder = BusResponder(self.bus, on_write=self._record_write)
        self.room = Room(self.seed)
        if self.vm is None:
            self.arm = SerialEndpoint(self.dev / "ttyACM0", self._respond)
            self.camera = Camera(self.dev / "camera0", self.truth, seed=self.seed)
            self.speaker = Speaker(self.dev, self.room, self.truth)
            self.microphone = Microphone(self.dev, self.room, self.truth)
        else:
            self._connect_vm()
        tty_name = self.arm.plug()
        if self.vm is None:
            (self.dev / "ttyACM0.json").write_text(json.dumps(ARM_USB_IDENTITY, indent=2) + "\n")
        self.camera.plug()
        self.speaker.start()
        self.microphone.start()
        self.started_at = time.time()
        self.truth.write("bench_up", seed=self.seed, joints=sorted(self.bus.servos), tty=tty_name,
                         scenario=self.scenario, vm=self.vm)
        self._last_positions = self._positions()
        self.truth.write("joints", positions=self._rounded(self._last_positions),
                         torque=self._torque())
        self._stop.clear()
        loops = [(self._run, "bench clock"), (self._serve_control, "bench control")]
        if self.vm is not None:
            loops.append((self._watch_vm_clock, "bench VM clock"))
        for target, name in loops:
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self) -> None:
        """Stop the bench, or whatever part of it a failed start left running."""
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=CONTROL_READ_SECONDS + 2)
        self._threads.clear()
        for name, action in (("arm", "unplug"), ("speaker", "stop"), ("microphone", "stop"), ("camera", "unplug")):
            device = getattr(self, name, None)
            if device is not None:
                getattr(device, action)()
        (self.dev / "ttyACM0.json").unlink(missing_ok=True)
        (self.hidden / "control.sock").unlink(missing_ok=True)
        if self.vm is not None:
            self._disconnect_vm()
        if self.truth is not None:
            self.truth.write("bench_down", reads={str(k): v for k, v in sorted(self.responder.reads.items())})
            self.truth.close()
            self.truth = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # ---- the VM ----------------------------------------------------------

    def _connect_vm(self) -> None:
        from octopus.bench import vm

        self.link = vm.Link().start()
        self.machine = vm.VirtualMachine(self.vm)
        self.machine.install_bridge()
        self._bridge_log = (self.hidden / "bridge.log").open("ab")
        self.bridge = self.machine.start_bridge(self.link.port, self.link.token, self._bridge_log)
        deadline = time.monotonic() + BRIDGE_SECONDS
        while not self.link.ready.wait(0.2):
            if self.bridge.poll() is not None or time.monotonic() > deadline:
                self.link.close()
                raise RuntimeError(f"the bridge in VM {self.vm} did not connect; see {self.hidden / 'bridge.log'}")
        offset, rtt = self.link.clock()
        self.truth.write("clock", offset=round(offset, 4), rtt=round(rtt, 4))
        self.arm = vm.LinkedSerial(self.link, self._respond)
        self.camera = vm.LinkedCamera(self.link, self.truth, seed=self.seed)
        self.speaker = vm.StreamSpeaker(self.link, self.room, self.truth)
        self.microphone = vm.StreamMicrophone(self.link, self.room, self.truth)

    def _watch_vm_clock(self) -> None:
        while not self._stop.wait(CLOCK_SECONDS):
            try:
                offset, rtt = self.link.clock()
            except OSError:
                continue
            self.truth.write("clock", offset=round(offset, 4), rtt=round(rtt, 4))

    def _disconnect_vm(self) -> None:
        link, bridge = getattr(self, "link", None), getattr(self, "bridge", None)
        if link is not None:
            try:
                link.request("stop", timeout=5)
            except OSError:
                pass
        if bridge is not None:
            try:
                bridge.wait(timeout=15)
            except subprocess.TimeoutExpired:
                bridge.kill()
                bridge.wait()
        if link is not None:
            link.close()
        if getattr(self, "_bridge_log", None) is not None:
            self._bridge_log.close()
        self.link = self.bridge = self._bridge_log = None

    # ---- faults ----------------------------------------------------------

    def inject(self, device: str, fault: str, joint: int | None = None, value: float | None = None) -> dict:
        if device not in FAULTS or fault not in FAULTS[device]:
            raise ValueError(f"unknown fault {device}/{fault}")
        if device == "arm" and fault != "usb_drop" and joint not in self.bus.servos:
            raise ValueError("an arm fault needs a joint the bench has")
        if device == "arm" and fault == "usb_drop":
            self.arm.unplug()  # outside the lock: the port's thread may be waiting for it
        previous = None
        with self.lock:
            if device == "arm":
                if fault == "usb_drop":
                    self.bus.drop()
                else:
                    previous = self.bus.servos[joint].regs[simbus.ADDR_TORQUE_ENABLE]
                    self.bus.inject(joint, fault, at=value)
            elif device == "camera":
                self.camera.set_fault(fault)
            elif device == "speaker":
                self.speaker.set_fault(fault, value)
            else:
                self.microphone.set_fault(fault)
            key = f"arm:{joint}:{fault}" if device == "arm" and fault != "usb_drop" else f"{device}:{fault}"
            self.active[key] = {"device": device, "fault": fault, "joint": joint, "value": value,
                                "torque_before": previous}
            pair = self.bus.goal_routes.get(joint) if fault == "wrong_joint" else None
            self.truth.write("fault", action="inject", device=device, fault=fault, joint=joint, value=value,
                             pair=pair)
        return {"ok": True, "active": list(self.active.values())}

    def clear(self, device: str = "all", joint: int | None = None) -> dict:
        with self.lock:
            for key, fault in list(self.active.items()):
                if device not in ("all", fault["device"]):
                    continue
                if joint is not None and fault["joint"] not in (None, joint):
                    continue
                self._clear_one(fault)
                del self.active[key]
                self.truth.write("fault", action="clear", device=fault["device"], fault=fault["fault"],
                                 joint=fault["joint"])
        return {"ok": True, "active": list(self.active.values())}

    def _clear_one(self, fault: dict) -> None:
        device = fault["device"]
        if device == "arm":
            if fault["fault"] == "usb_drop":
                self.bus.reconnect()
                tty_name = self.arm.plug()
                self.truth.write("arm_replugged", tty=tty_name)
            else:
                if fault["fault"] == "torque_off" and fault["torque_before"] is not None:
                    self.bus.servos[fault["joint"]].regs[simbus.ADDR_TORQUE_ENABLE] = fault["torque_before"]
                self.bus.clear_faults(fault["joint"])
        elif device == "camera":
            self.camera.set_fault(None)
        elif device == "speaker":
            self.speaker.clear()
        else:
            self.microphone.clear()

    # ---- the arm on the wire --------------------------------------------

    def _respond(self, packet: Packet) -> bytes:
        with self.lock:
            return self.responder.respond(packet)

    def _record_write(self, servo_id: int, address: int, value: int, accepted: bool) -> None:
        routed = self.bus.goal_routes.get(servo_id) if address == simbus.ADDR_GOAL_POSITION else None
        self.truth.write("arm_write", id=servo_id, address=address, value=value, accepted=accepted,
                         applied_to=routed if routed is not None else servo_id)

    def _positions(self) -> dict[int, float]:
        return {i: servo.position for i, servo in self.bus.servos.items()}

    def _torque(self) -> dict[str, int]:
        return {str(i): int(servo.can_move()) for i, servo in sorted(self.bus.servos.items())}

    @staticmethod
    def _rounded(positions: dict[int, float]) -> dict[str, float]:
        return {str(i): round(p, 1) for i, p in sorted(positions.items())}

    # ---- the clock -------------------------------------------------------

    def _run(self) -> None:
        last = time.monotonic()
        next_frame = 0.0
        last_torque = self._torque()
        pending = list(self.scenario)
        while not self._stop.is_set():
            time.sleep(self.tick)
            now = time.monotonic()
            wall = time.time()
            with self.lock:
                self.bus.step(now - last)
                positions = self._positions()
                moved = sum(abs(positions[i] - self._last_positions[i]) for i in positions)
                torque = self._torque()
                if moved >= 0.5 or torque != last_torque:
                    self.truth.write("joints", positions=self._rounded(positions), torque=torque)
                    self._last_positions, last_torque = positions, torque
                self.room.add_motion(wall, moved)
                if now >= next_frame:
                    self.camera.publish(positions, wall)
                    next_frame = now + self.frame_interval
            last = now
            while pending and wall - self.started_at >= pending[0]["at"]:
                item = pending.pop(0)
                try:
                    if item.get("clear"):
                        self.clear(item["clear"], item.get("joint"))
                    else:
                        self.inject(item["device"], item["fault"], item.get("joint"), item.get("value"))
                except ValueError as error:
                    self.truth.write("scenario_error", item=item, error=str(error))

    # ---- the fault injector's socket ------------------------------------

    def _serve_control(self) -> None:
        path = self.hidden / "control.sock"
        path.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(4)
            server.settimeout(0.1)
            while not self._stop.is_set():
                try:
                    connection, _ = server.accept()
                except (socket.timeout, OSError):
                    continue
                connection.settimeout(CONTROL_READ_SECONDS)  # a silent client can't hold the injector
                with connection:
                    try:
                        line = connection.makefile().readline(MAX_CONTROL_BYTES)
                        try:
                            reply = self.control(json.loads(line))
                        except (ValueError, KeyError, TypeError) as error:
                            reply = {"ok": False, "error": str(error)}
                        connection.sendall((json.dumps(reply) + "\n").encode())
                    except OSError:
                        continue

    def control(self, request: dict) -> dict:
        op = request.get("op")
        if op == "inject":
            return self.inject(request["device"], request["fault"], request.get("joint"), request.get("value"))
        if op == "clear":
            return self.clear(request.get("device", "all"), request.get("joint"))
        if op == "status":
            with self.lock:
                return {"ok": True, "active": list(self.active.values()),
                        "positions": self._rounded(self._positions()), "vm": self.vm}
        raise ValueError(f"unknown op {op!r}")


def send_control(root: Path, request: dict, timeout: float = 5.0) -> dict:
    """Talk to a running bench's fault injector from another process."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(Path(root) / "hidden" / "control.sock"))
        client.sendall((json.dumps(request) + "\n").encode())
        return json.loads(client.makefile().readline())


class BenchProcess:
    """Run a bench in its own process, as the real one runs apart from Octopus.

    The vendor servo SDK waits for replies in a busy loop, so a client in the
    same Python process would starve the bench's clock.
    """

    def __init__(self, root: Path, *, seed: int = 0, scenario: Path | None = None, ready_timeout: float | None = None,
                 vm: str | None = None):
        self.root = Path(root)
        self.vm = vm
        self.dev = self.root / "dev"
        self.hidden = self.root / "hidden"
        self.seed = seed
        self.scenario = scenario
        self.ready_timeout = ready_timeout or (BRIDGE_SECONDS + 30 if vm else 15.0)
        self.process = None

    def start(self) -> "BenchProcess":
        import subprocess
        import sys

        command = [sys.executable, "-m", "octopus.bench", "up", str(self.root), "--seed", str(self.seed)]
        if self.scenario is not None:
            command += ["--scenario", str(self.scenario)]
        if self.vm is not None:
            command += ["--vm", self.vm]
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.monotonic() + self.ready_timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"bench exited early:\n{self.process.stdout.read()}")
            if (self.vm or (self.dev / "ttyACM0").exists()) and (self.hidden / "control.sock").exists():
                try:
                    if send_control(self.root, {"op": "status"}, timeout=1.0).get("ok"):
                        return self
                except OSError:
                    pass
            time.sleep(0.05)
        self.stop()
        raise RuntimeError("bench did not come up in time")

    def inject(self, device: str, fault: str, joint: int | None = None, value: float | None = None) -> dict:
        return send_control(self.root, {"op": "inject", "device": device, "fault": fault,
                                        "joint": joint, "value": value})

    def clear(self, device: str = "all", joint: int | None = None) -> dict:
        return send_control(self.root, {"op": "clear", "device": device, "joint": joint})

    def status(self) -> dict:
        return send_control(self.root, {"op": "status"})

    def stop(self) -> str:
        if self.process is None:
            return ""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except Exception:
                self.process.kill()
                self.process.wait()
        output = self.process.stdout.read()
        self.process.stdout.close()
        self.process = None
        return output

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
