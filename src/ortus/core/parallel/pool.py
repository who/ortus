"""Bounded worker pool feeding one ordered integration consumer.

The coordinator is the only tracker and run-state writer. Workers run in their
own process groups, polled through the supervisor; integration happens one
candidate at a time behind an injectable callback. Admissions pause while a
candidate is being published, while polling and validation keep going.
"""

from __future__ import annotations

import asyncio
import heapq
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from ortus.core.parallel.budget import CpuGate
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.conflicts import Edges
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.handoff import CandidateReceipt, validate_candidate
from ortus.core.parallel.private_git import HandoffError
from ortus.core.parallel.publish import pending_publications
from ortus.core.parallel.recover_publish import RECOVERY_COMMAND
from ortus.core.parallel.recovery import Restart
from ortus.core.parallel.scheduler import Eligibility, Reservations, select_batch
from ortus.core.parallel.state import Run, StateError, work_revision
from ortus.core.parallel.worker import WorkerEvent

#: What an integration callback reports for one candidate.
Outcome = Literal["confirmed", "retry", "parked", "pending"]
OUTCOMES: frozenset[str] = frozenset({"confirmed", "retry", "parked", "pending"})


@dataclass(frozen=True)
class Integrated:
    """An integration outcome with the reason it stopped short, when known."""

    outcome: Outcome
    reason: str = ""
    path: str = ""

    def detail(self) -> str | None:
        """The reason text, naming the path when one is known."""
        if self.reason and self.path:
            return f"{self.reason}: {self.path}"
        return self.reason or self.path or None


#: The supervisor polls every live group at least this often.
MAX_INTERVAL = 1.0


class Workers(Protocol):
    """The slice of AttemptSupervisor the pool drives, bound to its launch settings."""

    async def launch(self, attempt_id: str) -> WorkerEvent | None: ...

    def poll(self, attempt_id: str) -> WorkerEvent | None: ...

    def stop_all(self) -> None: ...


#: Refresh eligibility and live reservations: the queue and its conflict edges.
Intake = Callable[[Run], tuple[Iterable[Eligibility], Edges]]
Integrate = Callable[[CandidateReceipt], Awaitable["Outcome | Integrated"]]
Validate = Callable[[ClaimManager, str, WorkerEvent], "CandidateReceipt | None"]
#: Route a failed or plan-gap worker exit to review before its slot is reused.
Park = Callable[[WorkerEvent], object]
#: Sample the CPU budget for these issue packets, keyed by issue ID, before a claim.
Cpu = Callable[[Run, Mapping[str, Mapping[str, Any]]], CpuGate]


@dataclass(frozen=True)
class PoolResult:
    #: Issues confirmed by this invocation, never earlier ones in the run.
    confirmed: tuple[str, ...]
    parked: tuple[str, ...]
    pending: tuple[str, ...]
    review: tuple[str, ...]
    #: Owned work left durably queued for the next run: past the task cap,
    #: or behind an interrupt or a pending publication.
    deferred: tuple[str, ...] = ()
    interrupted: bool = False

    @property
    def exit_code(self) -> int:
        return 1 if self.parked or self.pending or self.review else 0

    def report(self) -> str:
        """Name the recovery command whenever owned work is left unfinished."""
        if self.interrupted or self.pending or self.deferred:
            return f"recover with: {RECOVERY_COMMAND}"
        return ""


class Coordinator:
    """One event loop. Admit within the job and task caps, integrate in arrival order."""

    def __init__(
        self,
        claims: ClaimManager,
        run_id: str,
        *,
        workers: Workers,
        intake: Intake,
        integrate: Integrate,
        base_oid: Callable[[], str],
        events: EventLog,
        jobs: int,
        tasks: int,
        validate: Validate = validate_candidate,
        interval: float = MAX_INTERVAL,
        park: Park | None = None,
        recovered: Restart | None = None,
        cpu: Cpu | None = None,
    ):
        if jobs < 1 or tasks < 0:
            raise ValueError("jobs must be positive and tasks nonnegative")
        if not 0 < interval <= MAX_INTERVAL:
            raise ValueError(f"poll interval must be within (0, {MAX_INTERVAL}]")
        self.claims = claims
        self.store = claims.store
        self.run_id = run_id
        self.workers = workers
        self.intake = intake
        self.integrate = integrate
        self.base_oid = base_oid
        self.events = events
        self.jobs = jobs
        self.tasks = tasks
        self.validate = validate
        self.interval = interval
        self.park = park
        self.recovered = recovered
        self.cpu = cpu
        if recovered is not None and recovered.run_id != run_id:
            raise ValueError("restart belongs to another run")
        self._baseline: frozenset[str] = frozenset()
        self._running: dict[str, str] = {}  # attempt ID -> issue ID
        self._retries: list[str] = []  # claimed replacement attempts
        self._queue: list[tuple[int, str, str, CandidateReceipt]] = []
        self._integrating: asyncio.Task[Outcome] | None = None
        self._current: tuple[str, str] | None = None
        self._parked: list[str] = []
        self._pending: list[str] = []
        self._review: list[str] = []
        self._wake: asyncio.Event | None = None
        self._waits: dict[str, tuple[str, str]] = {}
        self._stopping = False

    # -- control -----------------------------------------------------------

    def request_stop(self) -> None:
        """Stop admitting, signal every group and keep polling until they exit."""
        if not self._stopping:
            self._stopping = True
            self.workers.stop_all()
        if self._wake is not None:
            self._wake.set()

    def _run(self) -> Run:
        return self.store.load(self.run_id)

    def _confirmed(self, run: Run) -> frozenset[str]:
        # Distinct issues confirmed by this invocation, never a global close
        # count. A restart reuses the run, so earlier confirmations are not
        # charged against this invocation's --tasks cap.
        return Reservations.from_run(run).confirmed - self._baseline

    def _reservations(self, run: Run) -> Reservations:
        found = Reservations.from_run(run)
        return replace(
            found,
            confirmed=found.confirmed - self._baseline,
            retired=found.retired | self._baseline,
        )

    @property
    def _capped(self) -> bool:
        return bool(self.tasks) and len(self._confirmed(self._run())) >= self.tasks

    @property
    def _busy(self) -> bool:
        if self._stopping or self._pending or self._capped:
            # Queued candidates and retries stay durable for the next run. A
            # pending publication halts claims and integrations until recovery.
            return bool(self._running or self._integrating)
        return bool(
            self._running or self._retries or self._queue or self._integrating
        )

    # -- loop --------------------------------------------------------------

    async def run(self) -> PoolResult:
        self._wake = asyncio.Event()
        self._baseline = Reservations.from_run(self._run()).confirmed
        # A durable publication left by an earlier coordinator freezes claims
        # and integrations exactly as one reported in this run would.
        for key in pending_publications(self._run()):
            if key not in self._pending:
                self._pending.append(key)
        if self.recovered is not None:
            self._resume(self.recovered)
        while True:
            self._wake.clear()
            await self._poll()
            await self._finish_integration()
            self._start_integration()
            if not (self._stopping or self._pending) and self._integrating is None:
                await self._launch_retries()
                await self._admit()
            if not self._busy:
                break
            if self._integrating is not None and self._integrating.done():
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), self.interval)
            except asyncio.TimeoutError:
                pass
        run = self._run()
        deferred = {key for _, key, _, _ in self._queue}
        deferred.update(run.owner(a).issue_id for a in self._retries)
        return PoolResult(
            tuple(sorted(self._confirmed(run))),
            tuple(self._parked),
            tuple(self._pending),
            tuple(self._review),
            tuple(sorted(deferred)),
            self._stopping,
        )

    def _resume(self, restart: Restart) -> None:
        """Owned candidates and retries go ahead of any new claim."""
        if restart.frozen and restart.publication.issue_id not in self._pending:
            self._pending.append(restart.publication.issue_id)
        self._parked.extend(restart.parked)
        self._review.extend(restart.review)
        for entry in restart.queued:
            heapq.heappush(self._queue, entry)
        for event in restart.handoffs:
            self._completed(event)
        self._retries.extend(restart.retries)

    async def _poll(self) -> None:
        # Same-tick exits are observed in issue order, so the persisted arrival
        # sequence already carries the issue-ID tie-break.
        for attempt_id, _ in sorted(self._running.items(), key=lambda kv: kv[1]):
            event = self.workers.poll(attempt_id)
            if event is not None:
                del self._running[attempt_id]
                self._completed(event)

    def _completed(self, event: WorkerEvent) -> None:
        run = self._run()
        claim = run.owner(event.attempt_id)
        key, attempt = claim.issue_id, claim.current
        if event.outcome != "candidate":
            if event.outcome == "interrupted":
                self._review.append(key)
            else:
                self._parked.append(key)
                if self.park is not None:
                    self.park(event)
            self.events.emit(
                "worker-exit",
                issue=key,
                attempt=event.attempt_id,
                result=event.outcome,
                reason=event.reason or None,
            )
            return
        try:
            receipt = self.validate(self.claims, self.run_id, event)
        except (HandoffError, StateError) as exc:
            # The rejected packet stays quarantined for operator review.
            self._review.append(key)
            self.events.emit(
                "handoff-rejected",
                issue=key,
                attempt=event.attempt_id,
                evidence="parked",
                reason=str(exc),
            )
            return
        if receipt is None:
            return  # A duplicate handoff earns no queue entry.
        arrival = attempt.arrival
        if arrival is None:
            raise StateError("handoff without a persisted arrival")
        heapq.heappush(self._queue, (arrival, key, event.attempt_id, receipt))
        self.events.emit(
            "enqueue",
            issue=key,
            attempt=event.attempt_id,
            base=attempt.base_oid,
            extra={"arrival": arrival},
        )

    def _start_integration(self) -> None:
        if (
            self._integrating is not None
            or not self._queue
            or self._stopping
            or self._pending
            or self._capped
        ):
            return
        _, key, attempt_id, receipt = heapq.heappop(self._queue)
        self._current = (key, attempt_id)
        self.events.phase("integrate", issue=key, attempt=attempt_id)
        task = asyncio.ensure_future(self.integrate(receipt))
        wake = self._wake
        assert wake is not None
        task.add_done_callback(lambda _: wake.set())
        self._integrating = task

    async def _finish_integration(self) -> None:
        task = self._integrating
        if task is None or not task.done():
            return
        self._integrating = None
        assert self._current is not None
        key, attempt_id = self._current
        self._current = None
        result = task.result()
        if not isinstance(result, Integrated):
            result = Integrated(result)
        outcome = result.outcome
        if outcome not in OUTCOMES:
            raise StateError(f"unknown integration outcome {outcome!r}")
        run = self._run()
        claim = next(c for c in run.claims if c.issue_id == key)
        if outcome == "confirmed":
            if claim.current.phase != "confirmed":
                raise StateError(f"{key} reported confirmed without a receipt")
        elif outcome == "retry":
            replacement = claim.current
            if replacement.attempt_id == attempt_id or replacement.phase != "claimed":
                raise StateError(f"{key} reported retry without a replacement")
            self._retries.append(replacement.attempt_id)
        elif outcome == "parked":
            self._parked.append(key)
        else:
            self._pending.append(key)
        self.events.emit(
            "integrated" if outcome == "confirmed" else outcome,
            issue=key,
            attempt=attempt_id,
            evidence=outcome,
            reason=result.detail(),
        )

    def _record_wait(self, key: str, reason: str, blocker: str = "") -> None:
        state = (reason, blocker)
        if self._waits.get(key) != state:
            # Record a wait once per reason, not once per tick.
            self._waits[key] = state
            self.events.wait(key, None, reason=reason, peer=blocker or None)

    async def _launch_retries(self) -> None:
        # A retry keeps its task slot and waits only for a free worker and,
        # under a CPU gate, for a grant that needs no poll to free it.
        while self._retries and len(self._running) < self.jobs and not self._capped:
            attempt_id = self._retries[0]
            run = self._run()
            claim = run.owner(attempt_id)
            key = claim.issue_id
            if self.cpu is not None:
                packet = json.loads(claim.spec_json) if claim.spec_json else {}
                gate = self.cpu(run, {key: packet})
                if key in gate.refused or gate.room < 1:
                    self._record_wait(key, "cpu")
                    return
            self._retries.pop(0)
            self._waits.pop(key, None)
            await self._launch(key, attempt_id)

    async def _admit(self) -> None:
        """Claim one dispatch at a time, refreshing the tracker after each."""
        while not self._stopping:
            run = self._run()
            try:
                queue, edges = self.intake(run)
                queue = tuple(queue)
            except HandoffError as exc:
                # An unsafe live sample withholds every admission this tick.
                self.events.emit("admission-withheld", reason=str(exc))
                return
            packets: Mapping[str, Mapping[str, Any]] = {
                entry.issue["id"]: entry.issue
                for entry in queue
                if entry.reason == "eligible"
            }
            # A fresh CPU sample before every claim: never claim work whose
            # launch would await a grant that only a later poll could free.
            gate = None if self.cpu is None else self.cpu(run, packets)
            batch = select_batch(
                queue,
                edges,
                self._reservations(run),
                jobs=self.jobs,
                tasks=self.tasks,
                cpu=gate,
            )
            for decision in batch.decisions:
                if decision.reason == "dispatch":
                    self._waits.pop(decision.issue_id, None)
                else:
                    self._record_wait(
                        decision.issue_id, decision.reason, decision.blocker
                    )
            if not batch.dispatch:
                return
            issue = packets[batch.dispatch[0]]
            result = self.claims.claim(run, issue, base_oid=self.base_oid())
            claim = result.run.owner(result.attempt_id)
            if claim.revision != work_revision(issue):
                raise StateError(f"{claim.issue_id} claimed a different revision")
            if result.outcome == "claimed":
                self.events.phase("launch", issue=claim.issue_id, attempt=result.attempt_id)
                await self._launch(claim.issue_id, result.attempt_id)
            elif result.outcome == "review":
                self._review.append(claim.issue_id)
                self.events.emit(
                    "claim-review",
                    issue=claim.issue_id,
                    attempt=result.attempt_id,
                    reason=result.reason,
                )
            # "refresh" falls through to a fresh read of tracker and run.

    async def _launch(self, key: str, attempt_id: str) -> None:
        event = await self.workers.launch(attempt_id)
        if event is None:
            self._running[attempt_id] = key
        elif event.outcome == "review":
            self._review.append(key)
            self.events.emit(
                "launch-review", issue=key, attempt=attempt_id, reason=event.reason
            )
        elif event.outcome != "refresh":
            self._completed(event)
