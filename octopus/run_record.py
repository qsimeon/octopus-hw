"""Run record: what one install run did, written by the orchestrator itself.

The coding agent writes the deploy stage's connection.json, and an agent can
get that file wrong: in July a local model wrote it as one escaped string
(literal backslash-n instead of line breaks) and copied the spec's example
tool count. The bench then reported "initialize failed" without saying why.
So the orchestrator does not take the agent's word. After the deploy stage it
reads connection.json, asks the MCP server it describes for its tools while
the server runs, and rewrites connection.json from what it observed. Every
pipeline run leaves _generated/run.json, and check_record() (or
`python -m octopus.run_record`) says whether that record is complete and
consistent.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

RECORD_VERSION = 1
LOG_TAIL_LINES = 40
ATTEMPT_RESULTS = {"success", "output_missing", "timeout", "not_live", "budget_exhausted"}
MCP_HEADERS = {"accept": "application/json, text/event-stream",
               "content-type": "application/json"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                         "clientInfo": {"name": "octopus-run-record", "version": "1"}}}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, data: dict) -> None:
    """Write through a temporary file so a crash never leaves half a record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# connection.json written by the agent
# ---------------------------------------------------------------------------

def read_connection(path: Path) -> tuple[dict | None, str | None]:
    """Parse the agent's connection.json. Return (data, None) or (None, problem)."""
    if not path.exists():
        return None, "connection.json missing"
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        return None, "connection.json is empty"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        where = f"{exc.msg} at line {exc.lineno} column {exc.colno}"
        if "\\n" in text and "\n" not in text.strip():
            return None, ("connection.json is not JSON: it holds literal \\n escapes "
                          f"instead of line breaks ({where})")
        return None, f"connection.json is not JSON: {where}"
    if not isinstance(data, dict):
        return None, "connection.json is not a JSON object"
    url, port = data.get("url"), data.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        return None, "connection.json has no valid port"
    if not isinstance(url, str):
        return None, "connection.json has no http url"
    try:
        parts = urlsplit(url)
        url_port = parts.port
    except ValueError as exc:
        return None, f"connection.json url {url!r} is malformed: {exc}"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None, f"connection.json url {url!r} is not an http url with a host"
    if url_port is not None and url_port != port:
        return None, f"connection.json url port {url_port} differs from port {port}"
    return data, None


def server_url(data: dict) -> str:
    """The agent's url with its declared port written out."""
    parts = urlsplit(data["url"])
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return urlunsplit(parts._replace(netloc=f"{host}:{data['port']}"))


def local_url(url: str) -> str:
    """A server bound to 0.0.0.0 is reached at 127.0.0.1 from the same machine."""
    parts = urlsplit(url)
    if parts.hostname in ("0.0.0.0", "::"):
        parts = parts._replace(netloc=f"127.0.0.1:{parts.port}")
    return urlunsplit(parts)


# ---------------------------------------------------------------------------
# MCP liveness
# ---------------------------------------------------------------------------

def describe(exc: BaseException) -> str:
    """Name an exception and what caused it, never an empty string.

    Wrapped exceptions often repeat their cause's message, so a repeated
    message is shown once and later links add only their type.
    """
    links, seen, last_text = [], set(), None
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(links) < 4:
        seen.add(id(current))
        name, text = type(current).__name__, str(current).strip()
        if text and text != last_text:
            links.append(f"{name}: {text}")
        elif not links or not links[-1].split(":")[0] == name:
            links.append(name)
        last_text = text or last_text
        if isinstance(current, BaseExceptionGroup) and current.exceptions:
            current = current.exceptions[0]
        else:
            current = current.__cause__ or current.__context__
    return " <- ".join(links)


def _root_name(exc: BaseException) -> str:
    current, seen = exc, set()
    while id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup) and current.exceptions:
            current = current.exceptions[0]
        elif current.__cause__ or current.__context__:
            current = current.__cause__ or current.__context__
        else:
            break
    return type(current).__name__


def probe_mcp(url: str, timeout: float = 10.0) -> dict:
    """Ask a streamable-HTTP MCP server to initialize, then list its tools.

    `timeout` bounds the whole probe. The first request is a plain initialize
    POST that reads only the status line, so a refusal keeps its HTTP status
    and body while a server that streams its answer is not waited on. The
    FastMCP client then initializes properly and lists the tools.
    """
    import httpx

    result = {"url": url, "transport": "streamable-http", "live": False,
              "http_status": None, "tools": None, "tool_names": [],
              "exception": None, "cause": None}
    t0 = time.monotonic()
    end = t0 + timeout

    def remaining() -> float:
        return max(0.1, end - time.monotonic())

    try:
        with httpx.stream("POST", url, json=INITIALIZE, headers=MCP_HEADERS,
                          timeout=remaining()) as resp:
            result["http_status"] = resp.status_code
            if resp.status_code != 200:
                body = b""
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) >= 2000 or time.monotonic() >= end:
                        break
                text = body.decode("utf-8", "replace").strip().replace("\n", " ")[-200:]
                result["cause"] = (f"initialize got HTTP {resp.status_code}"
                                   + (f": {text}" if text else " with an empty body"))
    except Exception as exc:
        result["exception"] = _root_name(exc)
        result["cause"] = f"initialize request failed: {describe(exc)}"
    if result["cause"]:
        result["seconds"] = round(time.monotonic() - t0, 2)
        return result

    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    async def list_tools():
        async with Client(StreamableHttpTransport(url), timeout=remaining()) as client:
            return await client.list_tools()

    try:
        tools = asyncio.run(asyncio.wait_for(list_tools(), remaining()))
    except Exception as exc:
        result["exception"] = _root_name(exc)
        result["cause"] = f"initialize answered but tools/list failed: {describe(exc)}"
    else:
        result.update(live=True, tools=len(tools), tool_names=sorted(t.name for t in tools))
    result["seconds"] = round(time.monotonic() - t0, 2)
    return result


# ---------------------------------------------------------------------------
# The deploy check
# ---------------------------------------------------------------------------

def server_state(deploy_dir: Path) -> dict:
    """Whether the server process named in server.pid runs, and for how long."""
    pid_path = deploy_dir / "server.pid"
    state = {"pid": None, "running": False, "pid_file_age_s": None, "problem": None}
    if not pid_path.exists():
        state["problem"] = "server.pid missing"
        return state
    state["pid_file_age_s"] = round(time.time() - pid_path.stat().st_mtime, 1)
    try:
        pid = int(pid_path.read_text().strip())
    except ValueError:
        state["problem"] = "server.pid is not a number"
        return state
    state["pid"] = pid
    if pid <= 0:  # 0 and negative ids name process groups, not one server
        state["problem"] = f"server.pid {pid} is not a process id"
        return state
    try:
        os.kill(pid, 0)
        state["running"] = True
    except ProcessLookupError:
        state["problem"] = "server process is not running"
    except PermissionError:
        state["running"] = True
    except (OverflowError, ValueError, OSError) as exc:
        state["problem"] = f"server.pid {pid} cannot be checked: {describe(exc)}"
    return state


def log_tail(path: Path, lines: int = LOG_TAIL_LINES) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:
        return []


def finish_deploy(deploy_dir: Path, *, wait_s: float = 20.0, probe_timeout: float = 10.0,
                  probe=None, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Check the deployed server and rewrite connection.json from what answered.

    Returns the deploy check. When the server does not answer, the agent's
    file is kept as connection.agent.json and connection.json is removed, so
    nothing downstream reads a connection that was never shown to work.
    """
    probe = probe or probe_mcp
    conn_path = deploy_dir / "connection.json"
    agent_copy = deploy_dir / "connection.agent.json"
    check = {"ok": False, "checked_at": utc_now(), "cause": None, "probe": None}
    data, problem = read_connection(conn_path)
    if problem:
        check["cause"] = problem
    else:
        url = local_url(server_url(data))
        deadline = clock() + wait_s
        while True:
            answer = probe(url, timeout=min(probe_timeout, max(1.0, deadline - clock())))
            if (answer["live"] and answer["tools"]) or clock() >= deadline:
                break
            sleep(min(1.0, max(0.0, deadline - clock())))
        check["probe"] = answer
        if not answer["live"]:
            check["cause"] = f"MCP server at {url} did not answer: {answer['cause']}"
        elif not answer["tools"]:
            check["cause"] = f"MCP server at {url} answered but serves 0 tools"
        else:
            check["ok"] = True
    check["server"] = server_state(deploy_dir)

    if conn_path.exists():
        os.replace(conn_path, agent_copy)
    if not check["ok"]:
        check["server_log_tail"] = log_tail(deploy_dir / "server.log")
        return check

    answer = check["probe"]
    _write_json(conn_path, {
        "status": "ok",
        "url": server_url(data),
        "port": data["port"],
        "transport": data.get("transport", "http"),
        "tool_count": answer["tools"],
        "tools": answer["tool_names"],
        "deps_installed": data.get("deps_installed", []),
        "deps_failed": data.get("deps_failed", []),
        "start_command": data.get("start_command", "bash _generated/deploy/start.sh"),
        "client_configs": data.get("client_configs", {}),
        "checked_by": "orchestrator",
        "checked_at": check["checked_at"],
    })
    if data.get("tool_count") not in (None, answer["tools"]):
        check["agent_tool_count"] = data.get("tool_count")
    return check


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

class RunRecord:
    """_generated/run.json, saved after every attempt so a crash leaves a record."""

    def __init__(self, path: Path, *, model: str, agent_command: str,
                 planned_stages: list[str], clock=time.monotonic):
        self.path, self.clock, self.t0 = path, clock, clock()
        self.current_stage: str | None = None   # where a failure would be charged
        self.cause: str | None = None            # why, if the run stops there
        self.data = {
            "record_version": RECORD_VERSION,
            "started_at": utc_now(), "finished_at": None,
            "model": model, "agent_command": agent_command,
            "planned_stages": list(planned_stages),
            "outcome": "running", "failed_stage": None, "cause": None,
            "wall_time_s": 0.0, "stages": {}, "deploy": None,
        }
        self.save()

    def stage(self, name: str) -> dict:
        return self.data["stages"].setdefault(
            name, {"ok": False, "resumed": False, "attempts": []})

    def attempt(self, name: str, result: str, duration_s: float,
                cause: str | None = None) -> None:
        entry = {"n": len(self.stage(name)["attempts"]) + 1, "result": result,
                 "duration_s": round(max(duration_s, 0.0), 2)}
        if cause:
            entry["cause"] = cause
        self.stage(name)["attempts"].append(entry)
        if result == "success":
            self.stage(name)["ok"] = True
        self.save()

    def resumed(self, name: str) -> None:
        self.stage(name).update(ok=True, resumed=True)
        self.save()

    def finish(self, outcome: str, failed_stage: str | None = None,
               cause: str | None = None) -> None:
        self.data.update(outcome=outcome, failed_stage=failed_stage, cause=cause,
                         finished_at=utc_now())
        self.save()

    def save(self) -> None:
        self.data["wall_time_s"] = round(self.clock() - self.t0, 2)
        _write_json(self.path, self.data)


def check_record(record: dict) -> list[str]:
    """Return every way the record is incomplete or contradicts itself."""
    problems = []
    if record.get("record_version") != RECORD_VERSION:
        problems.append(f"record_version is not {RECORD_VERSION}")
    for key in ("started_at", "model", "agent_command"):
        if not isinstance(record.get(key), str) or not record.get(key):
            problems.append(f"{key} is missing")
    planned = record.get("planned_stages")
    if not isinstance(planned, list) or not planned:
        problems.append("planned_stages is missing")
        planned = []
    outcome = record.get("outcome")
    if outcome in ("completed", "failed") and not record.get("finished_at"):
        problems.append("a finished run has no finished_at")
    if outcome == "running":
        problems.append("the run did not finish (outcome is still running)")
    elif outcome not in ("completed", "failed"):
        problems.append(f"unknown outcome {outcome!r}")
    wall = record.get("wall_time_s")
    if not isinstance(wall, (int, float)) or wall < 0:
        problems.append("wall_time_s is missing or negative")
        wall = None

    stages = record.get("stages") or {}
    if not stages:
        problems.append("no stages recorded")
    if planned and list(stages) != planned[:len(stages)]:
        problems.append(f"stages {list(stages)} do not follow the plan {planned}")
    total = 0.0
    for name, stage in stages.items():
        attempts = stage.get("attempts", [])
        for a in attempts:
            if a.get("result") not in ATTEMPT_RESULTS:
                problems.append(f"{name} attempt {a.get('n')} has unknown result {a.get('result')!r}")
            d = a.get("duration_s")
            if not isinstance(d, (int, float)) or d < 0:
                problems.append(f"{name} attempt {a.get('n')} has no duration")
            else:
                total += d
        succeeded = bool(attempts) and attempts[-1].get("result") == "success"
        if stage.get("ok") != (succeeded or bool(stage.get("resumed"))):
            problems.append(f"{name} ok={stage.get('ok')} contradicts its attempts")
    if wall is not None and total > wall + 1.0:
        problems.append(f"attempt durations add to {total:.1f} s, more than the "
                        f"{wall:.1f} s wall time")

    failed = record.get("failed_stage")
    deploy = record.get("deploy")
    if outcome == "failed":
        if failed not in stages:
            problems.append("a failed run must name a recorded failed_stage")
        elif stages[failed].get("ok"):
            problems.append(f"failed_stage {failed} is marked ok")
        if not record.get("cause"):
            problems.append("a failed run must give its cause")
        names = list(stages)
        if failed in names:
            for later in names[names.index(failed) + 1:]:
                problems.append(f"stage {later} ran after failed stage {failed}")
    if outcome == "completed":
        if failed is not None:
            problems.append("a completed run names a failed_stage")
        for name in planned:
            if name not in stages:
                problems.append(f"a completed run is missing planned stage {name}")
        for name, stage in stages.items():
            if not stage.get("ok"):
                problems.append(f"a completed run has stage {name} not ok")
        if "deploy" in stages and not (deploy and deploy.get("ok")):
            problems.append("a completed run has no passing deploy check")
    if deploy:
        probe = deploy.get("probe") or {}
        answered = probe.get("live") is True and isinstance(probe.get("tools"), int) \
            and probe["tools"] > 0
        if deploy.get("ok") and not answered:
            problems.append("the deploy check passed without a live server listing tools")
        if not deploy.get("ok") and not deploy.get("cause"):
            problems.append("a failed deploy check must give its cause")
    return problems


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else Path(__file__).resolve().parent.parent / "_generated" / "run.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"{path}: unreadable run record ({describe(exc)})")
        return 1
    problems = check_record(record)
    if problems:
        print(f"{path}: {len(problems)} problem(s)")
        for p in problems:
            print(f"  - {p}")
        return 1
    deploy = record.get("deploy") or {}
    tools = (deploy.get("probe") or {}).get("tools")
    print(f"{path}: valid; {record['outcome']} in {record['wall_time_s']} s"
          + (f", server listed {tools} tools" if tools else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
