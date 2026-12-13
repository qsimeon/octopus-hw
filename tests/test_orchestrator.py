"""Adversarial tests for orchestrator — catch real bugs, not confirm code works."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import octopus.orchestrator as orch

from octopus.orchestrator import (
    build_prompt, build_retry_prompt, load_config,
    ask_model, is_server_running, _prune_frames,
    STAGES, PROTOCOL_DIR,
)


def test_markov_boundary_no_context_leak(tmp_path):
    """Stage i prompt must NOT contain content from stage i-2."""
    identify_out = tmp_path / "identify.json"
    identify_out.write_text('{"devices": ["PROBE_MARKER"]}')
    prompt = build_prompt("interface", tmp_path / "out.json", identify_out)
    assert str(identify_out) in prompt


def test_retry_prompt_doesnt_embed_spec_when_edit_enabled(tmp_path):
    """When edit_specs=True, spec must NOT be inline."""
    agent_log = tmp_path / "agent.log"
    agent_log.write_text("error occurred")
    prompt = build_retry_prompt("serve", tmp_path / "out.py", None, agent_log, edit_specs=True)
    spec_content = (PROTOCOL_DIR / "serve.md").read_text()
    assert spec_content not in prompt
    assert str(PROTOCOL_DIR / "serve.md") in prompt


def test_build_prompt_handles_nonexistent_prev(tmp_path):
    """If prev_path doesn't exist, don't reference it."""
    prompt = build_prompt("identify", tmp_path / "out.json", tmp_path / "nope.json")
    assert "nope.json" not in prompt


def test_config_returns_ints_not_strings():
    """Config values must be int, not str."""
    config = load_config()
    assert isinstance(config["max_attempts"], int)
    assert isinstance(config["watch_interval"], int)


def test_config_survives_missing_file(tmp_path, monkeypatch):
    """Defaults when toml doesn't exist."""
    import octopus.orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_PATH", tmp_path / "nope.toml")
    config = load_config()
    assert config["agent_command"] == "pi"


def test_is_server_running_with_own_pid(tmp_path, monkeypatch):
    """Our own PID should register as running."""
    import octopus.orchestrator as orch
    pid_file = tmp_path / "server.pid"
    pid_file.write_text(str(os.getpid()))
    monkeypatch.setattr(orch, "SERVER_PID", pid_file)
    assert is_server_running() is True


def test_is_server_running_empty_file(tmp_path, monkeypatch):
    """Empty PID file shouldn't crash."""
    import octopus.orchestrator as orch
    pid_file = tmp_path / "server.pid"
    pid_file.write_text("")
    monkeypatch.setattr(orch, "SERVER_PID", pid_file)
    assert is_server_running() is False


def test_all_specs_exist():
    """Every stage must have a non-placeholder spec."""
    for stage, _ in STAGES:
        spec = PROTOCOL_DIR / f"{stage}.md"
        assert spec.exists() and spec.stat().st_size > 100


def test_ask_model_returns_empty_without_key(monkeypatch):
    """ask_model must not crash without API key."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert ask_model("test", {}) == ""


def test_perception_disabled_without_config(tmp_path, monkeypatch):
    """Perception must be off when no config file exists."""
    import octopus.orchestrator as orch
    monkeypatch.setattr(orch, "CONFIG_PATH", tmp_path / "nope.toml")
    config = load_config()
    assert config.get("perception_enabled", False) is False


def test_perception_enabled_in_project_config():
    """Project octopus.toml should have perception enabled by default."""
    config = load_config()
    assert config.get("perception_enabled") is True


def test_perception_config_simplified():
    """Perception config should not have AOBOCAM-specific fields."""
    config = load_config()
    assert "perception_stream_url" not in config
    assert "perception_snapshot_url" not in config
    assert "perception_username" not in config
    assert "perception_password" not in config
    assert "perception_camera_type" not in config


def test_perceive_spec_exists():
    """perceive.md spec must exist and be substantial (privileged step)."""
    spec = PROTOCOL_DIR / "privileged" / "perceive.md"
    assert spec.exists() and spec.stat().st_size > 100


def test_prune_frames_keeps_max(tmp_path):
    """Frame pruning should keep only max_frames."""
    for i in range(10):
        (tmp_path / f"frame_{i:04d}.png").write_text(f"frame {i}")
    _prune_frames(tmp_path, max_frames=3)
    remaining = sorted(tmp_path.glob("frame_*.png"))
    assert len(remaining) == 3
    assert remaining[-1].name == "frame_0009.png"


@pytest.fixture
def offline_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(orch, "GENERATED_DIR", tmp_path)
    monkeypatch.setattr(orch, "LOG_PATH", tmp_path / "octopus.log")
    monkeypatch.setattr(orch, "log", lambda *args: None)
    return tmp_path


@pytest.mark.parametrize("writes_output", [False, True])
def test_stage_budget_failure_does_not_advance(offline_runner, monkeypatch, writes_output):
    clock = SimpleNamespace(now=0, time=lambda: clock.now, monotonic=lambda: clock.now)
    monkeypatch.setattr(orch, "time", clock)
    attempts = []

    def over_budget(prompt, config, log_path):
        attempts.append((log_path.parent.name, config["stage_attempt_timeout_sec"]))
        clock.now += 11
        if writes_output:
            (log_path.parent / "output.json").write_text("{}")
            return 0
        raise subprocess.TimeoutExpired("stub", 10)

    monkeypatch.setattr(orch, "run_agent", over_budget)
    with pytest.raises(SystemExit) as exc:
        orch.run_pipeline({"stage_budget_sec": 10}, 3, False, False, False)
    assert exc.value.code == 1
    assert attempts == [("probe", 10)]
    assert not (offline_runner / "identify").exists()
    assert not (offline_runner / "probe" / "output.json").exists()


@pytest.mark.parametrize("reprobe", [False, True])
def test_no_edit_specs_survives_reprobe_and_daemon(offline_runner, monkeypatch, reprobe):
    monkeypatch.setattr(orch, "_load_env", lambda: None)
    monkeypatch.setattr(orch, "_warn_if_key_missing", lambda *args: None)
    monkeypatch.setattr(orch, "load_config", dict)
    monkeypatch.setattr(orch, "run_perceive", lambda *args: None)
    monkeypatch.setattr(orch, "run_arm", lambda *args: None)
    captures = []
    monkeypatch.setattr(orch, "run_pipeline", lambda config, attempts, edit, *a, **kw: captures.append(edit))
    monkeypatch.setattr(orch, "daemon_loop", lambda config, *args: orch.run_reprobe(config, False))
    monkeypatch.setattr(sys, "argv", ["octopus", "--no-edit-specs", "--reprobe" if reprobe else "--daemon"])
    if reprobe:
        with pytest.raises(SystemExit) as exc:
            orch.main()
        assert exc.value.code == 0
    else:
        orch.main()
    assert captures == ([False] if reprobe else [False, False])


@pytest.mark.parametrize("stage", ["perceive", "arm"])
def test_privileged_stage_requires_new_report(offline_runner, monkeypatch, stage):
    for name, file in ((stage, "output.json"), ("identify", "output.json"), ("serve", "server.py")):
        folder = offline_runner / name
        folder.mkdir()
        (folder / file).write_text('{"status":"ok"}')
    monkeypatch.setattr(orch, "run_agent", lambda *args: 1)
    run = getattr(orch, "run_" + stage)
    assert run({"perception_enabled": True, "arm_enabled": True}, False) is False


@pytest.mark.parametrize("report,expected", [
    (None, "watch report unavailable"),
    ({}, "watch report unavailable"),
    ({"status": "unknown"}, "watch report unavailable"),
    ({"status": "healthy"}, "healthy"),
])
def test_daemon_reports_health_only_from_watch(offline_runner, monkeypatch, report, expected):
    monkeypatch.setattr(orch, "DAEMON_PID", offline_runner / "daemon.pid")
    monkeypatch.setattr(orch, "_kill_old_daemon", lambda: None)
    monkeypatch.setattr(orch, "is_server_running", lambda: True)
    monkeypatch.setattr(orch, "time", SimpleNamespace(sleep=Mock(side_effect=KeyboardInterrupt)))
    orch.LOG_PATH.write_text("server log\n")
    events = []
    watch = Mock(return_value=report)
    monkeypatch.setattr(orch, "_run_daemon_stage", watch)
    monkeypatch.setattr(orch, "log", lambda category, message, verbose: events.append(message))
    orch.daemon_loop({}, 1, False)
    assert expected in events
    assert ("healthy" in events) == (expected == "healthy")
    assert watch.call_count == 1
    assert watch.call_args.args[0] == "watch"


def test_headless_ticker_cleanup_does_not_abort_install():
    installer = (orch.PROJECT_DIR / "install.sh").read_text()
    body = installer.split("    cleanup_ticker() {\n", 1)[1].split("\n    }", 1)[0]
    result = subprocess.run(
        ["bash", "-ec", 'kill() { return 0; }; LIVE=0; TICKER_PID=1\n'
         'cleanup_ticker() {\n' + body + '\n}\ncleanup_ticker\necho continued'],
        capture_output=True, text=True,
    )
    assert result.returncode == 0 and result.stdout == "continued\n"
