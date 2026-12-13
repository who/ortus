"""Durable parallel grind state. Only the coordinator holding grind_flock writes.

Each mutation returns the new immutable run snapshot. Wait for that write to
succeed before acting on an intent. Recovery inspects the actual side effect
before supplying a missing receipt. This module never performs or replays it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from ortus.core.git import GitClient

_VERSION = 1
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
_OID = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
_ACTIONS = ("close", "export", "commit", "tracker", "git", "confirmation")
_RETRIED = "retried"
_PUBLISHING = "publishing"
_CONFIRMED = "confirmed"
_TERMINAL = {"unclaimed", "released", "parked", _CONFIRMED, _RETRIED}

# Reservation is the claim intent. Launch and guarded release also have
# distinct intent phases. Retry and publication have dedicated operations.
_NEXT = {
    "reserved": {"claimed", "unclaimed", "parked"},
    "claimed": {"launching", "releasing", "parked"},
    "releasing": {"released", "parked"},
    "launching": {"running", "parked"},
    "running": {"handed_off", "parked"},
    "handed_off": {"preparing", "parked"},
    "preparing": {"prepared", "parked"},
    "prepared": {"preparing", "parked"},
}
_FIELDS = {
    "running": {"pid", "pgid", "start_token"},
    "handed_off": {"arrival", "candidate_oid"},
    "prepared": {"tested_oid"},
}


class StateError(ValueError):
    """Unsafe or inconsistent coordinator state. Preserve it for inspection."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def work_revision(issue: Mapping[str, Any]) -> str:
    """Hash the work in a bd show packet independently of ownership and status."""
    work = {key: issue[key] for key in ("id", "title", "issue_type", "priority")}
    for key in ("description", "design", "acceptance_criteria"):
        work[key] = issue.get(key, "")
    work["labels"] = sorted(issue.get("labels", []))
    work["dependencies"] = sorted(
        (dep["id"], dep["dependency_type"]) for dep in issue.get("dependencies", [])
    )
    return hashlib.sha256(_canonical(work)).hexdigest()


def scope_snapshot(issue: Mapping[str, Any]) -> str:
    """Keep scope independent of the revision it references, including absence."""
    metadata = issue.get("metadata") or {}
    key = "parallel_scope_v1"
    return _canonical({key: metadata[key]} if key in metadata else {}).decode()


@dataclass(frozen=True)
class Action:
    name: str
    intent: str
    receipt: str | None = None


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    base_oid: str
    workspace: str
    epoch: int
    phase: str
    pid: int | None = None
    pgid: int | None = None
    start_token: str | None = None
    arrival: int | None = None
    candidate_oid: str | None = None
    tested_oid: str | None = None
    final_oid: str | None = None
    checks: tuple[str, ...] = ()
    actions: tuple[Action, ...] = ()
    timeout_seconds: float | None = None
    stop_reason: str | None = None


@dataclass(frozen=True)
class Claim:
    issue_id: str
    actor: str
    revision: str
    spec_digest: str
    retries: int
    attempts: tuple[Attempt, ...]
    spec_json: str | None = None
    scope_json: str | None = None

    @property
    def current(self) -> Attempt:
        return self.attempts[-1]


@dataclass(frozen=True)
class Run:
    version: int
    run_id: str
    common_dir: str
    branch: str
    invocation: tuple[str, ...]
    claims: tuple[Claim, ...] = ()
    #: Rotated by every restart under the lock. A coordinator still holding
    #: an older snapshot can no longer write, so its late output is inert.
    coordinator: int = 0

    @property
    def unfinished(self) -> bool:
        return any(c.current.phase not in _TERMINAL for c in self.claims)

    def owner(self, attempt_id: str) -> Claim:
        for claim in self.claims:
            if claim.current.attempt_id == attempt_id:
                return claim
        raise StateError("unknown or superseded attempt")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise StateError(message)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _validate_attempt(a: Attempt, root: Path) -> None:
    _require(bool(re.fullmatch(_UUID, a.attempt_id)), "invalid attempt ID")
    workspace = root / "workspaces" / a.attempt_id
    _require(
        str(workspace) == a.workspace and workspace.resolve() == workspace,
        "unsafe workspace",
    )
    _require(
        _positive(a.epoch) and bool(re.fullmatch(_OID, a.base_oid)),
        "invalid base or epoch",
    )
    _require(
        a.phase in _NEXT or a.phase in _TERMINAL or a.phase == _PUBLISHING,
        "unknown phase",
    )
    _require(all(map(_text, a.checks)), "invalid check evidence")
    for oid in (a.candidate_oid, a.tested_oid, a.final_oid):
        _require(oid is None or bool(re.fullmatch(_OID, oid)), "invalid object ID")

    has_process = _positive(a.pid) and _positive(a.pgid) and _text(a.start_token)
    has_candidate = a.candidate_oid is not None and _positive(a.arrival)
    _require(
        has_process or (a.pid, a.pgid, a.start_token) == (None, None, None),
        "incomplete process identity",
    )
    _require(
        has_candidate or (a.candidate_oid, a.arrival) == (None, None),
        "incomplete handoff",
    )
    _require(not has_candidate or has_process, "candidate without process")
    if a.timeout_seconds is not None:
        _require(
            has_process
            and type(a.timeout_seconds) in (int, float)
            and 0 <= a.timeout_seconds < math.inf,
            "invalid worker timeout",
        )
    if a.stop_reason is not None:
        _require(
            a.phase in {"launching", "running", "parked"} and _text(a.stop_reason),
            "stopped attempt cannot progress",
        )
    _require(
        a.tested_oid is None or (has_candidate and bool(a.checks)), "untested candidate"
    )
    # Parked attempts retain whatever evidence was available at the failure.
    if a.phase != "parked":
        tested = a.phase in {"prepared", _PUBLISHING, _CONFIRMED}
        handed_off = tested or a.phase in {"handed_off", "preparing", _RETRIED}
        launched = handed_off or a.phase == "running"
        _require(has_process == launched, "invalid process phase")
        _require(has_candidate == handed_off, "invalid handoff phase")
        _require((a.tested_oid is not None) == tested, "invalid preparation phase")

    _require(
        bool(a.actions) == (a.phase in {_PUBLISHING, _CONFIRMED}),
        "invalid publication",
    )
    _require(
        tuple(act.name for act in a.actions) == _ACTIONS[: len(a.actions)],
        "out-of-order publication",
    )
    for index, action in enumerate(a.actions):
        _require(_text(action.intent), "missing intent")
        if action.receipt is None:
            _require(index == len(a.actions) - 1, "skipped receipt")
        else:
            _require(_text(action.receipt), "empty receipt")
    received = sum(act.receipt is not None for act in a.actions)
    _require(
        ("commit" in _ACTIONS[:received]) == (a.final_oid is not None),
        "inconsistent commit receipt",
    )
    _require(
        (received == len(_ACTIONS)) == (a.phase == _CONFIRMED), "invalid confirmation"
    )


def _validate(run: Run, root: Path) -> None:
    _require(
        type(run.version) is int and run.version == _VERSION, "unknown run version"
    )
    _require(run.common_dir == str(root.parent.parent), "wrong repository")
    _require(bool(re.fullmatch(_UUID, run.run_id)), "invalid run ID")
    _require(
        _text(run.branch) and bool(run.invocation) and all(map(_text, run.invocation)),
        "missing branch or invocation",
    )
    _require(
        type(run.coordinator) is int and run.coordinator >= 0,
        "invalid coordinator epoch",
    )
    seen: set[str] = set()
    actors: set[str] = set()
    issues: set[str] = set()
    for claim in run.claims:
        _require(
            _text(claim.issue_id) and claim.issue_id not in issues,
            "invalid or duplicate issue",
        )
        _require(
            _text(claim.actor) and claim.actor not in actors,
            "invalid or duplicate actor",
        )
        issues.add(claim.issue_id)
        actors.add(claim.actor)
        for digest in (claim.revision, claim.spec_digest):
            _require(bool(re.fullmatch("[0-9a-f]{64}", digest)), "invalid digest")
        if claim.spec_json is not None:
            spec = json.loads(claim.spec_json)
            _require(
                spec["id"] == claim.issue_id
                and hashlib.sha256(_canonical(spec)).hexdigest() == claim.spec_digest
                and work_revision(spec) == claim.revision
                and scope_snapshot(spec) == claim.scope_json,
                "inconsistent claim spec",
            )
        else:
            _require(claim.scope_json is None, "scope without claim spec")
        _require(
            type(claim.retries) is int
            and claim.retries in (0, 1)
            and len(claim.attempts) == claim.retries + 1,
            "invalid retry count",
        )
        for epoch, attempt in enumerate(claim.attempts, 1):
            _validate_attempt(attempt, root)
            _require(
                attempt.attempt_id not in seen and attempt.epoch == epoch,
                "duplicate attempt or wrong epoch",
            )
            seen.add(attempt.attempt_id)
            _require(
                (attempt.phase == _RETRIED) == (epoch <= claim.retries),
                "inconsistent retry history",
            )


def _encode(run: Run) -> bytes:
    data = asdict(run)
    # Keep digest-only v1 reservations byte-compatible across upgrades.
    if data["coordinator"] == 0:
        del data["coordinator"]
    for claim in data["claims"]:
        for attempt in claim["attempts"]:
            for key in ("timeout_seconds", "stop_reason"):
                if attempt[key] is None:
                    del attempt[key]
        if claim["spec_json"] is None:
            del claim["spec_json"], claim["scope_json"]
    return _canonical(
        {"run": data, "sha256": hashlib.sha256(_canonical(data)).hexdigest()}
    )


def _decode(raw: bytes) -> Run:
    data = json.loads(raw)["run"]
    data["invocation"] = tuple(data["invocation"])
    for claim in data["claims"]:
        for attempt in claim["attempts"]:
            attempt["actions"] = tuple(Action(**item) for item in attempt["actions"])
            attempt["checks"] = tuple(attempt["checks"])
        claim["attempts"] = tuple(Attempt(**a) for a in claim["attempts"])
    data["claims"] = tuple(Claim(**c) for c in data["claims"])
    run = Run(**data)
    # A byte comparison also rejects duplicate keys and omitted default fields.
    _require(_encode(run) == raw, "damaged or noncanonical snapshot")
    return run


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private_dir(path: Path, create: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            return False
        path.mkdir(mode=0o700)
        _sync_directory(path.parent)
        info = path.lstat()
    _require(
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.getuid(),
        f"unsafe state directory {path}",
    )
    return True


class RunStore:
    """One atomic file per run, including all claims and superseded attempts."""

    def __init__(self, repo: Path):
        self.repo = repo.resolve()
        common = GitClient(repo).common_dir()
        if common is None:
            raise StateError(f"cannot resolve Git common directory for {repo}")
        self.root = common / "parallel-grind" / f"v{_VERSION}"

    def _directory(self, create: bool = False) -> bool:
        if not _private_dir(self.root.parent, create):
            return False
        for path in self.root.parent.iterdir():
            _require(path == self.root, f"unknown state version {path}")
        if not _private_dir(self.root, create):
            return False
        _private_dir(self.root / "workspaces", create)
        return True

    def _read(self, path: Path) -> Run:
        try:
            info = path.lstat()
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600,
                "unsafe snapshot file",
            )
            run = _decode(path.read_bytes())
            _validate(run, self.root)
            _require(path.name == f"{run.run_id}.json", "mismatched run ID")
            return run
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            raise StateError(f"cannot read {path}: {exc}") from exc

    def runs(self) -> tuple[Run, ...]:
        """Inspect every record, including completed runs. Never discard evidence."""
        if not self._directory():
            return ()
        runs = []
        for path in sorted(self.root.iterdir()):
            if path.name == "workspaces":
                continue
            elif re.fullmatch(rf"\.{_UUID}\.tmp", path.name):
                # A writer killed before replace may have left a partial temp.
                _require(stat.S_ISREG(path.lstat().st_mode), f"unsafe temp {path}")
            else:
                _require(
                    bool(re.fullmatch(rf"{_UUID}\.json", path.name)),
                    f"unknown record {path}",
                )
                runs.append(self._read(path))
        return tuple(runs)

    def unfinished(self) -> tuple[Run, ...]:
        return tuple(run for run in self.runs() if run.unfinished)

    def load(self, run_id: str) -> Run:
        """Read the current snapshot without scanning historical runs on each poll."""
        _require(bool(re.fullmatch(_UUID, run_id)), "invalid run ID")
        _require(self._directory(), "missing coordinator state")
        return self._read(self.root / f"{run_id}.json")

    def _write(self, run: Run, previous: Run | None = None) -> Run:
        _validate(run, self.root)
        self._directory(create=True)
        path = self.root / f"{run.run_id}.json"
        if previous is None:
            _require(
                all(old.run_id != run.run_id for old in self.runs()), "duplicate run"
            )
        else:
            _require(self._read(path) == previous, "stale run snapshot")
        temp = self.root / f".{uuid4()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(_encode(run))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
            _sync_directory(self.root)
        finally:
            temp.unlink(missing_ok=True)
        return run

    def start(self, branch: str, invocation: tuple[str, ...]) -> Run:
        _require(isinstance(invocation, tuple), "expected invocation arguments")
        return self._write(
            Run(
                _VERSION, str(uuid4()), str(self.root.parent.parent), branch, invocation
            )
        )

    def fence(self, run: Run) -> Run:
        """Rotate the coordinator epoch before a restart touches any attempt.

        Every later write compares against this snapshot, so an earlier
        coordinator's stale view raises instead of advancing an attempt.
        """
        return self._write(replace(run, coordinator=run.coordinator + 1), run)

    def _attempt(self, base_oid: str, epoch: int, phase: str) -> Attempt:
        key = str(uuid4())
        return Attempt(key, base_oid, str(self.root / "workspaces" / key), epoch, phase)

    def reserve(
        self,
        run: Run,
        issue: Mapping[str, Any],
        *,
        actor: str,
        spec_digest: str | None = None,
        base_oid: str,
    ) -> Run:
        """Persist ownership intent and a first attempt before claiming in bd."""
        spec = None
        if spec_digest is None:
            spec = _canonical(issue)
            spec_digest = hashlib.sha256(spec).hexdigest()
        claim = Claim(
            issue["id"],
            actor,
            work_revision(issue),
            spec_digest,
            0,
            (self._attempt(base_oid, 1, "reserved"),),
            spec_json=spec.decode() if spec is not None else None,
            scope_json=scope_snapshot(issue) if spec is not None else None,
        )
        return self._write(replace(run, claims=(*run.claims, claim)), run)

    def _update(self, run: Run, attempt: Attempt, retry: Attempt | None = None) -> Run:
        claim = run.owner(attempt.attempt_id)
        attempts = (*claim.attempts[:-1], attempt)
        if retry is not None:
            attempts += (retry,)
        updated = replace(claim, attempts=attempts, retries=len(attempts) - 1)
        claims = tuple(updated if c is claim else c for c in run.claims)
        return self._write(replace(run, claims=claims), run)

    def advance(
        self,
        run: Run,
        attempt_id: str,
        phase: str,
        *,
        checks: tuple[str, ...] = (),
        timeout_seconds: float | None = None,
        stop_reason: str | None = None,
        **evidence: Any,
    ) -> Run:
        """Record a lifecycle transition with only the evidence for that phase."""
        current = run.owner(attempt_id).current
        _require(not current.stop_reason or phase == "parked", "attempt was stopped")
        _require(
            phase in _NEXT.get(current.phase, set()),
            f"{current.phase} cannot enter {phase}",
        )
        _require(
            evidence.keys() == _FIELDS.get(phase, set()), f"wrong evidence for {phase}"
        )
        if timeout_seconds is not None:
            _require(phase == "running", "timeout requires a launch receipt")
            evidence["timeout_seconds"] = timeout_seconds
        if stop_reason is not None:
            _require(phase == "parked", "failure requires a parked attempt")
            evidence["stop_reason"] = stop_reason
        if phase == "prepared":
            _require(bool(checks), "preparation needs fresh check evidence")
        if phase == "preparing":
            evidence["tested_oid"] = None
        return self._update(
            run,
            replace(current, phase=phase, checks=current.checks + checks, **evidence),
        )

    def checkpoint(self, run: Run, attempt_id: str, reason: str) -> Run:
        """Fence late output before signalling, retaining unfinished recovery state."""
        current = run.owner(attempt_id).current
        _require(current.phase in {"launching", "running"}, "no active worker")
        _require(current.stop_reason is None and _text(reason), "invalid stop intent")
        return self._update(run, replace(current, stop_reason=reason))

    def retry(
        self, run: Run, attempt_id: str, base_oid: str, *, checks: tuple[str, ...] = ()
    ) -> Run:
        """Debit the claim and reserve its sole replacement in the same write."""
        claim = run.owner(attempt_id)
        _require(
            not claim.retries and claim.current.phase == "preparing",
            "retry unavailable",
        )
        return self._update(
            run,
            replace(
                claim.current, phase=_RETRIED, checks=claim.current.checks + checks
            ),
            self._attempt(base_oid, 2, "claimed"),
        )

    def intent(self, run: Run, attempt_id: str, name: str, detail: str) -> Run:
        """Record the next publication action. Local-only syncs record a skip receipt."""
        current = run.owner(attempt_id).current
        _require(current.phase in {"prepared", _PUBLISHING}, "cannot publish")
        actions = (*current.actions, Action(name, detail))
        return self._update(run, replace(current, phase=_PUBLISHING, actions=actions))

    def replace_publication(
        self, run: Run, attempt_id: str, detail: str, *, final_oid: str
    ) -> Run:
        """Supersede an unpushed publication commit with a rebuilt replacement.

        Only valid after the tracker sync and before any Git receipt, which is
        the one point where the remote can advance without the commit. The
        commit receipt becomes ``detail``, which must link the old OID, and an
        unreceipted Git intent is dropped so confirmation pushes the
        replacement instead.
        """
        current = run.owner(attempt_id).current
        names = tuple(a.name for a in current.actions)
        _require(
            current.phase == _PUBLISHING
            and names in (_ACTIONS[:4], _ACTIONS[:5])
            and all(a.receipt is not None for a in current.actions[:4])
            and (len(names) == 4 or current.actions[4].receipt is None),
            "no replaceable publication",
        )
        _require(
            bool(re.fullmatch(_OID, final_oid)) and final_oid != current.final_oid,
            "replacement needs a new commit",
        )
        _require(
            _text(detail) and str(current.final_oid) in detail,
            "replacement must link the commit it supersedes",
        )
        commit = replace(current.actions[2], receipt=detail)
        actions = (*current.actions[:2], commit, current.actions[3])
        return self._update(run, replace(current, actions=actions, final_oid=final_oid))

    def receipt(
        self,
        run: Run,
        attempt_id: str,
        name: str,
        detail: str,
        *,
        final_oid: str | None = None,
    ) -> Run:
        current = run.owner(attempt_id).current
        _require(
            current.phase == _PUBLISHING
            and current.actions[-1].name == name
            and current.actions[-1].receipt is None,
            "no matching intent",
        )
        _require(
            (name == "commit") == (final_oid is not None), "commit needs final OID"
        )
        _require(_text(detail), "missing receipt")
        actions = (*current.actions[:-1], replace(current.actions[-1], receipt=detail))
        phase = _CONFIRMED if name == "confirmation" else _PUBLISHING
        return self._update(
            run,
            replace(
                current,
                actions=actions,
                phase=phase,
                final_oid=final_oid or current.final_oid,
            ),
        )
