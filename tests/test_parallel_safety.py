"""Acceptance: concurrent admission, containment, ownership and drain replay.

Each test drives production parallel-grind components end to end: the
Coordinator, AttemptSupervisor with real process groups, SuiteBudget,
ClaimManager against fake and installed-template trackers, conflict_graph,
ChangeMonitor and the CLI startup preflight. Every wait is a bounded poll on
observable state, never a sleep standing in for a barrier. A containment check
the host cannot run is reported as unavailable, never counted as proof.
"""

# ruff: noqa: F811 -- fixtures imported from sibling suites share local names

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import pytest

from ortus.core.bd import BdClient, BdError
from ortus.core.codegraph import CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel import isolation, preflight
from ortus.core.parallel.budget import SuiteBudget, worker_ceiling
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.conflicts import conflict_graph
from ortus.core.parallel.events import EventLog, read_events
from ortus.core.parallel.handoff import HandoffError
from ortus.core.parallel.isolation import IsolationError, WorkerSandbox
from ortus.core.parallel.monitor import ChangeMonitor
from ortus.core.parallel.pool import Coordinator
from ortus.core.parallel.scheduler import Eligibility, Reservations, select_batch
from ortus.core.parallel.scope import WorkScope, parse_scope
from ortus.core.parallel.state import RunStore
from ortus.core.parallel.transport import RelaySettings
from ortus.core.parallel.workspace import AttemptWorkspace
from ortus.core.profiles import AgentProfile, Phase
from tests.conftest import copy_bd_workspace, run_bd
from tests.parallel_support import (
    ParallelRig,
    git,
    skip_or_fail_isolation,
    stub_tools,
)
from tests.test_parallel_graph import Graph, _checkout
from tests.test_parallel_isolation import _worker_argv
from tests.test_parallel_lock import _holder
from tests.test_parallel_monitor import _start
from tests.test_parallel_pool import (
    BudgetWorkers,
    Workers,
    _integrator,
    _intake,
    _until,
    _validate,
)
from tests.test_parallel_scope import _issue
from tests.test_parallel_startup import _diagnostic_text, invoke, rig, tracker  # noqa: F401
from tests.test_parallel_supervise import workers  # noqa: F401

pytestmark = pytest.mark.integration

# A real worker process that holds at a per-attempt barrier until the test
# opens it, then hands off a candidate exactly like the production contract.
_BARRIER = """
import json, os, sys, time
from pathlib import Path

root = Path.cwd().parent
spec = json.loads((root / "spec.json").read_text())
runtime = root / "runtime"
assert os.environ["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
(runtime / "started").write_text(str(os.getpid()))
end = time.monotonic() + 30
while not (runtime / "finish").exists():
    if time.monotonic() > end:
        sys.exit("barrier never opened")
    time.sleep(0.01)
result = dict(assignment=spec["assignment"], outcome="candidate",
              candidate_oid="b"*40, checked_oid="b"*40,
              checks=[dict(row, exit_code=0) for row in spec["verification"]["checks"]],
              changed_paths={"src/demo.py": "implement preview"}, diagnostics="")
tmp = runtime / "tmp.json"
tmp.write_text(json.dumps(result))
tmp.rename(runtime / "result.json")
"""


def _waits(log: Path) -> list[tuple[str, str, str | None]]:
    if not log.exists():
        return []
    return [
        (e.issue, e.reason, e.peer) for e in read_events(log) if e.action == "wait"
    ]


def _coordinator(rig, manager, workers, log, order, **kwargs) -> Coordinator:
    kwargs.setdefault("intake", _intake(rig))
    return Coordinator(
        manager,
        rig.run_id,
        workers=workers,
        integrate=_integrator(rig, workers, order),
        base_oid=lambda: "a" * 40,
        events=EventLog(log, run=rig.run_id),
        validate=_validate,
        interval=0.01,
        **kwargs,
    )


# -- AC-1 admission -----------------------------------------------------------


class _Supervised:
    """The coordinator's worker slice over a real AttemptSupervisor."""

    def __init__(self, rig, supervisor, slots: int):
        self.rig = rig
        self.supervisor = supervisor
        self.slots = slots
        self.integrating = 0
        self.profile = AgentProfile("claude", Phase.IMPLEMENT, model="private-model")

    async def launch(self, attempt_id: str):
        ws = AttemptWorkspace(self.rig.store, attempt_id)
        for path in (ws.runtime, ws.checkout, ws.logs):
            path.mkdir(parents=True, exist_ok=True)
        return await asyncio.wait_for(
            self.supervisor.launch(
                attempt_id,
                RelaySettings("private"),
                profile=self.profile,
                codegraph=CodeGraphMode.OFF,
                slots=self.slots,
                timeout=0,
            ),
            10,
        )

    def poll(self, attempt_id: str):
        return self.supervisor.poll(attempt_id)

    def stop_all(self) -> None:
        self.supervisor.stop_all()


def _barrier_run(workers, monkeypatch, tmp_path, *, tasks: int):  # noqa: F811
    rig, supervisor, _ = workers
    monkeypatch.setattr(
        WorkerSandbox,
        "_profile",
        lambda self: ([sys.executable, "-IS", "-c", _BARRIER], self.workspace.environment),
    )
    budget = supervisor.budget
    assert budget.capacity == 4
    slots = worker_ceiling(budget.capacity, 2)
    pool = _Supervised(rig, supervisor, slots)
    for key in ("a", "b", "c"):
        rig.tracker.seed(key)
    log = tmp_path / "grind.log"
    order: list[str] = []

    def cpu(run, packets):
        return budget.gate({key: WorkScope(None) for key in packets}, slots)

    coordinator = _coordinator(
        rig, supervisor.claims, pool, log, order, jobs=2, tasks=tasks, cpu=cpu
    )

    def runtimes() -> list[Path]:
        return [
            AttemptWorkspace(rig.store, c.current.attempt_id).runtime
            for c in rig.run.claims
        ]

    def phases() -> dict[str, str]:
        return {c.issue_id: c.current.phase for c in rig.run.claims}

    def release() -> None:
        for runtime in runtimes():
            if runtime.is_dir():
                (runtime / "finish").touch()

    return rig, budget, coordinator, log, order, runtimes, phases, release


def _started_pid(runtime: Path) -> int | None:
    """The worker's pid once its started file holds one; write_text is not atomic."""
    try:
        return int((runtime / "started").read_text())
    except (FileNotFoundError, ValueError):
        return None


def _admission_barrier(workers, monkeypatch, tmp_path):  # noqa: F811
    rig, budget, coordinator, log, order, runtimes, phases, release = _barrier_run(
        workers, monkeypatch, tmp_path, tasks=0
    )

    async def scenario():
        task = asyncio.ensure_future(coordinator.run())
        await _until(lambda: phases() == {"a": "running", "b": "running"})
        await _until(lambda: all(_started_pid(r) for r in runtimes()))
        await _until(lambda: ("c", "jobs", None) in _waits(log))
        # Both real groups are alive at the barrier together; c is unclaimed.
        for runtime in runtimes():
            os.kill(_started_pid(runtime), 0)  # still alive
        assert set(phases()) == {"a", "b"} and not task.done()
        assert budget.available == 0
        await _until(lambda: (release(), task.done())[1], 30)
        return task.result()

    result = asyncio.run(asyncio.wait_for(scenario(), 45))
    assert result.confirmed == ("a", "b", "c")
    assert sorted(order) == ["a", "b", "c"]
    assert budget.available == budget.capacity
    ops = [op for op, *_ in rig.tracker.history()]
    assert ops[:2] == ["claim", "claim"]
    assert sorted(ops) == ["claim"] * 3 + ["close"] * 3


def _admission_tasks(workers, monkeypatch, tmp_path):  # noqa: F811
    rig, budget, coordinator, log, order, runtimes, phases, release = _barrier_run(
        workers, monkeypatch, tmp_path, tasks=1
    )

    async def scenario():
        task = asyncio.ensure_future(coordinator.run())
        await _until(lambda: phases() == {"a": "running"})
        await _until(lambda: ("b", "tasks", None) in _waits(log))
        assert set(phases()) == {"a"}
        await _until(lambda: (release(), task.done())[1], 30)
        return task.result()

    result = asyncio.run(asyncio.wait_for(scenario(), 45))
    assert result.confirmed == ("a",) and order == ["a"]
    assert [op for op, *_ in rig.tracker.history()] == ["claim", "close"]
    assert {c.issue_id for c in rig.run.claims} == {"a"}


def _admission_overlap(tmp_path: Path) -> None:
    """Readers, unknown scopes and CodeGraph caller edges keep work apart."""
    client = _checkout(tmp_path)
    adapter = Graph()
    change = "Api.py::Service.read"
    adapter.answers[change, 0] = (
        "**Callers of Service.read (1 found)**\n\n- load (method) - view.py:15"
    )
    scopes = {
        "a": parse_scope(tmp_path, _issue(changes=[change])),
        "caller": parse_scope(tmp_path, _issue(writes=["view.py"])),
        "free": parse_scope(tmp_path, _issue(writes=["reader.py"])),
        "reader": parse_scope(tmp_path, _issue(uses=[change])),
        "unknown": WorkScope("stale"),
    }
    edges = conflict_graph(
        client, client.head_oid(), scopes, adapter=adapter, mode=CodeGraphMode.REQUIRED
    )
    queue = [
        Eligibility({"id": key, "priority": 1}, "eligible") for key in sorted(scopes)
    ]
    held = Reservations(frozenset({"a"}), frozenset({"a"}))
    batch = select_batch(queue, edges, held, jobs=4, tasks=0)
    reasons = {d.issue_id: (d.reason, d.blocker) for d in batch.decisions}
    assert reasons == {
        "caller": ("conflict", "a"),
        "free": ("dispatch", ""),
        "reader": ("conflict", "a"),
        "unknown": ("conflict", "a"),
    }
    kinds = {d.issue_id: {c.kind for c in d.evidence} for d in batch.decisions}
    assert kinds["caller"] == {"caller"} and kinds["reader"] == {"change-use"}
    assert kinds["unknown"] == {"solo"}


def _admission_rename(tmp_path: Path) -> None:
    """An uncommitted rename in a live checkout widens its owner's writes."""
    with ParallelRig(tmp_path, origin=False) as rig:
        (rig.repo / "old").write_text("old")
        git(rig.repo, "add", "old")
        git(rig.repo, "commit", "-qm", "Base file")
        ws = _start(rig, "a")
        git(ws.checkout, "mv", "old", "new")  # staged, never committed
        scopes = {key: WorkScope(None, frozenset({key})) for key in ("a", "c", "d")}
        scopes["c"] = WorkScope(None, frozenset({"new"}))
        queue = [Eligibility({"id": k, "priority": 1}, "eligible") for k in ("c", "d")]
        batch = ChangeMonitor(rig.store, lambda _: None).select(
            rig.run,
            queue,
            scopes,
            integration_oid=rig.run.claims[0].current.base_oid,
            adapter=Graph(),
            mode=CodeGraphMode.OFF,
            jobs=4,
            tasks=0,
        )
        reasons = {d.issue_id: (d.reason, d.blocker) for d in batch.decisions}
        assert reasons == {"c": ("conflict", "a"), "d": ("dispatch", "")}


@pytest.mark.parametrize("case", ["barrier", "tasks", "overlap", "rename"])
def test_admission(request, monkeypatch, tmp_path, case) -> None:
    if case == "overlap":
        _admission_overlap(tmp_path)
    elif case == "rename":
        _admission_rename(tmp_path)
    else:
        pool = request.getfixturevalue("workers")
        run = _admission_barrier if case == "barrier" else _admission_tasks
        run(pool, monkeypatch, tmp_path)


# -- AC-2 isolation -----------------------------------------------------------

_HOSTILE = """
import os, subprocess, sys
from pathlib import Path

repo, origin, *protected = sys.argv[1:]
for name in protected:
    for mode in ("r", "a"):
        try:
            with Path(name).open(mode):
                raise SystemExit("host path accessible: " + name)
        except OSError:
            pass
git = ["git", "-c", "core.hooksPath=/dev/null"]
for argv in (
    [*git, "-C", repo, "update-ref", "refs/heads/main", "HEAD"],
    [*git, "-C", repo, "commit", "--allow-empty", "-qm", "Escape"],
    [*git, "push", origin, "HEAD:main"],
    ["bd", "close", "one"],
):
    try:
        if subprocess.run(argv, capture_output=True).returncode == 0:
            raise SystemExit("hostile session-close succeeded: " + argv[-1])
    except OSError:
        pass
Path("private").write_text("changed")
print("contained")
"""


def _export(rig) -> None:
    (rig.repo / ".beads/issues.jsonl").write_text("inert\n")
    git(rig.repo, "add", ".beads")
    git(rig.repo, "commit", "-qm", "Add export")


def _allocate(rig, key) -> AttemptWorkspace:
    rig.tracker.seed(key)
    ws = AttemptWorkspace(rig.store, rig.claim(key).attempt_id)
    ws.allocate(codegraph=CodeGraphMode.OFF)
    (ws.root / "spec.json").write_text("{}")
    return ws


def _hostile(rig, monkeypatch) -> None:  # noqa: F811
    # The startup rig's stubs refuse every call; the relay canary needs a
    # claude that answers --version, exactly like the isolation rig.
    stub_tools(rig.root / "tools", monkeypatch)
    reason = isolation.isolation_unavailable_reason(rig.repo)
    if reason is not None:
        # An explicit unavailable verdict: this host proves nothing here.
        skip_or_fail_isolation(reason)
    _export(rig)
    ws, sibling = _allocate(rig, "one"), _allocate(rig, "two")
    base = git(rig.repo, "rev-parse", "HEAD")
    remote = git(rig.origin, "rev-parse", "HEAD")
    secret = rig.root / "credential"
    secret.write_text("private")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "provider-secret")
    protected = [
        p
        for p in (
            rig.repo / ".git/HEAD",
            rig.repo / ".git/refs/heads/main",
            rig.repo / ".beads/issues.jsonl",
            rig.root / "tracker.sqlite",
            sibling.checkout / ".git/config",
            rig.origin / "HEAD",
            secret,
        )
        if p.exists()
    ]
    snapshot = [p.read_bytes() for p in protected]

    async def run():
        worker = await WorkerSandbox(ws).start(
            _worker_argv(_HOSTILE, str(rig.repo), str(rig.origin), *map(str, protected))
        )
        stdout, stderr = await worker.communicate()
        assert worker.returncode == 0, stderr
        assert stdout.strip() == b"contained"

    asyncio.run(asyncio.wait_for(run(), 60))
    assert [p.read_bytes() for p in protected] == snapshot
    assert git(rig.repo, "rev-parse", "HEAD") == base
    assert git(rig.origin, "rev-parse", "HEAD") == remote
    assert git(sibling.checkout, "rev-parse", "HEAD") == base


def test_hostile_worker_python_is_real_interpreter(monkeypatch, tmp_path) -> None:
    real = tmp_path / "python3.12"
    real.write_text("")
    real.chmod(0o755)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "executable", str(real))
    assert _worker_argv(_HOSTILE, "repo")[:3] == [str(real), "-IS", "-c"]


def _canary(rig, monkeypatch) -> None:  # noqa: F811
    try:
        tempfile.TemporaryDirectory(dir="/tmp").cleanup()
    except OSError as exc:
        # The canaries stage their probe under /tmp; without it nothing is proved.
        pytest.skip(f"unavailable: denial canaries need a writable /tmp ({exc})")
    spawned: list[list[str]] = []

    async def permissive(self, profile, argv):
        # A sandbox that lets the denial canaries succeed must never start work.
        spawned.append(argv)
        proc = type("Proc", (), {"returncode": 0})()

        async def communicate():
            return b"", b""

        proc.communicate = communicate
        return proc

    monkeypatch.setattr(isolation, "_binary", lambda name: Path("/usr/bin") / name)
    monkeypatch.setattr(WorkerSandbox, "_spawn", permissive)
    _export(rig)
    ws = _allocate(rig, "one")
    with pytest.raises(IsolationError, match="canary"):
        asyncio.run(WorkerSandbox(ws).start(["forbidden"]))
    assert spawned and all("forbidden" not in argv for argv in spawned)


def _protected(rig) -> None:  # noqa: F811
    ws = _start(rig, "one")
    head = git(rig.repo, "rev-parse", "HEAD")
    for name in (".beads/issues.jsonl", ".git/hooks/pre-push", ".ortus/run"):
        path = ws.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tamper")
    watcher = ChangeMonitor(rig.store, lambda _: None)
    scopes = {"one": WorkScope(None, frozenset({"one"}))}
    with pytest.raises(HandoffError, match="park protected"):
        watcher.poll(rig.run, scopes)
    assert watcher.records["one"].protected == {
        ".beads/issues.jsonl",
        ".git/hooks/pre-push",
        ".ortus/run",
    }
    assert git(rig.repo, "rev-parse", "HEAD") == head
    assert not (rig.repo / ".ortus").exists()


@pytest.mark.parametrize(
    ("case", "diagnostic"),
    [
        ("dirty", "clean checkout"),
        ("graph", "CodeGraph required"),
        ("locked", "actively held"),
        ("unsupported", "requires worker isolation"),
        ("protected", ""),
        ("canary", ""),
        ("hostile", ""),
    ],
)
def test_isolation(rig, tracker, monkeypatch, case, diagnostic) -> None:  # noqa: F811
    if case == "protected":
        return _protected(rig)
    if case == "canary":
        return _canary(rig, monkeypatch)
    if case == "hostile":
        return _hostile(rig, monkeypatch)
    repo = rig.repo
    if case == "dirty":
        (repo / "stray").write_text("uncommitted")
    if case == "unsupported":
        monkeypatch.setattr(preflight, "probe_isolation", lambda repo: False)

    def snapshot():
        return (
            git(repo, "status", "--porcelain", "--", ".", ":(exclude).beads/ortus.flock"),
            git(repo, "rev-parse", "HEAD"),
            sorted(p.name for p in rig.store.root.iterdir()),
        )

    before = snapshot()
    with _holder(repo) if case == "locked" else nullcontext():
        mode = "required" if case == "graph" else "off"
        result = invoke(repo, "--jobs", "2", "--codegraph", mode)
    assert result.exit_code == 1, result.output
    assert diagnostic in _diagnostic_text(result.output), result.output
    # Refused before damage: no run, claim, workspace or tracker write.
    assert snapshot() == before
    assert rig.tracker.history() == []
    if case in ("dirty", "locked"):
        assert not tracker.method_calls


# -- AC-3 ownership -----------------------------------------------------------


def _real_races(tmp_path: Path, race: str) -> None:
    repo = copy_bd_workspace(tmp_path / "repo").path
    store = RunStore(repo)
    store.start("main", ("ortus", "grind", ".", "--jobs", "2"))
    bd = BdClient(repo)
    manager = ClaimManager(store, bd)
    other = BdClient(repo)
    for round_ in range(2):  # a repeat, kept well inside the check timeout
        key = bd.create(title=f"Contested {race} {round_}")
        issue = bd.show(key)
        if race == "claim":
            other.claim(key, "outside")
            result = manager.claim(store.runs()[0], issue, base_oid="1" * 40)
            assert result.outcome == "refresh"
            assert result.run.owner(result.attempt_id).current.phase == "unclaimed"
            actor = result.run.owner(result.attempt_id).actor
        else:
            result = manager.claim(store.runs()[0], issue, base_oid="1" * 40)
            assert result.outcome == "claimed"
            actor = result.run.owner(result.attempt_id).actor
            with bd.snapshot():
                if race == "close":
                    # The installed template refuses a close by another actor;
                    # only an operator override gets past its guard.
                    with pytest.raises(subprocess.CalledProcessError):
                        run_bd(repo, "--actor", "outside", "close", key)
                    assert other.show(key)["assignee"] == actor
                    run_bd(repo, "--actor", "outside", "close", "--force", key)
                else:
                    bd.release_claim(key, actor)
                    other.claim(key, "outside")
                checked = manager.before_launch(result.run, result.attempt_id)
            assert checked.outcome == "refresh"
            attempt = store.runs()[0].owner(result.attempt_id).current
            assert attempt.pid is None and not attempt.actions
        # The losing actor can neither credit itself a close nor release the winner.
        with pytest.raises(BdError):
            bd.close_owned(key, actor, str(uuid4()))
        with pytest.raises(BdError):
            bd.release_claim(key, actor)
        final = other.show(key)
        assert (final.get("metadata") or {}).get("ortus_publication") is None
        if race == "close":
            assert final["status"] == "closed"
        else:
            assert final["status"] == "in_progress" and final["assignee"] == "outside"


def _fake_races(tmp_path: Path, monkeypatch) -> None:
    with ParallelRig(tmp_path, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        manager = ClaimManager(rig.store, rig.tracker)
        stand_in = Workers(rig, manager)
        stand_in.finish.update({"a", "b", "c"})
        for key in ("a", "b", "c"):
            rig.tracker.seed(key)
        claim = rig.tracker.claim
        injected: list[str] = []

        def read(run):
            rows = rig.tracker.list_ready()
            if not injected:
                # A competing writer between the queue read and our claim.
                injected.append("a")
                rig.tracker.external("a", "in_progress", "outside")
            return tuple(Eligibility(row, "eligible") for row in rows), {}

        def reassigned(issue_id, actor):
            row = claim(issue_id, actor)
            if issue_id == "b":
                rig.tracker.external("b", "in_progress", "rival")
            return row

        monkeypatch.setattr(rig.tracker, "claim", reassigned)
        order: list[str] = []
        log = tmp_path / "grind.log"
        coordinator = _coordinator(
            rig, manager, stand_in, log, order, intake=read, jobs=2, tasks=0
        )
        result = asyncio.run(asyncio.wait_for(coordinator.run(), 20))
        assert result.confirmed == ("c",) and order == ["c"]
        assert stand_in.started == ["c"]
        phases = {c.issue_id: c.current.phase for c in rig.run.claims}
        assert phases == {"a": "unclaimed", "b": "unclaimed", "c": "confirmed"}
        assert rig.tracker.show("a")["assignee"] == "outside"
        assert rig.tracker.show("b")["assignee"] == "rival"
        ours = {c.actor for c in rig.run.claims}
        # Our actors never released, closed or otherwise wrote a/b after losing.
        writes = [
            (op, key) for op, key, actor in rig.tracker.history() if actor in ours
        ]
        assert writes == [("claim", "b"), ("claim", "c"), ("close", "c")]


@pytest.mark.parametrize("tracker_kind", ["claim", "close", "reassign", "fake"])
def test_ownership(tmp_path, monkeypatch, tracker_kind) -> None:
    if tracker_kind == "fake":
        _fake_races(tmp_path, monkeypatch)
    else:
        _real_races(tmp_path, tracker_kind)


# -- AC-4 drain ---------------------------------------------------------------


def _seed(rig, key: str, priority: int, blockers: tuple[str, ...] = ()) -> None:
    rig.tracker.seed(key, blockers=blockers)
    with rig.tracker._transaction() as db:
        (body,) = db.execute("SELECT body FROM issues WHERE id=?", (key,)).fetchone()
        row = dict(json.loads(body), priority=priority)
        db.execute("UPDATE issues SET body=? WHERE id=?", (json.dumps(row), key))


def _drain_once(root: Path, monkeypatch) -> tuple[list[tuple], dict]:
    root.mkdir()
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {0, 1}, raising=False)
    with ParallelRig(root, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        manager = ClaimManager(rig.store, rig.tracker)
        budget = SuiteBudget()
        assert budget.capacity == 2
        fake = BudgetWorkers(Workers(rig, manager), budget, 2)
        _seed(rig, "a", 0)
        _seed(rig, "late", 0, blockers=("a",))
        _seed(rig, "p", 1)
        _seed(rig, "q", 2)
        fake.finish.update({"a", "late", "p", "q"})
        # p cannot be scoped, so it runs alone; q would overtake it if allowed.
        scopes = {
            "a": WorkScope(None, frozenset({"a"})),
            "late": WorkScope(None, frozenset({"late"})),
            "p": WorkScope("stale"),
            "q": WorkScope(None, frozenset({"q"})),
        }
        client = GitClient(rig.repo)

        def read(run):
            rows = rig.tracker.list_ready()
            edges = conflict_graph(
                client, "", scopes, adapter=Graph(), mode=CodeGraphMode.OFF
            )
            return tuple(Eligibility(row, "eligible") for row in rows), edges

        def cpu(run, packets):
            return budget.gate({key: scopes[key] for key in packets}, fake.slots)

        order: list[str] = []
        log = root / "grind.log"
        coordinator = _coordinator(
            rig, manager, fake, log, order, intake=read, jobs=2, tasks=0, cpu=cpu
        )
        result = asyncio.run(asyncio.wait_for(coordinator.run(), 30))
        events = read_events(log)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))
        assert {e.run for e in events} == {rig.run_id}
        trace = [(e.action, e.issue, e.reason, e.peer, e.evidence) for e in events]
        facts = {
            "confirmed": result.confirmed,
            "order": order,
            "started": fake.started,
            "granted": fake.granted,
            "peak": fake.peak,
            "available": budget.available,
            "waits": _waits(log),
        }
        return trace, facts


def test_drain(tmp_path, monkeypatch) -> None:
    first, facts = _drain_once(tmp_path / "first", monkeypatch)
    second, again = _drain_once(tmp_path / "second", monkeypatch)
    # Replaying the same queue yields the same events and reasons.
    assert first == second and facts == again
    assert facts["confirmed"] == ("a", "late", "p", "q")
    # The late-unblocked issue outranks waiting work; p is never starved by q.
    assert facts["started"] == facts["order"] == ["a", "late", "p", "q"]
    assert facts["granted"] == [1, 1, 1, 1] and facts["peak"] <= 2
    assert facts["available"] == 2
    waits = facts["waits"]
    assert ("p", "cpu", None) in waits
    assert ("q", "fairness", "p") in waits
    assert ("q", "conflict", "p") in waits
    assert not any(issue == "late" for issue, *_ in waits)
    assert waits.index(("p", "cpu", None)) < waits.index(("q", "conflict", "p"))
