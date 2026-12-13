"""Acceptance: kill and restart the parallel coordinator at every effect boundary.

Replay unit tests cannot prove safety between a real effect and the journal
write that records it. Here ``run_parallel`` runs in a spawned coordinator
process that holds at a named boundary right after the effect lands, is killed
with SIGKILL, and is then restarted twice on the same disk, the same fixture
tracker and the same local bare origin. Each restart goes through the
production recovery, publication replay, reconciliation and sync code; only the
worker sessions, combined verification and the tracker's network push are
controllable stand-ins. The audit afterwards counts distinct reachable commits,
publication tokens, tracker writes, pushes and workspace paths.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import psutil
import pytest

from ortus.core.bd import BdError
from ortus.core.checks import parse_criterion_checks
from ortus.core.codegraph import CodeGraphMode
from ortus.core.parallel import run as parallel_run
from ortus.core.parallel import sync
from ortus.core.parallel.budget import SuiteBudget, worker_ceiling
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import Assignment
from ortus.core.parallel.events import EventLog, read_events
from ortus.core.parallel.handoff import CandidateReceipt
from ortus.core.parallel.isolation import WorkerSandbox
from ortus.core.parallel.prepare import PreparedCandidate
from ortus.core.parallel.publish import EXPORT_PATH, Publisher
from ortus.core.parallel.reconcile import (
    HUMAN_LABEL,
    PARK_RECORD,
    Failure,
    park,
    park_worker_exit,
    reconcile,
)
from ortus.core.parallel.recovery import read_result, recover_run
from ortus.core.parallel.run import ParallelOutcome, Services, publication_message
from ortus.core.parallel.scheduler import Eligibility
from ortus.core.parallel.scope import WorkScope
from ortus.core.parallel.state import Run, RunStore, _canonical
from ortus.core.parallel.sync import confirm_publication
from ortus.core.parallel.transport import RelaySettings
from ortus.core.parallel.verify import CombinedVerification
from ortus.core.parallel.worker import AttemptSupervisor, WorkerEvent, matches_process
from ortus.core.parallel.workspace import AttemptWorkspace
from ortus.core.profiles import AgentProfile, Phase
from tests.parallel_support import ParallelRig, Tracker, git

pytestmark = pytest.mark.integration

TARGET = "dolt://tracker.example.invalid/ortus"
SHARED = "shared.txt"
_IDENTITY = ("-c", "user.name=Parallel Tests", "-c", "user.email=p@example.invalid")
_INVOCATION = ("ortus", "grind", ".", "--jobs", "2")


class _Free:
    """The restarted coordinator's checkpoints: nothing is held."""

    def __call__(self, name: str) -> None:
        pass

    def effect(self, name: str, action: Callable[[], Any]) -> Any:
        return action()


@dataclass(frozen=True)
class Plan:
    """Controllable faults, picklable so a spawned coordinator can carry them."""

    #: Issues whose candidates all write SHARED, so later ones conflict.
    shared: tuple[str, ...] = ()
    #: (issue, attempts) pairs whose first N combined commits fail their checks.
    regress: tuple[tuple[str, int], ...] = ()
    #: Land another change to SHARED before a retried candidate is combined.
    conflict_again: bool = False
    tracker_failure: str = ""
    git_failure: str = ""
    drop_git_reply: bool = False
    #: Another clone advances origin just before the first publication push.
    advance_remote: bool = False
    #: Real worker process groups through AttemptSupervisor.
    real: bool = False
    #: Worker mode per issue for real workers: go, hang or late.
    modes: tuple[tuple[str, str], ...] = ()
    timeout: float = 0.0

    def regressions(self, issue: str) -> int:
        return dict(self.regress).get(issue, 0)


class _Tracker(Tracker):
    """The fixture tracker plus guarded close, labels and comments, all durable."""

    def __init__(self, path: Path, points: Any = None):
        super().__init__(path)
        self.points = points or _Free()
        with self._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS notes (id TEXT, kind TEXT, body TEXT)"
            )

    def no_snapshot(self):
        return nullcontext()

    def claim(self, issue_id: str, actor: str) -> dict[str, Any]:
        return self.points.effect(
            "claim", lambda: super(_Tracker, self).claim(issue_id, actor)
        )

    def release_recovered(self, issue_id: str, actor: str, *, attempt_id: str) -> None:
        self.release_claim(issue_id, actor)

    def close_owned(self, issue_id: str, actor: str, token: str) -> dict[str, Any]:
        def close() -> dict[str, Any]:
            with self._transaction() as db:
                row = self._read(db, issue_id)
                if (
                    row["status"] == "closed"
                    and row.get("metadata", {}).get("ortus_publication") == token
                ):
                    return row
                if (row["status"], row["assignee"]) != ("in_progress", actor):
                    raise BdError(["close", issue_id], 1, "ownership changed")
                row.update(status="closed", metadata={"ortus_publication": token})
                db.execute(
                    "UPDATE issues SET body=? WHERE id=?", (json.dumps(row), issue_id)
                )
                db.execute(
                    "INSERT INTO history VALUES ('close', ?, ?)", (issue_id, actor)
                )
                return row

        return self.points.effect("close", close)

    def add_label(self, issue_id: str, label: str, *, actor: str | None = None) -> None:
        with self._transaction() as db:
            row = self._read(db, issue_id)
            row["labels"] = sorted({*row["labels"], label})
            db.execute(
                "UPDATE issues SET body=? WHERE id=?", (json.dumps(row), issue_id)
            )

    def add_comment(self, issue_id: str, body: str) -> None:
        self.note(issue_id, "comment", body)

    def has_comment(self, issue_id: str, marker: str) -> bool:
        return any(marker in body for body in self.comments(issue_id))

    def note(self, key: str, kind: str, body: str) -> None:
        with self._transaction() as db:
            db.execute("INSERT INTO notes VALUES (?, ?, ?)", (key, kind, body))

    def notes(self, kind: str) -> list[tuple[str, str]]:
        with self._transaction() as db:
            return list(
                db.execute(
                    "SELECT id, body FROM notes WHERE kind=? ORDER BY rowid", (kind,)
                )
            )

    def comments(self, issue_id: str) -> list[str]:
        return [body for key, body in self.notes("comment") if key == issue_id]


# -- the coordinator process --------------------------------------------------

# A real worker group: it hands off its prepared candidate, hangs until the
# supervisor's timeout, or writes its packet only once it is told to stop.
_WORKER = """
import json, os, signal, sys, time
from pathlib import Path

root = Path.cwd().parent
spec = json.loads((root / "spec.json").read_text())
runtime = root / "runtime"
mode = (runtime / "mode").read_text()
oid = (runtime / "oid").read_text()
paths = json.loads((runtime / "paths").read_text())

def hand_off(*_):
    result = dict(assignment=spec["assignment"], outcome="candidate",
                  candidate_oid=oid, checked_oid=oid,
                  checks=[dict(row, exit_code=0) for row in spec["verification"]["checks"]],
                  changed_paths={p: "implement the issue" for p in paths}, diagnostics="")
    tmp = runtime / "tmp.json"
    tmp.write_text(json.dumps(result))
    tmp.rename(runtime / "result.json")
    sys.exit(0)

if mode == "late":
    signal.signal(signal.SIGTERM, hand_off)
(runtime / "started").write_text(str(os.getpid()))
if mode == "go":
    hand_off()
end = time.monotonic() + 60
while time.monotonic() < end:
    time.sleep(0.01)
sys.exit("never released")
"""


class _Env:
    """Bind one coordinator process to the rig's disk, tracker and origin."""

    def __init__(
        self,
        root: Path,
        plan: Plan,
        points: Any,
        monkeypatch: pytest.MonkeyPatch,
    ):
        self.root = root
        self.repo = root / "repo"
        self.origin = root / "origin.git"
        self.plan = plan
        self.points = points
        self.tracker = _Tracker(root / "tracker.sqlite", points)
        mp = monkeypatch
        mp.setattr(
            parallel_run,
            "recover_run",
            functools.partial(
                recover_run, export=self.export, push=self.push, target=self.target
            ),
        )
        real_remote = sync._remote_git
        real_commit = Publisher._commit

        def remote(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
            if args[0] != "push":
                return real_remote(repo, *args)
            if plan.advance_remote and not (root / "advanced").exists():
                self.land_elsewhere(remote=True)
                (root / "advanced").touch()
            if plan.git_failure:
                return subprocess.CompletedProcess(
                    args, 128, b"", plan.git_failure.encode()
                )

            def push() -> subprocess.CompletedProcess[bytes]:
                proc = real_remote(repo, *args)
                if proc.returncode == 0:
                    self.tracker.note("origin", "push", args[-1].split(":")[0])
                return proc

            proc = points.effect("git", push)
            if plan.drop_git_reply:
                return subprocess.CompletedProcess(args, 128, b"", b"connection reset")
            return proc

        def commit(publisher, *args, **kwargs):
            return points.effect(
                "commit", lambda: real_commit(publisher, *args, **kwargs)
            )

        mp.setattr(sync, "_remote_git", remote)
        mp.setattr(Publisher, "_commit", commit)
        if plan.real:
            mp.setattr(os, "sched_getaffinity", lambda _: set(range(4)), raising=False)
            mp.setattr(
                "ortus.core.parallel.worker.parse_scope", lambda *_: WorkScope(None)
            )

            async def check(sandbox, profile) -> None:
                return None

            mp.setattr(WorkerSandbox, "_check", check)
            mp.setattr(
                WorkerSandbox,
                "_profile",
                lambda sandbox: (
                    [sys.executable, "-IS", "-c", _WORKER],
                    sandbox.workspace.environment,
                ),
            )

    # -- injected effects --------------------------------------------------

    def export(self, repo: Path) -> str:
        def write() -> str:
            with self.tracker._transaction() as db:
                rows = [json.loads(b) for (b,) in db.execute("SELECT body FROM issues")]
            lines = [json.dumps(r, sort_keys=True) for r in sorted(rows, key=str)]
            (repo / EXPORT_PATH).write_text("\n".join(lines) + "\n", encoding="utf-8")
            return ""

        return self.points.effect("export", write)

    def push(self, repo: Path) -> str:
        if self.plan.tracker_failure:
            return self.plan.tracker_failure

        def push() -> str:
            self.tracker.sync("dolt")
            return ""

        return self.points.effect("tracker", push)

    @staticmethod
    def target(repo: Path) -> str:
        return TARGET

    def land_elsewhere(self, *, remote: bool) -> None:
        """Another writer changes SHARED on origin, or on the integration branch."""
        other = self.root / f"other-{uuid4().hex[:8]}"
        source = self.origin if remote else self.repo
        git(self.root, "clone", "-q", str(source), str(other))
        (other / SHARED).write_text("elsewhere\n", encoding="utf-8")
        git(other, "add", "--", SHARED)
        git(other, *_IDENTITY, "commit", "-qm", "Land a change elsewhere")
        if remote:
            git(other, "push", "-q", "origin", "main")
        else:
            git(self.repo, "pull", "-q", "--ff-only", str(other), "main")

    # -- one run -----------------------------------------------------------

    def run(self, *, tasks: int = 0) -> ParallelOutcome:
        logs = self.root / "logs"
        logs.mkdir(exist_ok=True)
        return parallel_run.run_parallel(
            self.repo,
            jobs=2,
            tasks=tasks,
            branch="main",
            invocation=_INVOCATION,
            bd=self.tracker,
            start=lambda: None,
            services=self.services,
            log_path=logs / f"grind-{uuid4().hex[:8]}.log",
            release=True,
        )

    def services(self, claims: ClaimManager, run_id: str, events: EventLog) -> Services:
        store = claims.store
        plan = self.plan
        budget = SuiteBudget()
        workers = (
            _RealWorkers(self, claims, run_id, budget)
            if plan.real
            else _Workers(self, claims, run_id)
        )

        def base_oid() -> str:
            return git(self.repo, "rev-parse", "main")

        def intake(run: Run):
            rows = self.tracker.list_ready(exclude_labels=(HUMAN_LABEL,))
            return tuple(Eligibility(row, "eligible") for row in rows), {}

        def validate(manager: ClaimManager, key: str, event: WorkerEvent):
            return self.points.effect("handoff", lambda: _freeze(store, run_id, event))

        def recheck(prepared: PreparedCandidate) -> CombinedVerification:
            return _verdict(prepared, "passed")

        async def integrate(receipt: CandidateReceipt) -> str:
            key = receipt.assignment.attempt_id
            run = store.load(run_id)
            claim = run.owner(key)
            issue, attempt = claim.issue_id, claim.current
            if plan.conflict_again and issue in plan.shared and claim.retries:
                self.land_elsewhere(remote=False)
            prepared, failure = _combine(self.repo, store, run, key)
            if failure is None and attempt.epoch <= plan.regressions(issue):
                failure = Failure("regression", "AC-1 exited 1 on the combined commit")
            if failure is not None:
                decision = self.points.effect(
                    "debit",
                    lambda: reconcile(
                        claims, run_id, key, failure, base_oid=base_oid()
                    ),
                )
                if decision.decision == "retry":
                    return "retry"
                if decision.decision != "parked":
                    park(claims, run_id, key, failure)
                return "parked"
            assert prepared is not None
            store.advance(
                store.load(run_id),
                key,
                "prepared",
                checks=("passed",),
                tested_oid=prepared.combined_oid,
            )
            published = Publisher(claims, run_id, export=self.export).commit_tested(
                prepared,
                _verdict(prepared, "passed"),
                publication_message(issue, prepared),
            )
            if published.outcome == "pending":
                return "pending"
            assert published.outcome == "committed", published
            done = confirm_publication(
                store, run_id, key, self.tracker, push=self.push, target=self.target
            )
            return "confirmed" if done.outcome == "confirmed" else "pending"

        def cpu(run: Run, packets):
            return budget.gate({key: WorkScope(None) for key in packets}, workers.slots)

        return Services(
            workers=workers,
            intake=intake,
            integrate=integrate,
            base_oid=base_oid,
            recheck=recheck,
            validate=validate,
            park=lambda event: park_worker_exit(claims, run_id, event),
            interval=0.01,
            cpu=cpu if plan.real else None,
        )


def _verdict(prepared: PreparedCandidate, verdict: str) -> CombinedVerification:
    return CombinedVerification(
        verdict,
        "",
        prepared.combined_oid,
        prepared.parent_oid,
        prepared.tree_oid,
        head_oid=prepared.parent_oid,
    )


def _candidate(env: _Env, ws: AttemptWorkspace, run: Run) -> tuple[str, list[str]]:
    """Commit the issue's change in a private clone at the attempt's base."""
    claim = run.owner(ws.attempt_id)
    issue, attempt = claim.issue_id, claim.current
    ws.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    git(env.root, "clone", "-q", "--no-local", str(env.repo), str(ws.checkout))
    git(ws.checkout, "checkout", "-q", "--detach", attempt.base_oid)
    path = SHARED if issue in env.plan.shared else f"{issue}.txt"
    (ws.checkout / path).write_text(
        f"{issue} attempt {attempt.epoch}\n", encoding="utf-8"
    )
    git(ws.checkout, "add", "--", path)
    git(ws.checkout, *_IDENTITY, "commit", "-qm", f"Implement {issue}")
    return git(ws.checkout, "rev-parse", "HEAD"), [path]


def _packet(run: Run, attempt_id: str, oid: str, paths: list[str]) -> bytes:
    claim = run.owner(attempt_id)
    checks, _ = parse_criterion_checks(
        json.loads(claim.spec_json)["acceptance_criteria"]
    )
    return json.dumps(
        {
            "assignment": asdict(Assignment.from_run(run, attempt_id)),
            "outcome": "candidate",
            "candidate_oid": oid,
            "checked_oid": oid,
            "checks": [
                {"criterion_id": c.criterion_id, "command": c.command, "exit_code": 0}
                for c in checks
            ],
            "changed_paths": {path: "implement the issue" for path in paths},
            "diagnostics": "",
        }
    ).encode()


class _Workers:
    """Stand-in sessions: a real private commit and packet, no process group."""

    def __init__(self, env: _Env, claims: ClaimManager, run_id: str):
        self.env = env
        self.claims = claims
        self.store = claims.store
        self.run_id = run_id
        self.slots = 1
        self.live: dict[str, bytes] = {}

    async def launch(self, attempt_id: str) -> WorkerEvent | None:
        intent = self.claims.before_launch(self.store.load(self.run_id), attempt_id)
        if intent.outcome != "launching":
            return WorkerEvent(attempt_id, intent.outcome, intent.reason)
        ws = AttemptWorkspace(self.store, attempt_id)
        oid, paths = _candidate(self.env, ws, intent.run)
        run = self.store.advance(
            intent.run, attempt_id, "running", pid=1, pgid=1, start_token="stand-in"
        )
        # The session finishes at once and outlives a killed coordinator: its
        # packet is on disk before anyone polls it.
        raw = _packet(run, attempt_id, oid, paths)
        ws.runtime.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(ws.runtime / "result.json", os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        self.live[attempt_id] = raw
        return None

    def poll(self, attempt_id: str) -> WorkerEvent | None:
        raw = self.live.pop(attempt_id)
        run = self.store.load(self.run_id)
        result = read_result(run, attempt_id, raw)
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

    def stop_all(self) -> None:
        pass


class _RealWorkers:
    """AttemptSupervisor over real session leaders, minus the sandbox and relay."""

    def __init__(
        self, env: _Env, claims: ClaimManager, run_id: str, budget: SuiteBudget
    ):
        self.env = env
        self.store = claims.store
        self.supervisor = AttemptSupervisor(claims, run_id, budget=budget)
        self.slots = worker_ceiling(budget.capacity, 2)
        self.modes = dict(env.plan.modes)

    async def launch(self, attempt_id: str) -> WorkerEvent | None:
        run = self.store.load(self.supervisor.run_id)
        ws = AttemptWorkspace(self.store, attempt_id)
        oid, paths = _candidate(self.env, ws, run)
        for path in (ws.runtime, ws.logs):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        (ws.runtime / "oid").write_text(oid)
        (ws.runtime / "paths").write_text(json.dumps(paths))
        (ws.runtime / "mode").write_text(self.modes[run.owner(attempt_id).issue_id])
        return await self.supervisor.launch(
            attempt_id,
            RelaySettings("private"),
            profile=AgentProfile("claude", Phase.IMPLEMENT, model="private-model"),
            codegraph=CodeGraphMode.OFF,
            slots=self.slots,
            timeout=self.env.plan.timeout,
        )

    def poll(self, attempt_id: str) -> WorkerEvent | None:
        return self.supervisor.poll(attempt_id)

    def stop_all(self) -> None:
        self.supervisor.stop_all()


def _freeze(
    store: RunStore, run_id: str, event: WorkerEvent
) -> CandidateReceipt | None:
    """Freeze the handed-off candidate's patch and receipt, then mark it preparing."""
    run = store.load(run_id)
    key = event.attempt_id
    attempt = run.owner(key).current
    if attempt.phase != "handed_off":
        return None
    assert event.result is not None and attempt.candidate_oid and attempt.arrival
    ws = AttemptWorkspace(store, key)
    patch = subprocess.run(
        ["git", "diff", "--binary", attempt.base_oid, attempt.candidate_oid],
        cwd=ws.checkout,
        capture_output=True,
        check=True,
    ).stdout
    receipt = CandidateReceipt(
        Assignment.from_run(run, key),
        attempt.candidate_oid,
        attempt.arrival,
        event.result.digest(),
        hashlib.sha256(patch).hexdigest(),
    )
    raw = _canonical(asdict(receipt))
    handoff = ws.root / "handoff"
    handoff.mkdir(mode=0o700, exist_ok=True)
    (handoff / "candidate.patch").write_bytes(patch)
    (handoff / "receipt.json").write_bytes(raw)
    store.advance(run, key, "preparing", checks=(hashlib.sha256(raw).hexdigest(),))
    return receipt


def _combine(
    repo: Path, store: RunStore, run: Run, key: str
) -> tuple[PreparedCandidate | None, Failure | None]:
    """Cherry-pick the candidate onto the newest head in a disposable clone."""
    attempt = run.owner(key).current
    parent = git(repo, "rev-parse", "main")
    ws = AttemptWorkspace(store, key)
    checkout = ws.root / f"combined-{uuid4().hex[:8]}" / "checkout"
    checkout.parent.mkdir(mode=0o700)
    git(repo, "clone", "-q", str(repo), str(checkout))
    git(checkout, "checkout", "-q", "--detach", parent)
    git(checkout, "fetch", "-q", str(ws.checkout), "HEAD")
    assert git(checkout, "rev-parse", "FETCH_HEAD") == attempt.candidate_oid
    picked = subprocess.run(
        ["git", *_IDENTITY, "cherry-pick", "FETCH_HEAD"],
        cwd=checkout,
        capture_output=True,
        text=True,
    )
    if picked.returncode:
        paths = tuple(git(checkout, "diff", "--name-only", "--diff-filter=U").split())
        return None, Failure("conflict", "candidate conflicts with newer work", paths)
    combined = git(checkout, "rev-parse", "HEAD")
    paths = tuple(git(checkout, "diff", "--name-only", parent, combined).split())
    prepared = PreparedCandidate(
        _Receipt(key),
        parent,
        git(checkout, "rev-parse", "HEAD^{tree}"),
        combined,
        "0" * 64,
        paths,
        (),
        checkout,
    )
    return prepared, None


@dataclass(frozen=True)
class _Assigned:
    attempt_id: str


@dataclass(frozen=True)
class _Receipt:
    attempt_id: str

    @property
    def assignment(self) -> _Assigned:
        return _Assigned(self.attempt_id)


def _coordinate(points: Any, root: str, plan: Plan, tasks: int = 0) -> dict[str, Any]:
    """Spawned coordinator body. Returns the outcome only if nobody kills it."""
    with pytest.MonkeyPatch.context() as mp:
        result = _Env(Path(root), plan, points, mp).run(tasks=tasks)
    return {
        "run_id": result.run_id,
        "confirmed": result.confirmed,
        "parked": result.parked,
        "review": result.review,
        "pending": result.pending,
        "interrupted": result.interrupted,
        "exit": result.exit_code,
    }


# -- the rig ------------------------------------------------------------------


@dataclass
class Crash:
    rig: ParallelRig
    tracker: _Tracker
    monkeypatch: pytest.MonkeyPatch

    @property
    def root(self) -> Path:
        return self.rig.root

    @property
    def repo(self) -> Path:
        return self.rig.repo

    def seed(self, key: str, *, blockers: tuple[str, ...] = ()) -> None:
        self.tracker.seed(key, blockers=blockers)

    def spawn(self, plan: Plan, holds: tuple[str, ...] = (), tasks: int = 0):
        return self.rig.spawn(_coordinate, str(self.root), plan, tasks, holds=holds)

    def restart(self, plan: Plan = Plan(), *, tasks: int = 0) -> ParallelOutcome:
        with pytest.MonkeyPatch.context() as mp:
            return _Env(self.root, plan, _Free(), mp).run(tasks=tasks)

    @property
    def store(self) -> RunStore:
        return RunStore(self.repo)

    def runs(self) -> list[Run]:
        return [run for run in self.store.runs() if run.claims]

    def claim(self, issue: str):
        """The newest claim on ``issue`` across every run of this disk."""
        found = [c for run in self.runs() for c in run.claims if c.issue_id == issue]
        assert found, f"{issue} was never claimed"
        # Run records carry no order; a released claim was superseded by a later run.
        live = [c for c in found if c.current.phase not in ("released", "unclaimed")]
        assert len(live) <= 1, f"{issue} is owned by two runs"
        return (live or found)[-1]

    def publications(self, issue: str, ref: str = "main") -> list[str]:
        log = git(self.repo, "log", "--format=%H %s", ref).splitlines()
        return [line.split()[0] for line in log if line.split()[1] == f"{issue}:"]

    def history(self) -> list[tuple[str, str]]:
        return [(op, key) for op, key, _ in self.tracker.history()]

    def audit(
        self, *, confirmed: tuple[str, ...], parked: tuple[str, ...] = ()
    ) -> None:
        """Distinct reachable commits, tokens, writes and workspaces after recovery."""
        assert not self.store.unfinished()
        remote = self.rig.origin.exists()
        main = git(self.repo, "rev-parse", "main")
        if remote:
            assert git(self.rig.origin, "rev-parse", "main") == main
        assert git(self.repo, "status", "--porcelain") == ""
        history = self.history()
        pushes = [oid for _, oid in self.tracker.notes("push")]
        for issue in confirmed:
            claim = self.claim(issue)
            attempt = claim.current
            assert attempt.phase == "confirmed", (issue, attempt.phase)
            (published,) = self.publications(issue)
            assert published == attempt.final_oid
            token = json.loads(attempt.actions[0].intent)["token"]
            row = self.tracker.show(issue)
            assert (row["status"], row["assignee"]) == ("closed", claim.actor)
            assert row["metadata"] == {"ortus_publication": token}
            assert history.count(("close", issue)) == 1
            if remote:
                assert published in pushes
        for issue in parked:
            claim = self.claim(issue)
            assert claim.current.phase == "parked"
            assert self.publications(issue) == []
            assert ("close", issue) not in history
            row = self.tracker.show(issue)
            assert (row["status"], row["assignee"]) == ("in_progress", claim.actor)
            assert HUMAN_LABEL in row["labels"]
            assert len(self.tracker.comments(issue)) == 1
            for attempt in claim.attempts:
                assert Path(attempt.workspace).is_dir()
        assert len(pushes) == len(set(pushes))
        # Every claim beyond an issue's first follows a release of the previous one.
        for issue in {key for op, key in history if op == "claim"}:
            ops = [
                op for op, key in history if key == issue and op in ("claim", "release")
            ]
            assert ops == ["claim", "release"] * (len(ops) // 2) + ["claim"] * (
                len(ops) % 2
            )
        # Workspaces are private to one attempt each.
        paths = [
            a.workspace for run in self.runs() for c in run.claims for a in c.attempts
        ]
        assert len(paths) == len(set(paths))
        workspaces = self.store.root / "workspaces"
        assert all(Path(p).parent == workspaces for p in paths)


@pytest.fixture
def crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=True) as rig:
        yield _ready(rig, monkeypatch)


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        yield _ready(rig, monkeypatch)


def _ready(rig: ParallelRig, monkeypatch: pytest.MonkeyPatch) -> Crash:
    (rig.repo / ".beads").mkdir()
    (rig.repo / EXPORT_PATH).write_text("{}\n", encoding="utf-8")
    git(rig.repo, "add", "--", EXPORT_PATH)
    git(rig.repo, "commit", "-qm", "Seed the tracker export")
    if rig.origin.exists():
        git(rig.repo, "push", "-q", "origin", "main")
    tracker = _Tracker(rig.tracker.path)
    crash = Crash(rig, tracker, monkeypatch)

    def reap() -> None:
        # Real worker groups must never outlive the test.
        for run in RunStore(rig.repo).runs():
            for claim in run.claims:
                for attempt in claim.attempts:
                    if attempt.pgid and matches_process(attempt):
                        try:
                            os.killpg(attempt.pgid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass

    rig.callback(reap)
    return crash


def _killed(crash: Crash, plan: Plan, boundary: str, tasks: int = 0) -> None:
    """Run the coordinator until it holds right after ``boundary``, then SIGKILL it."""
    child = crash.spawn(plan, holds=(f"after:{boundary}",), tasks=tasks)
    child.wait(f"after:{boundary}")
    child.kill()


# -- AC-1 kill matrix ----------------------------------------------------------

KILL_POINTS = [
    "claim",
    "handoff",
    "debit",
    "close",
    "export",
    "commit",
    "tracker",
    "git",
]


@pytest.mark.parametrize("boundary", KILL_POINTS)
def test_kill_matrix(crash: Crash, boundary: str) -> None:
    for key in ("a", "b"):
        crash.seed(key)
    crash.seed("d", blockers=("a",))
    plan = Plan(regress=(("a", 1),) if boundary == "debit" else ())

    _killed(crash, plan, boundary)
    killed = crash.runs()
    assert len(killed) == 1 and killed[0].unfinished
    before = len(crash.tracker.history())

    first = crash.restart()
    second = crash.restart()

    assert first.run_id == killed[0].run_id
    assert first.exit_code == 0, first.report()
    assert not crash.store.load(first.run_id).unfinished
    assert crash.store.load(first.run_id).coordinator == 1
    # A run claims an issue once: a claim released by recovery is the next run's.
    later = ("a", "d") if boundary == "claim" else ()
    assert (second.exit_code, second.confirmed, second.parked) == (0, later, ())
    assert set(first.confirmed) == {"a", "b", "d"} - set(later) - _confirmed_before(
        crash, first
    )
    crash.audit(confirmed=("a", "b", "d"))
    # The dependent started only after its blocker's publication was synced.
    history = crash.history()
    assert history.index(("claim", "d")) > history.index(("close", "a"))
    synced = [i for i, entry in enumerate(history) if entry == ("sync", "dolt")]
    assert any(
        history.index(("close", "a")) < i < history.index(("claim", "d"))
        for i in synced
    )
    if boundary == "debit":
        claim = crash.claim("a")
        assert claim.retries == 1 and [a.phase for a in claim.attempts] == [
            "retried",
            "confirmed",
        ]
    if boundary == "claim":
        # The claim landed but its reply was lost: released once, then reclaimed.
        assert history[:before] == [("claim", "a")]
        assert history.count(("release", "a")) == 1


def _confirmed_before(crash: Crash, outcome: ParallelOutcome) -> set[str]:
    """Issues the killed coordinator had already confirmed itself."""
    run = next(r for r in crash.runs() if r.run_id == outcome.run_id)
    return {c.issue_id for c in run.claims if c.current.phase == "confirmed"} - set(
        outcome.confirmed
    )


# -- AC-2 retry matrix ---------------------------------------------------------


@pytest.mark.parametrize("crashed", [False, True], ids=["live", "killed"])
@pytest.mark.parametrize("repeat", [False, True], ids=["recovers", "repeats"])
@pytest.mark.parametrize("kind", ["conflict", "regression"])
def test_retry_matrix(crash: Crash, kind: str, repeat: bool, crashed: bool) -> None:
    for key in ("a", "b", "c"):
        crash.seed(key)
    if kind == "conflict":
        plan = Plan(shared=("a", "b"), conflict_again=repeat)
    else:
        plan = Plan(regress=(("b", 2 if repeat else 1),))

    if crashed:
        _killed(crash, plan, "debit")
        outcome = crash.restart(plan)
    else:
        outcome = crash.restart(plan)
    again = crash.restart(plan)

    claim = crash.claim("b")
    assert claim.retries == 1 and len(claim.attempts) == 2
    first, second = claim.attempts
    assert first.phase == "retried"
    retry = json.loads((Path(first.workspace) / "retry.json").read_text())
    assert retry["kind"] == kind and retry["original_diff"]
    assert (Path(first.workspace) / "handoff" / "candidate.patch").is_file()
    assert again.confirmed == () and again.parked == () and again.exit_code == 0
    if repeat:
        assert outcome.parked == ("b",) and outcome.exit_code == 1
        assert set(outcome.confirmed) == {"a", "c"} - _confirmed_before(crash, outcome)
        park_record = json.loads((Path(second.workspace) / PARK_RECORD).read_text())
        assert park_record["kind"] == kind
        crash.audit(confirmed=("a", "c"), parked=("b",))
        (comment,) = crash.tracker.comments("b")
        assert first.attempt_id in comment and second.attempt_id in comment
    else:
        assert outcome.exit_code == 0, outcome.report()
        assert second.phase == "confirmed"
        crash.audit(confirmed=("a", "b", "c"))
        if kind == "conflict":
            assert git(crash.repo, "show", f"main:{SHARED}") == "b attempt 2"


# -- AC-3 sync matrix ----------------------------------------------------------

SYNC_FAULTS = {
    "tracker": Plan(tracker_failure="dolt remote unreachable"),
    "git": Plan(git_failure="origin unreachable"),
    "dropped": Plan(drop_git_reply=True),
    "advanced": Plan(advance_remote=True),
}


@pytest.mark.parametrize("fault", [*SYNC_FAULTS, "local"])
def test_sync_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    with ParallelRig(tmp_path, origin=fault != "local") as rig:
        crash = _ready(rig, monkeypatch)
        crash.seed("a")
        crash.seed("d", blockers=("a",))
        if fault == "local":
            outcome = crash.restart(Plan())
            assert outcome.confirmed == ("a", "d") and outcome.exit_code == 0
            # Local-only: no tracker push and no network Git at all.
            assert ("sync", "dolt") not in crash.history()
            assert crash.tracker.notes("push") == []
            crash.audit(confirmed=("a", "d"))
            return

        plan = SYNC_FAULTS[fault]
        outcome = crash.restart(plan)
        if fault == "dropped":
            # A lost push reply is settled by ancestry, never by a second push.
            assert outcome.confirmed == ("a", "d") and outcome.exit_code == 0
            crash.audit(confirmed=("a", "d"))
            assert len(crash.tracker.notes("push")) == 2
            return

        # The publication is closed locally but unsynced: the dependent waits.
        assert outcome.pending == ("a",) and outcome.exit_code == 1, outcome.report()
        assert "d" not in {key for op, key in crash.history() if op == "claim"}
        assert crash.tracker.show("a")["status"] == "closed"
        assert crash.tracker.show("d")["status"] == "open"
        assert crash.claim("a").current.phase == "publishing"
        stuck = crash.claim("a").current.final_oid
        assert stuck and crash.publications("a") == []
        if fault == "advanced":
            plan = replace(plan, git_failure="origin still unreachable")
        blocked = crash.restart(plan)
        assert blocked.pending == ("a",) and blocked.exit_code == 1
        assert "d" not in {key for op, key in crash.history() if op == "claim"}

        healed = crash.restart(Plan())
        again = crash.restart(Plan())
        assert healed.confirmed == ("a", "d") and healed.exit_code == 0, healed.report()
        assert again.confirmed == () and again.exit_code == 0
        crash.audit(confirmed=("a", "d"))
        (published,) = crash.publications("a")
        if fault == "advanced":
            # Rebuilt on the advanced head; the stale commit is never published.
            assert published != stuck
            assert git(crash.repo, "show", f"main:{SHARED}") == "elsewhere"
            assert (
                subprocess.run(
                    ["git", "merge-base", "--is-ancestor", stuck, "main"],
                    cwd=crash.repo,
                ).returncode
                == 1
            )
        else:
            assert published == stuck


# -- AC-4 timeouts and signals ---------------------------------------------------


def _until(probe: Callable[[], Any], limit: float = 20.0) -> Any:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if value := probe():
            return value
        time.sleep(0.02)
    pytest.fail("the coordinator did not reach the expected state")


def _started(crash: Crash, count: int) -> list[Path]:
    # Never scan run records here: the live coordinator rewrites them meanwhile.
    workspaces = crash.store.root / "workspaces"

    def probe():
        found = sorted(workspaces.glob("*/runtime/started"))
        found = [p for p in found if p.stat().st_size]
        return found if len(found) >= count else None

    return _until(probe)


def _timeout(crash: Crash) -> None:
    plan = Plan(real=True, modes=(("slow", "hang"), ("fast", "go")), timeout=1.5)
    outcome = crash.restart(plan)
    again = crash.restart(plan)

    assert outcome.confirmed == ("fast",) and outcome.parked == ("slow",)
    assert outcome.exit_code == 1 and not outcome.interrupted
    assert again.confirmed == () and again.parked == ()
    slow = crash.claim("slow").current
    assert slow.stop_reason and slow.stop_reason.startswith("timeout")
    assert not psutil.pid_exists(slow.pid) or psutil.Process(slow.pid).status() == (
        psutil.STATUS_ZOMBIE
    )
    crash.audit(confirmed=("fast",), parked=("slow",))


def _interrupt(crash: Crash) -> None:
    plan = Plan(real=True, modes=(("left", "late"), ("right", "late")))
    child = crash.spawn(plan)
    packets = [p.with_name("result.json") for p in _started(crash, 2)]
    assert not any(p.exists() for p in packets)
    os.kill(child.process.pid, signal.SIGTERM)
    summary = child.receive()
    child.join()

    assert summary["interrupted"] and summary["exit"] == 1
    assert sorted(summary["review"]) == ["left", "right"]
    # The packets arrived only after the stop: they are evidence, not work.
    assert all(p.is_file() for p in packets)
    before = len(crash.tracker.history())
    first = crash.restart(plan)
    second = crash.restart(plan)
    assert sorted(first.parked) == ["left", "right"] and first.confirmed == ()
    assert second.confirmed == second.parked == ()
    for key in ("left", "right"):
        assert "interrupted: packet preserved" in crash.claim(key).current.stop_reason
    assert crash.history()[before:] == []
    crash.audit(confirmed=(), parked=("left", "right"))


def _late(crash: Crash) -> None:
    plan = Plan(real=True, modes=(("left", "late"), ("right", "late")))
    child = crash.spawn(plan)
    started = _started(crash, 2)
    leaders = [int(p.read_text()) for p in started]
    child.kill()
    # The killed coordinator's groups outlive it until a restart fences them.
    assert all(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE for pid in leaders)
    packets = [p.with_name("result.json") for p in started]
    assert not any(p.exists() for p in packets)

    first = crash.restart(plan)
    second = crash.restart(plan)
    assert sorted(first.parked) == ["left", "right"] and first.confirmed == ()
    assert sorted(first.restart.fenced) == sorted(leaders)
    assert second.confirmed == second.parked == ()
    assert all(p.is_file() for p in packets)
    for key in ("left", "right"):
        current = crash.claim(key).current
        assert current.stop_reason.endswith("late packet rejected after fence")
    events = [
        e
        for log in sorted((crash.root / "logs").glob("*.log"))
        for e in read_events(log)
        if e.action in ("enqueue", "integrate")
    ]
    assert events == []
    crash.audit(confirmed=(), parked=("left", "right"))


SIGNALS = {"timeout": _timeout, "interrupt": _interrupt, "late": _late}


@pytest.mark.parametrize("case", SIGNALS)
def test_signals(crash: Crash, case: str) -> None:
    keys = ("slow", "fast") if case == "timeout" else ("left", "right")
    for key in keys:
        crash.seed(key)
    SIGNALS[case](crash)
