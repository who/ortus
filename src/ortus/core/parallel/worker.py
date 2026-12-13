"""Coordinator-owned, independently polled parallel implementation sessions."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import psutil

from ortus.core.codegraph import (
    CodeGraphAdapter,
    CodeGraphMode,
    CodeGraphPhase,
    CodeGraphUnavailable,
    parse_transcript,
    require_handshake,
    sync_before_launch,
)
from ortus.core.parallel.budget import SuiteBudget, SuiteLease
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import RetryInput, WorkerResult, WorkerSpec
from ortus.core.parallel.isolation import WorkerSandbox
from ortus.core.parallel.scope import parse_scope
from ortus.core.parallel.state import Attempt, Run, StateError
from ortus.core.parallel.transport import RelaySettings
from ortus.core.parallel.workspace import AttemptWorkspace
from ortus.core.profiles import AgentProfile


@dataclass(frozen=True)
class WorkerEvent:
    attempt_id: str
    outcome: str
    reason: str = ""
    result: WorkerResult | None = None


@dataclass
class _Handle:
    process: subprocess.Popen[bytes]
    receipt: Attempt
    spec: WorkerSpec
    logs: Path
    deadline: float | None
    lease: SuiteLease
    kill_at: float | None = None


def _birth(pid: int) -> str:
    # Use the OS creation time at full precision on both Linux and macOS.
    return psutil.Process(pid).create_time().hex()


def matches_process(attempt: Attempt) -> bool:
    """Recovery must never infer ownership from the PID alone."""
    pid = attempt.pid
    if not pid or pid != attempt.pgid:
        return False
    try:
        # The gated process was verified as a session leader and cannot
        # change groups. getpgid may no longer see an unreaped zombie.
        return _birth(pid) == attempt.start_token
    except (ProcessLookupError, psutil.NoSuchProcess):
        return False


def _live(pid: int) -> bool:
    return psutil.Process(pid).status() not in (
        psutil.STATUS_ZOMBIE,
        psutil.STATUS_DEAD,
    )


def _quiescent(leader: int) -> bool:
    # Leave the leader waitable until its entire group has finished. Even a
    # zombie pins its PID, so a later killpg cannot hit a recycled group.
    if _live(leader):
        return False
    for pid in psutil.pids():
        try:
            if pid != leader and os.getpgid(pid) == leader and _live(pid):
                return False
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
    return True


class AttemptSupervisor:
    """One writer under grind_flock. Poll each launched ID until it emits an event."""

    def __init__(
        self,
        claims: ClaimManager,
        run_id: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        budget: SuiteBudget | None = None,
    ):
        self.claims = claims
        self.store = claims.store
        self.run_id = run_id
        self.clock = clock
        self.budget = budget or SuiteBudget()
        self._handles: dict[str, _Handle] = {}
        self._stopping = False

    def _run(self) -> Run:
        # Sibling claims and integrations may change the snapshot across awaits.
        return self.store.load(self.run_id)

    async def launch(
        self,
        attempt_id: str,
        relay: RelaySettings,
        *,
        profile: AgentProfile,
        codegraph: CodeGraphMode,
        slots: int | None = None,
        timeout: float,
        retry: RetryInput | None = None,
    ) -> WorkerEvent | None:
        """Start an allocated claim. A refused launch returns its terminal event."""
        if self._stopping:
            raise StateError("dispatch stopped")
        intent = self.claims.before_launch(self._run(), attempt_id)
        if intent.outcome != "launching":
            return WorkerEvent(attempt_id, intent.outcome, intent.reason)
        ws = AttemptWorkspace(self.store, attempt_id)

        def prepare() -> tuple[WorkerSpec, list[str]]:
            adapter = CodeGraphAdapter()
            graph = adapter.probe(ws.checkout, codegraph)
            sync = sync_before_launch(adapter, ws.checkout, graph)
            (ws.logs / "codegraph.log").write_text(sync.log_line() + "\n")
            if codegraph is CodeGraphMode.REQUIRED and sync.skipped:
                raise CodeGraphUnavailable("missing private CodeGraph sync")
            spec = WorkerSpec.from_run(intent.run, attempt_id, graph, retry=retry)
            return spec, spec.prepare(profile=profile)

        lease = None
        try:
            spec, argv = await asyncio.to_thread(prepare)
            scope = parse_scope(ws.checkout, json.loads(spec.issue_json))
            lease = await self.budget.acquire(scope, slots=slots)
            if self._stopping:
                raise StateError("dispatch stopped")
            proc = await WorkerSandbox(ws, relay).start_gated(argv, lease=lease)
            assert proc.stdin is not None
            try:
                with proc.stdin:
                    check = await asyncio.to_thread(
                        self.claims.check, self._run(), attempt_id
                    )
                    if check.status != "owned":
                        raise StateError(check.reason)
                    run = self._run()
                    if self._stopping or run.owner(attempt_id).current.stop_reason:
                        raise StateError("dispatch stopped")
                    if os.getpgid(proc.pid) != proc.pid or not _live(proc.pid):
                        raise StateError("missing gated session leader")
                    run = self.store.advance(
                        run,
                        attempt_id,
                        "running",
                        pid=proc.pid,
                        pgid=proc.pid,
                        start_token=_birth(proc.pid),
                        timeout_seconds=timeout,
                    )
                    receipt = run.owner(attempt_id).current
                    deadline = self.clock() + timeout if timeout else None
                    self._handles[attempt_id] = _Handle(
                        proc, receipt, spec, ws.logs, deadline, lease
                    )
                    lease = None  # The handle now owns it until group exit.
                    os.write(proc.stdin.fileno(), b"G")
            except BaseException:
                # EOF aborts an unreleased bootstrap even on coordinator death.
                if attempt_id not in self._handles:
                    proc.wait()
                raise
        except (
            OSError,
            ValueError,
            RuntimeError,
            psutil.Error,
            asyncio.TimeoutError,
        ) as exc:
            if attempt_id in self._handles:
                self.checkpoint(attempt_id, f"release failed: {exc}")
                return None
            run = self._run()
            reason = f"launch failed: {exc}"
            self.store.advance(run, attempt_id, "parked", stop_reason=reason)
            return WorkerEvent(attempt_id, "failure", reason)
        finally:
            if lease is not None:
                lease.release()
        return None

    def checkpoint(self, attempt_id: str, reason: str) -> None:
        """Persist a stop intent before TERM, including when fencing an old run."""
        run = self._run()
        current = run.owner(attempt_id).current
        if not current.stop_reason:
            self.store.checkpoint(run, attempt_id, reason)

    def stop_all(self) -> None:
        """Begin interrupt cleanup for all groups. Keep polling through the grace."""
        self._stopping = True
        for key, handle in self._handles.items():
            self.checkpoint(key, "interrupted")
            self._terminate(handle)

    def _terminate(self, handle: _Handle) -> None:
        now = self.clock()
        if handle.kill_at is not None and now < handle.kill_at:
            return
        if not matches_process(handle.receipt):
            raise StateError("cannot prove worker identity")
        sig = signal.SIGTERM if handle.kill_at is None else signal.SIGKILL
        try:
            os.killpg(handle.process.pid, sig)
        except ProcessLookupError:
            pass
        handle.kill_at = now + 2 if sig == signal.SIGTERM else float("inf")

    def poll(self, attempt_id: str) -> WorkerEvent | None:
        """Never wait on a live group or use tracker activity as an exit signal."""
        handle = self._handles[attempt_id]
        run = self._run()
        current = run.owner(attempt_id).current
        if replace(current, stop_reason=None) != handle.receipt:
            raise StateError("superseded worker receipt")
        if not matches_process(current):
            raise StateError("cannot prove worker identity")
        if not _quiescent(handle.process.pid):
            if current.stop_reason:
                self._terminate(handle)
            elif handle.deadline is not None and self.clock() >= handle.deadline:
                self.checkpoint(attempt_id, "timeout")
                self._terminate(handle)
            return None

        code = handle.process.wait()
        del self._handles[attempt_id]
        handle.lease.release()
        if current.stop_reason == "interrupted":
            # Remain unfinished so restart must reconcile the private workspace.
            return WorkerEvent(attempt_id, "interrupted", current.stop_reason)
        reason = current.stop_reason
        result = None
        if not reason and code:
            reason = f"worker exited {code}"
        if not reason:
            try:
                summary = parse_transcript(
                    handle.logs / "stdout.jsonl",
                    phase=CodeGraphPhase.IMPLEMENTATION,
                    probe=handle.spec.graph,
                )
                # This private Claude session registers exactly one server.
                # An unrelated call cannot substitute for its node lookup.
                summary.events = [
                    event
                    for event in summary.events
                    if event.tool == "mcp__codegraph__codegraph_node"
                    and event.hit is True
                ]
                require_handshake(summary)
                result = handle.spec.read_result()
            except (
                OSError,
                ValueError,
                TypeError,
                AttributeError,
                RuntimeError,
            ) as exc:
                reason = f"invalid handoff: {exc}"

        if result and result.outcome == "candidate":
            prior = (a.arrival or 0 for c in run.claims for a in c.attempts)
            self.store.advance(
                run,
                attempt_id,
                "handed_off",
                arrival=max(prior, default=0) + 1,
                candidate_oid=result.candidate_oid,
                checks=(result.digest(),),
            )
            return WorkerEvent(attempt_id, "candidate", result=result)
        if result:
            reason = result.diagnostics
        self.store.advance(run, attempt_id, "parked", stop_reason=reason)
        return WorkerEvent(
            attempt_id, result.outcome if result else "failure", reason, result
        )
