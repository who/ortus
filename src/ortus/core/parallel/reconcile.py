"""Reconcile one failed integration attempt: one fresh attempt, else park it.

Worker exits, preparation results and combined verification verdicts map to a
typed :class:`Failure`. Only an actual merge conflict or a newly failing
combined check may spend the claim's single retry; an observed overlap never
does. Infrastructure faults stop without writing anything, so the attempt stays
in place for another try, and a stale verdict simply asks for preparation again.

A retry writes its intent (the original diff, diagnostics and evidence paths)
beside the failed attempt and then debits the claim, binding the intent's digest
in the same atomic run write that reserves the replacement. The actor and task
slot carry over. A restart replays the same debit and never grants a third
attempt.

Everything else parks: the attempt keeps its evidence, the claim stays ours, and
the tracker receives a guarded ``human`` label plus one uniquely marked comment.
Plan gaps carry the literal ``PLAN-GAP``. When ownership was lost nothing is
written to the tracker; when a tracker write fails the result is nonzero and a
later call completes it without duplicating anything.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ortus.core.bd import BdError
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import RetryInput
from ortus.core.parallel.prepare import Preparation
from ortus.core.parallel.state import Attempt, Claim, Run, StateError, _canonical
from ortus.core.parallel.verify import CombinedVerification
from ortus.core.parallel.worker import WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace

Kind = Literal[
    "conflict",
    "regression",
    "plan_gap",
    "protected",
    "failure",
    "infrastructure",
    "stale",
]
Decision = Literal["retry", "parked", "stop", "again"]

#: The only failures that may spend the claim's single fresh attempt.
RETRYABLE: frozenset[str] = frozenset({"conflict", "regression"})
PLAN_GAP = "PLAN-GAP"
HUMAN_LABEL = "human"
PARK_MARKER = "ortus-parallel-park"
RETRY_INTENT = "retry.json"
PARK_RECORD = "park.json"
_EVIDENCE_LIMIT = 4_000


@dataclass(frozen=True)
class Failure:
    kind: Kind
    reason: str
    paths: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reconciliation:
    decision: Decision
    reason: str
    attempt_id: str = ""
    errors: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        """Nonzero while a stop or an unfinished park write needs another pass."""
        return 1 if self.errors or self.decision == "stop" else 0


def classify_worker(event: WorkerEvent) -> Failure | None:
    """A worker that handed off a candidate has not failed yet."""
    if event.outcome == "candidate":
        return None
    reason = event.reason or event.outcome
    if event.outcome == "plan_gap":
        return Failure("plan_gap", reason)
    if event.outcome == "failure":
        # Timeouts and ordinary worker failures park; neither earns a retry.
        return Failure("failure", reason)
    return Failure("infrastructure", reason)


def classify_preparation(result: Preparation) -> Failure | None:
    if result.outcome == "prepared":
        return None
    if result.outcome == "conflict":
        return Failure("conflict", result.reason, result.paths)
    if result.outcome == "park":
        return Failure("protected", result.reason, result.paths)
    if result.reason.startswith(PLAN_GAP):
        return Failure("plan_gap", result.reason, result.paths)
    return Failure("infrastructure", result.reason, result.paths)


def classify_verification(result: CombinedVerification) -> Failure | None:
    evidence = (str(result.evidence),) if result.evidence else ()
    if result.verdict == "passed":
        return None
    if result.verdict == "failed":
        return Failure("regression", result.reason, evidence=evidence)
    if result.verdict == "stale":
        return Failure("stale", result.reason, evidence=evidence)
    return Failure("infrastructure", result.reason, evidence=evidence)


def _locate(run: Run, attempt_id: str) -> tuple[Claim, Attempt]:
    """Find an attempt even after a retry superseded it."""
    for claim in run.claims:
        for attempt in claim.attempts:
            if attempt.attempt_id == attempt_id:
                return claim, attempt
    raise StateError("unknown attempt")


def _write_once(path: Path, data: bytes) -> None:
    """Replace atomically so a crash never leaves a partial record."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def _excerpt(path: str) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(unreadable: {exc})"
    return text.strip()[:_EVIDENCE_LIMIT]


def _diagnostics(failure: Failure) -> str:
    lines = [f"{failure.kind}: {failure.reason}"]
    if failure.paths:
        lines.append("Paths: " + ", ".join(failure.paths))
    for path in failure.evidence:
        lines.append(f"Evidence {path}:\n{_excerpt(path)}")
    return "\n".join(lines)


def _intent_check(digest: str) -> str:
    return f"retry-intent sha256:{digest}"


def retry_input(run: Run, attempt_id: str) -> RetryInput | None:
    """Load the replacement's bound retry intent, or None for a first attempt."""
    claim = run.owner(attempt_id)
    if not claim.retries:
        return None
    original = claim.attempts[0]
    path = Path(original.workspace) / RETRY_INTENT
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if _intent_check(digest) not in original.checks:
        raise StateError("retry intent does not match the recorded debit")
    intent = json.loads(raw)
    if intent.get("attempt_id") != original.attempt_id:
        raise StateError("retry intent belongs to another attempt")
    return RetryInput(intent["original_diff"], intent["diagnostics"])


def pending_retries(run: Run) -> tuple[str, ...]:
    """Replacement attempts debited before a restart but not yet launched."""
    return tuple(
        claim.current.attempt_id
        for claim in run.claims
        if claim.retries and claim.current.phase == "claimed"
    )


def reconcile(
    claims: ClaimManager,
    run_id: str,
    attempt_id: str,
    failure: Failure,
    *,
    base_oid: str,
) -> Reconciliation:
    """Spend the single retry on a conflict or regression, else park the work."""
    store = claims.store
    run = store.load(run_id)
    claim, attempt = _locate(run, attempt_id)
    if attempt is not claim.current:
        # A restart replays a debit that already landed. Never debit again.
        replacement = claim.attempts[attempt.epoch]
        return Reconciliation("retry", failure.reason, replacement.attempt_id)
    if failure.kind == "infrastructure":
        return Reconciliation("stop", failure.reason)
    if failure.kind == "stale":
        return Reconciliation("again", failure.reason)
    if failure.kind in RETRYABLE and not claim.retries:
        if attempt.phase != "preparing":
            return park(
                claims,
                run_id,
                attempt_id,
                Failure(
                    "plan_gap",
                    f"{PLAN_GAP}: cannot prove retry state from phase {attempt.phase}",
                    failure.paths,
                    failure.evidence,
                ),
            )
        check = claims.check(run, attempt_id)
        if check.status == "unknown":
            return Reconciliation("stop", check.reason)
        if check.status == "owned":
            ws = AttemptWorkspace(store, attempt_id)
            reason = "empty original diff"
            try:
                diff = (ws.root / "handoff" / "candidate.patch").read_text(
                    encoding="utf-8"
                )
            except (OSError, UnicodeDecodeError) as exc:
                diff = ""
                reason = f"cannot read the original diff: {exc}"
            if diff.strip():
                payload = _canonical(
                    {
                        "attempt_id": attempt_id,
                        "kind": failure.kind,
                        "reason": failure.reason,
                        "base_oid": base_oid,
                        "original_diff": diff,
                        "diagnostics": _diagnostics(failure),
                        "evidence": list(failure.evidence),
                        "paths": list(failure.paths),
                    }
                )
                _write_once(ws.root / RETRY_INTENT, payload)
                digest = hashlib.sha256(payload).hexdigest()
                run = store.retry(
                    run, attempt_id, base_oid, checks=(_intent_check(digest),)
                )
                replacement = _locate(run, attempt_id)[0].current
                return Reconciliation("retry", failure.reason, replacement.attempt_id)
            failure = Failure("failure", reason, failure.paths, failure.evidence)
    return park(claims, run_id, attempt_id, failure)


def _comment(claim: Claim, attempt: Attempt, failure: Failure, marker: str) -> str:
    head = f"{PLAN_GAP}: " if failure.kind == "plan_gap" else "Parked: "
    reason = failure.reason.removeprefix(f"{PLAN_GAP}: ")
    lines = [
        f"{head}parallel grind parked {claim.issue_id} ({failure.kind}).",
        "",
        f"Reason: {reason}",
        f"Attempts: {', '.join(a.attempt_id for a in claim.attempts)}",
        f"Workspace: {attempt.workspace}",
    ]
    if failure.paths:
        lines.append("Paths: " + ", ".join(failure.paths))
    for path in failure.evidence:
        lines.append(f"Evidence: {path}")
    lines += [
        "",
        f"The claim stays with {claim.actor} for review; after resolving it, "
        f"run: bd label remove {claim.issue_id} {HUMAN_LABEL}.",
        marker,
    ]
    return "\n".join(lines)


def park(
    claims: ClaimManager, run_id: str, attempt_id: str, failure: Failure
) -> Reconciliation:
    """Preserve the attempt and claim, then flag the issue once for review."""
    store = claims.store
    run = store.load(run_id)
    claim = run.owner(attempt_id)
    attempt = claim.current
    ws = AttemptWorkspace(store, attempt_id)
    record = ws.root / PARK_RECORD
    if not record.exists():
        _write_once(
            record,
            _canonical(
                {
                    "attempt_id": attempt_id,
                    "kind": failure.kind,
                    "reason": failure.reason,
                    "paths": list(failure.paths),
                    "evidence": list(failure.evidence),
                }
            ),
        )
    if attempt.phase != "parked":
        run = store.advance(
            run, attempt_id, "parked", stop_reason=f"{failure.kind}: {failure.reason}"
        )
        claim = run.owner(attempt_id)
        attempt = claim.current

    check = claims.check(run, attempt_id)
    if check.status == "lost":
        # Someone else owns the issue now. Keep our evidence, write nothing.
        return Reconciliation("parked", f"ownership lost: {check.reason}", attempt_id)
    if check.status == "unknown":
        return Reconciliation(
            "parked", failure.reason, attempt_id, (f"ownership: {check.reason}",)
        )

    bd = claims.bd
    key = claim.issue_id
    marker = f"<!-- {PARK_MARKER} {attempt_id} -->"
    errors: list[str] = []
    try:
        with bd.no_snapshot():
            labels = bd.show(key).get("labels") or ()
            if HUMAN_LABEL not in labels:
                bd.add_label(key, HUMAN_LABEL, actor=claim.actor)
    except (BdError, OSError, AttributeError, TypeError) as exc:
        errors.append(f"label: {exc}")
    try:
        with bd.no_snapshot():
            if not bd.has_comment(key, marker):
                bd.add_comment(key, _comment(claim, attempt, failure, marker))
    except (BdError, OSError) as exc:
        errors.append(f"comment: {exc}")
    return Reconciliation("parked", failure.reason, attempt_id, tuple(errors))


def park_worker_exit(
    claims: ClaimManager, run_id: str, event: WorkerEvent
) -> Reconciliation | None:
    """Route a failed or plan-gap worker exit to review; ignore anything else."""
    failure = classify_worker(event)
    if failure is None or failure.kind == "infrastructure":
        return None
    return park(claims, run_id, event.attempt_id, failure)
