"""One fresh attempt for a conflict or regression; everything else parks."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from ortus.core.bd import BdError
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.pool import Coordinator
from ortus.core.parallel.prepare import Preparation
from ortus.core.parallel.reconcile import (
    HUMAN_LABEL,
    PARK_MARKER,
    PARK_RECORD,
    PLAN_GAP,
    RETRY_INTENT,
    Failure,
    classify_preparation,
    classify_verification,
    classify_worker,
    park,
    park_worker_exit,
    pending_retries,
    reconcile,
    retry_input,
)
from ortus.core.parallel.state import RunStore
from ortus.core.parallel.verify import CombinedVerification
from ortus.core.parallel.worker import WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig
from tests.test_parallel_pool import Workers, _integrator, _intake, _validate

pytestmark = pytest.mark.integration

BASE = "a" * 40
NEWER = "c" * 40
CANDIDATE = "b" * 40
PATCH = "diff --git a/x.py b/x.py\n+print('candidate')\n"


def _tracked(rig: ParallelRig, monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """Give the fixture tracker the label and comment surface parking uses."""
    tracker = rig.tracker
    threads: dict[str, list[dict[str, str]]] = {}
    monkeypatch.setattr(tracker, "no_snapshot", nullcontext, raising=False)

    def add_label(issue_id: str, label: str, *, actor: str | None = None) -> None:
        with tracker._transaction() as db:
            row = tracker._read(db, issue_id)
            row["labels"] = sorted({*row["labels"], label})
            db.execute(
                "UPDATE issues SET body=? WHERE id=?", (json.dumps(row), issue_id)
            )

    def add_comment(issue_id: str, body: str) -> None:
        threads.setdefault(issue_id, []).append({"text": body})

    def has_comment(issue_id: str, marker: str) -> bool:
        return any(marker in c["text"] for c in threads.get(issue_id, ()))

    monkeypatch.setattr(tracker, "add_label", add_label, raising=False)
    monkeypatch.setattr(tracker, "add_comment", add_comment, raising=False)
    monkeypatch.setattr(tracker, "has_comment", has_comment, raising=False)
    return threads


def _hand_off(manager: ClaimManager, run_id: str, attempt_id: str) -> None:
    """Drive a claimed attempt to preparation with a frozen original diff."""
    store = manager.store
    run = store.advance(store.load(run_id), attempt_id, "launching")
    run = store.advance(run, attempt_id, "running", pid=1, pgid=1, start_token="t")
    run = store.advance(
        run, attempt_id, "handed_off", arrival=1, candidate_oid=CANDIDATE
    )
    store.advance(run, attempt_id, "preparing")
    frozen = AttemptWorkspace(store, attempt_id).root / "handoff"
    frozen.mkdir(parents=True)
    (frozen / "candidate.patch").write_text(PATCH, encoding="utf-8")


def _preparing(rig: ParallelRig, manager: ClaimManager, key: str) -> str:
    rig.tracker.seed(key)
    result = manager.claim(rig.run, rig.tracker.show(key), base_oid=BASE)
    assert result.outcome == "claimed", result.reason
    _hand_off(manager, rig.run_id, result.attempt_id)
    return result.attempt_id


def _failure(kind: str, tmp_path: Path) -> Failure:
    if kind == "conflict":
        failure = classify_preparation(
            Preparation("conflict", "patch does not apply", ("x.py",))
        )
    else:
        evidence = tmp_path / "verification.json"
        evidence.write_text('{"verdict": "failed"}', encoding="utf-8")
        failure = classify_verification(
            CombinedVerification(
                "failed", "AC-1 failed", "d" * 40, NEWER, "e" * 40, evidence=evidence
            )
        )
    assert failure is not None and failure.kind == kind
    return failure


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        rig.threads = _tracked(rig, monkeypatch)
        yield rig


@pytest.mark.parametrize("kind", ["conflict", "regression"])
def test_retry_once(rig: ParallelRig, tmp_path: Path, kind: str) -> None:
    manager = ClaimManager(rig.store, rig.tracker)
    first = _preparing(rig, manager, "ortus-a")
    failure = _failure(kind, tmp_path)

    result = reconcile(manager, rig.run_id, first, failure, base_oid=NEWER)
    assert (result.decision, result.exit_code) == ("retry", 0)
    run = rig.run
    (claim,) = run.claims
    replacement = claim.current
    assert replacement.attempt_id == result.attempt_id != first
    assert (claim.retries, len(claim.attempts)) == (1, 2)
    assert (replacement.phase, replacement.base_oid, replacement.epoch) == (
        "claimed",
        NEWER,
        2,
    )
    assert claim.attempts[0].phase == "retried"
    assert rig.tracker.show("ortus-a")["assignee"] == claim.actor
    retry = retry_input(run, replacement.attempt_id)
    assert retry is not None and retry.original_diff == PATCH
    assert retry.diagnostics.startswith(f"{kind}: {failure.reason}")
    assert pending_retries(run) == (replacement.attempt_id,)

    # A replayed report reuses the debit rather than taking another.
    again = reconcile(manager, rig.run_id, first, failure, base_oid=BASE)
    assert (again.decision, again.attempt_id) == ("retry", replacement.attempt_id)
    assert rig.run == run

    # The fresh attempt fails the same way and parks: exactly one retry.
    _hand_off(manager, rig.run_id, replacement.attempt_id)
    final = reconcile(
        manager, rig.run_id, replacement.attempt_id, failure, base_oid=NEWER
    )
    assert final.decision == "parked" and final.exit_code == 0
    (claim,) = rig.run.claims
    assert (claim.retries, len(claim.attempts), claim.current.phase) == (
        1,
        2,
        "parked",
    )
    assert HUMAN_LABEL in rig.tracker.show("ortus-a")["labels"]


def test_infrastructure_and_stale_spend_nothing(
    rig: ParallelRig, tmp_path: Path
) -> None:
    manager = ClaimManager(rig.store, rig.tracker)
    first = _preparing(rig, manager, "ortus-a")
    before = rig.run
    stop = classify_preparation(Preparation("stop", "cannot read the checkout"))
    stale = classify_verification(
        CombinedVerification("stale", "head moved", "d" * 40, NEWER, "e" * 40)
    )
    assert reconcile(manager, rig.run_id, first, stop, base_oid=NEWER).exit_code == 1
    assert reconcile(manager, rig.run_id, first, stale, base_oid=NEWER).decision == (
        "again"
    )
    assert rig.run == before and not rig.threads
    assert classify_worker(WorkerEvent(first, "interrupted")).kind == "infrastructure"


def test_restart_limit(
    rig: ParallelRig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ClaimManager(rig.store, rig.tracker)
    first = _preparing(rig, manager, "ortus-a")
    failure = _failure("conflict", tmp_path)

    # The coordinator dies after writing the intent but before the debit.
    def killed(*args, **kwargs):
        raise RuntimeError("coordinator killed")

    monkeypatch.setattr(rig.store, "retry", killed)
    with pytest.raises(RuntimeError):
        reconcile(manager, rig.run_id, first, failure, base_oid=NEWER)
    intent = AttemptWorkspace(rig.store, first).root / RETRY_INTENT
    assert intent.is_file()
    (claim,) = rig.run.claims
    assert (claim.retries, claim.current.phase) == (0, "preparing")

    # Restart: a fresh store resumes and debits exactly once.
    restarted = ClaimManager(RunStore(rig.repo), rig.tracker)
    result = reconcile(restarted, rig.run_id, first, failure, base_oid=NEWER)
    assert result.decision == "retry"
    replacement = result.attempt_id

    # Restart again before launch: the same replacement is still pending.
    again = ClaimManager(RunStore(rig.repo), rig.tracker)
    run = again.store.load(rig.run_id)
    assert pending_retries(run) == (replacement,)
    replay = reconcile(again, rig.run_id, first, failure, base_oid=BASE)
    assert replay.attempt_id == replacement
    assert again.store.load(rig.run_id) == run

    # The replacement fails too. No third attempt is ever granted.
    _hand_off(again, rig.run_id, replacement)
    final = reconcile(again, rig.run_id, replacement, failure, base_oid=NEWER)
    assert final.decision == "parked"
    run = again.store.load(rig.run_id)
    (claim,) = run.claims
    assert claim.retries == 1 and len(claim.attempts) == 2
    assert [a.phase for a in claim.attempts] == ["retried", "parked"]
    assert pending_retries(run) == ()

    # Both failed attempts stay inspectable on disk.
    original, second = (
        AttemptWorkspace(again.store, a.attempt_id) for a in claim.attempts
    )
    assert json.loads(intent.read_bytes())["original_diff"] == PATCH
    assert (original.root / "handoff" / "candidate.patch").is_file()
    assert (second.root / "handoff" / "candidate.patch").is_file()
    assert json.loads((second.root / PARK_RECORD).read_bytes())["kind"] == "conflict"
    assert retry_input(run, replacement).original_diff == PATCH
    (comment,) = rig.threads["ortus-a"]
    assert first in comment["text"] and replacement in comment["text"]


class _PlanGapWorkers(Workers):
    """Hand off normally except for issues that exit with a plan gap."""

    gaps: set[str] = set()

    def poll(self, attempt_id: str) -> WorkerEvent | None:
        key = self.live[attempt_id]
        if key not in self.gaps:
            return super().poll(attempt_id)
        del self.live[attempt_id]
        reason = f"{PLAN_GAP}: WorkerSpec.retry contract missing"
        self.rig.store.advance(self.rig.run, attempt_id, "parked", stop_reason=reason)
        return WorkerEvent(attempt_id, "plan_gap", reason)


def test_park(
    rig: ParallelRig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ClaimManager(rig.store, rig.tracker)
    for key in ("ortus-gap", "ortus-ok"):
        rig.tracker.seed(key)
    workers = _PlanGapWorkers(rig, manager)
    workers.gaps = {"ortus-gap"}
    workers.finish = {"ortus-gap", "ortus-ok"}
    order: list[str] = []
    coordinator = Coordinator(
        manager,
        rig.run_id,
        workers=workers,
        intake=_intake(rig),
        integrate=_integrator(rig, workers, order),
        base_oid=lambda: BASE,
        events=EventLog(tmp_path / "grind.log", run=rig.run_id),
        jobs=1,
        tasks=2,
        validate=_validate,
        interval=0.01,
        park=lambda event: park_worker_exit(manager, rig.run_id, event),
    )
    result = asyncio.run(asyncio.wait_for(coordinator.run(), 20))

    # The plan gap parks for review while unrelated work still lands.
    assert result.confirmed == ("ortus-ok",) and order == ["ortus-ok"]
    assert result.parked == ("ortus-gap",)
    gap = rig.tracker.show("ortus-gap")
    assert HUMAN_LABEL in gap["labels"] and gap["status"] == "in_progress"
    (comment,) = rig.threads["ortus-gap"]
    assert comment["text"].startswith(PLAN_GAP) and PARK_MARKER in comment["text"]
    claim = next(c for c in rig.run.claims if c.issue_id == "ortus-gap")
    assert gap["assignee"] == claim.actor

    # Parking again is idempotent.
    failure = Failure("plan_gap", f"{PLAN_GAP}: again")
    again = park(manager, rig.run_id, claim.current.attempt_id, failure)
    assert again.exit_code == 0 and len(rig.threads["ortus-gap"]) == 1

    # Lost ownership keeps evidence but writes nothing to the tracker.
    lost = _preparing(rig, manager, "ortus-lost")
    rig.tracker.external("ortus-lost", "open", "")
    outcome = park(manager, rig.run_id, lost, Failure("failure", "timeout"))
    assert outcome.decision == "parked" and outcome.exit_code == 0
    assert "ortus-lost" not in rig.threads
    assert HUMAN_LABEL not in rig.tracker.show("ortus-lost")["labels"]
    assert (AttemptWorkspace(rig.store, lost).root / PARK_RECORD).is_file()

    # A failed tracker write stays nonzero and a later pass completes it.
    flaky = _preparing(rig, manager, "ortus-flaky")
    real = rig.tracker.add_comment

    def refuse(issue_id: str, body: str) -> None:
        raise BdError(["comments", "add", issue_id], 1, "tracker unavailable")

    monkeypatch.setattr(rig.tracker, "add_comment", refuse)
    broken = park(manager, rig.run_id, flaky, Failure("failure", "worker exited 1"))
    assert broken.exit_code == 1 and broken.errors
    assert rig.run.owner(flaky).current.phase == "parked"
    monkeypatch.setattr(rig.tracker, "add_comment", real)
    healed = park(manager, rig.run_id, flaky, Failure("failure", "worker exited 1"))
    assert healed.exit_code == 0 and len(rig.threads["ortus-flaky"]) == 1
