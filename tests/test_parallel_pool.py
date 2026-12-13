"""Coordinator pool: job and task caps, live intake and one ordered integrator."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from pathlib import Path

import pytest

from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import Assignment
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.handoff import CandidateReceipt
from ortus.core.parallel.pool import Coordinator
from ortus.core.parallel.scheduler import Eligibility
from ortus.core.parallel.state import Run
from ortus.core.parallel.worker import WorkerEvent
from tests.parallel_support import ParallelRig

pytestmark = pytest.mark.integration

_OID = "b" * 40
_ACTIONS = ("close", "export", "commit", "tracker", "git", "confirmation")


class Workers:
    """Stand-in supervisor: real claim checks and run phases, no processes."""

    def __init__(self, rig: ParallelRig, manager: ClaimManager):
        self.rig = rig
        self.manager = manager
        self.started: list[str] = []
        self.live: dict[str, str] = {}  # attempt -> issue
        self.finish: set[str] = set()  # issues allowed to hand off
        self.peak = 0
        self.integrating = 0

    async def launch(self, attempt_id: str) -> WorkerEvent | None:
        assert self.integrating == 0, "admitted during publication"
        intent = self.manager.before_launch(self.rig.run, attempt_id)
        if intent.outcome != "launching":
            return WorkerEvent(attempt_id, intent.outcome, intent.reason)
        run = self.rig.store.advance(
            intent.run, attempt_id, "running", pid=1, pgid=1, start_token="t"
        )
        key = run.owner(attempt_id).issue_id
        self.started.append(key)
        self.live[attempt_id] = key
        self.peak = max(self.peak, len(self.live))
        return None

    def poll(self, attempt_id: str) -> WorkerEvent | None:
        key = self.live[attempt_id]
        if key not in self.finish:
            return None
        del self.live[attempt_id]
        run = self.rig.run
        prior = (a.arrival or 0 for c in run.claims for a in c.attempts)
        self.rig.store.advance(
            run,
            attempt_id,
            "handed_off",
            arrival=max(prior, default=0) + 1,
            candidate_oid=_OID,
        )
        return WorkerEvent(attempt_id, "candidate")

    def stop_all(self) -> None:
        pass


def _validate(manager: ClaimManager, run_id: str, event: WorkerEvent):
    run = manager.store.load(run_id)
    attempt = run.owner(event.attempt_id).current
    run = manager.store.advance(run, event.attempt_id, "preparing")
    return CandidateReceipt(
        Assignment.from_run(run, event.attempt_id),
        _OID,
        attempt.arrival,
        "0" * 64,
        "0" * 64,
    )


def _intake(rig: ParallelRig):
    def read(run: Run):
        rows = rig.tracker.list_ready()
        return tuple(Eligibility(row, "eligible") for row in rows), {}

    return read


def _integrator(rig: ParallelRig, workers: Workers, order: list[str], delay=0.0):
    async def integrate(receipt: CandidateReceipt) -> str:
        workers.integrating += 1
        assert workers.integrating == 1, "two integrations at once"
        try:
            await asyncio.sleep(delay)
            key = receipt.assignment.attempt_id
            store = rig.store
            run = store.advance(rig.run, key, "prepared", checks=("c",), tested_oid=_OID)
            claim = run.owner(key)
            rig.tracker.close(claim.issue_id, claim.actor)
            for name in _ACTIONS:
                run = store.intent(run, key, name, f"{name} intent")
                final = _OID if name == "commit" else None
                run = store.receipt(run, key, name, f"{name} done", final_oid=final)
            order.append(claim.issue_id)
            return "confirmed"
        finally:
            workers.integrating -= 1

    return integrate


@pytest.fixture
def pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        manager = ClaimManager(rig.store, rig.tracker)
        workers = Workers(rig, manager)
        order: list[str] = []

        def make(*, jobs: int, tasks: int, delay: float = 0.0) -> Coordinator:
            return Coordinator(
                manager,
                rig.run_id,
                workers=workers,
                intake=_intake(rig),
                integrate=_integrator(rig, workers, order, delay),
                base_oid=lambda: "a" * 40,
                events=EventLog(tmp_path / "grind.log", run=rig.run_id),
                jobs=jobs,
                tasks=tasks,
                validate=_validate,
                interval=0.01,
            )

        yield rig, workers, order, make


async def _until(probe, limit: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + limit
    while not probe():
        if loop.time() > end:
            pytest.fail("pool did not reach the expected state")
        await asyncio.sleep(0.005)


def test_barrier(pool) -> None:
    rig, workers, order, make = pool
    for key in ("a", "b", "c"):
        rig.tracker.seed(key)

    async def scenario():
        task = asyncio.ensure_future(make(jobs=2, tasks=0).run())
        await _until(lambda: len(workers.started) == 2)
        # Both workers sit at the barrier for many poll ticks.
        await asyncio.sleep(0.2)
        assert workers.started == ["a", "b"]
        assert not task.done()
        workers.finish.update({"a", "b", "c"})
        return await asyncio.wait_for(task, 20)

    result = asyncio.run(scenario())
    assert result.confirmed == ("a", "b", "c")
    assert workers.started == ["a", "b", "c"]
    assert workers.peak == 2
    assert sorted(order) == ["a", "b", "c"]


def test_cap(pool) -> None:
    rig, workers, order, make = pool
    for key in ("a", "b", "c", "d"):
        rig.tracker.seed(key)
    workers.finish.update({"a", "b", "c", "d"})

    result = asyncio.run(asyncio.wait_for(make(jobs=4, tasks=1).run(), 20))

    assert result.confirmed == ("a",)
    assert workers.started == ["a"] and order == ["a"]
    assert [c.issue_id for c in rig.run.claims] == ["a"]
    assert [op for op, *_ in rig.tracker.history()] == ["claim", "close"]


def test_intake(pool) -> None:
    rig, workers, order, make = pool
    rig.tracker.seed("a")
    rig.tracker.seed("b", blockers=("a",))

    async def scenario():
        task = asyncio.ensure_future(make(jobs=2, tasks=0).run())
        await _until(lambda: workers.started == ["a"])
        # The only ready issue is running: an empty queue must not end the run.
        await asyncio.sleep(0.2)
        assert not task.done()
        rig.tracker.seed("d")  # filed mid-run
        await _until(lambda: workers.started == ["a", "d"])
        workers.finish.add("a")
        # Closing a unblocks b, which the next refresh picks up.
        await _until(lambda: "b" in workers.started)
        assert not task.done()
        workers.finish.update({"b", "d"})
        return await asyncio.wait_for(task, 20)

    result = asyncio.run(scenario())
    assert result.confirmed == ("a", "b", "d")
    assert workers.started == ["a", "d", "b"]


def test_arrival(pool) -> None:
    rig, workers, order, make = pool
    for key in ("a", "b", "c"):
        rig.tracker.seed(key)

    async def scenario():
        task = asyncio.ensure_future(make(jobs=2, tasks=0, delay=0.05).run())
        await _until(lambda: len(workers.started) == 2)
        # Both exit in the same tick, the later issue first.
        workers.finish.update({"b", "a"})
        await _until(lambda: order == ["a"])
        # c waits for publication to finish even though both workers exited.
        assert workers.started == ["a", "b"]
        workers.finish.add("c")
        return await asyncio.wait_for(task, 20)

    result = asyncio.run(scenario())
    assert result.confirmed == ("a", "b", "c")
    assert order == ["a", "b", "c"]
    arrivals = {c.issue_id: c.current.arrival for c in rig.run.claims}
    assert arrivals["a"] < arrivals["b"]
