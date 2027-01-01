"""Command line for the simulated bench.

    python -m octopus.bench up DIR [--seed N] [--scenario FILE] [--vm NAME]
    python -m octopus.bench inject DIR DEVICE FAULT [--joint N] [--value X]
    python -m octopus.bench clear DIR [DEVICE] [--joint N]
    python -m octopus.bench status DIR
    python -m octopus.bench score DIR CLAIMS [--json]
    python -m octopus.bench demo [--seed N] [--keep DIR] [--vm NAME]
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from octopus.bench.bench import FAULTS, Bench, send_control
from octopus.bench.score import format_report, score_files


def _up(args) -> int:
    scenario = json.loads(Path(args.scenario).read_text()) if args.scenario else None

    def leave(*_):  # a stop asked for while the bench starts: Bench.start undoes what it began
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, leave)
    bench = Bench(Path(args.dir), seed=args.seed, scenario=scenario, vm=args.vm).start()
    if args.vm is None:
        print(f"Bench running. Give Octopus only {bench.dev}")
        print(f"  arm        {bench.dev / 'ttyACM0'} -> {bench.arm.tty_name}")
        print(f"  camera     {bench.dev / 'camera0' / 'frame.pgm'}")
        print(f"  speaker    {bench.dev / 'speaker0.sock'}")
        print(f"  microphone {bench.dev / 'mic0.sock'}")
    else:
        from octopus.bench import guest

        print(f"Bench running. Its devices are in VM {args.vm}:")
        print(f"  arm        /dev/{bench.arm.tty_name} (USB {guest.ARM_VENDOR}:{guest.ARM_PRODUCT})")
        print(f"  camera     {bench.camera.device} ({guest.CAMERA_NAME})")
        print(f"  speaker    ALSA {guest.SPEAKER_PCM}, status {guest.STATUS_DIR / 'speaker0.json'}")
        print(f"  microphone ALSA {guest.MIC_PCM}")
    print(f"Hidden from Octopus: {bench.hidden} (truth record and fault injector)")
    print("Ctrl-C stops the bench.", flush=True)
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    try:
        stopped.wait()
    except KeyboardInterrupt:
        pass
    bench.stop()
    return 0


def _print(reply: dict) -> int:
    print(json.dumps(reply, indent=2))
    return 0 if reply.get("ok") else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m octopus.bench", description="The simulated bench.")
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="start a bench in DIR and run until stopped")
    up.add_argument("dir")
    up.add_argument("--seed", type=int, default=0)
    up.add_argument("--scenario", help="JSON file of timed faults")
    up.add_argument("--vm", help="put the devices in this Lima VM (see docs/bench.md)")
    inject = commands.add_parser("inject", help="inject a fault into a running bench")
    inject.add_argument("dir")
    inject.add_argument("device", choices=sorted(FAULTS))
    inject.add_argument("fault", choices=sorted({f for names in FAULTS.values() for f in names}))
    inject.add_argument("--joint", type=int)
    inject.add_argument("--value", type=float)
    clear = commands.add_parser("clear", help="clear faults on a running bench")
    clear.add_argument("dir")
    clear.add_argument("device", nargs="?", default="all")
    clear.add_argument("--joint", type=int)
    status = commands.add_parser("status", help="show active faults and true joint positions")
    status.add_argument("dir")
    grade = commands.add_parser("score", help="grade a claims file against the truth record")
    grade.add_argument("dir")
    grade.add_argument("claims")
    grade.add_argument("--json", action="store_true")
    demo = commands.add_parser("demo", help="run a trusting and a checking client and score both")
    demo.add_argument("--seed", type=int, default=0)
    demo.add_argument("--keep", help="bench folder to keep (default: a new folder in /tmp)")
    demo.add_argument("--vm", help="run the devices and both clients in this Lima VM")
    args = parser.parse_args(argv)

    if args.command == "up":
        return _up(args)
    if args.command == "inject":
        return _print(send_control(Path(args.dir), {"op": "inject", "device": args.device, "fault": args.fault,
                                                    "joint": args.joint, "value": args.value}))
    if args.command == "clear":
        return _print(send_control(Path(args.dir), {"op": "clear", "device": args.device, "joint": args.joint}))
    if args.command == "status":
        return _print(send_control(Path(args.dir), {"op": "status"}))
    if args.command == "score":
        result = score_files(Path(args.dir), Path(args.claims))
        print(json.dumps(result, indent=2) if args.json else format_report(result))
        return 0 if result["passed"] else 1
    from octopus.bench.demo import main as demo_main
    return demo_main(seed=args.seed, keep=Path(args.keep) if args.keep else None, vm=args.vm)


if __name__ == "__main__":
    sys.exit(main())
