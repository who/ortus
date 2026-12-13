"""Ordered coordinator events for parallel grind, joined by identity.

Events are appended to the ordinary grind log as stamped lines whose body is
``parallel-event <json>``. The serial cost parser matches stamped bodies by
marker and ignores this one, so serial logs and their readers are unchanged.
Every event carries one coordinator sequence number; same-tick order is that
sequence, never the clock.
"""

from __future__ import annotations

import datetime as _dt
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ortus.core import output
from ortus.core.cost import RunCost
from ortus.core.spill import redact_secrets

MARKER = "parallel-event "
EXCERPT_LIMIT = 400
#: Phases expected to run longer than this get a coarse estimate on stderr.
LONG_PHASE_SECONDS = 5.0

#: What a piece of evidence is. A forecast is planning's guess; the rest are
#: observed facts and stay distinct from it and from each other.
EVIDENCE_KINDS = frozenset(
    {
        "forecast",
        "observed-expansion",
        "merge-conflict",
        "combined-failure",
        "retry",
        "parked",
        "confirmed",
        "pending",
    }
)
#: Outcomes that end an attempt's integration story.
_TERMINAL = {"integrated", "retried", "parked", "pending"}
#: Evidence that only an operator can clear.
_INTERVENTIONS = {"parked"}


@dataclass(frozen=True)
class Event:
    seq: int
    at: str
    run: str
    epoch: int
    action: str
    issue: str | None = None
    attempt: str | None = None
    base: str | None = None
    peer: str | None = None
    resource: str | None = None
    evidence: str | None = None
    result: str | None = None
    receipt: str | None = None
    reason: str | None = None
    started: float | None = None
    finished: float | None = None
    log_ref: str | None = None
    excerpt: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


def _bounded(text: str | None) -> str | None:
    if text is None:
        return None
    clean = redact_secrets(text)
    if len(clean) > EXCERPT_LIMIT:
        clean = clean[:EXCERPT_LIMIT] + "…"
    return clean


class EventLog:
    """Append coordinator events to one grind log under a single sequence."""

    def __init__(
        self,
        path: Path,
        *,
        run: str,
        epoch: int = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.run = run
        self.epoch = epoch
        self.clock = clock
        self._seq = 0
        self._waits: dict[str, tuple[str | None, str | None, str | None]] = {}

    def emit(self, action: str, **fields: Any) -> Event:
        evidence = fields.get("evidence")
        if evidence is not None and evidence not in EVIDENCE_KINDS:
            raise ValueError(f"unknown evidence kind: {evidence}")
        for key in ("reason", "result", "receipt"):
            if fields.get(key) is not None:
                fields[key] = redact_secrets(str(fields[key]))
        fields["excerpt"] = _bounded(fields.get("excerpt"))
        self._seq += 1
        now = self.clock()
        event = Event(
            seq=self._seq,
            at=_dt.datetime.fromtimestamp(now).isoformat(timespec="milliseconds"),
            run=self.run,
            epoch=self.epoch,
            action=action,
            **fields,
        )
        stamp = _dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {MARKER}{event.to_json()}\n")
        return event

    # -- stderr progress ---------------------------------------------------

    def wait(self, issue: str, attempt: str | None, **fields: Any) -> Event:
        """Record a wait; report it on stderr only when its reason changed."""
        event = self.emit("wait", issue=issue, attempt=attempt, **fields)
        key = (event.reason, event.peer, event.resource)
        if self._waits.get(issue) != key:
            self._waits[issue] = key
            peer = f" on {event.peer}" if event.peer else ""
            resource = f" for {event.resource}" if event.resource else ""
            output.progress(
                "grind", f"{issue} waits{peer}{resource}: {event.reason or 'unknown'}"
            )
        return event

    def phase(
        self,
        name: str,
        *,
        issue: str | None = None,
        attempt: str | None = None,
        expected_seconds: float | None = None,
        estimate: str | None = None,
    ) -> Event:
        """Record a phase start and announce it, with an estimate when long."""
        self._waits.pop(issue or "", None)
        event = self.emit("phase", issue=issue, attempt=attempt, reason=name)
        who = f"{issue} attempt {attempt}: " if issue and attempt else (
            f"{issue}: " if issue else ""
        )
        line = f"{who}{name}"
        if expected_seconds is not None and expected_seconds > LONG_PHASE_SECONDS:
            line += f" (this typically takes {estimate or f'~{expected_seconds:.0f}s'})"
        output.progress("grind", line)
        return event

    def summary(self, events: Iterable[Event]) -> dict[str, int]:
        counts = summarize(events)
        output.progress(
            "grind",
            "done ("
            + ", ".join(f"{counts[key]} {key}" for key in sorted(_TERMINAL))
            + ")",
        )
        return counts


# -- reading ----------------------------------------------------------------


def _event(payload: Mapping[str, Any]) -> Event | None:
    try:
        return Event(**payload)
    except TypeError:
        return None


def read_events(path: Path) -> list[Event]:
    """Every parallel event in one grind log, in coordinator order."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    events: list[Event] = []
    for line in text.splitlines():
        start = line.find("] " + MARKER)
        if not line.startswith("[") or start < 0:
            continue
        try:
            payload = json.loads(line[start + 2 + len(MARKER) :])
        except ValueError:
            continue
        if isinstance(payload, dict) and (event := _event(payload)) is not None:
            events.append(event)
    return sorted(events, key=lambda event: (event.epoch, event.seq))


def attempt_trail(events: Iterable[Event], issue: str, attempt: str) -> list[Event]:
    """One attempt's events, from its wait reasons to its outcome."""
    return [e for e in events if e.issue == issue and e.attempt in (attempt, None)]


def outcome(events: Iterable[Event], issue: str, attempt: str) -> str | None:
    """The attempt's final integration result, or None while undecided."""
    final = None
    for event in attempt_trail(events, issue, attempt):
        if event.attempt == attempt and event.result in _TERMINAL:
            final = event.result
    return final


def pair_outcome(events: Iterable[Event], left: str, right: str) -> str:
    """What is known about running two issues together.

    A pair that was delayed never ran concurrently, so its concurrent outcome
    is ``unknown`` whatever happened to either issue later. Only a recorded
    merge conflict or combined failure between them is a concurrent result.
    """
    pair = {left, right}
    known = "unknown"
    for event in events:
        if {event.issue, event.peer} != pair:
            continue
        if event.evidence in {"merge-conflict", "combined-failure"}:
            known = event.evidence
        elif event.action == "integrate" and event.result == "integrated":
            known = "compatible" if known == "unknown" else known
    return known


def summarize(events: Iterable[Event]) -> dict[str, int]:
    """Final counts per terminal result, latest result per attempt."""
    last: dict[tuple[str | None, str | None], str] = {}
    for event in events:
        if event.result in _TERMINAL and event.attempt is not None:
            last[(event.issue, event.attempt)] = event.result
    counts = {key: 0 for key in _TERMINAL}
    for result in last.values():
        counts[result] += 1
    return counts


def trial_metrics(events: Iterable[Event], cost: RunCost | None = None) -> dict[str, Any]:
    """Waiting, checks, cost and interventions for a parallel trial.

    Cost joins serial cost records by issue id. An issue with no billed window
    has unknown cost (None), never zero.
    """
    ordered = list(events)
    waiting: dict[str, float] = {}
    open_wait: dict[str, float] = {}
    checks = 0
    interventions = 0
    issues: set[str] = set()
    for event in ordered:
        if event.issue is None:
            continue
        issues.add(event.issue)
        if event.action == "wait" and event.started is not None:
            open_wait.setdefault(event.issue, event.started)
        elif event.issue in open_wait and event.started is not None:
            began = open_wait.pop(event.issue)
            waiting[event.issue] = waiting.get(event.issue, 0.0) + max(
                event.started - began, 0.0
            )
        if event.action == "check":
            checks += 1
        if event.evidence in _INTERVENTIONS:
            interventions += 1
    spend: dict[str, float | None] = {issue: None for issue in issues}
    if cost is not None:
        for session in cost.sessions:
            dollars = session.usage.cost_usd
            if session.issue_id in spend and dollars is not None:
                spend[session.issue_id] = (spend[session.issue_id] or 0.0) + dollars
    return {
        "waiting_seconds": waiting,
        "checks": checks,
        "interventions": interventions,
        "cost_usd": spend,
        "outcomes": summarize(ordered),
    }
