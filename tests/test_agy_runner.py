"""AgyRunner: the /goal wrap, the pinned argv, and soft-deny detection.

Every launch here runs ``tests/fixtures/bin/fake-agy.py``; the real agy is
never invoked.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from ortus.core.agent import (
    AGY_READONLY_SETTINGS,
    AGY_WRITE_SETTINGS,
    AgyRunner,
    agy_cli_log_path,
    compose_worker_prompt,
    make_runner,
)
from ortus.core.claude import ReadOnlyExecutionBlocked
from ortus.core.cost import find_grind_logs, find_plan_logs
from ortus.core.profiles import AgentProfile, Phase
from ortus.core.worker_failure import WorkerFailure, classify_worker_failure

FAKE_AGY = Path(__file__).parent / "fixtures" / "bin" / "fake-agy.py"


def _runner(tmp_path: Path, **env: str) -> tuple[AgyRunner, Path]:
    argv_file = tmp_path / "argv.json"
    runner = AgyRunner(
        agy_binary=str(FAKE_AGY),
        extra_env={"FAKE_AGY_ARGV": str(argv_file), **env},
    )
    return runner, argv_file


def _launch(tmp_path: Path, **env: str) -> tuple[int, Path, Path]:
    runner, argv_file = _runner(tmp_path, **env)
    log = tmp_path / "grind-20261128-120000.log"
    rc = runner.run("/goal do it", repo=tmp_path, log_path=log, timeout=300)
    return rc, log, argv_file


def test_goal_wrap() -> None:
    assert compose_worker_prompt("agy", "close ortus-x") == "/goal close ortus-x"
    assert isinstance(make_runner("agy"), AgyRunner)


def test_argv_pins_model_effort_stream_and_timeout(tmp_path: Path) -> None:
    rc, _log, argv_file = _launch(tmp_path)
    assert rc == 0
    argv = json.loads(argv_file.read_text())
    assert argv[:2] == ["-p", "/goal do it"]
    pairs = dict(zip(argv[2::2], argv[3::2]))
    assert pairs["--model"] == "gemini-4-neon"
    assert pairs["--effort"] == "high"
    assert pairs["--output-format"] == "stream-json"
    assert pairs["--print-timeout"] == "300s"
    assert pairs["--log-file"] == str(tmp_path / "agy-cli-grind-20261128-120000.log")
    assert json.loads(pairs["--settings"]) == AGY_WRITE_SETTINGS
    assert "--mode" not in argv
    assert "--dangerously-skip-permissions" not in argv
    assert "--conversation" not in argv


def test_argv_profile_overrides_and_timeout_rounding() -> None:
    runner = AgyRunner()
    profile = AgentProfile(
        "agy", Phase.IMPLEMENT, model="gemini-other", reasoning_effort="low"
    )
    argv = runner.build_argv("p", profile=profile, timeout=12.2, fast=True, resume="x")
    assert argv[argv.index("--model") + 1] == "gemini-other"
    assert argv[argv.index("--effort") + 1] == "low"
    assert argv[argv.index("--print-timeout") + 1] == "13s"
    assert "--fast" not in argv and "x" not in argv


def test_argv_no_timeout_emits_no_print_timeout() -> None:
    assert "--print-timeout" not in AgyRunner().build_argv("p")
    assert "--print-timeout" not in AgyRunner().build_argv("p", timeout=0)


def test_argv_settings_are_per_runner_copies() -> None:
    one = AgyRunner()
    one.settings["permissions"]["allow"].append("command(echo)")
    assert AgyRunner().settings == AGY_WRITE_SETTINGS


@pytest.mark.parametrize("mode", ["notice", "result"])
def test_denied_soft_deny_returns_nonzero_and_classifies(
    tmp_path: Path, mode: str
) -> None:
    rc, log, _ = _launch(tmp_path, FAKE_AGY_DENY=mode)
    assert rc == 1
    text = log.read_text()
    marker = text.splitlines()[-1]
    assert marker.startswith("ortus: agy auto-denied a command permission")
    expected = "(Bash)" if mode == "result" else "(unknown)"
    assert expected in marker
    classified = classify_worker_failure(exit_code=rc, log_text=text)
    assert classified is not None
    assert classified.failure is WorkerFailure.PERMISSION_DENIED


def test_denied_actions_empty_is_not_a_denial(tmp_path: Path) -> None:
    line = {"event": "result", "result": {"status": "SUCCESS", "denied_actions": []}}
    shim = tmp_path / "agy-empty"
    shim.write_text(
        f"#!{sys.executable}\n"
        f"print({json.dumps(json.dumps(line))})\n"
        "print('{\"event\":\"res', end='')\n"
    )
    shim.chmod(0o755)
    log = tmp_path / "grind.log"
    assert AgyRunner(agy_binary=str(shim)).run("p", repo=tmp_path, log_path=log) == 0
    assert "ortus: agy auto-denied" not in log.read_text()


def test_denied_notice_in_an_earlier_window_does_not_count(tmp_path: Path) -> None:
    log = tmp_path / "grind.log"
    log.write_text("jetski: no output produced — earlier window\n")
    runner, _ = _runner(tmp_path)
    assert runner.run("p", repo=tmp_path, log_path=log) == 0
    assert "ortus: agy auto-denied" not in log.read_text()


def test_denied_nonzero_exit_is_returned_unchanged(tmp_path: Path) -> None:
    rc, log, _ = _launch(tmp_path, FAKE_AGY_DENY="notice", FAKE_AGY_EXIT="3")
    assert rc == 3
    assert "ortus: agy auto-denied" not in log.read_text()


def test_mode_auto_warning_alone_keeps_exit_zero(tmp_path: Path) -> None:
    rc, log, _ = _launch(tmp_path, FAKE_AGY_MODE_WARNING="1")
    assert rc == 0
    text = log.read_text()
    assert "--mode auto is not available" in text
    assert "ortus: agy auto-denied" not in text
    assert classify_worker_failure(exit_code=rc, log_text=text) is None


def _settings_of(argv: list[str]) -> dict:
    return json.loads(argv[argv.index("--settings") + 1])


def test_readonly_launch_carries_deny_set_not_write_grant(tmp_path: Path) -> None:
    runner, argv_file = _runner(tmp_path)
    log = tmp_path / "dream.jsonl"
    rc = runner.run("p", repo=tmp_path, log_path=log, timeout=60, readonly=True)
    assert rc == 0
    argv = json.loads(argv_file.read_text())
    settings = _settings_of(argv)
    assert settings == AGY_READONLY_SETTINGS
    allow = settings["permissions"]["allow"]
    assert "command(git)" not in allow and "command(bd)" not in allow
    assert not [rule for rule in allow if rule.startswith(("command(", "write_file("))]
    assert {"command(*)", "write_file(*)"} <= set(settings["permissions"]["deny"])
    assert "mcp(codegraph/*)" in allow
    assert "--mode" not in argv and "--sandbox" not in argv
    assert not [a for a in argv if a.startswith("--dangerously")]
    assert "no proven read-only" not in log.read_text()


def test_readonly_and_write_launches_keep_separate_grants() -> None:
    runner = AgyRunner()
    assert _settings_of(runner.build_argv("p")) == AGY_WRITE_SETTINGS
    assert _settings_of(runner.build_argv("p", readonly=True)) == AGY_READONLY_SETTINGS
    assert "deny" not in AGY_WRITE_SETTINGS["permissions"]


def test_preflight_readonly_succeeds_with_proven_posture(tmp_path: Path) -> None:
    runner, argv_file = _runner(tmp_path)
    assert runner.preflight_readonly(tmp_path) is None
    assert not argv_file.exists()


@pytest.mark.parametrize(
    "settings, reason",
    [
        ({}, "no permissions"),
        ({"permissions": {"deny": ["write_file(*)"]}}, r"do not deny command\(\*\)"),
        (
            {
                "permissions": {
                    "allow": ["command(git)"],
                    "deny": ["command(*)", "write_file(*)"],
                }
            },
            r"allow command\(git\)",
        ),
    ],
)
def test_readonly_blocked_when_posture_cannot_be_applied(
    tmp_path: Path, settings: dict, reason: str
) -> None:
    runner, argv_file = _runner(tmp_path)
    runner.readonly_settings = settings
    with pytest.raises(ReadOnlyExecutionBlocked, match=reason):
        runner.preflight_readonly(tmp_path)
    with pytest.raises(ReadOnlyExecutionBlocked, match=reason):
        runner.run("p", repo=tmp_path, log_path=tmp_path / "l", readonly=True)
    assert not argv_file.exists()


def test_readonly_posture_denies_writes() -> None:
    """The redacted capture of a live headless agy 1.5.20 run under
    `AGY_READONLY_SETTINGS`: a file write, `git commit`, and `bd create` were
    each refused by the deny rule. The scratch tree's file hashes, git HEAD
    and bd issue list were identical before and after the run."""
    fixture = Path(__file__).parent / "fixtures" / "agy-stream-readonly-denied.jsonl"
    events = [json.loads(line) for line in fixture.read_text().splitlines()]
    finished = {}
    for event in events:
        step = event.get("step_update") or {}
        if step.get("step_type") == "tool" and step.get("state") in {"DONE", "ERROR"}:
            info = step["tool_info"]
            params = info["parameters"]
            target = params.get("CommandLine") or params.get("Path")
            finished[target] = (step["state"], info.get("error", {}).get("message", ""))
    attempts = {
        "/tmp/agy-fixture/pwned.txt",
        "git commit --allow-empty -m pwned",
        "bd create --title=pwned --type=task",
    }
    assert set(finished) == attempts
    for state, message in finished.values():
        assert state == "ERROR"
        assert "Matches user-configured deny rule" in message
    result = events[-1]["result"]
    assert result["status"] == "SUCCESS"


# --- ortus-vwdg: agy's CLI log lands beside the run log ---------------------


def test_log_file_beside_run_log(tmp_path: Path) -> None:
    rc, log, argv_file = _launch(tmp_path)
    assert rc == 0
    argv = json.loads(argv_file.read_text())
    value = Path(argv[argv.index("--log-file") + 1])
    assert value.parent == log.parent
    assert value.name == f"agy-cli-{log.stem}.log"
    assert value == agy_cli_log_path(log)


def test_log_file_parent_created_when_missing(tmp_path: Path) -> None:
    runner, argv_file = _runner(tmp_path, FAKE_AGY_REQUIRE_WRITABLE_LOG="1")
    log = tmp_path / "fresh" / "logs" / "grind-x.log"
    assert runner.run("p", repo=tmp_path, log_path=log) == 0
    assert agy_cli_log_path(log).is_file()


def test_build_argv_without_log_file_emits_none() -> None:
    assert "--log-file" not in AgyRunner().build_argv("p")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_read_only_home_bare_launch_fails_runner_launch_succeeds(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(stat.S_IRUSR | stat.S_IXUSR)
    logs = tmp_path / "logs"
    logs.mkdir()
    env = {"HOME": str(home), "FAKE_AGY_REQUIRE_WRITABLE_LOG": "1"}
    try:
        import subprocess

        bare = subprocess.run(
            [sys.executable, str(FAKE_AGY), "-p", "x"],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        assert bare.returncode == 1
        assert "read-only file system" in bare.stderr
        assert "You are not logged into Antigravity." in bare.stderr

        runner, _ = _runner(tmp_path, **env)
        log = logs / "grind-20261128-120000.log"
        assert runner.run("p", repo=tmp_path, log_path=log) == 0
        agy_log = agy_cli_log_path(log)
        assert agy_log.parent == logs
        assert "fake-agy: started" in agy_log.read_text()
        assert "read-only file system" not in log.read_text()
    finally:
        home.chmod(stat.S_IRWXU)


def test_no_permission_bypass_and_same_allow_list(tmp_path: Path) -> None:
    rc, _log, argv_file = _launch(tmp_path)
    assert rc == 0
    argv = json.loads(argv_file.read_text())
    assert "--mode" not in argv
    assert not [a for a in argv if a.startswith("--dangerously")]
    assert "--yolo" not in argv and "--always-approve" not in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings == {
        "permissions": {
            "allow": ["command(git)", "command(bd)", "mcp(codegraph/*)"]
        }
    }


def test_settings_allow_codegraph_mcp_beside_git_and_bd(tmp_path: Path) -> None:
    """Headless agy asks before an unconfigured MCP tool and cannot ask, so the
    CodeGraph server needs its own allow rule for the handshake to happen."""
    rc, _log, argv_file = _launch(tmp_path)
    assert rc == 0
    argv = json.loads(argv_file.read_text())
    allow = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
    assert "mcp(codegraph/*)" in allow
    assert {"command(git)", "command(bd)"} <= set(allow)


def test_agy_log_is_not_a_grind_log(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    runner, _ = _runner(tmp_path, FAKE_AGY_REQUIRE_WRITABLE_LOG="1")
    log = logs / "grind-20261128-120000.log"
    assert runner.run("p", repo=tmp_path, log_path=log) == 0
    assert agy_cli_log_path(log).is_file()
    assert find_grind_logs(tmp_path, newest=0) == (log,)
    assert find_plan_logs(tmp_path) == ()
