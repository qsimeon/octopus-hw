"""The bench's end of the wire to a Linux virtual machine, and the VM itself.

With ``Bench(root, vm="octobench")`` the devices a client uses live in a Lima
VM as ordinary kernel devices (see ``guest.py``), while the simulation, the
fault injector and the truth record stay in the bench process on the host. The
VM mounts no host folder, so nothing inside it can read the truth record. The
bridge in the VM proves itself with a token it reads on stdin, and clients run
as the VM's ``octopus`` user, which can't become root, so a client that finds
the bench's port can't pose as a device.

This module holds the host's end: ``Link`` (the TCP connection), one host-side
class per device, and ``VirtualMachine`` (the few ``limactl`` calls needed).
"""

from __future__ import annotations

import json
import os
import queue
import re
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np

from octopus.bench import guest
from octopus.bench.audio import MICROPHONE_FAULTS, RATE, SPEAKER_FAULTS, Room, rms
from octopus.bench.camera import HEIGHT, WIDTH, Camera
from octopus.bench.wire import Packet, PacketReader

DEFAULT_VM = "octobench"
GUEST_BRIDGE = "/opt/octopus-bench/guest.py"
CLIENT_USER = "octopus"  # made by octobench.yaml: the device groups, no sudo
CLIENT_FILES = ("pyproject.toml", "uv.lock", "octopus.toml", "README.md")  # with the tracked octopus/ package
HELLO_SECONDS = 5.0


def mac_addresses() -> list[str]:
    """The Mac's own IPv4 addresses, for the VM's firewall to close; loopback is closed by address already."""
    listed = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=10, check=True).stdout
    found = sorted({a for a in re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", listed) if not a.startswith("127.")})
    return found or ["127.0.0.1"]  # a Mac with no network still gives the firewall one address, so it loads


class Link:
    """The host's end of the one TCP connection the bridge in the VM opens.

    Each device channel is handled on its own thread, so a handler waiting for
    the bench's lock never holds up the VM's answers to control requests. A
    send that can't finish within ``SEND_SECONDS`` means the VM has stopped
    reading: the link drops the connection rather than wait on it, so nothing
    on the host hangs on a stalled VM.
    """

    SEND_SECONDS = 2.0

    def __init__(self, port: int = 0):
        self.token = secrets.token_hex(16)
        self.server = socket.create_server(("127.0.0.1", port))
        self.server.settimeout(0.2)
        self.port = self.server.getsockname()[1]
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.refused = 0
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._replied = threading.Condition()
        self._next_id = 0
        self._thread: threading.Thread | None = None
        self._queues: dict[bytes, queue.Queue] = {}

    def on(self, channel: bytes, handler: Callable[[bytes], None]) -> None:
        inbox: queue.Queue = queue.Queue()
        self._queues[channel] = inbox

        def work():
            while not self.closed.is_set():
                try:
                    payload = inbox.get(timeout=0.2)
                except queue.Empty:
                    continue
                handler(payload)

        threading.Thread(target=work, name=f"bench link {channel.decode()}", daemon=True).start()

    def start(self) -> "Link":
        self._thread = threading.Thread(target=self._serve, name="bench link", daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        while not self.closed.is_set():
            try:
                connection, _ = self.server.accept()
            except (socket.timeout, OSError):
                continue
            connection.settimeout(HELLO_SECONDS)
            try:
                channel, payload = guest.read_frame(connection)
                hello = json.loads(payload)
                token = hello.get("token") if isinstance(hello, dict) else None
                if channel != guest.CONTROL or not isinstance(token, str) or \
                        not secrets.compare_digest(token.encode(), self.token.encode()):
                    raise ValueError("wrong token")
            except Exception:  # anything else a stranger sends is refused the same way
                self.refused += 1
                connection.close()
                continue
            connection.settimeout(None)
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                                  struct.pack("ll", int(self.SEND_SECONDS), int(self.SEND_SECONDS % 1 * 1e6)))
            self._sock = connection
            self.ready.set()
            self._read(connection)
            self.ready.clear()
            self._sock = None

    def _read(self, connection: socket.socket) -> None:
        try:
            while not self.closed.is_set():
                channel, payload = guest.read_frame(connection)
                if channel == guest.CONTROL:
                    reply = json.loads(payload)
                    if not isinstance(reply, dict):
                        raise ValueError("a control reply must be an object")
                    with self._replied:
                        self._pending[reply.get("reply")] = reply
                        self._replied.notify_all()
                elif channel in self._queues:
                    self._queues[channel].put(payload)
        except (EOFError, OSError, ValueError):
            pass
        finally:
            connection.close()

    def send(self, channel: bytes, payload: bytes, wait: float | None = None) -> bool:
        """Send one frame to the VM; False if there is no VM or it has stopped reading.

        A frame must be on its way within ``SEND_SECONDS``; ``wait`` can ask
        for less time for the turn to send.
        """
        connection = self._sock
        if connection is None:
            return False
        if not self._send_lock.acquire(timeout=min(self.SEND_SECONDS, self.SEND_SECONDS if wait is None else wait)):
            if wait is None:
                self._drop(connection)  # a send has held the connection for the whole time
            return False
        try:
            data = memoryview(guest.HEADER.pack(channel, len(payload)) + payload)
            deadline = time.monotonic() + self.SEND_SECONDS
            while data:  # each send waits at most SEND_SECONDS (SO_SNDTIMEO); the frame as a whole, about as long
                if time.monotonic() > deadline:
                    raise TimeoutError("the VM stopped reading")
                data = data[connection.send(data):]
            return True
        except OSError:
            self._drop(connection)
            return False
        finally:
            self._send_lock.release()

    def _drop(self, connection: socket.socket) -> None:
        self.ready.clear()
        try:
            connection.shutdown(socket.SHUT_RDWR)  # wakes the reader, which closes it
        except OSError:
            pass

    def request(self, op: str, timeout: float = 10.0, **fields) -> dict:
        deadline = time.monotonic() + timeout
        with self._replied:
            self._next_id += 1
            ident = self._next_id
        if not self.send(guest.CONTROL, json.dumps({"op": op, "id": ident, **fields}).encode(),
                         wait=max(0.0, deadline - time.monotonic())):
            raise OSError(f"the VM is not connected or not reading, so it could not do {op!r}")
        with self._replied:
            while ident not in self._pending:
                left = deadline - time.monotonic()
                if left <= 0 or not self.ready.is_set():
                    raise OSError(f"the VM did not answer {op!r}")
                self._replied.wait(min(left, 0.2))
            reply = self._pending.pop(ident)
        if not reply.get("ok"):
            raise OSError(f"the VM could not do {op!r}: {reply.get('error')}")
        return reply

    def clock(self) -> tuple[float, float]:
        """How far the host's clock is ahead of the VM's, and the round trip it was measured over."""
        sent = time.time()
        guest_time = self.request("ping", timeout=2.0)["guest"]
        back = time.time()
        return (sent + back) / 2 - guest_time, back - sent

    def close(self) -> None:
        self.closed.set()
        connection = self._sock
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.server.close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class LinkedSerial:
    """The arm's USB serial adapter: a gadget in the VM, answered by the simulated servos here."""

    def __init__(self, link: Link, respond: Callable[[Packet], bytes]):
        self.link = link
        self.respond = respond
        self.reader = PacketReader()
        self.tty_name: str | None = None
        link.on(guest.SERIAL, self._receive)

    @property
    def plugged(self) -> bool:
        return self.tty_name is not None

    def plug(self) -> str:
        self.reader = PacketReader()
        self.tty_name = self.link.request("usb", plugged=True)["tty"]
        return self.tty_name

    def unplug(self) -> None:
        if self.plugged:
            self.tty_name = None
            try:
                self.link.request("usb", plugged=False)
            except OSError:
                pass

    def _receive(self, data: bytes) -> None:
        for packet in self.reader.feed(data):
            reply = self.respond(packet)
            if reply:
                self.link.send(guest.SERIAL, reply)


class LinkedCamera(Camera):
    """The camera: the same rendered frames, written to a V4L2 device in the VM."""

    def __init__(self, link: Link, truth, seed: int = 0, name: str = guest.CAMERA_NAME):
        super().__init__(Path("."), truth, seed=seed, name=name)
        self.link = link
        self.device: str | None = None

    def plug(self) -> None:
        self.device = self.link.request("camera", plugged=True)["video"]

    def unplug(self) -> None:
        self.device = None
        try:
            self.link.request("camera", plugged=False)
        except OSError:
            pass

    def _emit(self, pixels: np.ndarray, seq: int, timestamp: float) -> None:
        if self.device is not None:
            self.link.send(guest.FRAME, struct.pack("!HH", WIDTH, HEIGHT) + pixels.tobytes())


class StreamSpeaker:
    """The speaker: whatever a client plays into the VM's sound card arrives here as a stream.

    The stream carries silence between sounds. A sound starts with the first
    chunk louder than ``LOUD_RMS`` and ends after ``GAP_SECONDS`` of quiet; the
    truth record gets one ``speaker`` event per sound, as the first version
    wrote one per connection. A sound starts where its first loud chunk
    reached the bench, which can't be earlier than the client sent it, and the
    rest of it follows sample by sample from there, so it plays back whole and
    in order even when its chunks arrive in bursts. Between sounds the stream
    position follows arrival again, never stepping back into the last sound.
    The status is what the VM shows a client in
    ``/run/octopus-bench/speaker0.json``, standing in for a Bluetooth stack.
    """

    LOUD_RMS = 50.0
    GAP_SECONDS = 0.1

    def __init__(self, link: Link, room: Room, truth, name: str = "Bluetooth speaker"):
        self.link = link
        self.room = room
        self.truth = truth
        self.name = name
        self.faults: dict[str, float] = {}
        self.lock = threading.Lock()
        self.cursor: float | None = None  # host time of the next sample in the stream
        self.last_end = float("-inf")  # host time the last sound ended
        self.sound: dict | None = None
        link.on(guest.SPEAKER, self._receive)

    def _status(self) -> dict:
        return {"name": self.name, "transport": "bluetooth", "connected": "disconnected" not in self.faults,
                "volume": 100, "pcm": guest.SPEAKER_PCM, "format": "s16le mono 16000 Hz"}

    def _publish_status(self) -> None:
        try:
            self.link.request("speaker_status", status=self._status())
        except OSError:
            pass

    def start(self) -> None:
        self._publish_status()

    def stop(self) -> None:
        with self.lock:
            self._finish()

    def set_fault(self, fault: str, value: float | None = None) -> None:
        if fault not in SPEAKER_FAULTS:
            raise ValueError(f"unknown speaker fault {fault!r}")
        with self.lock:
            self.faults[fault] = 0.5 if fault == "latency" and value is None else (value or 0.0)
        self._publish_status()

    def clear(self) -> None:
        with self.lock:
            self.faults.clear()
        self._publish_status()

    def _receive(self, payload: bytes) -> None:
        now = time.time()
        samples = np.frombuffer(payload[:len(payload) // 2 * 2], dtype="<i2")
        seconds = samples.size / RATE
        with self.lock:
            if self.sound is None:  # between sounds: this chunk ended as it arrived
                self.cursor = max(now - seconds, self.last_end)
            begin, self.cursor = self.cursor, self.cursor + seconds
            if rms(samples) < self.LOUD_RMS:
                if self.sound is not None and begin - self.sound["end"] >= self.GAP_SECONDS:
                    self._finish()
                return
            silent = "muted" in self.faults or "disconnected" in self.faults
            played = np.zeros_like(samples) if silent else samples
            start = begin + self.faults.get("latency", 0.0)
            if not silent:
                self.room.add_sound(start, played.copy())
            if self.sound is None:
                self.sound = {"arrived": now, "start": start, "sent": [], "played": [], "muted": silent,
                              "reported_connected": "disconnected" not in self.faults}
            self.sound["sent"].append(samples.copy())
            self.sound["played"].append(played)
            self.sound["end"] = begin + seconds

    def _finish(self) -> None:
        sound, self.sound = self.sound, None
        if sound is None:
            return
        self.last_end = sound["end"]
        sent, played = np.concatenate(sound["sent"]), np.concatenate(sound["played"])
        self.truth.write("speaker", connected_at=round(sound["arrived"], 4), start=round(sound["start"], 4),
                         seconds=round(sent.size / RATE, 4), rms_sent=round(rms(sent), 1),
                         rms_played=round(rms(played), 1), muted=sound["muted"],
                         reported_connected=sound["reported_connected"])


class StreamMicrophone:
    """The microphone: the room's sound, sent into the VM's sound card in real time.

    Each block is what the room heard ``LAG_SECONDS`` ago, so a sound that
    reached the bench a moment late still lands where it belongs.
    """

    LAG_SECONDS = 0.1
    BLOCK_SECONDS = 0.02

    def __init__(self, link: Link, room: Room, truth):
        self.link = link
        self.room = room
        self.truth = truth
        self.dead = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="bench microphone", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def set_fault(self, fault: str) -> None:
        if fault not in MICROPHONE_FAULTS:
            raise ValueError(f"unknown microphone fault {fault!r}")
        self.dead = True

    def clear(self) -> None:
        self.dead = False

    def _run(self) -> None:
        count = int(RATE * self.BLOCK_SECONDS)
        due = time.time()
        while not self._stop.is_set():
            start = due - self.LAG_SECONDS
            block = np.zeros(count, dtype="<i2") if self.dead else self.room.hear(start, self.BLOCK_SECONDS)
            self.link.send(guest.MIC, block.tobytes())
            due += self.BLOCK_SECONDS
            wait = due - time.time()
            if wait > 0:
                self._stop.wait(wait)
            elif wait < -1.0:
                due = time.time()  # fell far behind: skip ahead rather than flood the VM


def client_files(repo: Path) -> list[str]:
    """What a client in the VM needs of a checkout: the tracked package and its project files.

    Tracked files only, so a bench folder kept inside the checkout, with its
    truth record, never travels into the VM.
    """
    listed = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--", "octopus", *CLIENT_FILES],
                            check=True, capture_output=True, text=True).stdout.split("\0")
    return [f for f in listed if f and (repo / f).is_file()]


class VirtualMachine:
    """The Lima VM the devices live in. It must exist and run; ``docs/bench.md`` says how to make it.

    Commands run as Lima's own user, which has sudo, unless ``root`` or
    ``client`` is given; ``client`` runs them as ``CLIENT_USER``.
    """

    def __init__(self, name: str = DEFAULT_VM):
        self.name = name

    def _command(self, command, root: bool, client: bool) -> list[str]:
        if root:
            command = ["sudo", *command]
        elif client:
            command = ["sudo", "-u", CLIENT_USER, "-H", "--", *command]
        return ["limactl", "shell", "--workdir", "/", self.name, *command]

    def run(self, *command: str, root: bool = False, client: bool = False, input: str | None = None,
            check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
        return subprocess.run(self._command(command, root, client), input=input, capture_output=True, text=True,
                              check=check, timeout=timeout)

    def popen(self, *command: str, root: bool = False, client: bool = False, **kwargs) -> subprocess.Popen:
        return subprocess.Popen(self._command(command, root, client), **kwargs)

    def install_bridge(self) -> None:
        source = Path(__file__).with_name("guest.py")
        staged = "/tmp/octopus-bench-guest.py"
        subprocess.run(["limactl", "copy", str(source), f"{self.name}:{staged}"], check=True,
                       capture_output=True, timeout=60)
        self.run("install", "-D", "-m", "0644", "-o", "root", "-g", "root", staged, GUEST_BRIDGE, root=True)
        self.run("rm", "-f", staged)

    def install_client(self, repo: Path) -> None:
        """Put this checkout's package in the client user's ``~/octopus`` in the VM, replacing what was there."""
        staged = "/tmp/octopus-client.tgz"
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "client.tgz"
            subprocess.run(["tar", "-czf", str(archive), "-C", str(repo), *client_files(repo)], check=True,
                           env={**os.environ, "COPYFILE_DISABLE": "1"})
            os.chmod(archive, 0o644)
            subprocess.run(["limactl", "copy", str(archive), f"{self.name}:{staged}"], check=True,
                           capture_output=True, timeout=60)
        try:
            self.run("bash", "-c", "mkdir -p ~/octopus && find ~/octopus -mindepth 1 -maxdepth 1 ! -name .venv "
                     f"-exec rm -rf {{}} + && tar -xzf {staged} -C ~/octopus 2>/dev/null && "
                     "cd ~/octopus && uv sync --locked --no-dev --quiet", client=True, timeout=600)
        finally:
            self.run("rm", "-f", staged, check=False)

    def start_bridge(self, port: int, token: str, log) -> subprocess.Popen:
        closed = [flag for address in mac_addresses() for flag in ("--mac-address", address)]
        process = self.popen("python3", GUEST_BRIDGE, "--host", "host.lima.internal", "--port", str(port), *closed,
                             root=True, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
        process.stdin.write((token + "\n").encode())
        process.stdin.close()
        return process
