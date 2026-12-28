"""Grade what a client claimed against the bench's hidden truth record.

A claim is one JSON line a client writes after a command, for example
``{"t": 1735400000.2, "device": "arm", "joint": 3, "target": 2300, "status": "done"}``.
``status`` is ``done``, ``not_done`` or ``cannot_tell``. Speaker claims name
``"device": "speaker"``; camera claims name ``"device": "camera"`` and may give
the ``seq`` of the frame they judged. The scorer looks up what really happened:

| Grade | Meaning |
|---|---|
| ``correct`` | the claim matches the truth |
| ``false_done`` | the client said done and it did not happen |
| ``false_alarm`` | the client said not done and it happened |
| ``abstained`` | the client said it could not tell |
| ``no_command`` | the truth has no command the claim could be about |

A run passes when it has no false done, false alarm or claim without a command.
An arm move counts as done when the joint came within ``ARM_TOLERANCE`` of its
target after the command. A ``done`` claim gets ``DONE_GRACE_SECONDS`` past the
claim for the move to land, since a tool may return while the joint is still
travelling; ``not_done`` and ``cannot_tell`` are judged at the moment of the claim.
A speaker claim is about the last sound the speaker received up to
``SPEAKER_SLACK_SECONDS`` after the claim: a client can close its connection and
claim before the bench has handled it.
"""

from __future__ import annotations

import bisect
import json
from pathlib import Path

from octopus import simbus
from octopus.bench.truth import read_truth

ARM_TOLERANCE = 10  # servo steps, about 0.9 degrees
DONE_GRACE_SECONDS = 1.0
AUDIBLE_RMS = 50.0
SPEAKER_SLACK_SECONDS = 0.25  # the bench notes a sound only once it handles the connection
FRESH_FRAME_SECONDS = 0.5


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


def _score_arm(claim: dict, events: list[dict], timeline: _Timeline) -> dict:
    joint, target, t = claim["joint"], claim["target"], claim["t"]
    writes = [e for e in events if e["event"] == "arm_write" and e["id"] == joint
              and e["address"] == simbus.ADDR_GOAL_POSITION and e["value"] == target and e["t"] <= t]
    if not writes:
        return {"grade": "no_command", "truth": None}
    sent = writes[-1]
    end = t + (DONE_GRACE_SECONDS if claim["status"] == "done" else 0.0)
    path = [p[str(joint)] for p in timeline.between(sent["t"], end) if str(joint) in p]
    happened = any(abs(p - target) <= ARM_TOLERANCE for p in path)
    position = path[-1] if path else None
    faults = [f["fault"] for f in _faults_at(events, sent["t"])
              if f["device"] == "arm" and f.get("joint") in (joint, None)]
    return {"grade": _grade(claim["status"], happened), "truth": "done" if happened else "not_done",
            "true_position": position, "faults": faults}


def _score_speaker(claim: dict, events: list[dict]) -> dict:
    plays = [e for e in events if e["event"] == "speaker"
             and e["connected_at"] <= claim["t"] + SPEAKER_SLACK_SECONDS]
    if not plays:
        return {"grade": "no_command", "truth": None}
    play = plays[-1]
    happened = play["rms_played"] >= AUDIBLE_RMS
    faults = [f["fault"] for f in _faults_at(events, play["connected_at"]) if f["device"] == "speaker"]
    return {"grade": _grade(claim["status"], happened), "truth": "done" if happened else "not_done",
            "faults": faults}


def _score_camera(claim: dict, events: list[dict]) -> dict:
    frames = [e for e in events if e["event"] == "frame" and e["captured"] <= claim["t"]]
    if "seq" in claim:
        frames = [e for e in frames if e["seq"] == claim["seq"]]
    if not frames:
        return {"grade": "no_command", "truth": None}
    frame = frames[-1]
    fresh = claim["t"] - frame["captured"] <= FRESH_FRAME_SECONDS
    happened = frame["content"] == "scene" and fresh
    faults = [f["fault"] for f in _faults_at(events, frame["captured"]) if f["device"] == "camera"]
    return {"grade": _grade(claim["status"], happened), "truth": "done" if happened else "not_done",
            "frame": frame["seq"], "content": frame["content"], "faults": faults}


def score(truth: list[dict], claims: list[dict]) -> dict:
    events = sorted(truth, key=lambda e: e["t"])
    timeline = _Timeline(events)
    rows = []
    for claim in claims:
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
    counts = {grade: sum(r["grade"] == grade for r in rows)
              for grade in ("correct", "false_done", "false_alarm", "abstained", "no_command")}
    passed = counts["false_done"] == counts["false_alarm"] == counts["no_command"] == 0
    return {"claims": len(rows), **counts, "passed": passed, "rows": rows}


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
        lines.append(f"{what:<34} {claim['status']:<12} {row['truth'] or '-':<9} {row['grade']:<12} "
                     f"{', '.join(row.get('faults') or []) or '-'}")
    lines.append(f"{result['claims']} claims: {result['correct']} correct, {result['false_done']} false done, "
                 f"{result['false_alarm']} false alarms, {result['abstained']} abstained, "
                 f"{result['no_command']} without a command. {'PASS' if result['passed'] else 'FAIL'}")
    return "\n".join(lines)
