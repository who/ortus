"""Read a fresh queue, then plan one batch without claiming any work."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Literal, Mapping

from ortus.core.bd import BdClient
from ortus.core.checks import missing_check_programs
from ortus.core.grind_loop import EXCLUDED_LABELS
from ortus.core.parallel.budget import CpuGate
from ortus.core.parallel.conflicts import Conflict, Edges
from ortus.core.parallel.state import Run
from ortus.core.readiness import validate_issue


@dataclass(frozen=True)
class Eligibility:
    issue: Mapping[str, Any]
    reason: Literal[
        "eligible", "unavailable", "excluded", "epic", "blocked", "unready", "missing-program"
    ]
    detail: str = ""


def _inspect(bd: BdClient, issue_id: str, path: str) -> Eligibility:
    issue = bd.show(issue_id)
    if issue.get("id") != issue_id:
        raise ValueError(f"unexpected tracker response for {issue_id}")
    if issue.get("status") != "open" or issue.get("assignee"):
        return Eligibility(issue, "unavailable")
    if set(EXCLUDED_LABELS).intersection(issue.get("labels") or ()):
        return Eligibility(issue, "excluded")
    if str(issue.get("issue_type") or issue.get("type")).strip().lower() == "epic":
        return Eligibility(issue, "epic")

    # As in ClaimManager, a parent is not a blocker and the embedded status
    # of a blocking dependency is not proof that it is still closed.
    blockers = {
        dep["id"] for dep in issue.get("dependencies", ())
        if dep["dependency_type"] in ("blocks", "until")
    }
    for key in sorted(blockers):
        blocker = bd.show(key)
        if blocker.get("id") != key or blocker.get("status") != "closed":
            return Eligibility(issue, "blocked", key)

    report = validate_issue(issue)
    if not report.ready:
        return Eligibility(issue, "unready", report.diagnostic())
    missing = missing_check_programs(issue.get("acceptance_criteria"), path=path)
    if missing:
        return Eligibility(issue, "missing-program", ", ".join(missing))
    return Eligibility(issue, "eligible")


def read_queue(bd: BdClient, *, path: str) -> tuple[Eligibility, ...]:
    """Refresh before each dispatch using the worker PATH and full packets."""
    with bd.no_snapshot():
        rows = bd.list_ready(exclude_labels=EXCLUDED_LABELS, unlimited=True)
        return tuple(_inspect(bd, key, path) for key in sorted({row["id"] for row in rows}))


@dataclass(frozen=True)
class Reservations:
    """One task per live issue, even when its worker has handed off."""

    active: frozenset[str] = frozenset()
    workers: frozenset[str] = frozenset()
    confirmed: frozenset[str] = frozenset()
    retired: frozenset[str] = frozenset()

    @classmethod
    def from_run(cls, run: Run) -> Reservations:
        """Rebuild after each event. Only the current attempt consumes slots."""
        phases = {claim.issue_id: claim.current.phase for claim in run.claims}
        confirmed = frozenset(key for key, phase in phases.items() if phase == "confirmed")
        # RunStore permits only one claim per issue, including failed claims.
        retired = frozenset(
            key for key, phase in phases.items() if phase in ("unclaimed", "released", "parked")
        )
        workers = frozenset(
            key for key, phase in phases.items()
            if phase in ("reserved", "claimed", "launching", "running")
        )
        return cls(frozenset(phases) - confirmed - retired, workers, confirmed, retired)


@dataclass(frozen=True)
class Decision:
    issue_id: str
    reason: Literal["dispatch", "jobs", "tasks", "cpu", "conflict", "fairness"]
    blocker: str = ""
    evidence: tuple[Conflict, ...] = ()


@dataclass(frozen=True)
class Batch:
    decisions: tuple[Decision, ...]
    reservations: Reservations

    @property
    def dispatch(self) -> tuple[str, ...]:
        return tuple(d.issue_id for d in self.decisions if d.reason == "dispatch")

    @property
    def waiting(self) -> bool:
        """An empty dispatch drains the run only when no work is outstanding."""
        return not self.dispatch and bool(self.reservations.active)


def select_batch(
    queue: Iterable[Eligibility],
    edges: Edges,
    reservations: Reservations,
    *,
    jobs: int,
    tasks: int,
    cpu: CpuGate | None = None,
) -> Batch:
    """Plan against conflict_graph edges covering active and eligible issues.

    ``cpu`` is a fresh budget sample: a candidate within the job and task caps
    that the budget would not grant right now waits with reason ``cpu``.
    Reserve both slots before claim. Discard the plan and refresh from the run
    and tracker on any event, including a lost claim.
    """
    if jobs < 1 or tasks < 0:
        raise ValueError("jobs must be positive and tasks nonnegative")
    charged = reservations.active | reservations.confirmed
    seen = set(charged | reservations.retired)
    candidates = sorted(
        (entry.issue for entry in queue if entry.reason == "eligible"),
        key=lambda issue: (int(issue["priority"]), issue["id"]),
    )
    # Active owners take precedence in diagnostics, then earlier candidates
    # in scheduling order. A waiting owner protects only its own conflicts.
    owners = sorted(reservations.active)
    decisions: list[Decision] = []
    selected: set[str] = set()
    for issue in candidates:
        key = issue["id"]
        if key in seen:
            continue
        seen.add(key)
        if tasks and len(charged) + len(selected) >= tasks:
            decisions.append(Decision(key, "tasks"))
            continue
        if len(reservations.workers) + len(selected) >= jobs:
            decisions.append(Decision(key, "jobs"))
            continue
        if cpu is not None and (key in cpu.refused or len(selected) >= cpu.room):
            # Unlike the monotone job and task caps, a refusal can be specific
            # to this issue, so it keeps its conflicts against later work.
            decisions.append(Decision(key, "cpu"))
            owners.append(key)
            continue
        for peer in owners:
            evidence = edges.get((min(key, peer), max(key, peer)))
            if evidence:
                decisions.append(Decision(
                    key,
                    "conflict" if peer in reservations.active or peer in selected else "fairness",
                    peer,
                    evidence,
                ))
                break
        else:
            decisions.append(Decision(key, "dispatch"))
            selected.add(key)
        owners.append(key)

    return Batch(
        tuple(decisions),
        replace(
            reservations,
            active=reservations.active | selected,
            workers=reservations.workers | selected,
        ),
    )
