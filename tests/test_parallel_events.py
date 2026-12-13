"""Parallel coordinator events: correlation, honest predictions, quiet stderr."""

from pathlib import Path

import pytest

from ortus.core.cost import RunCost, SessionCost, UsageBuckets, parse_grind_log
from ortus.core.parallel.events import (
    EventLog,
    attempt_trail,
    outcome,
    pair_outcome,
    read_events,
    trial_metrics,
)

pytestmark = pytest.mark.fast


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _log(tmp_path: Path) -> tuple[EventLog, Path]:
    path = tmp_path / "logs" / "grind-20261212-000000.log"
    return EventLog(path, run="run-1", epoch=1, clock=Clock()), path


def test_correlation(tmp_path: Path) -> None:
    events, path = _log(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        "[2026-12-12 00:00:00] iter 1: spawning claude worker\n", encoding="utf-8"
    )
    # Same clock tick throughout: order must come from the sequence alone.
    events.wait("a", "a-1", base="abc", peer="b", resource="src/x.py",
                evidence="forecast", reason="shared path", started=10.0)
    events.emit("dispatch", issue="a", attempt="a-1", base="abc", started=25.0)
    events.emit("attempt-end", issue="a", attempt="a-1",
                log_ref="logs/workers/a-1.log", excerpt="token=hunter2 " + "x" * 900)
    events.emit("integrate", issue="a", attempt="a-1", base="abc",
                result="integrated", receipt="def456")
    events.emit("integrate", issue="b", attempt="b-1", result="parked",
                evidence="parked")

    parsed = read_events(path)
    assert [e.seq for e in parsed] == [1, 2, 3, 4, 5]
    trail = attempt_trail(parsed, "a", "a-1")
    assert [e.action for e in trail] == ["wait", "dispatch", "attempt-end", "integrate"]
    assert trail[0].reason == "shared path" and trail[0].base == "abc"
    assert trail[2].log_ref == "logs/workers/a-1.log"
    assert "hunter2" not in path.read_text(encoding="utf-8")
    assert len(trail[2].excerpt) <= 401
    assert outcome(parsed, "a", "a-1") == "integrated"
    assert trail[-1].receipt == "def456"

    # Serial parsing ignores the event lines.
    assert parse_grind_log(path).backend == "unknown"
    cost = RunCost(
        run_id="r", path=path, backend="claude",
        sessions=(SessionCost(run_id="r", backend="claude", issue_id="a",
                              usage=UsageBuckets(cost_usd=1.5)),),
    )
    metrics = trial_metrics(parsed, cost)
    assert metrics["waiting_seconds"] == {"a": 15.0}
    assert metrics["cost_usd"] == {"a": 1.5, "b": None}
    assert metrics["interventions"] == 1
    assert metrics["outcomes"]["integrated"] == 1
    assert metrics["outcomes"]["parked"] == 1


def test_predictions(tmp_path: Path) -> None:
    events, path = _log(tmp_path)
    events.wait("a", "a-1", peer="b", evidence="forecast", reason="shared symbol")
    events.emit("integrate", issue="b", attempt="b-1", result="integrated")
    events.emit("dispatch", issue="a", attempt="a-1")
    events.emit("integrate", issue="a", attempt="a-1", evidence="combined-failure",
                result="retried", reason="tests failed against main")
    events.emit("integrate", issue="c", attempt="c-1", peer="d",
                evidence="merge-conflict", result="retried")

    parsed = read_events(path)
    # Delayed pair: no concurrent result is invented from later failures.
    assert pair_outcome(parsed, "a", "b") == "unknown"
    assert outcome(parsed, "a", "a-1") == "retried"
    kinds = [e.evidence for e in parsed if e.issue == "a"]
    assert kinds == ["forecast", None, "combined-failure"]
    # An actual conflict between two issues is a distinct observed result.
    assert pair_outcome(parsed, "c", "d") == "merge-conflict"
    with pytest.raises(ValueError):
        events.emit("wait", issue="a", evidence="guess")


def test_progress(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    events, path = _log(tmp_path)
    for _ in range(3):
        events.wait("a", "a-1", peer="b", reason="shared path")
    events.wait("a", "a-1", resource="cpu", reason="cpu budget")
    events.phase("combined checks", expected_seconds=90, estimate="1-3 min")
    events.phase("reconcile", expected_seconds=1)
    events.emit("integrate", issue="a", attempt="a-1", result="integrated")
    events.emit("integrate", issue="b", attempt="b-1", result="pending")
    events.summary(read_events(path))

    captured = capsys.readouterr()
    assert captured.out == ""
    err = captured.err
    assert err.count("a waits on b: shared path") == 1
    assert "a waits for cpu: cpu budget" in err
    assert "combined checks (this typically takes 1-3 min)" in err
    assert "reconcile\n" in err and "reconcile (" not in err
    assert "done (1 integrated, 0 parked, 1 pending, 0 retried)" in err
