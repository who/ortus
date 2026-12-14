"""One parallel grind run: recovery, startup, the coordinator and its services.

``grind --jobs N`` with N above one routes here under ``grind_flock``. The
order is fixed: an unfinished run is recovered first, because a pending
publication can itself account for a dirty checkout, and only then does the
clean startup probe run before any new claim. Services are injected through
one factory so hermetic tests exercise this exact path with controllable
workers and tracker; production dispatch builds them from the real backend.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ortus.core import output
from ortus.core.bd import BdClient
from ortus.core.codegraph import CodeGraphAdapter, CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel.budget import CpuGate, SuiteBudget, worker_ceiling
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.conflicts import conflict_graph
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.handoff import CandidateReceipt, validate_candidate
from ortus.core.parallel.monitor import ChangeMonitor
from ortus.core.parallel.pool import (
    MAX_INTERVAL,
    Coordinator,
    Cpu,
    Intake,
    Integrate,
    Integrated,
    Outcome,
    Park,
    PoolResult,
    Validate,
    Workers,
)
from ortus.core.parallel.prepare import (
    PreparedCandidate,
    _Stop,
    index_combined,
    prepare_candidate,
)
from ortus.core.parallel.preflight import StartupError
from ortus.core.parallel.publish import Publisher
from ortus.core.parallel.reconcile import (
    Failure,
    classify_preparation,
    classify_verification,
    park,
    park_worker_exit,
    reconcile,
    retry_input,
)
from ortus.core.parallel.recover_publish import RECOVERY_COMMAND, Recheck, Recovery
from ortus.core.parallel.recovery import Restart, recover_run
from ortus.core.parallel.scheduler import Reservations, read_queue
from ortus.core.parallel.scope import WorkScope, parse_scope
from ortus.core.parallel.state import Run, RunStore, StateError, _canonical
from ortus.core.parallel.sync import confirm_publication
from ortus.core.parallel.transport import ModelRelay
from ortus.core.parallel.verify import CombinedVerification, verify_combined
from ortus.core.parallel.worker import AttemptSupervisor, WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace

#: Stale preparations refreshed before the candidate is parked for review.
_STALE_LIMIT = 3


@dataclass(frozen=True)
class Services:
    """Everything the coordinator drives, bound to one run."""

    workers: Workers
    intake: Intake
    integrate: Integrate
    base_oid: Callable[[], str]
    recheck: Recheck
    validate: Validate = validate_candidate
    park: Park | None = None
    interval: float = MAX_INTERVAL
    #: Release per-run resources such as model relays, inside the loop.
    close: Callable[[], Any] | None = None
    #: CPU admission gate sampled before every claim; None admits on caps alone.
    cpu: Cpu | None = None


#: Build services for ``run_id``. Called once, after the run is chosen.
ServiceFactory = Callable[[ClaimManager, str, EventLog], Services]


@dataclass(frozen=True)
class ParallelOutcome:
    """Separate final counts. Any park, review or pending sync exits nonzero."""

    run_id: str
    confirmed: tuple[str, ...] = ()
    parked: tuple[str, ...] = ()
    review: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    interrupted: bool = False
    restart: Restart | None = field(default=None, compare=False)

    @classmethod
    def combine(
        cls, run_id: str, restart: Restart | None, pool: PoolResult | None
    ) -> ParallelOutcome:
        def merged(*groups: tuple[str, ...]) -> tuple[str, ...]:
            return tuple(sorted({key for group in groups for key in group}))

        before = restart or Restart(run_id, 0, Recovery("clear"))
        frozen = (before.publication.issue_id,) if before.frozen else ()
        after = pool or PoolResult((), (), (), ())
        return cls(
            run_id,
            confirmed=merged(before.publication.confirmed, after.confirmed),
            parked=merged(before.parked, after.parked),
            review=merged(before.review, after.review),
            pending=merged(frozen, after.pending),
            deferred=merged(after.deferred),
            interrupted=after.interrupted,
            restart=restart,
        )

    @property
    def exit_code(self) -> int:
        return 1 if self.parked or self.review or self.pending or self.interrupted else 0

    def counts(self) -> dict[str, int]:
        return {
            "confirmed": len(self.confirmed),
            "parked": len(self.parked),
            "review": len(self.review),
            "pending": len(self.pending),
            "deferred": len(self.deferred),
        }

    def report(self) -> str:
        lines = [f"run {self.run_id}"]
        for name, keys in (
            ("parked", self.parked),
            ("review", self.review),
            ("pending sync", self.pending),
            ("deferred", self.deferred),
        ):
            lines.extend(f"{key}: {name}" for key in keys)
        if self.restart is not None and self.restart.frozen:
            lines.append(self.restart.report())
        if self.exit_code or self.deferred:
            lines.append(f"recover with: {RECOVERY_COMMAND}")
        return "\n".join(lines)


def run_parallel(
    repo: Path,
    *,
    jobs: int,
    tasks: int,
    branch: str,
    invocation: tuple[str, ...],
    bd: BdClient,
    start: Callable[[], None],
    services: ServiceFactory,
    log_path: Path,
) -> ParallelOutcome:
    """Recover, probe, then drive the coordinator. Call under ``grind_flock``.

    ``start`` is the read-only clean-start probe. It runs before any new run
    record or claim is written, so a refused probe leaves no trace.
    """
    if jobs < 2:
        raise ValueError("run_parallel handles more than one job")
    store = RunStore(repo)
    unfinished = store.unfinished()
    if len(unfinished) > 1:
        raise StartupError(
            "several unfinished parallel runs: "
            + ", ".join(run.run_id for run in unfinished)
            + ". Inspect them before recovering"
        )

    claims = ClaimManager(store, bd)
    restart: Restart | None = None
    if unfinished:
        run = unfinished[0]
        events = EventLog(log_path, run=run.run_id, epoch=run.coordinator + 1)
        bound = services(claims, run.run_id, events)
        output.progress(
            "grind",
            f"recovering run {run.run_id}: fencing old workers and replaying "
            "publication (this typically takes 5-60s)",
        )
        restart = recover_run(claims, run.run_id, recheck=bound.recheck)
        if restart.frozen:
            output.warn(restart.report())
            return ParallelOutcome.combine(run.run_id, restart, None)
        output.progress("grind", f"checking parallel startup for {jobs} jobs")
        start()
        # Logged only after the clean probe: the log may live in the checkout.
        events.emit(
            "recovered",
            reason=f"fenced={len(restart.fenced)} parked={len(restart.parked)}",
        )
    else:
        output.progress("grind", f"checking parallel startup for {jobs} jobs")
        start()
        run = store.start(branch, invocation)
        events = EventLog(log_path, run=run.run_id)
        bound = services(claims, run.run_id, events)

    output.progress(
        "grind", f"run {run.run_id}: {jobs} jobs, tasks={tasks or 'drain'}, log {log_path}"
    )
    coordinator = Coordinator(
        claims,
        run.run_id,
        workers=bound.workers,
        intake=bound.intake,
        integrate=bound.integrate,
        base_oid=bound.base_oid,
        events=events,
        jobs=jobs,
        tasks=tasks,
        validate=bound.validate,
        interval=bound.interval,
        park=bound.park,
        recovered=restart,
        cpu=bound.cpu,
    )
    pool = asyncio.run(_drive(coordinator, bound))
    result = ParallelOutcome.combine(run.run_id, restart, pool)
    counts = result.counts()
    output.progress(
        "grind",
        "done (" + ", ".join(f"{counts[k]} {k}" for k in counts) + ")",
    )
    if result.exit_code or result.deferred:
        output.warn(result.report())
    return result


async def _drive(coordinator: Coordinator, bound: Services) -> PoolResult:
    """Run the loop; an operator interrupt stops intake and reaps every group."""
    loop = asyncio.get_running_loop()
    installed = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, coordinator.request_stop)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    try:
        return await coordinator.run()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if bound.close is not None:
            closing = bound.close()
            if asyncio.iscoroutine(closing):
                await closing


# -- production services ------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """Launch settings resolved once by ``grind`` from options and ``.ortusrc``."""

    profile: Any
    codegraph: CodeGraphMode
    worker_timeout: float
    #: Concurrent workers; each launches with ``worker_ceiling`` CPU slots.
    jobs: int = 1


class _SupervisedWorkers:
    """Bind the supervisor to one model relay per live attempt."""

    def __init__(self, supervisor: AttemptSupervisor, settings: Settings):
        self.supervisor = supervisor
        self.settings = settings
        self.slots = worker_ceiling(supervisor.budget.capacity, settings.jobs)
        self._relays: dict[str, AsyncExitStack] = {}
        self._closing: set[asyncio.Task[None]] = set()

    async def launch(self, attempt_id: str) -> WorkerEvent | None:
        refused = await asyncio.to_thread(self._allocate, attempt_id)
        if refused is not None:
            return refused
        stack = AsyncExitStack()
        try:
            relay = await stack.enter_async_context(ModelRelay())
            run = self.supervisor.store.load(self.supervisor.run_id)
            event = await self.supervisor.launch(
                attempt_id,
                relay,
                profile=self.settings.profile,
                codegraph=self.settings.codegraph,
                slots=self.slots,
                timeout=self.settings.worker_timeout,
                retry=retry_input(run, attempt_id),
            )
        except BaseException:
            await stack.aclose()
            raise
        if event is None:
            self._relays[attempt_id] = stack
        else:
            await stack.aclose()
        return event

    def _allocate(self, attempt_id: str) -> WorkerEvent | None:
        """Give a claimed attempt its private checkout and index before launch.

        Every launch passes here: first claims, retries and resumed retries. A
        workspace finished before a coordinator restart is reused; a partial
        one stays on disk for inspection and parks the attempt.
        """
        ws = AttemptWorkspace(self.supervisor.store, attempt_id)
        try:
            if os.path.lexists(ws.root):
                if not (ws.root / "owner").is_file() or not ws.checkout.is_dir():
                    raise StateError("partial workspace allocation left for inspection")
                return None
            ws.allocate(codegraph=self.settings.codegraph)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            reason = f"workspace allocation failed: {exc}"
            store = self.supervisor.store
            run = store.load(self.supervisor.run_id)
            store.advance(run, attempt_id, "parked", stop_reason=reason)
            return WorkerEvent(attempt_id, "failure", reason)
        return None

    def poll(self, attempt_id: str) -> WorkerEvent | None:
        event = self.supervisor.poll(attempt_id)
        if event is not None:
            stack = self._relays.pop(attempt_id, None)
            if stack is not None:
                task = asyncio.ensure_future(stack.aclose())
                self._closing.add(task)
                task.add_done_callback(self._closing.discard)
        return event

    def stop_all(self) -> None:
        self.supervisor.stop_all()

    async def close(self) -> None:
        while self._relays:
            await self._relays.popitem()[1].aclose()
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)


def _scope(repo: Path, run: Run, attempt_id: str) -> WorkScope:
    spec = run.owner(attempt_id).spec_json
    return parse_scope(repo, json.loads(spec) if spec else {})


def _record_tested(
    store: RunStore, run_id: str, key: str, verdict: CombinedVerification
) -> Run:
    """Pin the passing combined commit as the attempt's tested candidate."""
    digest = hashlib.sha256(_canonical(verdict.record())).hexdigest()
    return store.advance(
        store.load(run_id),
        key,
        "prepared",
        checks=(digest,),
        tested_oid=verdict.combined_oid,
    )


def publication_message(issue_id: str, prepared: PreparedCandidate) -> str:
    """Deterministic publication message that satisfies the repository rules."""
    named = prepared.paths[0] if prepared.paths else ".beads/issues.jsonl"
    return (
        f"{issue_id}: Publish the tested parallel candidate\n\n"
        f"Integrate the candidate for {issue_id} onto the newest integration "
        f"head, touching `{named}` among its changed paths.\n\n"
        "The combined commit passed its criterion, targeted and affected "
        "checks in a disposable clone before the guarded close and export."
    )


def production_services(
    repo: Path, bd: BdClient, settings: Settings
) -> ServiceFactory:
    """Real supervisor, tracker queue, conflict graph and guarded publisher."""
    repo = repo.resolve()
    git = GitClient(repo)
    adapter = CodeGraphAdapter()
    budget = SuiteBudget()

    def build(claims: ClaimManager, run_id: str, events: EventLog) -> Services:
        store = claims.store
        monitor = ChangeMonitor(store)
        supervisor = AttemptSupervisor(claims, run_id, budget=budget)
        workers = _SupervisedWorkers(supervisor, settings)

        def base_oid() -> str:
            return git.head_oid()

        def intake(run: Run):
            queue = read_queue(bd, path=os.environ.get("PATH", ""))
            scopes = {
                entry.issue["id"]: parse_scope(repo, entry.issue)
                for entry in queue
                if entry.reason == "eligible"
            }
            active = Reservations.from_run(run).active
            for claim in run.claims:
                if claim.issue_id in active and claim.spec_json:
                    scopes[claim.issue_id] = parse_scope(repo, json.loads(claim.spec_json))
            widened = monitor.poll(run, scopes)
            edges = conflict_graph(
                git, base_oid(), widened, adapter=adapter, mode=settings.codegraph
            )
            return queue, edges

        def cpu(run: Run, packets: Mapping[str, Mapping[str, Any]]) -> CpuGate:
            scopes = {key: parse_scope(repo, packet) for key, packet in packets.items()}
            return budget.gate(scopes, workers.slots)

        def check(prepared: PreparedCandidate, lease: Any) -> CombinedVerification:
            probe = adapter.probe(prepared.checkout, settings.codegraph)
            return verify_combined(
                claims, run_id, prepared, lease=lease, codegraph=probe
            )

        def recheck(prepared: PreparedCandidate) -> CombinedVerification:
            # Recovery rebuilds its own combined checkout outside preparation.
            try:
                index_combined(prepared.checkout, settings.codegraph)
            except _Stop as stop:
                return CombinedVerification(
                    "infrastructure",
                    stop.result.reason,
                    prepared.combined_oid,
                    prepared.parent_oid,
                    prepared.tree_oid,
                )
            key = prepared.receipt.assignment.attempt_id
            scope = _scope(repo, store.load(run_id), key)
            return asyncio.run(budget.run(scope, lambda lease: check(prepared, lease)))

        async def integrate(receipt: CandidateReceipt) -> Outcome | Integrated:
            key = receipt.assignment.attempt_id
            loop = asyncio.get_running_loop()
            failure: Failure | None = None
            for _ in range(_STALE_LIMIT):
                prep = await loop.run_in_executor(
                    None, lambda: prepare_candidate(
                        claims, run_id, receipt, codegraph=settings.codegraph
                    )
                )
                failure = classify_preparation(prep)
                if failure is None and prep.candidate is not None:
                    prepared = prep.candidate
                    events.phase(
                        "verify combined commit",
                        issue=store.load(run_id).owner(key).issue_id,
                        attempt=key,
                        expected_seconds=600,
                        estimate="1-15 min",
                    )
                    scope = _scope(repo, store.load(run_id), key)
                    verdict = await budget.run(
                        scope, lambda lease: check(prepared, lease)
                    )
                    failure = classify_verification(verdict)
                    if failure is None:
                        run = _record_tested(store, run_id, key, verdict)
                        issue = run.owner(key).issue_id
                        published = Publisher(claims, run_id).commit_tested(
                            prepared, verdict, publication_message(issue, prepared)
                        )
                        if published.outcome == "committed":
                            done = confirm_publication(store, run_id, key, bd)
                            if done.outcome == "confirmed":
                                return "confirmed"
                            return Integrated("pending", done.reason, done.path)
                        if published.outcome == "pending":
                            return Integrated(
                                "pending", published.reason, published.path
                            )
                        # Refused publication wrote nothing; reopen preparation.
                        store.advance(store.load(run_id), key, "preparing")
                        failure = Failure("stale", published.reason)
                decision = reconcile(claims, run_id, key, failure, base_oid=base_oid())
                if decision.decision == "retry":
                    return "retry"
                if decision.decision == "parked":
                    return "parked"
                if decision.decision == "stop":
                    park(claims, run_id, key, failure)
                    return "parked"
            assert failure is not None
            park(
                claims,
                run_id,
                key,
                Failure("failure", f"stale {_STALE_LIMIT} times: {failure.reason}"),
            )
            return "parked"

        return Services(
            workers=workers,
            intake=intake,
            integrate=integrate,
            base_oid=base_oid,
            recheck=recheck,
            park=lambda event: park_worker_exit(claims, run_id, event),
            close=workers.close,
            cpu=cpu,
        )

    return build
