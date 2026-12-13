"""Restart and interrupt: fence old groups, account for every owned attempt."""

from __future__ import annotations

import asyncio
import hashlib
import json
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import psutil
import pytest

from ortus.core.checks import parse_criterion_checks
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import Assignment
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.handoff import CandidateReceipt
from ortus.core.parallel.pool import Coordinator
from ortus.core.parallel.recover_publish import RECOVERY_COMMAND
from ortus.core.parallel.recovery import recover_run
from ortus.core.parallel.scheduler import Eligibility
from ortus.core.parallel.state import StateError, _canonical
from ortus.core.parallel.worker import AttemptSupervisor, _birth, _Handle
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_pool import Workers, _integrator, _intake, _validate

pytestmark = pytest.mark.integration

_OID = "b" * 40
_ACTIONS = ("close", "export", "commit", "tracker", "git", "confirmation")
_SLEEP = "import time\nwhile True: time.sleep(0.05)\n"


def _never(candidate):
    raise AssertionError("nothing was pending")


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        tracker = rig.tracker
        labels: dict[str, set[str]] = {}
        comments: dict[str, list[str]] = {}
        monkeypatch.setattr(tracker, "no_snapshot", nullcontext, raising=False)
        monkeypatch.setattr(
            tracker,
            "add_label",
            lambda key, label, *, actor=None: labels.setdefault(key, set()).add(label),
            raising=False,
        )
        monkeypatch.setattr(
            tracker,
            "add_comment",
            lambda key, body: comments.setdefault(key, []).append(body),
            raising=False,
        )
        monkeypatch.setattr(
            tracker,
            "has_comment",
            lambda key, marker: any(marker in c for c in comments.get(key, [])),
            raising=False,
        )
        monkeypatch.setattr(
            tracker,
            "release_recovered",
            lambda key, actor, *, attempt_id: tracker.release_claim(key, actor),
            raising=False,
        )
        rig.labels, rig.comments = labels, comments
        yield rig


def _manager(rig: ParallelRig) -> ClaimManager:
    return ClaimManager(rig.store, rig.tracker)


def _head(rig: ParallelRig) -> str:
    return git(rig.repo, "rev-parse", "HEAD")


def _reserve(rig: ParallelRig, key: str) -> str:
    rig.tracker.seed(key)
    issue = rig.tracker.show(key)
    actor = f"ortus-{rig.run_id}-{uuid4()}"
    run = rig.store.reserve(rig.run, issue, actor=actor, base_oid=_head(rig))
    return run.claims[-1].current.attempt_id


def _claim(rig: ParallelRig, key: str) -> str:
    attempt_id = _reserve(rig, key)
    claim = rig.run.owner(attempt_id)
    rig.tracker.claim(key, claim.actor)
    rig.store.advance(rig.run, attempt_id, "claimed")
    return attempt_id


def _root(rig: ParallelRig, attempt_id: str) -> Path:
    root = Path(rig.run.owner(attempt_id).current.workspace)
    root.mkdir(mode=0o700, exist_ok=True)
    (root / "runtime").mkdir(mode=0o700, exist_ok=True)
    return root


def _running(
    rig: ParallelRig,
    attempt_id: str,
    *,
    proc: subprocess.Popen | None = None,
    pid: int = 1,
    token: str = "gone",
) -> None:
    _root(rig, attempt_id)
    run = rig.store.advance(rig.run, attempt_id, "launching")
    if proc is not None:
        pid = proc.pid
    rig.store.advance(run, attempt_id, "running", pid=pid, pgid=pid, start_token=token)


def _spawn(code: str = _SLEEP) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], start_new_session=True)


def _packet(rig: ParallelRig, attempt_id: str, *, epoch: int | None = None) -> bytes:
    run = rig.run
    claim = run.owner(attempt_id)
    assignment = asdict(Assignment.from_run(run, attempt_id))
    if epoch is not None:
        assignment["epoch"] = epoch
    checks, _ = parse_criterion_checks(json.loads(claim.spec_json)["acceptance_criteria"])
    return json.dumps(
        {
            "assignment": assignment,
            "outcome": "candidate",
            "candidate_oid": _OID,
            "checked_oid": _OID,
            "checks": [
                {"criterion_id": c.criterion_id, "command": c.command, "exit_code": 0}
                for c in checks
            ],
            "changed_paths": {"src/demo.py": "implement preview"},
            "diagnostics": "",
        }
    ).encode()


def _freeze(rig: ParallelRig, attempt_id: str, arrival: int) -> CandidateReceipt:
    """Drive a claimed attempt to a frozen, preparing candidate."""
    _running(rig, attempt_id)
    run = rig.store.advance(
        rig.run, attempt_id, "handed_off", arrival=arrival, candidate_oid=_OID
    )
    receipt = CandidateReceipt(
        Assignment.from_run(run, attempt_id), _OID, arrival, "0" * 64, "0" * 64
    )
    raw = _canonical(asdict(receipt))
    handoff = _root(rig, attempt_id) / "handoff"
    handoff.mkdir(mode=0o700)
    (handoff / "receipt.json").write_bytes(raw)
    rig.store.advance(
        run, attempt_id, "preparing", checks=(hashlib.sha256(raw).hexdigest(),)
    )
    return receipt


def _confirm(rig: ParallelRig, attempt_id: str) -> None:
    run = rig.store.advance(
        rig.run, attempt_id, "prepared", checks=("c",), tested_oid=_OID
    )
    for name in _ACTIONS:
        run = rig.store.intent(run, attempt_id, name, f"{name} intent")
        final = _OID if name == "commit" else None
        run = rig.store.receipt(run, attempt_id, name, f"{name} done", final_oid=final)
    claim = run.owner(attempt_id)
    rig.tracker.close(claim.issue_id, claim.actor)


def _issue(rig: ParallelRig, key: str):
    return next(c for c in rig.run.claims if c.issue_id == key)


def _coordinator(rig, manager, workers, order, *, tasks=0, recovered=None, path):
    return Coordinator(
        manager,
        rig.run_id,
        workers=workers,
        intake=_intake(rig),
        integrate=_integrator(rig, workers, order),
        base_oid=lambda: _head(rig),
        events=EventLog(path / "grind.log", run=rig.run_id),
        jobs=2,
        tasks=tasks,
        validate=_validate,
        interval=0.01,
        recovered=recovered,
    )


class _Lease:
    def release(self) -> None:
        pass


class _Live:
    """Real session leaders polled by the real supervisor, without a sandbox."""

    def __init__(self, rig: ParallelRig, manager: ClaimManager):
        self.rig = rig
        self.manager = manager
        self.supervisor = AttemptSupervisor(manager, rig.run_id, clock=rig.clock)
        self.procs: dict[str, subprocess.Popen] = {}

    async def launch(self, attempt_id: str):
        intent = self.manager.before_launch(self.rig.run, attempt_id)
        assert intent.outcome == "launching"
        root = _root(self.rig, attempt_id)
        (root / "work.txt").write_text("partial edit\n")
        proc = _spawn()
        self.procs[attempt_id] = proc
        run = self.rig.store.advance(
            intent.run,
            attempt_id,
            "running",
            pid=proc.pid,
            pgid=proc.pid,
            start_token=_birth(proc.pid),
        )
        receipt = run.owner(attempt_id).current
        self.supervisor._handles[attempt_id] = _Handle(
            proc, receipt, None, root, None, _Lease()
        )
        return None

    def poll(self, attempt_id: str):
        return self.supervisor.poll(attempt_id)

    def stop_all(self) -> None:
        self.supervisor.stop_all()


def test_interrupt(rig, tmp_path) -> None:
    for key in ("a", "b"):
        rig.tracker.seed(key)
    manager = _manager(rig)
    live = _Live(rig, manager)

    def read(run):
        return tuple(Eligibility(r, "eligible") for r in rig.tracker.list_ready()), {}

    async def integrate(receipt):
        raise AssertionError("nothing hands off before the interrupt")

    coordinator = Coordinator(
        manager,
        rig.run_id,
        workers=live,
        intake=read,
        integrate=integrate,
        base_oid=lambda: _head(rig),
        events=EventLog(tmp_path / "grind.log", run=rig.run_id),
        jobs=2,
        tasks=0,
        interval=0.01,
    )

    async def scenario():
        task = asyncio.ensure_future(coordinator.run())
        end = time.monotonic() + 10
        while len(live.procs) < 2:
            assert time.monotonic() < end, "workers did not start"
            await asyncio.sleep(0.01)
        coordinator.request_stop()
        return await asyncio.wait_for(task, 20)

    result = asyncio.run(scenario())

    # Intake stopped, every owned group was stopped and reaped, and the
    # report names the recovery command.
    assert result.interrupted and result.confirmed == ()
    assert sorted(result.review) == ["a", "b"]
    assert RECOVERY_COMMAND in result.report()
    assert RECOVERY_COMMAND == "ortus grind . --jobs 2"
    for proc in live.procs.values():
        assert proc.returncode == -signal.SIGTERM
    # Each unfinished workspace is checkpointed and stays for restart.
    run = rig.run
    assert run.unfinished
    for claim in run.claims:
        attempt = claim.current
        assert (attempt.phase, attempt.stop_reason) == ("running", "interrupted")
        assert (Path(attempt.workspace) / "work.txt").read_text() == "partial edit\n"
        assert rig.tracker.show(claim.issue_id)["assignee"] == claim.actor
    assert [op for op, *_ in rig.tracker.history()] == ["claim", "claim"]

    # The restart fences nothing live, parks both with their evidence and
    # reports nonzero until review.
    restart = recover_run(manager, rig.run_id, recheck=_never)
    assert restart.fenced == () and sorted(restart.parked) == ["a", "b"]
    assert restart.exit_code == 1 and RECOVERY_COMMAND in restart.report()
    for claim in rig.run.claims:
        assert claim.current.phase == "parked"
        assert "interrupted" in claim.current.stop_reason
        assert (Path(claim.current.workspace) / "work.txt").exists()
        assert rig.labels[claim.issue_id] == {"human"}


def test_late_packet(rig) -> None:
    manager = _manager(rig)
    procs: list[subprocess.Popen] = []
    try:
        # a: the old worker answers TERM by writing a packet. It is late.
        late = _claim(rig, "a")
        root = _root(rig, late)
        ready = root / "ready"
        packet = _packet(rig, late)
        proc = _spawn(
            "import pathlib, signal, sys, time\n"
            f"def late(*_):\n"
            f"    pathlib.Path({str(root / 'runtime/result.json')!r}).write_bytes({packet!r})\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, late)\n"
            f"pathlib.Path({str(ready)!r}).write_text('ready')\n"
            "while True: time.sleep(0.05)\n"
        )
        procs.append(proc)
        end = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < end
            time.sleep(0.01)
        _running(rig, late, proc=proc, token=_birth(proc.pid))

        # b: a reused PID now belongs to an unrelated session leader.
        reused = _claim(rig, "b")
        bystander = _spawn()
        procs.append(bystander)
        _running(rig, reused, proc=bystander, token="an earlier process")

        # c: a packet stamped with an old epoch was on disk before the fence.
        stale = _claim(rig, "c")
        _running(rig, stale)
        (_root(rig, stale) / "runtime/result.json").write_bytes(
            _packet(rig, stale, epoch=2)
        )

        # d: a verified packet on disk before the fence is accepted.
        good = _claim(rig, "d")
        _running(rig, good)
        (_root(rig, good) / "runtime/result.json").write_bytes(_packet(rig, good))

        old = rig.run
        restart = recover_run(manager, rig.run_id, recheck=_never, grace=5)

        assert restart.epoch == rig.run.coordinator == 1
        assert restart.fenced == (proc.pid,)
        assert proc.wait(5) == 0
        assert bystander.poll() is None
        assert psutil.Process(bystander.pid).status() != psutil.STATUS_ZOMBIE

        assert _issue(rig, "a").current.phase == "parked"
        assert "late packet" in _issue(rig, "a").current.stop_reason
        assert _issue(rig, "a").current.candidate_oid is None
        assert _issue(rig, "b").current.phase == "parked"
        assert "no handoff" in _issue(rig, "b").current.stop_reason
        assert _issue(rig, "c").current.phase == "parked"
        assert "invalid handoff" in _issue(rig, "c").current.stop_reason
        assert _issue(rig, "c").current.candidate_oid is None

        accepted = _issue(rig, "d").current
        assert accepted.phase == "handed_off" and accepted.candidate_oid == _OID
        assert [e.attempt_id for e in restart.handoffs] == [good]
        assert sorted(restart.parked) == ["a", "b", "c"]

        # An old coordinator's snapshot can no longer advance any attempt.
        with pytest.raises(StateError, match="stale run snapshot"):
            rig.store.advance(old, good, "parked", stop_reason="late writer")
        assert _issue(rig, "d").current.phase == "handed_off"
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
            p.wait(5)


def test_recover_claim(rig, tmp_path) -> None:
    manager = _manager(rig)
    # a: the claim write landed but its reply was lost before the receipt.
    lost = _reserve(rig, "a")
    rig.tracker.claim("a", rig.run.owner(lost).actor)
    # b: an owned candidate frozen before the crash.
    candidate = _claim(rig, "b")
    _freeze(rig, candidate, arrival=1)
    # c: someone else took the issue over while we were down.
    _claim(rig, "c")
    rig.tracker.external("c", "in_progress", "someone-else")
    # d: a worker committed but never reported before the crash.
    partial = _claim(rig, "d")
    _running(rig, partial)
    checkout = _root(rig, partial) / "checkout"
    git(rig.repo, "clone", "-q", str(rig.repo), str(checkout))
    git(checkout, "config", "user.name", "Worker")
    git(checkout, "config", "user.email", "worker@example.invalid")
    (checkout / "work.py").write_text("print('work')\n")
    git(checkout, "add", "work.py")
    git(checkout, "commit", "-qm", "Unreported work")
    tip = git(checkout, "rev-parse", "HEAD")
    rig.tracker.seed("e")
    writes = len(rig.tracker.history())

    restart = recover_run(manager, rig.run_id, recheck=_never)

    assert restart.released == ("a",)
    assert rig.tracker.show("a")["status"] == "open"
    assert [e[:2] for e in rig.tracker.history()[writes:]] == [("release", "a")]
    assert [q[1:3] for q in restart.queued] == [("b", candidate)]
    assert sorted(restart.parked) == ["c", "d"]
    # The foreign claim is preserved untouched.
    assert _issue(rig, "c").current.phase == "parked"
    assert rig.tracker.show("c")["assignee"] == "someone-else"
    assert "c" not in rig.labels and "c" not in rig.comments
    # The unreported commit is kept for review, and the claim stays ours.
    assert "1 unreported commit" in _issue(rig, "d").current.stop_reason
    assert git(checkout, "rev-parse", "HEAD") == tip
    assert rig.tracker.show("d")["assignee"] == _issue(rig, "d").actor
    assert rig.labels["d"] == {"human"}
    assert restart.exit_code == 1

    # The owned candidate integrates before any new claim.
    workers = Workers(rig, manager)
    workers.finish.add("e")
    order: list[str] = []
    started_at: dict[str, int] = {}
    integrate = _integrator(rig, workers, order)

    async def watched(receipt):
        started_at[receipt.assignment.issue_id] = len(workers.started)
        return await integrate(receipt)

    coordinator = _coordinator(
        rig, manager, workers, order, recovered=restart, path=tmp_path
    )
    coordinator.integrate = watched
    result = asyncio.run(asyncio.wait_for(coordinator.run(), 20))

    assert order == ["b", "e"] and started_at["b"] == 0
    assert result.confirmed == ("b", "e")
    assert sorted(result.parked) == ["c", "d"]
    assert workers.started == ["e"]


def test_retry_cap(rig, tmp_path) -> None:
    manager = _manager(rig)
    # z: confirmed by the earlier invocation, its workspace still on disk.
    done = _claim(rig, "z")
    _freeze(rig, done, arrival=1)
    _confirm(rig, done)
    ws = AttemptWorkspace(rig.store, done)
    (ws.root / "owner").write_bytes(ws._marker(rig.run.owner(done).current))
    # r: a debited retry whose replacement never launched.
    first = _claim(rig, "r")
    _freeze(rig, first, arrival=2)
    rig.store.retry(rig.run, first, _head(rig))
    replacement = _issue(rig, "r").current
    replacement_id = replacement.attempt_id
    assert replacement.phase == "claimed"
    # s: a replacement an earlier restart already launched, then crashed.
    once = _claim(rig, "s")
    _freeze(rig, once, arrival=3)
    rig.store.retry(rig.run, once, _head(rig))
    rig.store.advance(rig.run, _issue(rig, "s").current.attempt_id, "launching")
    # b, c: frozen candidates waiting for integration.
    b = _claim(rig, "b")
    _freeze(rig, b, arrival=4)
    c = _claim(rig, "c")
    _freeze(rig, c, arrival=5)
    failed = Path(_issue(rig, "s").attempts[0].workspace)

    restart = recover_run(manager, rig.run_id, recheck=_never)
    again = recover_run(manager, rig.run_id, recheck=_never)

    # Recovery is idempotent: one replacement, one debit, resumed once.
    assert restart.retries == again.retries == (replacement_id,)
    assert restart.removed == (done,) and not ws.root.exists()
    assert restart.parked == ("s",) and again.parked == ()
    assert _issue(rig, "s").current.phase == "parked"
    assert failed.is_dir()
    claim = _issue(rig, "r")
    assert claim.retries == 1 and len(claim.attempts) == 2
    assert [q[1] for q in again.queued] == ["b", "c"]

    # A smaller cap integrates one candidate and leaves the rest queued. The
    # earlier invocation's confirmation is not charged against it.
    workers = Workers(rig, manager)
    order: list[str] = []
    capped = _coordinator(
        rig, manager, workers, order, tasks=1, recovered=again, path=tmp_path
    )
    first_pass = asyncio.run(asyncio.wait_for(capped.run(), 20))

    assert first_pass.confirmed == ("b",) and order == ["b"]
    assert first_pass.deferred == ("c", "r") and first_pass.exit_code == 0
    assert RECOVERY_COMMAND in first_pass.report()
    assert workers.started == []
    assert _issue(rig, "c").current.phase == "preparing"
    assert _issue(rig, "r").current.attempt_id == replacement_id
    assert _issue(rig, "r").current.phase == "claimed"

    # The next invocation resumes the surplus, launching the retry once.
    third = recover_run(manager, rig.run_id, recheck=_never)
    assert third.retries == (replacement_id,)
    assert [q[1] for q in third.queued] == ["c"]
    workers.finish.add("r")
    resumed = _coordinator(
        rig, manager, workers, order, tasks=0, recovered=third, path=tmp_path
    )
    second_pass = asyncio.run(asyncio.wait_for(resumed.run(), 20))

    assert second_pass.confirmed == ("c", "r")
    assert workers.started == ["r"]
    assert order == ["b", "c", "r"]
    claim = _issue(rig, "r")
    assert claim.retries == 1 and len(claim.attempts) == 2
    assert claim.current.phase == "confirmed"
