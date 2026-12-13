"""Coordinator scheduling with no workers, live tracker or CodeGraph server."""

from itertools import permutations
from pathlib import Path
from typing import Any

import pytest

from ortus.core.bd import BdClient
from ortus.core.codegraph import CodeGraphAdapter, CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel.budget import CpuGate
from ortus.core.parallel.conflicts import Conflict, conflict_graph
from ortus.core.parallel.scheduler import (
    Decision,
    Eligibility,
    Reservations,
    read_queue,
    select_batch,
)
from ortus.core.parallel.scope import WorkScope
from ortus.core.parallel.state import Attempt, Claim, Run
from tests.test_readiness import ready_issue


def _candidate(key: str, priority: int = 1) -> Eligibility:
    return Eligibility({"id": key, "priority": priority}, "eligible")


def _reservations(*phases: str) -> Reservations:
    attempts = tuple(
        Attempt(str(epoch), "base", "workspace", epoch, phase)
        for epoch, phase in enumerate(phases, start=1)
    )
    claim = Claim("a", "actor", "revision", "digest", len(attempts) - 1, attempts)
    return Reservations.from_run(Run(1, "run", "repo", "main", ("grind",), (claim,)))


def test_caps() -> None:
    queue = [_candidate(key) for key in "abc"]
    empty = Reservations()
    first = select_batch(queue, {}, empty, jobs=4, tasks=1)
    assert first.dispatch == ("a",)
    assert first.reservations == _reservations("reserved")
    assert empty.active == frozenset()
    assert first.decisions[1:] == (Decision("b", "tasks"), Decision("c", "tasks"))

    for phase in ("reserved", "claimed", "launching", "running"):
        live = _reservations(phase)
        assert select_batch([], {}, live, jobs=4, tasks=1).waiting
        assert select_batch(queue, {}, live, jobs=4, tasks=1).waiting
        limited = select_batch(queue, {}, live, jobs=2, tasks=0)
        assert limited.dispatch == ("b",)
        assert limited.decisions[-1] == Decision("c", "jobs")

    for phase in ("handed_off", "preparing", "prepared", "publishing"):
        queued = _reservations(phase)
        assert select_batch(queue, {}, queued, jobs=4, tasks=1).waiting
        assert select_batch(queue, {}, queued, jobs=1, tasks=2).dispatch == ("b",)

    retry = _reservations("retried", "claimed")
    assert select_batch(queue, {}, retry, jobs=4, tasks=1).waiting
    assert select_batch(queue, {}, retry, jobs=4, tasks=2).dispatch == ("b",)
    done = select_batch(queue, {}, _reservations("retried", "confirmed"), jobs=4, tasks=1)
    assert not done.dispatch and not done.waiting
    for phase in ("parked", "unclaimed", "released"):
        assert select_batch(queue, {}, _reservations(phase), jobs=4, tasks=1).dispatch == ("b",)


def test_cpu_wait() -> None:
    queue = [_candidate(key) for key in "abc"]
    empty = Reservations()
    plain = select_batch(queue, {}, empty, jobs=2, tasks=0)
    assert select_batch(queue, {}, empty, jobs=2, tasks=0, cpu=None) == plain
    assert plain.dispatch == ("a", "b")
    assert plain.decisions[-1] == Decision("c", "jobs")

    roomy = select_batch(queue, {}, empty, jobs=2, tasks=0, cpu=CpuGate(4))
    assert roomy == plain

    full = select_batch(queue, {}, empty, jobs=2, tasks=0, cpu=CpuGate(0))
    assert not full.dispatch and not full.waiting
    assert full.decisions == (
        Decision("a", "cpu"), Decision("b", "cpu"), Decision("c", "cpu")
    )
    assert full.reservations == empty

    one = select_batch(queue, {}, empty, jobs=2, tasks=0, cpu=CpuGate(1))
    assert one.dispatch == ("a",)
    assert one.decisions[1:] == (Decision("b", "cpu"), Decision("c", "cpu"))

    refused = CpuGate(2, frozenset({"a"}))
    skipped = select_batch(queue, {}, empty, jobs=2, tasks=0, cpu=refused)
    assert skipped.decisions[0] == Decision("a", "cpu")
    assert skipped.dispatch == ("b", "c")

    # The task cap still reports first; a live worker still counts toward jobs.
    live = _reservations("running")
    capped = select_batch(queue, {}, live, jobs=2, tasks=1, cpu=CpuGate(0))
    assert capped.decisions == (Decision("b", "tasks"), Decision("c", "tasks"))
    waiting = select_batch(queue, {}, live, jobs=2, tasks=0, cpu=CpuGate(0))
    assert waiting.waiting
    assert waiting.decisions == (Decision("b", "cpu"), Decision("c", "cpu"))
    beside = select_batch(queue, {}, live, jobs=2, tasks=0, cpu=CpuGate(1))
    assert beside.dispatch == ("b",)
    assert beside.decisions[-1] == Decision("c", "jobs")


def test_fairness(tmp_path: Path) -> None:
    scopes = {
        "a": WorkScope(None, writes=frozenset({"first"})),
        "high": WorkScope(None, writes=frozenset({"first", "second"})),
        "backfill": WorkScope(None, writes=frozenset({"second"})),
        "other": WorkScope(None, writes=frozenset({"third"})),
        "solo": WorkScope("missing"),
    }
    edges = conflict_graph(
        GitClient(tmp_path), "base", scopes, adapter=CodeGraphAdapter(), mode=CodeGraphMode.OFF
    )
    queue = [_candidate("backfill"), _candidate("other"), _candidate("high", 0)]
    active = _reservations("handed_off")
    batch = select_batch(queue, edges, active, jobs=3, tasks=0)
    assert batch.decisions == (
        Decision("high", "conflict", "a", (Conflict("write", "first"),)),
        Decision("backfill", "fairness", "high", (Conflict("write", "second"),)),
        Decision("other", "dispatch"),
    )
    idle = _reservations("confirmed")
    assert select_batch(queue, edges, idle, jobs=3, tasks=0).dispatch == ("high", "other")
    queue = [_candidate("solo", 0), _candidate("other")]
    assert select_batch(queue, edges, active, jobs=3, tasks=0).waiting
    assert select_batch(queue, edges, idle, jobs=3, tasks=0).dispatch == ("solo",)


def test_determinism() -> None:
    queue = [_candidate("d", 0), _candidate("b"), _candidate("a"), _candidate("c")]
    evidence = (Conflict("exclusive", "db"),)
    edges = {("a", "b"): evidence, ("b", "c"): evidence}
    for order in permutations(queue):
        batch = select_batch(order, edges, Reservations(), jobs=4, tasks=0)
        assert batch.decisions == (
            Decision("d", "dispatch"),
            Decision("a", "dispatch"),
            Decision("b", "conflict", "a", evidence),
            Decision("c", "fairness", "b", evidence),
        )


def test_eligibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bd = BdClient(tmp_path)
    tool = tmp_path / "uv"
    tool.touch(mode=0o755)
    rows = {
        key: dict(ready_issue(key), title=key, priority=1, status="open")
        for key in ("ok", "excluded", "busy", "assigned", "bad", "tool", "epic", "blocked", "until")
    }
    rows["epic"]["issue_type"] = "epic"
    rows["ok"]["dependencies"] = [{"id": "epic", "dependency_type": "parent-child"}]
    rows["busy"]["status"] = "in_progress"
    rows["assigned"]["assignee"] = "other"
    rows["bad"]["design"] = ""
    rows["tool"]["acceptance_criteria"] = rows["tool"]["acceptance_criteria"].replace(
        "uv run pytest", "python -m pytest"
    )
    for key, kind in (("blocked", "blocks"), ("until", "until")):
        rows[key]["dependencies"] = [{"id": "busy", "dependency_type": kind, "status": "closed"}]

    def run(*args: str, parse_json: bool) -> tuple[str, Any]:
        assert parse_json
        if args[0] == "ready":
            assert args == ("ready", "--limit", "0", "--exclude-label", "human", "--json")
            return "", [{"id": key} for key in reversed(rows)]
        assert args[:-1] == ("show", "--json", "--")
        return "", [rows[args[-1]].copy()]

    monkeypatch.setattr(bd, "_run", run)
    with bd.snapshot():
        bd.show("excluded")
        rows["excluded"]["labels"] = ["human"]
        queue = read_queue(bd, path=str(tmp_path))
    assert [e.detail for e in queue if e.reason == "missing-program"] == ["python"]
    assert {entry.issue["id"]: entry.reason for entry in queue} == {
        "ok": "eligible",
        "excluded": "excluded",
        "busy": "unavailable",
        "assigned": "unavailable",
        "epic": "epic",
        "bad": "unready",
        "tool": "missing-program",
        "blocked": "blocked",
        "until": "blocked",
    }
    assert select_batch(queue, {}, Reservations(), jobs=4, tasks=0).dispatch == ("ok",)
    rows["busy"]["status"] = "closed"
    queue = read_queue(bd, path=str(tmp_path))
    assert select_batch(queue, {}, Reservations(), jobs=4, tasks=0).dispatch == (
        "blocked", "ok", "until"
    )
