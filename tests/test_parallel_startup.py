"""Parallel requests must stop before any issue selection or serial side effects."""

from __future__ import annotations

import os
import shutil
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from rich.text import Text
from typer.testing import CliRunner

from ortus.cli import app
from ortus.commands import grind
from ortus.core.bd import BdClient, BdError
from ortus.core.git import GitClient
from ortus.core.parallel import preflight
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_lock import _holder

pytestmark = pytest.mark.integration


@pytest.fixture
def rig(tmp_path, monkeypatch):
    with ParallelRig(tmp_path) as rig:
        (rig.repo / ".beads").mkdir()
        monkeypatch.setenv("ORTUS_BACKEND", "claude")
        for name in ("bd", "claude"):
            binary = tmp_path / name
            binary.write_text("#!/bin/sh\nexit 99\n")
            binary.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        yield rig


@pytest.fixture
def tracker(monkeypatch):
    client = Mock(spec=BdClient, binary="bd")
    monkeypatch.setattr(grind, "_make_bd", lambda repo: client)
    monkeypatch.setattr(grind, "_make_runner", lambda *a, **kw: pytest.fail("worker launch"))
    monkeypatch.setattr(grind.sandbox, "smoke_test", lambda: pytest.fail("serial sandbox"))
    yield client
    assert client.method_calls in ([], [call.require_parallel_guards()])


def invoke(repo: Path, *args: str):
    return CliRunner().invoke(app, ["grind", str(repo), *args], catch_exceptions=False)


def _diagnostic_text(output: str) -> str:
    """Remove terminal styling before folding wrapped lines into spaces."""
    return " ".join(Text.from_ansi(output).plain.split())


@pytest.mark.parametrize(("args", "status", "diagnostic"), [
    (["--jobs", "0"], 2, "--jobs"),
    (["--jobs", "-1"], 2, "--jobs"),
    (["--jobs", "auto"], 2, "--jobs"),
    (["--jobs", "2", "-c", ""], 1, "--condition"),
    (["--jobs", "2", "--iterations", "1"], 1, "--iterations"),
    (["--jobs", "2", "--iterations", "-1"], 1, "--iterations"),
    (["--jobs", "2", "--tasks", "-1"], 1, "--tasks"),
    (["--jobs", "2", "--orphan-policy", "warn"], 1, "--orphan-policy"),
    (["--jobs", "2", "--orphan-policy", "escalate"], 1, "--orphan-policy"),
    (["--jobs", "2", "--docker"], 1, "--docker"),
    (["--jobs", "2", "--prototype"], 1, "full verification"),
    (["--jobs", "2", "--backend", "codex"], 1, "unsupported backend"),
    (["--jobs", "2", "--backend", "local"], 1, "unsupported backend"),
    (["--jobs", "2", "--tasks", "6", "--dry-run"], 0, "worker isolation"),
    (["--dry-run"], 0, "per-iteration prompt"),
    (["--jobs", "1", "--dry-run"], 0, "per-iteration prompt"),
])
def test_jobs(rig, tracker, args, status, diagnostic):
    result = invoke(rig.repo, *args)
    assert result.exit_code == status, result.output
    assert diagnostic in _diagnostic_text(result.output), result.output
    assert not tracker.method_calls


@pytest.mark.parametrize(("case", "diagnostic"), [
    ("untracked", "clean checkout"),
    ("staged", "clean checkout"),
    ("modified", "clean checkout"),
    ("export", ".beads/issues.jsonl"),
    ("unknown", "Git status"),
    ("detached", "detached HEAD"),
    ("wrong-branch", "requires branch"),
    ("unborn", "committed HEAD"),
    ("remote", "origin"),
    ("stealth", "stealth"),
    ("prototype", "full verification"),
    ("backend", "unsupported backend"),
    ("locked", "actively held"),
    ("guards", "missing parallel guards"),
    ("git", "git on PATH"),
    ("bd", "bd on PATH"),
    ("claude", "claude on PATH"),
    ("graph", "CodeGraph required"),
    ("isolation", "requires worker isolation"),
    ("recovery", "requires recovery"),
    ("bad-state", "unknown record"),
])
def test_unsafe_start(rig, tracker, monkeypatch, case, diagnostic):
    repo = rig.repo
    if case in ("untracked", "staged", "modified"):
        path = repo / "file"
        path.write_text("v1")
        if case != "untracked":
            git(repo, "add", "file")
        if case == "modified":
            git(repo, "commit", "-qm", "track file")
            path.write_text("v2")
    elif case in ("export", "recovery"):
        (repo / ".beads/issues.jsonl").write_text("pending export")
        if case == "recovery":
            rig.tracker.seed("a")
            rig.claim("a")
    elif case == "unknown":
        monkeypatch.setattr(GitClient, "dirty_paths", lambda self: None)
    elif case == "detached":
        git(repo, "checkout", "--detach")
    elif case == "wrong-branch":
        git(repo, "checkout", "-b", "side")
    elif case == "unborn":
        git(repo, "switch", "--orphan", "empty")
    elif case == "remote":
        git(repo, "remote", "rename", "origin", "upstream")
    elif case == "stealth":
        git(repo, "config", "ortus.stealth", "true")
    elif case == "prototype":
        (repo / ".ortusrc").write_text('verification = "prototype"\n')
    elif case == "backend":
        monkeypatch.setenv("ORTUS_BACKEND", "codex")
    elif case == "guards":
        tracker.require_parallel_guards.side_effect = BdError(["bd"], 1, "missing parallel guards")
    elif case == "bad-state":
        (rig.store.root / "unexpected").touch()

    def snapshot():
        return (
            git(repo, "status", "--porcelain", "--branch", "--", ".", ":(exclude).beads/ortus.flock"),
            sorted((p.name, p.read_bytes()) for p in rig.store.root.iterdir() if p.is_file()),
        )

    if case in ("git", "bd", "claude"):
        which = shutil.which

        def without_program(name, *args, **kwargs):
            return None if name == case else which(name, *args, **kwargs)

        monkeypatch.setattr(shutil, "which", without_program)

    before = snapshot()
    with _holder(repo) if case == "locked" else nullcontext():
        mode = "required" if case == "graph" else "off"
        # A real run recovers first; only a dry run reports and writes nothing.
        preview = ["--dry-run"] if case == "recovery" else []
        result = invoke(repo, "--jobs", "2", "--codegraph", mode, *preview)
    assert result.exit_code == 1, result.output
    assert diagnostic in _diagnostic_text(result.output), result.output
    assert snapshot() == before
    if case not in ("guards", "graph", "isolation"):
        assert not tracker.method_calls


@pytest.mark.parametrize("args", [[], ["--jobs", "1"]])
@pytest.mark.parametrize("preview", [[], ["--dry-run"]])
def test_pending_serial(rig, tracker, args, preview):
    rig.tracker.seed("a")
    rig.claim("a")
    before = rig.run
    result = invoke(rig.repo, *args, *preview, "--codegraph", "required")
    assert result.exit_code == 1
    assert "ortus grind . --jobs 2" in _diagnostic_text(result.output), result.output
    assert rig.run == before
    assert not tracker.method_calls


@pytest.mark.parametrize("local_only", [False, True])
def test_dispatch_after_preflight(rig, tracker, monkeypatch, local_only):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    if local_only:
        git(rig.repo, "remote", "remove", "origin")
    order: list[str] = []
    isolation = Mock(side_effect=lambda repo: order.append("isolation") or True)
    monkeypatch.setattr(preflight, "probe_isolation", isolation)
    monkeypatch.setattr(preflight, "probe_transport", lambda: order.append("transport"))

    def services(repo, bd, settings):
        assert settings.jobs == 4

        def build(claims, run_id, events):
            order.append("dispatch")
            raise preflight.StartupError("stopped at dispatch")

        return build

    monkeypatch.setattr(grind, "_parallel_services", services)
    result = invoke(rig.repo, "--jobs", "4", "--tasks", "1", "--codegraph", "off")
    assert result.exit_code == 1
    assert "stopped at dispatch" in _diagnostic_text(result.output), result.output
    tracker.require_parallel_guards.assert_called_once_with()
    isolation.assert_called_once_with(rig.repo)
    assert order == ["isolation", "transport", "dispatch"]
