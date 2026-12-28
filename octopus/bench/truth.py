"""The hidden truth record: what each simulated device really did, one JSON line per event."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path


class TruthRecord:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._file = self.path.open("a", buffering=1)
        self._lock = threading.Lock()

    def write(self, event: str, **fields) -> None:
        line = json.dumps({"t": round(time.time(), 4), "event": event, **fields}, sort_keys=True)
        with self._lock:
            if not self._file.closed:
                self._file.write(line + "\n")

    def close(self) -> None:
        with self._lock:
            self._file.close()


def read_truth(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
