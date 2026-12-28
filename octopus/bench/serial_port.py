"""A pseudo-terminal that looks like a USB serial adapter with a servo bus behind it.

The bench opens a pseudo-terminal pair, links the client end to a stable name
such as ``dev/ttyACM0`` and answers whatever arrives on the other end. Any
serial client (pyserial, the vendor ``scservo_sdk``, LeRobot) opens the link
as an ordinary serial port. Line speed is not simulated: Linux accepts the
servo bus's 1,000,000 baud on a pseudo-terminal, macOS accepts only standard
rates such as 115,200, and either way the bytes arrive at once.
"""

from __future__ import annotations

import os
import select
import threading
import tty
from pathlib import Path
from typing import Callable

from octopus.bench.wire import Packet, PacketReader


class SerialEndpoint:
    def __init__(self, link: Path, respond: Callable[[Packet], bytes]):
        self.link = Path(link)
        self.respond = respond
        self.master: int | None = None
        self.slave: int | None = None
        self.tty_name: str | None = None
        self.reader = PacketReader()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def plugged(self) -> bool:
        return self.master is not None

    def plug(self) -> str:
        if self.plugged:
            return self.tty_name
        master, slave = os.openpty()
        tty.setraw(slave)
        self.master, self.slave = master, slave
        self.tty_name = os.ttyname(slave)
        self.reader = PacketReader()
        temporary = self.link.with_name(self.link.name + ".new")
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(self.tty_name)
        os.replace(temporary, self.link)
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name=f"serial {self.link.name}", daemon=True)
        self._thread.start()
        return self.tty_name

    def unplug(self) -> None:
        if not self.plugged:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.link.unlink(missing_ok=True)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass
        self.master = self.slave = None
        self.tty_name = None

    def _serve(self) -> None:
        master = self.master
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([master], [], [], 0.05)
                if not ready:
                    continue
                data = os.read(master, 4096)
            except OSError:
                return
            if not data:
                continue
            for packet in self.reader.feed(data):
                reply = self.respond(packet)
                if reply:
                    try:
                        os.write(master, reply)
                    except OSError:
                        return
