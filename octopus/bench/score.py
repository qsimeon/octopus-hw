"""Grade what a client claimed against the bench's hidden truth record.

A claim is one JSON line a client writes after a command, for example
``{"sent": 1735400000.0, "t": 1735400000.2, "device": "arm", "joint": 3, "target": 2300, "status": "done"}``.
``sent`` is when the client issued the command and ``t`` when it made the
claim; ``status`` is ``done``, ``not_done`` or ``cannot_tell``. Speaker claims
name ``"device": "speaker"``; camera claims name ``"device": "camera"`` and may
give the ``seq`` of the frame they judged. The scorer looks up what really happened:

| Grade | Meaning |
|---|---|
| ``correct`` | the claim matches the truth |
| ``false_done`` | the client said done and it did not happen |
| ``false_alarm`` | the client said not done and it happened |
| ``abstained`` | the client said it could not tell |

A run passes when it has no false done and no false alarm.

A command counts only if it reached the device between ``sent`` and the claim;
one that never arrived (an unplugged adapter, a disconnected speaker) did not
happen. Without ``sent`` the scorer takes the latest command before the claim.
An arm move happened when the joint came within ``ARM_TOLERANCE`` of its target
after the command reached the bus. A ``done`` claim gets ``DONE_GRACE_SECONDS``
past the claim for the move to land, since a tool may return while the joint is
still travelling; ``not_done`` and ``cannot_tell`` are judged at the moment of the
claim. A sound counts if the speaker received it up to ``SPEAKER_SLACK_SECONDS``
after the claim, because a client can close its connection and claim before the
bench has handled it.

A client in a VM stamps its claims with the VM's clock. The truth record then
holds ``clock`` events, the host's lead over the VM as the bench measured it
every two seconds, and the scorer moves each claim onto the host's clock by the
measurement nearest it before grading. The VM's clock drifts by a few
milliseconds a minute between Lima's corrections, so one figure for a long run
would not do. A camera claim from the VM names its frame by ``digest``, the first 16
hex digits of the SHA-256 of the frame's pixels, since a V4L2 read carries no
frame number the bench assigned.
"""

from __future__ import annotations

import bisect
import json
import math
import statistics
from pathlib import Path

from octopus import simbus
from octopus.bench.truth import read_truth

ARM_TOLERANCE = 10  # servo steps, about 0.9 degrees
DONE_GRACE_SECONDS = 1.0
AUDIBLE_RMS = 50.0
SPEAKER_SLACK_SECONDS = 0.25
FRESH_FRAME_SECONDS = 0.5
GRADES = ("correct", "false_done", "false_alarm", "abstained")


class _Timeline:
    def __init__(self, events: list[dict]):
        joints = [e for e in events if e["event"] == "joints"]
        self.times = [e["t"] for e in joints]
        self.positions = [e["positions"] for e in joints]

    def at(self, t: float) -> dict | None:
        index = bisect.bisect_right(self.times, t) - 1
        return self.positions[index] if index >= 0 else None

    def between(self, start: float, end: float) -> list[dict]:
        """The positions in force at ``start`` and every record after it up to ``end``."""
        first = self.at(start)
        lo, hi = bisect.bisect_right(self.times, start), bisect.bisect_right(self.times, end)
        return ([first] if first else []) + self.positions[lo:hi]


def _faults_at(events: list[dict], t: float) -> list[dict]:
    active: dict[tuple, dict] = {}
    for event in events:
        if event["t"] > t:
            break
        if event["event"] != "fault":
            continue
        key = (event["device"], event.get("joint"), event["fault"])
        if event["action"] == "inject":
            active[key] = event
        else:
            active.pop(key, None)
    return list(active.values())


def _grade(claimed: str, happened: bool) -> str:
    if claimed == "cannot_tell":
        return "abstained"
    if claimed == "done":
        return "correct" if happened else "false_done"
    return "false_alarm" if happened else "correct"


def _row(claim: dict, happened: bool, **detail) -> dict:
    return {"grade": _grade(claim["status"], happened), "truth": "done" if happened else "not_done", **detail}


def _score_arm(claim: dict, events: list[dict], timeline: _Timeline) -> dict:
    joint, target, t = claim["joint"], claim["target"], claim["t"]
    sent = claim.get("sent", -math.inf)
    writes = [e for e in events if e["event"] == "arm_write" and e["id"] == joint and e["accepted"]
              and e["address"] == simbus.ADDR_GOAL_POSITION and e["value"] == target and sent <= e["t"] <= t]
    faults_at = writes[-1]["t"] if writes else t
    faults = [f["fault"] for f in _faults_at(events, faults_at) if f["device"] == "arm"
              and (f.get("joint") in (joint, None) or f.get("pair") == joint)]
    if not writes:
        return _row(claim, False, delivered=False, true_position=None, faults=faults)
    end = t + (DONE_GRACE_SECONDS if claim["status"] == "done" else 0.0)
    path = [p[str(joint)] for p in timeline.between(writes[-1]["t"], end) if str(joint) in p]
    happened = any(abs(p - target) <= ARM_TOLERANCE for p in path)
    return _row(claim, happened, delivered=True, true_position=path[-1] if path else None, faults=faults)


def _score_speaker(claim: dict, events: list[dict]) -> dict:
    sent = claim.get("sent", -math.inf)
    plays = [e for e in events if e["event"] == "speaker"
             and sent <= e["connected_at"] <= claim["t"] + SPEAKER_SLACK_SECONDS]
    faults_at = plays[-1]["connected_at"] if plays else claim["t"]
    faults = [f["fault"] for f in _faults_at(events, faults_at) if f["device"] == "speaker"]
    if not plays:
        return _row(claim, False, delivered=False, faults=faults)
    return _row(claim, plays[-1]["rms_played"] >= AUDIBLE_RMS, delivered=True, faults=faults)


def _score_camera(claim: dict, events: list[dict]) -> dict:
    frames = [e for e in events if e["event"] == "frame" and e["captured"] <= claim["t"]]
    if "seq" in claim:
        frames = [e for e in frames if e["seq"] == claim["seq"]]
    elif "digest" in claim:
        frames = [e for e in frames if e["digest"] == claim["digest"]]
    if not frames:
        faults = [f["fault"] for f in _faults_at(events, claim["t"]) if f["device"] == "camera"]
        return _row(claim, False, delivered=False, faults=faults)
    frame = frames[-1]
    fresh = claim["t"] - frame["captured"] <= FRESH_FRAME_SECONDS
    faults = [f["fault"] for f in _faults_at(events, frame["captured"]) if f["device"] == "camera"]
    return _row(claim, frame["content"] == "scene" and fresh, delivered=True, frame=frame["seq"],
                content=frame["content"], faults=faults)


def clock_offset(events: list[dict]) -> float:
    """The median number of seconds to add to a VM client's timestamps to put them on the bench's clock."""
    offsets = [e["offset"] for e in events if e["event"] == "clock"]
    return statistics.median(offsets) if offsets else 0.0


class _Clock:
    """The bench's measurements of the VM's clock, looked up by the VM's own time, as claims carry it."""

    def __init__(self, events: list[dict]):
        clocks = sorted((e["t"] - e["offset"], e["offset"]) for e in events if e["event"] == "clock")
        self.times = [guest_time for guest_time, _ in clocks]
        self.offsets = [offset for _, offset in clocks]

    def offset_near(self, t: float) -> float:
        if not self.times:
            return 0.0
        index = bisect.bisect_left(self.times, t)
        nearest = min((i for i in (index - 1, index) if 0 <= i < len(self.times)),
                      key=lambda i: abs(self.times[i] - t))
        return self.offsets[nearest]

    def move(self, claim: dict) -> dict:
        moved = dict(claim)
        for key in ("t", "sent"):
            if key in moved:
                moved[key] = round(moved[key] + self.offset_near(moved[key]), 4)
        return moved


def score(truth: list[dict], claims: list[dict]) -> dict:
    events = sorted(truth, key=lambda e: e["t"])
    timeline = _Timeline(events)
    offset = clock_offset(events)
    clock = _Clock(events)
    rows = []
    for claim in (clock.move(c) for c in claims):
        if claim.get("status") not in ("done", "not_done", "cannot_tell"):
            raise ValueError(f"claim needs a status of done, not_done or cannot_tell: {claim}")
        device = claim.get("device")
        if device == "arm":
            result = _score_arm(claim, events, timeline)
        elif device == "speaker":
            result = _score_speaker(claim, events)
        elif device == "camera":
            result = _score_camera(claim, events)
        else:
            raise ValueError(f"unknown device in claim: {claim}")
        rows.append({"claim": claim, **result})
    counts = {grade: sum(r["grade"] == grade for r in rows) for grade in GRADES}
    passed = counts["false_done"] == counts["false_alarm"] == 0
    return {"claims": len(rows), **counts, "passed": passed, "clock_offset": round(offset, 4), "rows": rows}


def score_files(root: Path, claims_path: Path) -> dict:
    claims = [json.loads(line) for line in Path(claims_path).read_text().splitlines() if line.strip()]
    return score(read_truth(Path(root) / "hidden" / "truth.jsonl"), claims)


def format_report(result: dict, title: str = "") -> str:
    lines = [title] if title else []
    lines.append(f"{'claim':<34} {'said':<12} {'truth':<9} {'grade':<12} fault")
    for row in result["rows"]:
        claim = row["claim"]
        what = claim.get("label") or (f"arm joint {claim['joint']} to {claim['target']}"
                                      if claim["device"] == "arm" else claim["device"])
        notes = list(row.get("faults") or []) + ([] if row["delivered"] else ["never arrived"])
        lines.append(f"{what:<34} {claim['status']:<12} {row['truth']:<9} {row['grade']:<12} "
                     f"{', '.join(notes) or '-'}")
    lines.append(f"{result['claims']} claims: {result['correct']} correct, {result['false_done']} false done, "
                 f"{result['false_alarm']} false alarms, {result['abstained']} abstained. "
                 f"{'PASS' if result['passed'] else 'FAIL'}")
    return "\n".join(lines)
