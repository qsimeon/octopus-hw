"""Deterministic command outcome checks, independent of any device or transport."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Callable, Literal

Status = Literal["done", "not_done", "cannot_tell"]
SignalValue = float | int | tuple[int, ...] | None


@dataclass(frozen=True)
class Expectation:
    device: str
    signal: str
    target: float
    tolerance: float
    settle_window: float
    deadline: float
    required_values: tuple[tuple[str, float], ...] = ()

    def __post_init__(self):
        numbers = (self.target, self.tolerance, self.settle_window, self.deadline)
        if not all(math.isfinite(n) for n in numbers):
            raise ValueError("expectation values must be finite")
        if self.tolerance < 0 or not 0 < self.settle_window <= self.deadline:
            raise ValueError("need tolerance >= 0 and 0 < settle_window <= deadline")
        if not self.device or not self.signal:
            raise ValueError("device and signal are required")


@dataclass(frozen=True)
class Reading:
    elapsed: float
    values: dict[str, SignalValue]


@dataclass(frozen=True)
class Observation:
    before: Reading
    readings: tuple[Reading, ...]
    sample_interval: float


@dataclass(frozen=True)
class Verdict:
    status: Status
    cause: str | None
    elapsed: float
    expectation: Expectation
    observation: Observation

    def to_dict(self) -> dict:
        return asdict(self)


def _number(value: SignalValue) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _matches(expectation: Expectation, reading: Reading) -> bool:
    value = reading.values.get(expectation.signal)
    return (_number(value) and abs(value - expectation.target) <= expectation.tolerance
            and all(reading.values.get(name) == target
                    for name, target in expectation.required_values))


def judge(expectation: Expectation, observation: Observation,
          diagnose: Callable[[Expectation, Observation], tuple[Status, str]] | None = None) -> Verdict:
    readings = observation.readings
    interval = observation.sample_interval
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("sample_interval must be positive and finite")
    previous = -1.0
    settled_since = None
    for index, reading in enumerate(readings):
        if (not math.isfinite(reading.elapsed) or reading.elapsed < 0
                or reading.elapsed <= previous or reading.elapsed > expectation.deadline + 1e-9):
            raise ValueError("readings must be ordered within the command deadline")
        if reading.elapsed - previous > interval * 1.5:
            settled_since = None
        previous = reading.elapsed
        if _matches(expectation, reading):
            if settled_since is None:
                settled_since = reading.elapsed
            if (index == len(readings) - 1
                    and reading.elapsed - settled_since >= expectation.settle_window - 1e-9):
                return Verdict("done", None, reading.elapsed, expectation, observation)
        else:
            settled_since = None
    elapsed = readings[-1].elapsed if readings else 0.0
    if not readings or elapsed < expectation.deadline - 1e-9:
        status, cause = "cannot_tell", "incomplete_observation"
    elif diagnose is not None:
        status, cause = diagnose(expectation, observation)
    elif any(not _number(r.values.get(expectation.signal)) for r in readings):
        status, cause = "cannot_tell", "missing_readback"
    else:
        status, cause = "not_done", "not_settled"
    return Verdict(status, cause, elapsed, expectation, observation)


def sample_times(deadline: float, interval: float):
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("sample interval must be positive and finite")
    yield 0.0
    tick = 1
    while tick * interval < deadline - 1e-9:
        yield round(tick * interval, 9)
        tick += 1
    yield deadline


def observe(expectation: Expectation, before: Reading, *,
            sample: Callable[[float], Reading], advance: Callable[[float], None],
            sample_interval: float,
            diagnose: Callable[[Expectation, Observation], tuple[Status, str]]) -> Verdict:
    times = tuple(sample_times(expectation.deadline, sample_interval))
    readings = []
    previous = 0.0
    for elapsed in times:
        advance(elapsed - previous)
        readings.append(sample(elapsed))
        previous = elapsed
        verdict = judge(expectation, Observation(before, tuple(readings), sample_interval), diagnose)
        if verdict.status == "done":
            return verdict
    return verdict


@dataclass(frozen=True)
class RecentVerdict:
    recorded_at: float
    verdict: Verdict


def health_summary(recent: list[RecentVerdict], devices: tuple[str, ...], *,
                   now: float, max_age: float = 60.0) -> dict:
    if not math.isfinite(now) or not math.isfinite(max_age) or max_age <= 0:
        raise ValueError("health needs a finite clock and positive max_age")
    latest: dict[str, RecentVerdict] = {}
    for entry in recent:
        device = entry.verdict.expectation.device
        if device not in latest or entry.recorded_at >= latest[device].recorded_at:
            latest[device] = entry
    rows = []
    for device in devices:
        entry = latest.get(device)
        if entry is None or not 0 <= now - entry.recorded_at <= max_age:
            rows.append({"device": device, "status": "cannot_tell", "cause": "no_recent_verdict"})
        else:
            verdict = entry.verdict
            rows.append({"device": device, "status": verdict.status, "cause": verdict.cause})
    healthy = bool(rows) and all(row["status"] == "done" for row in rows)
    return {"status": "healthy" if healthy else "degraded", "devices": rows,
            "summary": "All requested devices completed recent commands." if healthy else
                       "Device completion is failed, uncertain, or not recently observed."}
