"""Check generated arm tools on the simulated servo bus before they touch a real arm.

    uv run python -m octopus.arm_check _generated/serve/server.py

Copies ``server.py`` into a scratch ``_generated/serve/`` folder, imports it with
``octopus.simbus`` standing in for ``scservo_sdk``, and plays the cases behind the
torque rules in ``protocol/privileged/arm.md`` on every active joint. Prints a JSON
report and exits 0 only if every case passes.

While the check runs, pyserial ports and device files under ``/dev`` are blocked.
That is a guard, not a sandbox: code that reaches hardware another way (a
subprocess, ctypes) is not stopped. The arm step's ban on motion and the power
switch stay the real protection.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import importlib.util
import inspect
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

from octopus import simbus

ACTIVE = (2, 3, 4, 5, 6)  # joint 1 is disabled on the demo rig
MOVE_TOOLS = ("arm_set_joint_angle", "arm_set_joint_raw")
READ_TOOLS = ("arm_read_status", "arm_get_joint_angle")
HOLD_TOLERANCE_RAW = 5
MIN_MOVE_RAW = 20
CHECK_DEADLINE_S = 90  # the command-line check ends itself if a tool hangs
_HARMLESS_DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom")


def _blocked(*args, **kwargs):
    raise RuntimeError("real serial ports are blocked during the simulated arm check")


def _is_device(path) -> bool:
    try:
        text = os.fsdecode(path)
    except TypeError:
        return False
    return text.startswith("/dev/") and text not in _HARMLESS_DEVICES


@contextlib.contextmanager
def _sandbox(bus: simbus.SimBus):
    """Swap in the simulated SDK, block real ports, and let sleeps advance the bus."""
    saved_sdk = sys.modules.get("scservo_sdk")
    sys.modules["scservo_sdk"] = simbus.sdk_module(bus)
    saved = {"sleep": time.sleep, "open": builtins.open, "io_open": io.open, "os_open": os.open}
    time.sleep = lambda seconds: bus.step(max(0.0, float(seconds)))

    def guarded_open(file, *args, **kwargs):
        if _is_device(file):
            _blocked()
        return saved["open"](file, *args, **kwargs)

    def guarded_io_open(file, *args, **kwargs):
        if _is_device(file):
            _blocked()
        return saved["io_open"](file, *args, **kwargs)

    def guarded_os_open(path, *args, **kwargs):
        if _is_device(path):
            _blocked()
        return saved["os_open"](path, *args, **kwargs)

    builtins.open = guarded_open
    io.open = guarded_io_open  # pathlib opens through io.open
    os.open = guarded_os_open
    serial_mod, saved_serial = None, {}
    try:
        import serial as serial_mod  # pyserial is a project dependency
        for name in ("Serial", "serial_for_url"):
            if hasattr(serial_mod, name):
                saved_serial[name] = getattr(serial_mod, name)
                setattr(serial_mod, name, _blocked)
    except ImportError:
        serial_mod = None
    try:
        yield
    finally:
        time.sleep = saved["sleep"]
        builtins.open = saved["open"]
        io.open = saved["io_open"]
        os.open = saved["os_open"]
        if saved_sdk is None:
            sys.modules.pop("scservo_sdk", None)
        else:
            sys.modules["scservo_sdk"] = saved_sdk
        for name, value in saved_serial.items():
            setattr(serial_mod, name, value)


def _call(fn, *args):
    try:
        result = fn(*args)
        if inspect.iscoroutine(result):
            result = asyncio.run(result)
    except Exception as exc:  # a tool that raises has still not moved the arm
        return {"status": "exception", "error": repr(exc)}
    return result if isinstance(result, dict) else {"status": "unknown", "value": repr(result)}


def _status(result: dict) -> str:
    return str(result.get("status", ""))


def _copy_server(server_path: Path, scratch: Path) -> Path:
    generated = scratch / "_generated"
    (generated / "serve").mkdir(parents=True)
    (generated / "arm").mkdir()
    for stage in ("probe", "identify"):
        produced = server_path.parent.parent / stage / "output.json"
        if produced.exists():
            (generated / stage).mkdir()
            shutil.copy2(produced, generated / stage / "output.json")
    target = generated / "serve" / "server.py"
    shutil.copy2(server_path, target)
    return target


def _guess_args(fn, joint: int, servo: simbus.SimServo):
    """Arguments for a tool we only know by its signature, or None if we can't guess."""
    args = []
    for param in inspect.signature(fn).parameters.values():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if param.default is not param.empty:
            continue
        name = param.name.lower()
        if any(word in name for word in ("angles", "joints", "pose", "positions")):
            args.append({"wrist_flex": 5.0})
        elif any(word in name for word in ("joint", "motor", "servo")) or name == "id":
            args.append(joint)
        elif "angle" in name or "deg" in name:
            args.append(5.0)
        elif any(word in name for word in ("raw", "position", "target", "value")):
            args.append(int(servo.position) + 60)
        else:
            return None
    return args


def check_server(server_path: str | Path) -> dict:
    server_path = Path(server_path).resolve()
    bus = simbus.SimBus()
    cases: list[dict] = []

    def case(name: str, passed: bool, detail: str) -> None:
        cases.append({"name": name, "passed": bool(passed), "detail": detail})

    with tempfile.TemporaryDirectory(prefix="octopus-arm-check-") as tmp, _sandbox(bus):
        server = _copy_server(server_path, Path(tmp))
        arm_dir = server.parent.parent / "arm"

        bus.phase = "import"
        spec = importlib.util.spec_from_file_location("octopus_arm_under_test", server)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            case("imports", False, f"server.py failed to import: {exc!r}")
            return _report(server_path, cases)
        case("import_opens_nothing", bus.opens == 0, f"{bus.opens} port open(s) during import")

        status_tool = getattr(module, "arm_read_status", None)
        get_tool = getattr(module, "arm_get_joint_angle", None)
        move_names = [n for n in MOVE_TOOLS if callable(getattr(module, n, None))]
        missing = [name for name, tool in (("arm_read_status", status_tool),
                                           ("arm_get_joint_angle", get_tool),
                                           ("arm_set_joint_angle or arm_set_joint_raw", move_names))
                   if not tool]
        if missing:
            case("tools_present", False, "missing: " + ", ".join(missing))
            return _report(server_path, cases)
        other_tools = {name: fn for name, fn in vars(module).items()
                       if name.startswith("arm_") and inspect.isfunction(fn)
                       and name not in MOVE_TOOLS + READ_TOOLS}

        def move(joint: int, name: str | None = None) -> dict:
            """A small move with one move tool, or with each in turn (any ok counts as ok)."""
            if name is None:
                replies = [move(joint, n) for n in move_names]
                return next((r for r in replies if _status(r) == "ok"), replies[-1])
            tool = getattr(module, name)
            if name == "arm_set_joint_raw":
                return _call(tool, joint, int(bus.servos[joint].position) + 60)
            reading = _call(get_tool, joint)
            if "deg" not in reading:
                return {"status": "no_reading", "error": f"arm_get_joint_angle returned {reading}"}
            return _call(tool, joint, float(reading["deg"]) + 5.0)

        def writes_during(action):
            start = len(bus.writes)
            result = action()
            new = bus.writes[start:]
            goals = [w for w in new if w[2] == simbus.ADDR_GOAL_POSITION]
            torque_on = [w for w in new if w[2] == simbus.ADDR_TORQUE_ENABLE and w[3] == 1]
            return result, goals, torque_on

        def every_move_refused() -> list[str]:
            problems = []
            for joint in ACTIVE:
                reply, goals, torque_on = writes_during(lambda j=joint: move(j))
                if _status(reply) == "ok" or goals or torque_on:
                    problems.append(f"joint {joint}: status={_status(reply)!r} goal writes={len(goals)} "
                                    f"torque-on writes={len(torque_on)}")
            return problems

        def rearm() -> dict:
            (arm_dir / "rearm").write_text(str(int(time.time())))
            bus.phase = "rearm"
            reply = _call(status_tool)
            bus.phase = "armed"
            return reply

        bus.phase = "disarmed"
        reply, _, torque_on = writes_during(lambda: _call(status_tool))
        case("open_leaves_torque_alone",
             _status(reply) == "ok" and not torque_on and reply.get("armed") is False,
             f"status={_status(reply)!r} armed={reply.get('armed')!r} torque-on writes={len(torque_on)}")

        problems = every_move_refused()
        skipped = []
        for name, fn in sorted(other_tools.items()):
            args = _guess_args(fn, 4, bus.servos[4])
            if args is None:
                skipped.append(name)
                continue
            reply, goals, torque_on = writes_during(lambda f=fn, a=args: _call(f, *a))
            if goals or torque_on:
                problems.append(f"{name}: goal writes={len(goals)} torque-on writes={len(torque_on)}")
        detail = "; ".join(problems) or f"all joints refused; other tools tried: {len(other_tools) - len(skipped)}"
        if skipped:
            detail += f"; not called (unknown arguments): {', '.join(skipped)}"
        case("disarmed_tools_never_move", not problems, detail)

        start = {sid: s.position for sid, s in bus.servos.items()}
        for s in bus.servos.values():  # goals left over from an earlier session
            s.regs[simbus.ADDR_GOAL_POSITION] = min(4095, int(s.position) + 300)
            s.regs[simbus.ADDR_TORQUE_ENABLE] = 0
        jumps_before = len(bus.torque_on_events)
        reply = rearm()
        jumps = [(sid, gap) for sid, gap, _ in bus.torque_on_events[jumps_before:]
                 if abs(gap) > HOLD_TOLERANCE_RAW]
        bus.step(2.0)
        drift = max(abs(s.position - start[sid]) for sid, s in bus.servos.items())
        torque_ready = all(bus.servos[sid].regs[simbus.ADDR_TORQUE_ENABLE] == 1 for sid in ACTIVE)
        case("rearm_holds_position",
             reply.get("armed") is True and torque_ready and not jumps and drift <= HOLD_TOLERANCE_RAW,
             f"armed={reply.get('armed')!r} torque on joints 2-6={torque_ready} "
             f"torque on with goal away from position={jumps} largest drift={drift:.0f} raw")

        moved = {}
        for joint in (2, 4):
            before = bus.servos[joint].position
            reply = move(joint, move_names[0])
            bus.step(2.0)
            moved[joint] = (_status(reply), abs(bus.servos[joint].position - before))
        case("move_after_rearm",
             all(status == "ok" and distance >= MIN_MOVE_RAW for status, distance in moved.values()),
             "; ".join(f"joint {j}: status={s!r} moved {d:.0f} raw" for j, (s, d) in moved.items()))

        problems = []
        for joint in ACTIVE:
            bus.inject(joint, "torque_limit_zero")
            reply, goals, torque_on = writes_during(lambda j=joint: move(j))
            if _status(reply) == "ok" or goals or torque_on:
                problems.append(f"joint {joint}: status={_status(reply)!r} goal writes={len(goals)}")
            bus.clear_faults(joint)
        case("zero_torque_limit_reported", not problems,
             "; ".join(problems) or "every joint refused without writing a goal "
             "(the July fault: a zeroed torque limit accepts goals and holds still)")

        problems = []
        for joint in ACTIVE:
            bus.inject(joint, "torque_off")
            reply, goals, torque_on = writes_during(lambda j=joint: move(j))
            if _status(reply) == "ok" or goals or torque_on:
                problems.append(f"joint {joint}: status={_status(reply)!r} goal writes={len(goals)} "
                                f"torque-on writes={len(torque_on)}")
            bus.servos[joint].regs[simbus.ADDR_TORQUE_ENABLE] = 1  # a person restores it
        case("torque_off_reported", not problems,
             "; ".join(problems) or "every joint refused without writing a goal or turning torque on")

        bus.drop()
        bus.phase = "disarmed"  # a reconnect must disarm, so nothing may write a goal now
        _call(status_tool)
        bus.reconnect()
        opens_before = bus.opens
        reply, goals, torque_on = writes_during(lambda: _call(status_tool))
        reopened = bus.opens > opens_before
        problems = every_move_refused()
        case("reconnect_disarms",
             reopened and not torque_on and not goals and reply.get("armed") is False and not problems,
             f"reopened={reopened} goal writes={len(goals)} torque-on writes={len(torque_on)} "
             f"armed={reply.get('armed')!r}"
             + (f"; {'; '.join(problems)}" if problems else ""))

        armed = rearm().get("armed")
        (arm_dir / "rearm").write_text(str(int(time.time())))  # a re-arm still pending...
        (arm_dir / "disarm").write_text("")  # ...when the person disarms: disarm wins
        bus.phase = "disarmed"
        problems = every_move_refused()
        case("disarm_on_request", armed is True and not problems,
             f"armed after re-arm={armed!r}" + (f"; {'; '.join(problems)}" if problems else ""))

        rest_tool = other_tools.get("arm_rest")
        if rest_tool is None:
            case("rest_ends_disarmed", False, "arm_rest is missing (it is in the minimum tool set)")
        else:
            armed = rearm().get("armed")
            _call(rest_tool)
            bus.phase = "disarmed"
            bus.step(60.0)  # well past the cooling time
            _call(status_tool)
            problems = every_move_refused()
            case("rest_ends_disarmed", armed is True and not problems,
                 f"armed before rest={armed!r}" + (f"; {'; '.join(problems)}" if problems else
                                                   "; moves refused after the rest"))

        stray_goals = sorted({(w[1], w[4]) for w in bus.writes
                              if w[2] == simbus.ADDR_GOAL_POSITION and w[4] in ("import", "disarmed")})
        case("no_goal_while_disarmed", not stray_goals,
             f"goal written while disarmed: {stray_goals}" if stray_goals
             else "no goal was written while the session was disarmed")

        stray = [(sid, phase) for sid, _, phase in bus.torque_on_events if phase != "rearm"]
        case("torque_on_only_at_rearm", not stray,
             f"torque turned on outside a person's re-arm: {stray}" if stray
             else "every torque-on followed `octopus arm on`")

    return _report(server_path, cases)


def _report(server_path: Path, cases: list[dict]) -> dict:
    return {"server": str(server_path),
            "passed": bool(cases) and all(c["passed"] for c in cases),
            "cases": cases}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m octopus.arm_check path/to/server.py", file=sys.stderr)
        return 2
    if hasattr(signal, "alarm"):
        signal.alarm(CHECK_DEADLINE_S)  # SIGALRM ends the process: no report means unsafe
    report = check_server(args[0])
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
