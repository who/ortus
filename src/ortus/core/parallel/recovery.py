"""Restart a parallel run: fence the old coordinator, then account for every attempt.

The serial orphan path sees only an ``in_progress`` claim. It cannot tell a
private candidate interrupted mid-run from someone else's work. A parallel
restart therefore accounts for each durable intent it owns, under
``grind_flock`` and before any new claim:

1. Rotate the coordinator epoch. Any snapshot an earlier coordinator still
   holds becomes stale, so its late writes raise instead of advancing state.
2. Snapshot each live attempt's handoff file before signalling anything, then
   fence its old process group. The group is signalled only when the PID, the
   PGID and the OS birth token all match the launch receipt. A reused PID
   therefore never receives a signal.
3. Replay any pending publication. While one stays pending, nothing else
   moves.
4. Compare every current attempt with live Git, process and tracker facts.
   Frozen candidates go back to the integration queue in arrival order, and a
   recorded but unlaunched retry is resumed exactly once. A fresh claim is
   released only when its workspace is provably empty. Partial, late or
   ambiguous work parks with its evidence, and a foreign claim is never
   written to.

Only confirmed workspaces are discarded. Everything else stays on disk for
the next run or for review.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import psutil

from ortus.core.bd import BdError
from ortus.core.checks import parse_criterion_checks
from ortus.core.codegraph import CodeGraphMode, CodeGraphProbe
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import (
    MAX_RESULT_BYTES,
    Assignment,
    ContractError,
    WorkerResult,
    WorkerSpec,
)
from ortus.core.parallel.handoff import CandidateReceipt
from ortus.core.parallel.publish import Exporter, export_tracker
from ortus.core.parallel.reconcile import (
    Failure,
    Reconciliation,
    classify_worker,
    park,
)
from ortus.core.parallel.recover_publish import (
    RECOVERY_COMMAND,
    Recheck,
    Recovery,
    resume_publication,
)
from ortus.core.parallel.state import Attempt, Run, StateError, _canonical
from ortus.core.parallel.sync import (
    TrackerPush,
    TrackerTarget,
    push_tracker,
    tracker_target,
)
from ortus.core.parallel.worker import WorkerEvent, _quiescent, matches_process
from ortus.core.parallel.workspace import AttemptWorkspace

#: Matches the supervisor's TERM-to-KILL grace.
GRACE = 2.0
RESULT = "runtime/result.json"
RECEIPT = "handoff/receipt.json"

#: Park one attempt with evidence. Defaults to the reconciler's guarded park.
Park = Callable[[ClaimManager, str, str, Failure], Reconciliation]
#: Parse a worker packet against the attempt's own assignment and checks.
ReadResult = Callable[[Run, str, bytes], WorkerResult]


@dataclass(frozen=True)
class Restart:
    """What a restart settled, in the order the coordinator should consume it."""

    run_id: str
    epoch: int
    publication: Recovery
    #: Verified handoffs not yet frozen, as worker events in arrival order.
    handoffs: tuple[WorkerEvent, ...] = ()
    #: Frozen candidates as (arrival, issue, attempt, receipt) queue entries.
    queued: tuple[tuple[int, str, str, CandidateReceipt], ...] = ()
    #: Debited replacement attempts that were never launched.
    retries: tuple[str, ...] = ()
    released: tuple[str, ...] = ()
    parked: tuple[str, ...] = ()
    review: tuple[str, ...] = ()
    #: Process groups this restart signalled after proving their identity.
    fenced: tuple[int, ...] = ()
    #: Confirmed attempt workspaces that were discarded.
    removed: tuple[str, ...] = ()
    reasons: dict[str, str] = field(default_factory=dict, compare=False)

    @property
    def frozen(self) -> bool:
        return self.publication.frozen

    @property
    def exit_code(self) -> int:
        """Nonzero while a park, a review or a publication still needs a person."""
        return 1 if self.frozen or self.parked or self.review else 0

    def report(self) -> str:
        if self.frozen:
            return self.publication.report()
        lines = [
            f"{key}: {verb} ({self.reasons.get(key, verb)})"
            for verb, keys in (("parked", self.parked), ("review", self.review))
            for key in keys
        ]
        if lines:
            lines.append(f"recover with: {RECOVERY_COMMAND}")
        return "\n".join(lines)


def _read_private(path: Path) -> bytes | None:
    """Read a worker file without following links. None means it is absent."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ContractError(f"unsafe worker file {path.name}: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ContractError(f"expected a private regular {path.name}")
        return stream.read(MAX_RESULT_BYTES + 1)


def _snapshot(attempt: Attempt) -> bytes | ContractError | None:
    try:
        return _read_private(Path(attempt.workspace) / RESULT)
    except ContractError as exc:
        return exc


def read_result(run: Run, attempt_id: str, raw: bytes) -> WorkerResult:
    """Parse a packet exactly as the supervisor would, minus the launch probe."""
    claim = run.owner(attempt_id)
    if not claim.spec_json:
        raise ContractError("missing durable issue spec")
    checks, errors = parse_criterion_checks(
        json.loads(claim.spec_json).get("acceptance_criteria")
    )
    if errors or not checks:
        raise ContractError("missing or invalid criterion checks")
    probe = CodeGraphProbe(CodeGraphMode.OFF, False, False, False)
    spec = WorkerSpec(
        Assignment.from_run(run, attempt_id),
        Path(claim.current.workspace),
        claim.spec_json,
        tuple(checks),
        probe,
        None,
    )
    return spec.parse_result(raw)


def _signal(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _settled(pgid: int, until: float) -> bool:
    while True:
        try:
            if _quiescent(pgid):
                return True
        except (ProcessLookupError, psutil.NoSuchProcess):
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(0.02)


def fence(attempt: Attempt, *, grace: float = GRACE) -> bool:
    """Stop an old worker group, but only one whose identity is proven.

    Returns True when this call signalled the group. A PID that no longer
    carries the recorded birth token belongs to someone else and is left alone.
    """
    if attempt.pgid is None or not matches_process(attempt):
        return False
    _signal(attempt.pgid, signal.SIGTERM)
    if not _settled(attempt.pgid, time.monotonic() + grace):
        # Prove the identity again: the leader may have been reaped meanwhile.
        if matches_process(attempt):
            _signal(attempt.pgid, signal.SIGKILL)
        if not _settled(attempt.pgid, time.monotonic() + grace):
            raise StateError(f"cannot fence worker group {attempt.pgid}")
    return True


def _commits(attempt: Attempt) -> int:
    """Count commits the worker made past its base, without trusting its hooks."""
    checkout = Path(attempt.workspace) / "checkout"
    if not checkout.is_dir():
        return 0
    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "rev-list",
            "--count",
            f"{attempt.base_oid}..HEAD",
        ],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise StateError(f"cannot inspect worker checkout: {proc.stderr.strip()}")
    return int(proc.stdout.strip() or 0)


def _empty(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return path.is_dir() and not path.is_symlink() and not any(path.iterdir())


def _load_receipt(run: Run, attempt_id: str) -> CandidateReceipt:
    """Reload a frozen receipt and bind it to the attempt's recorded digest."""
    attempt = run.owner(attempt_id).current
    raw = _read_private(Path(attempt.workspace) / RECEIPT)
    if raw is None:
        raise ContractError("missing frozen candidate receipt")
    if hashlib.sha256(raw).hexdigest() not in attempt.checks:
        raise ContractError("frozen receipt does not match the recorded digest")
    data = json.loads(raw)
    receipt = CandidateReceipt(Assignment(**data.pop("assignment")), **data)
    if _canonical(asdict(receipt)) != raw or receipt.assignment != Assignment.from_run(
        run, attempt_id
    ):
        raise ContractError("frozen receipt belongs to another assignment")
    if (receipt.candidate_oid, receipt.arrival) != (
        attempt.candidate_oid,
        attempt.arrival,
    ):
        raise ContractError("frozen receipt names another candidate")
    return receipt


class _Restart:
    def __init__(
        self,
        claims: ClaimManager,
        run_id: str,
        *,
        park_with: Park,
        parse: ReadResult,
    ):
        self.claims = claims
        self.store = claims.store
        self.run_id = run_id
        self.park_with = park_with
        self.parse = parse
        self.handoffs: list[tuple[int, str, WorkerEvent]] = []
        self.queued: list[tuple[int, str, str, CandidateReceipt]] = []
        self.retries: list[str] = []
        self.released: list[str] = []
        self.parked: list[str] = []
        self.review: list[str] = []
        self.removed: list[str] = []
        self.reasons: dict[str, str] = {}

    def run(self) -> Run:
        return self.store.load(self.run_id)

    def _review(self, key: str, reason: str) -> None:
        self.review.append(key)
        self.reasons[key] = reason

    def _park(self, key: str, attempt_id: str, failure: Failure) -> None:
        result = self.park_with(self.claims, self.run_id, attempt_id, failure)
        self.parked.append(key)
        detail = "; ".join(result.errors)
        self.reasons[key] = failure.reason + (f" ({detail})" if detail else "")

    # -- per phase ---------------------------------------------------------

    def account(self, key: str, pre: bytes | ContractError | None) -> None:
        run = self.run()
        claim = next(c for c in run.claims if c.issue_id == key)
        attempt = claim.current
        phase = attempt.phase
        if phase == "confirmed":
            self._discard(attempt)
        elif phase == "reserved":
            # A lost reply after the claim write is settled by a fresh read.
            result = self.claims.reconcile(run, attempt.attempt_id)
            if result.outcome == "review":
                self._review(key, result.reason)
            elif result.outcome == "claimed":
                self.account(key, None)
        elif phase == "claimed":
            if claim.retries:
                self.retries.append(attempt.attempt_id)
            else:
                self._release(key, attempt)
        elif phase == "releasing":
            self._release(key, attempt)
        elif phase == "launching":
            self._park(
                key,
                attempt.attempt_id,
                Failure("failure", "interrupted before the launch receipt"),
            )
        elif phase == "running":
            self._running(key, attempt, pre)
        elif phase == "handed_off":
            self._handed_off(key, run, attempt)
        elif phase in ("preparing", "prepared"):
            self._frozen(key, run, attempt)
        elif phase == "publishing":
            self._review(key, "publication still pending after replay")

    def _discard(self, attempt: Attempt) -> None:
        ws = AttemptWorkspace(self.store, attempt.attempt_id)
        if not ws.root.exists():
            return
        try:
            ws.cleanup()
        except (OSError, StateError):
            return  # An unproven workspace stays for inspection.
        self.removed.append(attempt.attempt_id)

    def _release(self, key: str, attempt: Attempt) -> None:
        """Release only a fresh, provably empty claim this run still owns."""
        run = self.run()
        attempt_id = attempt.attempt_id
        check = self.claims.check(run, attempt_id)
        if check.status == "unknown":
            self._review(key, check.reason)
            return
        if check.status == "lost":
            # Someone else owns it now. Record that and write nothing to bd.
            next_state = "released" if attempt.phase == "releasing" else "parked"
            self.store.advance(run, attempt_id, next_state)
            if next_state == "parked":
                self.parked.append(key)
                self.reasons[key] = f"ownership lost: {check.reason}"
            return
        if not _empty(Path(attempt.workspace)):
            self._park(
                key,
                attempt_id,
                Failure("failure", "unlaunched claim with a partial workspace"),
            )
            return
        claim = run.owner(attempt_id)
        if attempt.phase == "claimed":
            run = self.store.advance(run, attempt_id, "releasing")
        try:
            with self.claims.bd.no_snapshot():
                self.claims.bd.release_recovered(
                    claim.issue_id, claim.actor, attempt_id=attempt_id
                )
        except (BdError, OSError) as exc:
            self._review(key, f"guarded release failed: {exc}")
            return
        self.store.advance(run, attempt_id, "released")
        self.released.append(key)

    def _running(
        self, key: str, attempt: Attempt, pre: bytes | ContractError | None
    ) -> None:
        attempt_id = attempt.attempt_id
        post = _snapshot(attempt)
        if isinstance(pre, ContractError) or isinstance(post, ContractError):
            self._park(
                key, attempt_id, Failure("failure", f"unsafe handoff: {pre or post}")
            )
            return
        if post != pre:
            # Written or changed after the fence: never let it advance state.
            self._park(
                key, attempt_id, Failure("failure", "late packet rejected after fence")
            )
            return
        if pre is None:
            commits = _commits(attempt)
            reason = (
                f"{commits} unreported commit(s) preserved for review"
                if commits
                else "no handoff before the fence"
            )
            if attempt.stop_reason:
                reason = f"{attempt.stop_reason}: {reason}"
            self._park(key, attempt_id, Failure("failure", reason))
            return
        if attempt.stop_reason:
            # A checkpoint fences output written after it. Only review can
            # decide whether this packet predates the stop.
            self._park(
                key,
                attempt_id,
                Failure("failure", f"{attempt.stop_reason}: packet preserved"),
            )
            return
        run = self.run()
        try:
            result = self.parse(run, attempt_id, pre)
        except (ContractError, ValueError, TypeError, KeyError) as exc:
            self._park(key, attempt_id, Failure("failure", f"invalid handoff: {exc}"))
            return
        if result.outcome != "candidate":
            event = WorkerEvent(attempt_id, result.outcome, result.diagnostics, result)
            failure = classify_worker(event)
            assert failure is not None
            self._park(key, attempt_id, failure)
            return
        prior = (a.arrival or 0 for c in run.claims for a in c.attempts)
        arrival = max(prior, default=0) + 1
        self.store.advance(
            run,
            attempt_id,
            "handed_off",
            arrival=arrival,
            candidate_oid=result.candidate_oid,
            checks=(result.digest(),),
        )
        event = WorkerEvent(attempt_id, "candidate", result=result)
        self.handoffs.append((arrival, key, event))

    def _handed_off(self, key: str, run: Run, attempt: Attempt) -> None:
        attempt_id = attempt.attempt_id
        try:
            raw = _read_private(Path(attempt.workspace) / RESULT)
            if raw is None:
                raise ContractError("missing recorded handoff")
            result = self.parse(run, attempt_id, raw)
            if (
                result.outcome != "candidate"
                or result.digest() not in attempt.checks
                or result.candidate_oid != attempt.candidate_oid
            ):
                raise ContractError("packet differs from the recorded handoff")
        except (ContractError, ValueError, TypeError, KeyError) as exc:
            self._park(key, attempt_id, Failure("failure", f"invalid handoff: {exc}"))
            return
        assert attempt.arrival is not None
        event = WorkerEvent(attempt_id, "candidate", result=result)
        self.handoffs.append((attempt.arrival, key, event))

    def _frozen(self, key: str, run: Run, attempt: Attempt) -> None:
        attempt_id = attempt.attempt_id
        try:
            receipt = _load_receipt(run, attempt_id)
        except (ContractError, ValueError, TypeError, KeyError) as exc:
            self._park(key, attempt_id, Failure("failure", f"invalid receipt: {exc}"))
            return
        if attempt.phase == "prepared":
            # A pass recorded by the old coordinator is stale on restart.
            self.store.advance(run, attempt_id, "preparing")
        assert attempt.arrival is not None
        self.queued.append((attempt.arrival, key, attempt_id, receipt))


def recover_run(
    claims: ClaimManager,
    run_id: str,
    *,
    recheck: Recheck,
    grace: float = GRACE,
    park_with: Park = park,
    parse: ReadResult = read_result,
    export: Exporter = export_tracker,
    push: TrackerPush = push_tracker,
    target: TrackerTarget = tracker_target,
) -> Restart:
    """Account for every owned attempt of ``run_id`` before any new claim.

    Call under ``grind_flock``. A ``frozen`` result keeps the publication
    freeze and leaves the other attempts untouched for a later replay.
    """
    store = claims.store
    run = store.fence(store.load(run_id))
    epoch = run.coordinator
    live = [
        claim.current
        for claim in run.claims
        if claim.current.phase in ("launching", "running")
    ]
    # Evidence first: a packet that appears only after the signal is late.
    evidence = {a.attempt_id: _snapshot(a) for a in live}
    fenced = tuple(
        a.pgid for a in live if a.pgid is not None and fence(a, grace=grace)
    )

    publication = resume_publication(
        claims, run_id, recheck=recheck, export=export, push=push, target=target
    )
    if publication.frozen:
        return Restart(run_id, epoch, publication, fenced=fenced)

    restart = _Restart(claims, run_id, park_with=park_with, parse=parse)
    for claim in store.load(run_id).claims:
        restart.account(claim.issue_id, evidence.get(claim.current.attempt_id))
    return Restart(
        run_id,
        epoch,
        publication,
        handoffs=tuple(event for *_, event in sorted(restart.handoffs, key=lambda h: h[:2])),
        queued=tuple(sorted(restart.queued, key=lambda q: q[:2])),
        retries=tuple(restart.retries),
        released=tuple(restart.released),
        parked=tuple(restart.parked),
        review=tuple(restart.review),
        fenced=fenced,
        removed=tuple(restart.removed),
        reasons=restart.reasons,
    )
