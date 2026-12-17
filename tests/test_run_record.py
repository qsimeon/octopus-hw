"""The run record: the orchestrator checks the deploy stage itself.

Regression cases come from the July local-model bench: qwen3:8b runs 1, 2
and 5 wrote connection.json with literal backslash-n escapes, the record
still said the run completed, and other runs said "initialize failed" with
no cause. Nothing here touches hardware.
"""

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
import time
from pathlib import Path

import pytest

import octopus.orchestrator as orch
from octopus import run_record
from octopus.run_record import check_record, finish_deploy, probe_mcp, read_connection

FIXTURES = Path(__file__).parent / "fixtures"
JULY_CONNECTION = FIXTURES / "connection_july_qwen3_8b_run1.json"
GOOD_CONNECTION = {"status": "ok", "url": "http://0.0.0.0:7777/mcp", "port": 7777,
                   "transport": "http", "deps_installed": [], "deps_failed": [],
                   "tool_count": 30}
LIVE_3 = {"url": "http://127.0.0.1:7777/mcp", "transport": "streamable-http", "live": True,
          "http_status": 200, "tools": 3, "tool_names": ["a", "b", "c"],
          "exception": None, "cause": None}
REFUSED = {"url": "http://127.0.0.1:7777/mcp", "transport": "streamable-http", "live": False,
           "http_status": None, "tools": None, "tool_names": [], "exception": "ConnectionRefusedError",
           "cause": "initialize request failed: ConnectError: All connection attempts failed"}


@pytest.fixture
def generated(tmp_path, monkeypatch):
    monkeypatch.setattr(orch, "GENERATED_DIR", tmp_path)
    monkeypatch.setattr(orch, "LOG_PATH", tmp_path / "octopus.log")
    monkeypatch.setattr(orch, "log", lambda *args: None)
    return tmp_path


def fake_agent(deploy_text, prompts=None, fail_on=None):
    """A stand-in coding agent that writes each stage's output file."""
    outputs = dict(orch.STAGES)

    def agent(prompt, config, log_path):
        stage = log_path.parent.name
        if prompts is not None:
            prompts.append((stage, prompt))
        if stage == fail_on:
            raise RuntimeError("agent crashed")
        log_path.write_text(f"{stage} attempt ran\n")
        out = log_path.parent / outputs[stage]
        out.write_text(deploy_text if stage == "deploy" else '{"status": "ok"}')
        return 0
    return agent


def probes(*answers):
    """A stub MCP probe that gives the answers in order, then repeats the last."""
    calls = []

    def probe(url, timeout=None):
        calls.append(url)
        return dict(answers[min(len(calls), len(answers)) - 1])
    probe.calls = calls
    return probe


def load_record(folder):
    return json.loads((folder / "run.json").read_text())


# --- the July failures ------------------------------------------------------

def test_july_escaped_connection_file_fails_the_run(generated, monkeypatch):
    probe = probes(LIVE_3)
    monkeypatch.setattr(run_record, "probe_mcp", probe)
    monkeypatch.setattr(orch, "run_agent", fake_agent(JULY_CONNECTION.read_text()))

    with pytest.raises(SystemExit) as exc:
        orch.run_pipeline({"deploy_live_wait_sec": 0}, 2, False, False, False)

    assert exc.value.code == 1
    record = load_record(generated)
    assert record["outcome"] == "failed" and record["failed_stage"] == "deploy"
    assert "literal \\n escapes" in record["cause"]
    assert [a["result"] for a in record["stages"]["deploy"]["attempts"]] == ["not_live"] * 2
    assert probe.calls == []          # nothing to probe: the file names no server
    assert not (generated / "deploy" / "connection.json").exists()
    assert (generated / "deploy" / "connection.agent.json").read_text() == JULY_CONNECTION.read_text()
    assert check_record(record) == []


def test_escaped_file_is_named_as_such():
    data, problem = read_connection(JULY_CONNECTION)
    assert data is None
    assert problem.startswith("connection.json is not JSON: it holds literal \\n escapes")
    assert "line 1 column 2" in problem


def test_refused_connection_names_its_cause():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    answer = probe_mcp(f"http://127.0.0.1:{port}/mcp", timeout=2)
    assert answer["live"] is False
    assert answer["exception"] == "ConnectionRefusedError"
    assert answer["cause"].startswith("initialize request failed: ConnectError")


class _EmptyRefusal(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(404)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_http_refusal_with_empty_body_names_its_cause():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EmptyRefusal)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        answer = probe_mcp(f"http://127.0.0.1:{server.server_port}/mcp", timeout=2)
    finally:
        server.shutdown()
    assert answer["live"] is False and answer["http_status"] == 404
    assert answer["cause"] == "initialize got HTTP 404 with an empty body"


def test_checker_rejects_the_july_record_shapes():
    run4 = {  # qwen3:8b run 4: "completed" with a failed stage and impossible times
        "record_version": 1, "outcome": "completed", "failed_stage": "identify",
        "cause": None, "wall_time_s": 1228.0,
        "stages": {
            "probe": {"ok": True, "attempts": [{"n": 1, "result": "success", "duration_s": 2882.2}]},
            "identify": {"ok": False, "attempts": [{"n": 1, "result": "output_missing",
                                                    "duration_s": 3290.2}]},
            "deploy": {"ok": True, "attempts": [{"n": 1, "result": "success", "duration_s": 550.4}]},
        },
        "deploy": {"ok": False, "cause": ""},
    }
    problems = " | ".join(check_record(run4))
    assert "more than the 1228.0 s wall time" in problems
    assert "a completed run names a failed_stage" in problems
    assert "a completed run has stage identify not ok" in problems
    assert "a completed run has no passing deploy check" in problems
    assert "a failed deploy check must give its cause" in problems


# --- the live server --------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_port(port, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"test server never listened on {port}")


def test_live_server_check_rewrites_connection_from_what_answered(tmp_path):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    port = _free_port()
    with open(deploy / "server.log", "w") as log:
        server = subprocess.Popen([sys.executable, str(FIXTURES / "mcp_two_tools.py"), str(port)],
                                  stdout=log, stderr=subprocess.STDOUT)
    try:
        (deploy / "server.pid").write_text(str(server.pid))
        agent_file = {**GOOD_CONNECTION, "url": f"http://0.0.0.0:{port}/mcp", "port": port}
        (deploy / "connection.json").write_text(json.dumps(agent_file))
        _wait_for_port(port)

        check = finish_deploy(deploy, wait_s=10)

        assert check["ok"] is True, check["cause"]
        assert check["probe"]["tools"] == 2
        assert check["agent_tool_count"] == 30     # the spec's example, copied
        assert check["server"]["running"] is True
        written = json.loads((deploy / "connection.json").read_text())
        assert written["tool_count"] == 2 and written["tools"] == ["add", "ping"]
        assert written["port"] == port and written["checked_by"] == "orchestrator"
        assert json.loads((deploy / "connection.agent.json").read_text())["tool_count"] == 30
    finally:
        server.terminate()
        server.wait(timeout=10)

    shutil.copy(deploy / "connection.agent.json", deploy / "connection.json")
    check = finish_deploy(deploy, wait_s=0)
    assert check["ok"] is False
    assert "did not answer: initialize request failed: ConnectError" in check["cause"]
    assert check["server"]["running"] is False
    assert check["server"]["problem"] == "server process is not running"
    assert any("two-tool server starting" in line for line in check["server_log_tail"])
    assert not (deploy / "connection.json").exists()


# --- the pipeline -----------------------------------------------------------

def test_completed_run_leaves_a_valid_record(generated, monkeypatch):
    monkeypatch.setattr(run_record, "probe_mcp", probes(LIVE_3))
    monkeypatch.setattr(orch, "run_agent", fake_agent(json.dumps(GOOD_CONNECTION)))

    orch.run_pipeline({"deploy_live_wait_sec": 0}, 2, False, False, False)

    record = load_record(generated)
    assert record["outcome"] == "completed" and check_record(record) == []
    assert record["deploy"]["probe"]["tools"] == 3
    written = json.loads((generated / "deploy" / "connection.json").read_text())
    assert written["tool_count"] == 3          # not the agent's 30
    assert run_record.main([str(generated / "run.json")]) == 0


def test_dead_server_is_retried_and_the_agent_is_told_why(generated, monkeypatch):
    prompts = []
    monkeypatch.setattr(run_record, "probe_mcp", probes(REFUSED, LIVE_3))
    monkeypatch.setattr(orch, "run_agent", fake_agent(json.dumps(GOOD_CONNECTION), prompts))

    orch.run_pipeline({"deploy_live_wait_sec": 0}, 3, False, False, False)

    record = load_record(generated)
    attempts = record["stages"]["deploy"]["attempts"]
    assert [a["result"] for a in attempts] == ["not_live", "success"]
    assert "ConnectError" in attempts[0]["cause"]
    retry_prompt = [p for stage, p in prompts if stage == "deploy"][1]
    assert "ConnectError: All connection attempts failed" in retry_prompt
    assert check_record(record) == []


def test_resume_reruns_deploy_when_its_server_is_down(generated, monkeypatch):
    prompts = []
    for stage, filename in orch.STAGES:
        (generated / stage).mkdir()
        (generated / stage / filename).write_text(json.dumps(GOOD_CONNECTION))
    monkeypatch.setattr(run_record, "probe_mcp", probes(REFUSED, LIVE_3))
    monkeypatch.setattr(orch, "run_agent", fake_agent(json.dumps(GOOD_CONNECTION), prompts))

    orch.run_pipeline({"deploy_live_wait_sec": 0}, 2, False, True, False)

    assert [stage for stage, _ in prompts] == ["deploy"]
    record = load_record(generated)
    assert all(record["stages"][s]["resumed"] for s in ("probe", "identify", "interface", "serve"))
    assert record["stages"]["deploy"]["resumed"] is False
    assert check_record(record) == []


def test_crash_leaves_a_record_that_says_the_run_did_not_finish(generated, monkeypatch):
    monkeypatch.setattr(orch, "run_agent", fake_agent("{}", fail_on="identify"))
    with pytest.raises(RuntimeError):
        orch.run_pipeline({}, 2, False, False, False)
    record = load_record(generated)
    assert record["outcome"] == "running"
    assert record["stages"]["probe"]["ok"] is True
    assert "the run did not finish (outcome is still running)" in check_record(record)
    assert run_record.main([str(generated / "run.json")]) == 1


# --- review findings ---------------------------------------------------------

@pytest.mark.parametrize("url", ["http://127.0.0.1:notaport/mcp", "http://[::1/mcp"])
def test_malformed_url_fails_the_attempt_without_crashing(generated, monkeypatch, url):
    monkeypatch.setattr(run_record, "probe_mcp", probes(LIVE_3))
    bad = json.dumps({**GOOD_CONNECTION, "url": url})
    monkeypatch.setattr(orch, "run_agent", fake_agent(bad))
    with pytest.raises(SystemExit):
        orch.run_pipeline({"deploy_live_wait_sec": 0}, 2, False, False, False)
    record = load_record(generated)
    assert record["outcome"] == "failed" and record["failed_stage"] == "deploy"
    assert "is malformed" in record["cause"]
    assert check_record(record) == []


def test_url_without_port_is_checked_at_the_declared_port(generated, monkeypatch):
    probe = probes(LIVE_3)
    monkeypatch.setattr(run_record, "probe_mcp", probe)
    no_port = json.dumps({**GOOD_CONNECTION, "url": "http://0.0.0.0/mcp", "port": 7781})
    monkeypatch.setattr(orch, "run_agent", fake_agent(no_port))
    orch.run_pipeline({"deploy_live_wait_sec": 0}, 1, False, False, False)
    assert probe.calls == ["http://127.0.0.1:7781/mcp"]
    written = json.loads((generated / "deploy" / "connection.json").read_text())
    assert written["url"] == "http://0.0.0.0:7781/mcp" and written["port"] == 7781


def test_checker_rejects_a_passing_deploy_without_a_live_server(generated, monkeypatch):
    monkeypatch.setattr(run_record, "probe_mcp", probes(LIVE_3))
    monkeypatch.setattr(orch, "run_agent", fake_agent(json.dumps(GOOD_CONNECTION)))
    orch.run_pipeline({"deploy_live_wait_sec": 0}, 1, False, False, False)
    record = load_record(generated)
    record["deploy"]["probe"]["live"] = False
    assert "the deploy check passed without a live server listing tools" in check_record(record)


def test_checker_requires_metadata_and_every_planned_stage(generated, monkeypatch):
    monkeypatch.setattr(run_record, "probe_mcp", probes(LIVE_3))
    monkeypatch.setattr(orch, "run_agent", fake_agent(json.dumps(GOOD_CONNECTION)))
    orch.run_pipeline({"deploy_live_wait_sec": 0}, 1, False, False, False)
    record = load_record(generated)
    for key in ("model", "finished_at"):
        record.pop(key)
    del record["stages"]["interface"]
    problems = check_record(record)
    assert "model is missing" in problems
    assert "a finished run has no finished_at" in problems
    assert "a completed run is missing planned stage interface" in problems


def test_reprobe_record_is_valid_with_its_two_stages(generated, monkeypatch):
    monkeypatch.setattr(orch, "run_agent", fake_agent("{}"))
    orch.run_pipeline({}, 1, False, False, False, stages=orch.STAGES[:2])
    record = json.loads((generated / "reprobe-run.json").read_text())
    assert record["planned_stages"] == ["probe", "identify"]
    assert record["outcome"] == "completed" and check_record(record) == []
    assert not (generated / "run.json").exists()


def test_server_check_cannot_overrun_the_stage_budget(generated, monkeypatch):
    clock = SimpleNamespace(now=0.0, time=lambda: clock.now, monotonic=lambda: clock.now)
    monkeypatch.setattr(orch, "time", clock)

    def slow_live(url, timeout=None):
        clock.now += 30          # the server answers, but only after the budget is gone
        return dict(LIVE_3)
    monkeypatch.setattr(run_record, "probe_mcp", slow_live)
    monkeypatch.setattr(orch, "run_agent", fake_agent(json.dumps(GOOD_CONNECTION)))

    with pytest.raises(SystemExit):
        orch.run_pipeline({"stage_budget_sec": 10, "deploy_live_wait_sec": 20}, 3, False, False, False)

    record = load_record(generated)
    assert record["failed_stage"] == "deploy"
    assert [a["result"] for a in record["stages"]["deploy"]["attempts"]] == ["budget_exhausted"]
    assert record["cause"] == "deploy exhausted its stage budget"
    assert not (generated / "deploy" / "connection.json").exists()
    assert check_record(record) == []


class _SlowStream(http.server.BaseHTTPRequestHandler):
    """Answers initialize over SSE and keeps the stream open; lists one tool."""
    hold_s = 12.0

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if "id" not in message:                      # a notification
            self.send_response(202)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        if message["method"] == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"],
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "slow-stream", "version": "1"}}
        else:
            result = {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("mcp-session-id", "s1")
        self.end_headers()
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        self.wfile.write(f"event: message\ndata: {json.dumps(reply)}\n\n".encode())
        self.wfile.flush()
        if message["method"] == "initialize":
            deadline = time.monotonic() + self.hold_s
            try:
                while time.monotonic() < deadline:   # keep the stream open
                    time.sleep(0.2)
                    self.wfile.write(b": still here\n\n")
                    self.wfile.flush()
            except OSError:
                pass

    def do_GET(self):
        self.send_response(405)
        self.send_header("content-length", "0")
        self.end_headers()

    do_DELETE = do_GET

    def log_message(self, *args):
        pass


class _Heartbeat(http.server.BaseHTTPRequestHandler):
    """Says 200 and streams comments forever without ever answering."""

    def do_POST(self):
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        try:
            while True:
                time.sleep(0.1)
                self.wfile.write(b": tick\n\n")
                self.wfile.flush()
        except OSError:
            pass

    def do_GET(self):
        self.send_response(405)
        self.send_header("content-length", "0")
        self.end_headers()

    do_DELETE = do_GET

    def log_message(self, *args):
        pass


def _serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_server_that_keeps_its_answer_stream_open_counts_as_live():
    server = _serve(_SlowStream)
    try:
        t0 = time.monotonic()
        answer = probe_mcp(f"http://127.0.0.1:{server.server_port}/mcp", timeout=8)
        elapsed = time.monotonic() - t0
    finally:
        server.shutdown()
    assert answer["live"] is True, answer["cause"]
    assert answer["tool_names"] == ["ping"]
    assert elapsed < 4                     # not held by the open stream


def test_probe_stops_at_its_time_limit_on_an_endless_stream():
    server = _serve(_Heartbeat)
    try:
        t0 = time.monotonic()
        answer = probe_mcp(f"http://127.0.0.1:{server.server_port}/mcp", timeout=1.5)
        elapsed = time.monotonic() - t0
    finally:
        server.shutdown()
    assert answer["live"] is False and answer["cause"]
    assert elapsed < 4


def test_unreadable_pid_does_not_overturn_a_live_server(tmp_path):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "connection.json").write_text(json.dumps(GOOD_CONNECTION))
    (deploy / "server.pid").write_text("9" * 25)
    check = finish_deploy(deploy, wait_s=0, probe=probes(LIVE_3))
    assert check["ok"] is True
    assert "cannot be checked" in check["server"]["problem"]
    (deploy / "connection.json").write_text(json.dumps(GOOD_CONNECTION))
    (deploy / "server.pid").write_text("0")
    check = finish_deploy(deploy, wait_s=0, probe=probes(LIVE_3))
    assert check["server"]["running"] is False
    assert check["server"]["problem"] == "server.pid 0 is not a process id"
    assert json.loads((deploy / "connection.json").read_text())["tool_count"] == 3
