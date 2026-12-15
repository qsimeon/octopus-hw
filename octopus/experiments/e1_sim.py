"""Run seeded command checks under injected simulator faults."""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import Counter
from pathlib import Path

from octopus import simbus
from octopus.arm_sense import SimArmAdapter
from octopus.body_sense import RecentVerdict, health_summary
from octopus.camera_sense import CAMERA_FAULTS, SimCamera, SimCameraAdapter

ARM_FAULTS = ("none", "torque_off", "torque_limit_zero", "blocked", "unplugged",
              "wrong_joint", "frozen_readback")


def _arm_trial(rng: random.Random, fault: str):
    bus = simbus.SimBus(torque_on_at_power_up=True)
    joint = rng.randint(2, 6)
    start = rng.randint(1200, 2800)
    for servo in bus.servos.values():
        servo.position = start
        servo.regs[simbus.ADDR_GOAL_POSITION] = start
    distance = rng.choice((-1, 1)) * rng.randint(60, 400)
    target = start + distance
    speed = rng.randint(300, 800)
    if fault != "none":
        stop = start + distance * rng.uniform(0.0, 0.6) if fault == "blocked" else None
        bus.inject(joint, fault, at=stop)
    verdict = SimArmAdapter(bus).move(joint, target, speed=speed, sample_interval=0.1)
    command = {"joint": joint, "target": target, "speed": speed}
    return command, verdict


def _camera_trial(rng: random.Random, fault: str):
    scene = rng.randint(0, 255)
    latency = rng.choice((0.05, 0.1, 0.15))
    camera = SimCamera(fault, scene, latency)
    return {"capture": True, "scene": scene, "latency": latency}, SimCameraAdapter(camera).capture()


def _label(verdict):
    return verdict.status if verdict.cause is None else f"{verdict.status}:{verdict.cause}"


def july_regression() -> dict:
    bus = simbus.SimBus(torque_on_at_power_up=True)
    adapter = SimArmAdapter(bus)
    recent = []
    now = 0.0
    for joint in (2, 3, 4):
        bus.inject(joint, "torque_limit_zero")
        verdict = adapter.move(joint, 2200, sample_interval=0.1)
        now += verdict.elapsed
        recent.append(RecentVerdict(now, verdict))
    return health_summary(recent, ("joint_2", "joint_3", "joint_4"), now=now)


def run_experiment(seed: int = 0, trials: int = 200) -> tuple[dict, list[dict]]:
    if trials <= 0:
        raise ValueError("trials must be positive (per condition)")
    rng = random.Random(seed)
    records = []
    conditions = []
    confusion = {}
    clean_alarms = clean_trials = 0
    for adapter, faults, trial in (("arm", ARM_FAULTS, _arm_trial),
                                   ("camera", CAMERA_FAULTS, _camera_trial)):
        for fault in faults:
            labels = Counter()
            elapsed = []
            for index in range(trials):
                command, verdict = trial(rng, fault)
                label = _label(verdict)
                labels[label] += 1
                elapsed.append(verdict.elapsed)
                records.append({"adapter": adapter, "fault": fault, "trial": index,
                                "command": command, "verdict": verdict.to_dict()})
            done = labels.get("done", 0)
            not_done = sum(count for label, count in labels.items() if label.startswith("not_done:"))
            uncertain = trials - done - not_done
            if fault == "none":
                clean_trials += trials
                clean_alarms += trials - done
            conditions.append({"adapter": adapter, "fault": fault, "trials": trials,
                               "done": done, "not_done": not_done, "cannot_tell": uncertain,
                               "detection_rate": (trials - done) / trials if fault != "none" else None,
                               "median_time_to_verdict_s": statistics.median(elapsed)})
            confusion[f"{adapter}/{fault}"] = dict(sorted(labels.items()))
    summary = {
        "seed": seed, "trials_per_condition": trials, "total_trials": len(records),
        "time_basis": "simulated seconds from command through last required readback",
        "detection_definition": "non-done verdict; cannot_tell counts as detection, not a diagnosed failure",
        "conditions": conditions, "confusion_matrix": confusion,
        "false_alarms": {"count": clean_alarms, "clean_trials": clean_trials,
                         "rate": clean_alarms / clean_trials},
        "median_time_to_verdict_s": statistics.median(
            record["verdict"]["elapsed"] for record in records),
        "july_health": july_regression(),
    }
    return summary, records


def markdown_table(summary: dict) -> str:
    lines = ["# E1 simulator results", "",
             f"Seed {summary['seed']}; {summary['trials_per_condition']} trials per condition; "
             f"{summary['total_trials']} commands. Times are simulated seconds, not wall-clock latency.", "",
             "Detection means a verdict other than done. Uncertainty is not a diagnosed failure.", "",
             "| Device | Injected fault | Done | Not done | Cannot tell | Detection | Median seconds |",
             "|---|---|---:|---:|---:|---:|---:|"]
    for row in summary["conditions"]:
        detection = "—" if row["detection_rate"] is None else f"{row['detection_rate']:.1%}"
        lines.append(f"| {row['adapter']} | {row['fault']} | {row['done']} | {row['not_done']} | "
                     f"{row['cannot_tell']} | {detection} | {row['median_time_to_verdict_s']:.2f} |")
    alarms = summary["false_alarms"]
    lines += ["", f"False alarms: {alarms['count']}/{alarms['clean_trials']} clean trials "
              f"({alarms['rate']:.1%}).", "", "## Confusion matrix", "",
              "| Injected condition | Returned verdict | Commands |", "|---|---|---:|"]
    for condition, counts in summary["confusion_matrix"].items():
        for label, count in counts.items():
            lines.append(f"| {condition} | {label} | {count} |")
    lines += ["", "## Three zeroed torque limits", "",
              f"Health: **{summary['july_health']['status']}**."]
    for device in summary["july_health"]["devices"]:
        lines.append(f"- {device['device']}: {device['status']} ({device['cause']}).")
    return "\n".join(lines) + "\n"


def write_results(directory: Path, summary: dict, records: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    with (directory / "trials.jsonl").open("w") as stream:
        for record in records:
            stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    (directory / "results.md").write_text(markdown_table(summary))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--trials", type=int, default=200, help="trials per injected condition")
    parser.add_argument("--output", type=Path, default=Path("results/e1-sim"))
    args = parser.parse_args(argv)
    if args.trials <= 0:
        parser.error("--trials must be positive")
    summary, records = run_experiment(args.seed, args.trials)
    write_results(args.output, summary, records)
    print(markdown_table(summary), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
