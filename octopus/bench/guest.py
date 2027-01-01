"""The bench's bridge inside the Linux virtual machine.

The bridge turns the kernel's own fake devices into the Pi rig's hardware and
carries their far ends over one TCP connection to the bench on the host, where
the simulation, the fault injector and the truth record run:

| Device | What a client in the VM sees | Kernel piece | Far end, carried to the host |
|---|---|---|---|
| Arm | ``/dev/ttyACM0``; ``lsusb`` lists 1a86:55d3 | a configfs USB gadget with one ACM serial function on ``usbip-vudc``, attached back through ``vhci-hcd`` | ``/dev/ttyGS0`` |
| Camera | ``/dev/video0`` named "USB 2.0 Camera", YUYV 96 by 72 | ``v4l2loopback`` | frames this bridge writes |
| Speaker | ALSA card ``Loopback``, device 0, subdevice 0 | ``snd-aloop`` | recorded from device 1, subdevice 0 |
| Microphone | ALSA card ``Loopback``, device 0, subdevice 1 | ``snd-aloop`` | played into device 1, subdevice 1 |

Ubuntu's kernel leaves out ``dummy_hcd``, the usual loop from a gadget to a
host port, so the arm goes the long way: the gadget binds to USB/IP's virtual
device controller and the VM attaches it to its own virtual host controller,
as it would a USB device shared over a network. Unplugging detaches it, which
the kernel sees as a cable pulled.

The bridge runs as root, keeps no record of its own and sends everything it
sees to the host. A client runs as the VM's ``octopus`` user, which has no
sudo, and the arm's far end is root's alone, so a client can use the devices
but can't answer for them. The VM's firewall keeps the Mac's own services out
of reach; the bridge opens the bench's port, for root only, while it runs. The bridge uses only the standard library, so it
runs on the VM's system Python, and the host imports its framing and V4L2
helpers.

    sudo python3 guest.py --host host.lima.internal --port PORT   # token on stdin
"""

from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import os
import queue
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import tty
from pathlib import Path

# ---- the wire between the bridge and the bench -------------------------------

SERIAL, FRAME, SPEAKER, MIC, CONTROL = b"S", b"F", b"A", b"M", b"C"
HEADER = struct.Struct("!cI")
MAX_PAYLOAD = 1 << 20


def send_frame(sock: socket.socket, lock: threading.Lock, channel: bytes, payload: bytes) -> None:
    with lock:
        sock.sendall(HEADER.pack(channel, len(payload)) + payload)


def read_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("the other end closed the connection")
        data += chunk
    return bytes(data)


def read_frame(sock: socket.socket) -> tuple[bytes, bytes]:
    channel, size = HEADER.unpack(read_exact(sock, HEADER.size))
    if size > MAX_PAYLOAD:
        raise ValueError(f"frame of {size} bytes is too large")
    return channel, read_exact(sock, size)


# ---- V4L2, the little of it the camera needs ---------------------------------

VIDIOC_G_FMT, VIDIOC_S_FMT = 0xC0D05604, 0xC0D05605  # _IOWR('V', 4 and 5, struct v4l2_format), 208 bytes
CAPTURE, OUTPUT = 1, 2
YUYV = int.from_bytes(b"YUYV", "little")
FIELD_NONE, COLORSPACE_SRGB = 1, 8
V4L2_FORMAT = struct.Struct("=I4x12I152x")  # type, padding, struct v4l2_pix_format, rest of the union
CAMERA_NAME = "USB 2.0 Camera"


def set_format(fd: int, kind: int, width: int, height: int) -> tuple:
    request = bytearray(V4L2_FORMAT.pack(kind, width, height, YUYV, FIELD_NONE, width * 2, width * height * 2,
                                         COLORSPACE_SRGB, 0, 0, 0, 0, 0))
    fcntl.ioctl(fd, VIDIOC_S_FMT, request)
    return V4L2_FORMAT.unpack(request)


def get_format(fd: int, kind: int) -> tuple:
    request = bytearray(V4L2_FORMAT.pack(kind, *([0] * 12)))
    fcntl.ioctl(fd, VIDIOC_G_FMT, request)
    return V4L2_FORMAT.unpack(request)


def to_yuyv(gray: bytes) -> bytes:
    out = bytearray(2 * len(gray))
    out[0::2] = gray
    out[1::2] = b"\x80" * len(gray)
    return bytes(out)


def luma(yuyv: bytes) -> bytes:
    return yuyv[0::2]


def find_video(name: str = CAMERA_NAME) -> str | None:
    for entry in sorted(Path("/sys/class/video4linux").glob("video*")):
        try:
            if (entry / "name").read_text().strip() == name:
                return f"/dev/{entry.name}"
        except OSError:
            continue
    return None


# ---- the arm's USB identity ----------------------------------------------------

ARM_VENDOR, ARM_PRODUCT = "1a86", "55d3"
ARM_STRINGS = {"manufacturer": "QinHeng Electronics", "product": "USB Single Serial", "serialnumber": "5A7B004821"}
GADGET = Path("/sys/kernel/config/usb_gadget/octopus-arm")
UDC = "usbip-vudc.0"


def find_arm_tty() -> str | None:
    """The ttyACM node whose USB device carries the CH343 adapter's vendor and product IDs."""
    for entry in sorted(Path("/sys/class/tty").glob("ttyACM*")):
        try:
            device = (entry / "device").resolve().parent
            if ((device / "idVendor").read_text().strip(), (device / "idProduct").read_text().strip()) == \
                    (ARM_VENDOR, ARM_PRODUCT):
                return entry.name
        except OSError:
            continue
    return None


# ---- ALSA names --------------------------------------------------------------

PCM = ["-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw"]
SPEAKER_PCM = "plughw:CARD=Loopback,DEV=0,SUBDEV=0"  # a client plays here
MIC_PCM = "plughw:CARD=Loopback,DEV=0,SUBDEV=1"  # a client records here
SPEAKER_TAP = "plughw:CARD=Loopback,DEV=1,SUBDEV=0"
MIC_FEED = "plughw:CARD=Loopback,DEV=1,SUBDEV=1"
STATUS_DIR = Path("/run/octopus-bench")
USBIPD_PID = STATUS_DIR / "usbipd.pid"
CHUNK_BYTES = 640  # 20 ms of 16 kHz mono 16-bit audio


def _run(*command: str) -> None:
    subprocess.run(command, check=True, capture_output=True, text=True)


def _write(path: Path, value: str) -> None:
    path.write_text(value)


def _end(process: subprocess.Popen | None, seconds: float = 1.0) -> None:
    """Stop a helper process, then close its pipes.

    aplay can sit out a SIGTERM while its buffer drains, so it gets a kill
    after ``seconds``. The pipes close only once it has gone: closing a full
    one first would wait on a reader that is no longer reading.
    """
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def arm_ports(listing: str) -> list[int]:
    """The ``usbip port`` numbers that carry this bench's arm, and no other imported device."""
    blocks = re.split(r"^(?=Port \d+:)", listing, flags=re.MULTILINE)
    return [int(block.split(":")[0].split()[1]) for block in blocks
            if block.startswith("Port ") and f"({ARM_VENDOR}:{ARM_PRODUCT})" in block]


def wait_for_arm(seconds: float = 5.0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        name = find_arm_tty()
        if name and Path(f"/dev/{name}").exists():
            return name
        time.sleep(0.05)
    raise OSError("the arm's serial port did not appear")


def _ports() -> str:
    return subprocess.run(["usbip", "port"], capture_output=True, text=True).stdout


def stop_old_usbipd() -> None:
    """Stop the USB/IP daemon a killed bridge left behind, if it is still that daemon."""
    try:
        pid = int(USBIPD_PID.read_text())
        if Path(f"/proc/{pid}/comm").read_text().strip() == "usbipd":
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    USBIPD_PID.unlink(missing_ok=True)


def make_private(fd: int) -> None:
    """Make an open device node root's alone, and check it stayed so once udev has had its say."""
    subprocess.run(["udevadm", "settle", "--timeout=5"], capture_output=True)
    os.fchown(fd, 0, 0)
    os.fchmod(fd, 0o600)
    mode = os.fstat(fd)
    if mode.st_uid != 0 or mode.st_gid != 0 or mode.st_mode & 0o077:
        raise OSError("the arm's far end is open to other users")


MAC_ADDRESSES_FILE = Path("/etc/octobench-mac-addresses.nft")  # read by /etc/nftables.conf at boot


def open_bench_port(port: int, mac_addresses: list[str]) -> None:
    """Let root in the VM reach the bench's port on the Mac, and close the Mac's own addresses: see octobench.yaml.

    One nft transaction, so no moment passes with the Mac's addresses open. They stay closed after the bench
    stops, and from early in the next boot, until the Mac next says where it is.
    """
    closed = [str(ipaddress.IPv4Address(address)) for address in mac_addresses]
    if not closed:
        raise OSError("the bench gave no addresses for the Mac, so the firewall can't close them")
    elements = "{ " + ", ".join(closed) + " }"
    script = (f"flush set inet octobench bench_ports\n"  # ports a killed bridge left open
              f"flush set inet octobench mac_addresses\n"
              f"add element inet octobench mac_addresses {elements}\n"
              f"add element inet octobench bench_ports {{ {port} }}\n")
    result = subprocess.run(["nft", "-f", "-"], input=script, capture_output=True, text=True)
    if result.returncode:
        raise OSError("this VM has no bench firewall, so it could reach every service on the Mac; "
                      f"make it from octobench.yaml ({result.stderr.strip()})")
    temporary = MAC_ADDRESSES_FILE.with_suffix(".new")
    temporary.write_text(f"add element inet octobench mac_addresses {elements}\n")
    os.replace(temporary, MAC_ADDRESSES_FILE)


def close_bench_port(port: int) -> None:
    subprocess.run(["nft", "delete", "element", "inet", "octobench", "bench_ports", f"{{ {port} }}"],
                   capture_output=True)


class Bridge:
    def __init__(self, host: str, port: int, token: str, mac_addresses: list[str] = ()):
        self.host, self.port, self.token = host, port, token
        self.mac_addresses = list(mac_addresses)
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.stop = threading.Event()
        self.serial_fd: int | None = None
        self.video_fd: int | None = None
        self.video_size: tuple[int, int] | None = None
        self.tap: subprocess.Popen | None = None
        self.feed: subprocess.Popen | None = None
        self.mic_queue: queue.Queue[bytes] = queue.Queue(maxsize=50)
        self.usbipd: subprocess.Popen | None = None
        self.attached: list[int] | None = None  # USB/IP ports this bridge attached the arm to; None before any

    # ---- devices -------------------------------------------------------

    def load_modules(self) -> None:
        _run("modprobe", "usbip-vudc", "num=1")
        _run("modprobe", "vhci-hcd")
        _run("modprobe", "libcomposite")
        _run("modprobe", "snd-aloop", "pcm_substreams=2")
        _run("modprobe", "v4l2loopback", "devices=1", "video_nr=0", f"card_label={CAMERA_NAME}",
             "exclusive_caps=1")

    def make_gadget(self) -> None:
        STATUS_DIR.mkdir(mode=0o755, exist_ok=True)
        stop_old_usbipd()
        if GADGET.exists():
            self.remove_gadget()
        GADGET.mkdir()
        _write(GADGET / "idVendor", f"0x{ARM_VENDOR}")
        _write(GADGET / "idProduct", f"0x{ARM_PRODUCT}")
        _write(GADGET / "bcdDevice", "0x0445")
        _write(GADGET / "bcdUSB", "0x0200")
        strings = GADGET / "strings" / "0x409"
        strings.mkdir()
        for name, value in ARM_STRINGS.items():
            _write(strings / name, value)
        config = GADGET / "configs" / "c.1"
        config.mkdir()
        _write(config / "MaxPower", "100")
        function = GADGET / "functions" / "acm.usb0"
        function.mkdir()
        (config / "acm.usb0").symlink_to(function)
        port = int((function / "port_num").read_text())
        self.serial_fd = os.open(f"/dev/ttyGS{port}", os.O_RDWR | os.O_NOCTTY)
        make_private(self.serial_fd)
        tty.setraw(self.serial_fd)
        _write(GADGET / "UDC", UDC)
        self.usbipd = subprocess.Popen(["usbipd", "--device", "--ipv4"], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        USBIPD_PID.write_text(f"{self.usbipd.pid}\n")
        time.sleep(0.5)

    def remove_gadget(self) -> None:
        try:
            self.plug_usb(False)
        except (OSError, subprocess.CalledProcessError):
            pass
        _end(self.usbipd)
        USBIPD_PID.unlink(missing_ok=True)
        if (GADGET / "UDC").exists() and (GADGET / "UDC").read_text().strip():
            _write(GADGET / "UDC", "\n")
        for path in (GADGET / "configs" / "c.1" / "acm.usb0",):
            if path.is_symlink():
                path.unlink()
        for path in (GADGET / "configs" / "c.1", GADGET / "functions" / "acm.usb0", GADGET / "strings" / "0x409",
                     GADGET):
            if path.exists():
                os.rmdir(path)

    def plug_usb(self, plugged: bool) -> dict:
        if plugged:
            if find_arm_tty() is not None:
                return {"tty": wait_for_arm()}
            before = set(arm_ports(_ports()))
            _run("usbip", "attach", "-r", "127.0.0.1", "-d", UDC)
            name = wait_for_arm()
            # Only now does `usbip port` show the arm's IDs: they are read from the device once it has enumerated.
            self.attached = (self.attached or []) + [port for port in arm_ports(_ports()) if port not in before]
            return {"tty": name}
        # The ports it attached; before it has attached any, as after a bridge that was killed, what carries the arm's IDs.
        for port in arm_ports(_ports()) if self.attached is None else self.attached:
            _run("usbip", "detach", "-p", str(port))
        self.attached = []
        deadline = time.monotonic() + 5
        while find_arm_tty() is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        return {"tty": None}

    def plug_camera(self, plugged: bool) -> dict:
        if plugged:
            if self.video_fd is not None:
                return {"video": find_video()}
            device = find_video()
            if device is None:
                _run("v4l2loopback-ctl", "add", "-n", CAMERA_NAME, "-x", "1", "/dev/video0")
                device = find_video()
            self.video_fd = os.open(device, os.O_RDWR)
            self.video_size = None
            return {"video": device}
        fd, self.video_fd = self.video_fd, None
        if fd is not None:
            os.close(fd)
        device = find_video()
        if device is not None:
            _run("v4l2loopback-ctl", "delete", device)
        return {"video": None}

    def write_status(self, status: dict) -> dict:
        STATUS_DIR.mkdir(mode=0o755, exist_ok=True)
        path = STATUS_DIR / "speaker0.json"
        temporary = path.with_suffix(".new")
        temporary.write_text(json.dumps(status, indent=2) + "\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
        return {"status": str(path)}

    def start_audio(self) -> None:
        self.tap = subprocess.Popen(["arecord", "-q", "-D", SPEAKER_TAP, *PCM, "--period-time=20000",
                                     "--buffer-time=100000"], stdout=subprocess.PIPE)
        self.feed = subprocess.Popen(["aplay", "-q", "-D", MIC_FEED, *PCM, "--period-time=20000",
                                      "--buffer-time=200000"], stdin=subprocess.PIPE)

    # ---- pumps -----------------------------------------------------------

    def send(self, channel: bytes, payload: bytes) -> None:
        send_frame(self.sock, self.send_lock, channel, payload)

    def pump_serial(self) -> None:
        while not self.stop.is_set():
            try:
                ready, _, _ = select.select([self.serial_fd], [], [], 0.1)
                if not ready:
                    continue
                data = os.read(self.serial_fd, 4096)
            except (OSError, ValueError, TypeError):
                if self.serial_fd is None:
                    return
                time.sleep(0.05)
                continue
            if data:
                self.send(SERIAL, data)

    def pump_speaker(self) -> None:
        while not self.stop.is_set():
            chunk = self.tap.stdout.read(CHUNK_BYTES)
            if not chunk:
                return
            self.send(SPEAKER, chunk)

    def pump_microphone(self) -> None:
        while not self.stop.is_set():
            try:
                chunk = self.mic_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.feed.stdin.write(chunk)
                self.feed.stdin.flush()
            except (BrokenPipeError, OSError):
                return

    def show_frame(self, payload: bytes) -> None:
        if self.video_fd is None:
            return
        width, height = struct.unpack("!HH", payload[:4])
        if self.video_size != (width, height):
            set_format(self.video_fd, OUTPUT, width, height)
            self.video_size = (width, height)
        os.write(self.video_fd, to_yuyv(payload[4:]))

    def control(self, request: dict) -> dict:
        op = request.get("op")
        if op == "ping":
            return {"guest": time.time()}
        if op == "usb":
            return self.plug_usb(bool(request["plugged"]))
        if op == "camera":
            return self.plug_camera(bool(request["plugged"]))
        if op == "speaker_status":
            return self.write_status(request["status"])
        if op == "stop":
            self.stop.set()
            return {}
        raise ValueError(f"unknown op {op!r}")

    # ---- run -------------------------------------------------------------

    def run(self) -> None:
        try:
            self.load_modules()
            self.make_gadget()
            self.start_audio()
            open_bench_port(self.port, self.mac_addresses)
            self.sock = socket.create_connection((self.host, self.port), timeout=10)
            self.sock.settimeout(None)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.send(CONTROL, json.dumps({"op": "hello", "token": self.token, "guest": time.time()}).encode())
            for target in (self.pump_serial, self.pump_speaker, self.pump_microphone):
                threading.Thread(target=target, name=target.__name__, daemon=True).start()
            try:
                while not self.stop.is_set():
                    channel, payload = read_frame(self.sock)
                    if channel == SERIAL and self.serial_fd is not None:
                        os.write(self.serial_fd, payload)
                    elif channel == FRAME:
                        self.show_frame(payload)
                    elif channel == MIC:
                        try:
                            self.mic_queue.put_nowait(payload)
                        except queue.Full:
                            pass
                    elif channel == CONTROL:
                        request = json.loads(payload)
                        try:
                            reply = {"ok": True, **self.control(request)}
                        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
                            reply = {"ok": False, "error": str(error)}
                        self.send(CONTROL, json.dumps({"reply": request.get("id"), **reply}).encode())
            except (EOFError, OSError):
                pass  # the bench went away
        finally:
            self.close()

    def close(self) -> None:
        """Leave the VM as the bridge found it: no arm, no camera, no sound streams.

        The gadget's serial port must be closed before its configfs folder is
        removed: removing it waits for every opener of ``/dev/ttyGS0`` to let go,
        and would wait on this process forever.
        """
        self.stop.set()
        for process in (self.tap, self.feed, self.usbipd):
            _end(process)
        try:
            self.plug_usb(False)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"could not unplug the arm: {error}", file=sys.stderr)
        fd, self.serial_fd = self.serial_fd, None
        if fd is not None:
            os.close(fd)
        try:
            self.plug_camera(False)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"could not unplug the camera: {error}", file=sys.stderr)
        try:
            self.remove_gadget()
        except OSError as error:
            print(f"could not remove the USB gadget: {error}", file=sys.stderr)
        if self.sock is not None:
            self.sock.close()
        close_bench_port(self.port)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="The bench's bridge inside the VM. Reads its token from stdin.")
    parser.add_argument("--host", default="host.lima.internal")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--mac-address", action="append", default=[], help="an address of the Mac to keep closed")
    args = parser.parse_args(argv)
    token = sys.stdin.readline().strip()
    if not token:
        print("the token must arrive on stdin", file=sys.stderr)
        return 2

    def leave(signum, frame):  # a closed shell sends SIGHUP: clean up rather than die mid-way
        raise SystemExit(0)

    for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, leave)
    Bridge(args.host, args.port, token, args.mac_address).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
