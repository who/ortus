"""The internal parallel run path through the CLI, behind the release gate."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from rich.text import Text
from typer.testing import CliRunner

from ortus.cli import app
from ortus.commands import grind
from ortus.core.parallel import preflight
from ortus.core.parallel import run as parallel_run
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.events import read_events
from ortus.core.parallel.pool import PoolResult
from ortus.core.parallel.recover_publish import RECOVERY_COMMAND
from ortus.core.parallel.run import ParallelOutcome, Services
from ortus.core.parallel.worker import WorkerEvent
from tests.parallel_support import git
from tests.test_parallel_pool import Workers, _integrator, _intake, _validate
from tests.test_parallel_restart import _claim, _freeze, _never, rig  # noqa: F401

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cli(rig, tmp_path, monkeypatch):  # noqa: F811
    """Route grind's parallel seam to controllable workers and tracker."""
    (rig.repo / ".beads").mkdir(exist_ok=True)
    monkeypatch.setenv("ORTUS_BACKEND", "claude")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("bd", "claude"):
        binary = bin_dir / name
        binary.write_text("#!/bin/sh\nexit 99\n")
        binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(grind, "_make_bd", lambda repo: rig.tracker)
    monkeypatch.setattr(
        grind, "_make_runner", lambda *a, **kw: pytest.fail("serial worker launch")
    )
    calls: list[str] = []

    def start(*args, **kwargs):
        # Recovery must already have rotated the epoch of an unfinished run.
        calls.append(f"start epoch={rig.run.coordinator}")

    monkeypatch.setattr(preflight, "check_start", start)
    state: dict[str, object] = {"calls": calls}

    def services(repo, bd, settings):
        assert bd is rig.tracker
        assert settings.codegraph.value == "off"

        def build(claims: ClaimManager, run_id: str, events) -> Services:
            assert run_id == rig.run_id
            calls.append("services")
            workers = Workers(rig, claims)
            workers.finish.update(state.get("finish", ("b", "e")))
            order: list[str] = []
            state["order"] = order
            integrate = state.get("integrate") or _integrator(rig, workers, order)
            if "poll" in state:
                workers.poll = state["poll"](workers)
            return Services(
                workers=workers,
                intake=_intake(rig),
                integrate=integrate,
                base_oid=lambda: git(rig.repo, "rev-parse", "HEAD"),
                recheck=_never,
                validate=_validate,
                interval=0.01,
            )

        return build

    monkeypatch.setattr(grind, "_parallel_services", services)

    def invoke(*args: str):
        result = CliRunner().invoke(
            app,
            ["grind", str(rig.repo), "--jobs", "2", "--codegraph", "off", *args],
            catch_exceptions=False,
        )
        return result, " ".join(Text.from_ansi(result.output).plain.split())

    state["invoke"] = invoke
    return state


def _unfinished(rig) -> str:  # noqa: F811
    """A frozen candidate 'b' left by a coordinator that died, plus new work 'e'."""
    attempt = _claim(rig, "b")
    _freeze(rig, attempt, arrival=1)
    rig.tracker.seed("e")
    return attempt


def test_seam(cli, rig, monkeypatch) -> None:  # noqa: F811
    _unfinished(rig)
    before = rig.run

    # The public gate is closed: nothing recovers, claims or launches.
    result, text = cli["invoke"]()
    assert result.exit_code == 1, text
    assert "requires recovery" in text and "disabled in this release" in text
    assert rig.run == before and cli["calls"] == []

    # A dry run never recovers, even behind an open gate.
    monkeypatch.setattr(parallel_run, "_RELEASED", True)
    result, text = cli["invoke"]("--dry-run")
    assert result.exit_code == 1 and "requires recovery" in text
    assert rig.run == before and cli["calls"] == []

    # Through the internal seam: recovery, then the clean probe, then the pool.
    result, text = cli["invoke"]()
    assert result.exit_code == 0, text
    assert cli["calls"] == ["services", "start epoch=1"]
    assert cli["order"] == ["b", "e"]
    run = rig.run
    assert not run.unfinished and run.coordinator == 1
    assert {c.issue_id: c.current.phase for c in run.claims} == {
        "b": "confirmed",
        "e": "confirmed",
    }
    assert rig.tracker.show("b")["status"] == "closed"
    assert "done (2 confirmed, 0 parked, 0 review, 0 pending, 0 deferred)" in text
    logs = sorted((rig.repo / "logs").glob("grind-*.log"))
    events = [e for log in logs for e in read_events(log)]
    actions = [e.action for e in events]
    assert actions.index("recovered") < actions.index("enqueue")
    assert {e.run for e in events} == {rig.run_id}
    assert all(e.epoch == 1 for e in events)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))


@pytest.mark.parametrize(
    ("outcome", "status", "count"),
    [
        ("confirmed", 0, "1 confirmed"),
        ("parked", 1, "1 parked"),
        ("pending", 1, "1 pending"),
        ("failure", 1, "1 parked"),
        ("interrupted", 1, "1 review"),
    ],
)
def test_exit(cli, rig, monkeypatch, outcome, status, count) -> None:  # noqa: F811
    attempt = _claim(rig, "b")
    _freeze(rig, attempt, arrival=1)
    monkeypatch.setattr(parallel_run, "_RELEASED", True)
    if outcome in ("parked", "pending"):

        async def integrate(receipt):
            return outcome

        cli["integrate"] = integrate
    elif outcome in ("failure", "interrupted"):
        rig.tracker.seed("e")
        cli["finish"] = ()

        def poll(workers):
            def exit_now(attempt_id):
                workers.live.pop(attempt_id)
                return WorkerEvent(attempt_id, outcome, f"worker {outcome}")

            return exit_now

        cli["poll"] = poll

    result, text = cli["invoke"]()
    assert result.exit_code == status, text
    assert count in text
    if status:
        assert f"recover with: {RECOVERY_COMMAND}" in text
        if outcome == "pending":
            assert "b: pending sync" in text
    else:
        assert "recover with" not in text


def test_exit_counts() -> None:
    """Every unresolved kind is counted on its own and each one fails the run."""
    clean = ParallelOutcome.combine(
        "r", None, PoolResult(("a", "b"), (), (), (), deferred=("c",))
    )
    assert clean.exit_code == 0
    assert clean.counts() == {
        "confirmed": 2, "parked": 0, "review": 0, "pending": 0, "deferred": 1,
    }
    assert RECOVERY_COMMAND in clean.report()
    for field in ("parked", "pending", "review"):
        kwargs = {"parked": (), "pending": (), "review": ()}
        kwargs[field] = ("x",)
        mixed = ParallelOutcome.combine(
            "r", None, PoolResult(("a",), kwargs["parked"], kwargs["pending"], kwargs["review"])
        )
        assert mixed.exit_code == 1
        assert mixed.counts()[field] == 1 and mixed.counts()["confirmed"] == 1
    interrupted = ParallelOutcome.combine(
        "r", None, PoolResult((), (), (), (), interrupted=True)
    )
    assert interrupted.exit_code == 1


def test_docs() -> None:
    guide = (_ROOT / "docs" / "parallel-grind.md").read_text(encoding="utf-8")
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    assert "(docs/parallel-grind.md)" in readme
    lowered = guide.lower()
    for phrase in (
        "disabled in this release",
        "linux",
        "macos",
        "one machine",
        "anthropic_api_key",
        "bwrap",
        "sandbox-exec",
        "unsupported modes",
        "--docker",
        "--condition",
        "stealth",
        "prototype",
        "--tasks",
        "--dry-run",
        "parallel_scope_v1",
        "scheduled alone",
        "logs/grind-",
        "parallel-event",
        "privacy",
        "redaction",
        "cleanup",
        "one retry",
        "human",
        "interruption and recovery",
    ):
        assert phrase in lowered, phrase
    assert RECOVERY_COMMAND in guide
    assert re.search(r"ortus grind \. --jobs \d", guide)
    # Every documented refusal is one the preflight actually raises.
    source = (_ROOT / "src/ortus/core/parallel/preflight.py").read_text()
    for flag in ("--condition", "--iterations", "--orphan-policy", "--docker"):
        assert flag in source and flag in guide
