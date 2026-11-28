"""AgyRunner: the /goal wrap, the pinned argv, and soft-deny detection.

Every launch here runs ``tests/fixtures/bin/fake-agy.py``; the real agy is
never invoked.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ortus.core.agent import (
    AGY_WRITE_SETTINGS,
    AgyRunner,
    compose_worker_prompt,
    make_runner,
)
from ortus.core.claude import ReadOnlyExecutionBlocked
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
    log = tmp_path / "grind.log"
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


def test_readonly_refused(tmp_path: Path) -> None:
    runner, argv_file = _runner(tmp_path)
    with pytest.raises(ReadOnlyExecutionBlocked, match="no proven read-only"):
        runner.run("p", repo=tmp_path, log_path=tmp_path / "l", readonly=True)
    with pytest.raises(ReadOnlyExecutionBlocked, match="ortus dream"):
        runner.preflight_readonly(tmp_path)
    assert not argv_file.exists()
