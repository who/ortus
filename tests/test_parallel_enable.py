"""Explicit ``--jobs`` above one is public; one job stays the serial grind.

These run the public ``ortus grind`` command. Only the parallel services and
tracker are injected, the same seam the wiring tests use; no test touches a
release flag, because there is none left to touch.
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ortus.cli import app
from ortus.commands import grind as grind_mod
from ortus.core.bd import BdError
from ortus.core.parallel import preflight
from ortus.core.parallel import run as parallel_run
from tests._fake_bd import FakeBdClient
from tests.test_grind import _bd_repo, _fake_sandbox, _squashed_console
from tests.test_grind_completion_contract import (
    _fake_claim_with_no_close_marker,
    _fake_ready_leaf,
    _isolate_home,
)
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_restart import rig  # noqa: F401
from tests.test_parallel_startup import _diagnostic_text, tracker  # noqa: F401
from tests.test_parallel_wire import _unfinished, cli  # noqa: F401

pytestmark = pytest.mark.integration


def test_public(cli, rig, monkeypatch) -> None:  # noqa: F811
    """AC-1: ``--jobs 2`` drives the real coordinator; the default stays one."""
    assert not hasattr(parallel_run, "_RELEASED")
    assert "release" not in inspect.signature(parallel_run.run_parallel).parameters
    assert inspect.signature(grind_mod.grind).parameters["jobs"].default == 1

    built: list[int] = []
    real = parallel_run.Coordinator

    def coordinator(*args, **kwargs):
        built.append(kwargs["jobs"])
        return real(*args, **kwargs)

    monkeypatch.setattr(parallel_run, "Coordinator", coordinator)
    _unfinished(rig)

    result, text = cli["invoke"]()

    assert result.exit_code == 0, text
    assert built == [2]
    assert cli["calls"] == ["services", "start epoch=1"]
    assert {c.issue_id: c.current.phase for c in rig.run.claims} == {
        "b": "confirmed",
        "e": "confirmed",
    }
    assert "done (2 confirmed, 0 parked, 0 review, 0 pending, 0 deferred)" in text


class _Recorder:
    """A serial worker that records its launch, then session-closes its claim."""

    extra_env: dict[str, str] = {}

    def __init__(self, fake: FakeBdClient) -> None:
        self.tracker = fake
        self.calls: list[dict[str, object]] = []

    def run(self, prompt: str, **kwargs: object) -> int:
        self.calls.append({"prompt": prompt, **kwargs})
        claimed = sorted(self.tracker.in_progress_ids())
        if claimed:
            issue_id = claimed[0]
        else:
            issue_id = next(
                row["id"]
                for row in self.tracker.list_ready()
                if row.get("issue_type") != "epic"
            )
            self.tracker.update_status(issue_id, "in_progress")
        self.tracker.close(issue_id, reason="worker closed")
        return 0


def _serial_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: list[str], resume: bool
) -> tuple[str, dict[str, object], str]:
    name = f"serial-{'resume' if resume else 'fresh'}-{len(jobs)}"
    repo = _bd_repo(tmp_path, name)
    fake = FakeBdClient(repo)
    monkeypatch.setattr(grind_mod, "_make_bd", lambda target: fake)
    if resume:
        issue_id = _fake_claim_with_no_close_marker(fake, "leftover", windows=None)
    else:
        issue_id = _fake_ready_leaf(fake, "fresh leaf")
    recorder = _Recorder(fake)
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: recorder)
    result = CliRunner().invoke(
        app,
        [
            "grind", str(repo), *jobs,
            "--backend", "claude",
            "--codegraph", "off",
            "--tasks", "1",
            "--idle-sleep", "0",
            "--worker-timeout", "37",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert fake.show(issue_id)["status"] == "closed"
    assert "1 landed this session" in _squashed_console(result)
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    prompt = str(call["prompt"]).replace(str(repo), "<repo>")
    return issue_id, call, prompt


@pytest.mark.parametrize("resume", [False, True])
def test_serial(tmp_path, monkeypatch, resume) -> None:
    """AC-2: omitted ``--jobs`` and ``--jobs 1`` run the identical serial loop."""
    _fake_sandbox(monkeypatch)
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(
        parallel_run, "run_parallel", lambda *a, **k: pytest.fail("parallel dispatch")
    )
    omitted = _serial_window(tmp_path, monkeypatch, [], resume)
    explicit = _serial_window(tmp_path, monkeypatch, ["--jobs", "1"], resume)

    for issue_id, call, prompt in (omitted, explicit):
        assert prompt.startswith("/goal ")
        assert call["timeout"] == 37
        assert "resume" not in call
    assert omitted[0] == explicit[0]
    assert omitted[2] == explicit[2]


@pytest.fixture
def startup(tmp_path, monkeypatch):
    """A clean main checkout whose bd and claude would fail if ever run."""
    with ParallelRig(tmp_path) as started:
        (started.repo / ".beads").mkdir()
        monkeypatch.setenv("ORTUS_BACKEND", "claude")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name in ("bd", "claude"):
            binary = bin_dir / name
            binary.write_text("#!/bin/sh\nexit 99\n")
            binary.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        yield started


@pytest.mark.parametrize(("args", "case", "diagnostic"), [
    (["--backend", "codex"], None, "unsupported backend"),
    (["--docker"], None, "--docker"),
    (["-c", "custom"], None, "--condition"),
    (["--prototype"], None, "full verification"),
    ([], "stealth", "stealth"),
    ([], "guards", "missing parallel guards"),
    ([], "isolation", "requires worker isolation"),
])
def test_fail_closed(
    startup, tracker, monkeypatch, args, case, diagnostic  # noqa: F811
) -> None:
    """AC-3: unsafe combinations stop before any claim, run record or worker."""
    repo = startup.repo
    isolation = Mock(return_value=case != "isolation")
    monkeypatch.setattr(preflight, "probe_isolation", isolation)
    monkeypatch.setattr(
        grind_mod,
        "_parallel_services",
        lambda *a, **k: lambda *b: pytest.fail("parallel services built"),
    )
    if case == "stealth":
        git(startup.repo, "config", "ortus.stealth", "true")
    if case == "guards":
        tracker.require_parallel_guards.side_effect = BdError(
            ["bd"], 1, "missing parallel guards"
        )
    before = startup.store.runs()

    result = CliRunner().invoke(
        app,
        ["grind", str(repo), "--jobs", "2", "--codegraph", "off", *args],
        catch_exceptions=False,
    )

    assert result.exit_code == 1, result.output
    assert diagnostic in _diagnostic_text(result.output), result.output
    assert startup.store.runs() == before
    assert not [c for c in tracker.method_calls if c[0] != "require_parallel_guards"]
    if case == "isolation":
        isolation.assert_called_once_with(repo)
