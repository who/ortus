"""One coordinator-owned claim at a time, under the repository grind lock."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping
from uuid import uuid4

from ortus.core.bd import BdClient, BdError
from ortus.core.grind_loop import EXCLUDED_LABELS
from ortus.core.parallel.state import (
    Claim,
    Run,
    RunStore,
    StateError,
    scope_snapshot,
    work_revision,
)


@dataclass(frozen=True)
class ClaimResult:
    run: Run
    attempt_id: str
    outcome: Literal["claimed", "launching", "refresh", "review"]
    reason: str = ""


@dataclass(frozen=True)
class ClaimCheck:
    status: Literal["owned", "lost", "changed", "unknown"]
    reason: str = ""


class ClaimManager:
    """Bind a selected full bd packet to its reservation and current attempt."""

    def __init__(self, store: RunStore, bd: BdClient):
        self.store = store
        self.bd = bd

    def claim(
        self, run: Run, issue: Mapping[str, Any], *, base_oid: str
    ) -> ClaimResult:
        """Persist intent before the sole claim write. Never replay a lost reply."""
        run = self.store.reserve(
            run, issue, actor=f"ortus-{run.run_id}-{uuid4()}", base_oid=base_oid
        )
        claim = run.claims[-1]
        with self.bd.no_snapshot():
            try:
                self.bd.claim(claim.issue_id, claim.actor)
            except (BdError, OSError):
                # The write may have landed. Only a fresh read can decide.
                pass
        return self.reconcile(run, claim.current.attempt_id)

    def reconcile(self, run: Run, attempt_id: str) -> ClaimResult:
        """Resolve a reserved intent, including after a coordinator restart."""
        return self._confirm(run, attempt_id, "reserved")

    def before_launch(self, run: Run, attempt_id: str) -> ClaimResult:
        """Only a launching result authorizes spawn, including on retry."""
        return self._confirm(run, attempt_id, "claimed")

    def check(self, run: Run, attempt_id: str) -> ClaimCheck:
        """Read-only assignment check for dispatch, validation and recovery."""
        claim = run.owner(attempt_id)
        if claim.spec_json is None:
            return ClaimCheck("unknown", "missing durable issue spec")
        with self.bd.no_snapshot():
            try:
                issue = self.bd.show(claim.issue_id)
                return self._inspect(claim, issue)
            except (BdError, KeyError, TypeError, ValueError, OSError) as exc:
                return ClaimCheck("unknown", f"cannot verify assignment: {exc}")

    def _inspect(self, claim: Claim, issue: dict[str, Any]) -> ClaimCheck:
        if not isinstance(issue, dict) or issue.get("id") != claim.issue_id:
            return ClaimCheck("unknown", "unexpected issue identity")
        status, actor = issue.get("status"), issue.get("assignee")
        if status in ("closed", "open") or (
            status == "in_progress" and actor and actor != claim.actor
        ):
            return ClaimCheck("lost", "issue no longer owned")
        if status != "in_progress" or actor != claim.actor:
            return ClaimCheck("unknown", "cannot establish claim ownership")
        if set(issue.get("labels", ())).intersection(EXCLUDED_LABELS):
            return ClaimCheck("changed", "excluded label")
        if work_revision(issue) != claim.revision:
            return ClaimCheck("changed", "work revision changed")
        if scope_snapshot(issue) != claim.scope_json:
            return ClaimCheck("changed", "parallel scope changed")
        # Claimed issues disappear from bd ready. Dependency status is
        # deliberately outside the work revision and needs its own fresh read.
        for dep in issue.get("dependencies", ()):
            if dep["dependency_type"] not in ("blocks", "until"):
                continue
            blocker = self.bd.show(dep["id"])
            if (
                not isinstance(blocker, dict)
                or blocker.get("id") != dep["id"]
                or blocker.get("status")
                not in ("open", "in_progress", "blocked", "deferred", "closed")
            ):
                return ClaimCheck("unknown", "cannot verify blocker")
            if blocker["status"] != "closed":
                return ClaimCheck("changed", f"live blocker {dep['id']}")
        return ClaimCheck("owned")

    def _confirm(
        self, run: Run, attempt_id: str, expected: Literal["reserved", "claimed"]
    ) -> ClaimResult:
        claim = run.owner(attempt_id)
        if claim.current.phase != expected:
            raise StateError(f"expected {expected} attempt")
        check = self.check(run, attempt_id)
        if check.status == "unknown":
            # Keep the last intent unfinished for inspection or another read.
            return ClaimResult(run, attempt_id, "review", check.reason)
        if check.status == "lost":
            next_state = "unclaimed" if expected == "reserved" else "parked"
            run = self.store.advance(run, attempt_id, next_state)
            return ClaimResult(run, attempt_id, "refresh", check.reason)

        if expected == "reserved":
            run = self.store.advance(run, attempt_id, "claimed")
        if check.status == "changed":
            # A retry has an earlier candidate to preserve even if the new
            # workspace is empty. Never release that claim automatically.
            if claim.retries:
                run = self.store.advance(run, attempt_id, "parked")
                return ClaimResult(run, attempt_id, "review", check.reason)
            run = self.store.advance(run, attempt_id, "releasing")
            try:
                self.bd.release_recovered(
                    claim.issue_id, claim.actor, attempt_id=attempt_id
                )
            except (BdError, OSError) as exc:
                return ClaimResult(run, attempt_id, "review", f"{check.reason}: {exc}")
            run = self.store.advance(run, attempt_id, "released")
            return ClaimResult(run, attempt_id, "refresh", check.reason)

        if expected == "reserved":
            return ClaimResult(run, attempt_id, "claimed")
        run = self.store.advance(run, attempt_id, "launching")
        return ClaimResult(run, attempt_id, "launching")
