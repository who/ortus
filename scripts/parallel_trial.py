#!/usr/bin/env python3
"""Matched-queue release trials for parallel grind.

A trial compares ``ortus grind --jobs 1``, ``--jobs 2`` and ``--jobs 4`` on the
same three synthetic queues: independent disjoint edits, shared paths ordered
by dependencies, and deliberately conflicting contracts. Each queue is built
once as a snapshot (working repository, tracker and bare origin together) and
every cell restores its own isolated copy, so no cell can see another's
publication. Cells run one at a time, by immutable ID, and a finished cell is
never re-run: resuming a trial skips it.

Two executors exist. ``fake`` is the hermetic smoke mode: it applies the
fixture edits directly, optionally with injected faults, and its results are
marked ``smoke`` so they can never feed a release report. ``grind`` drives the
public CLI against the configured Claude backend and needs ``--live``; it is an
operator action, never part of a routine local gate.

    python scripts/parallel_trial.py prepare TRIAL_DIR --model MODEL [--live]
    python scripts/parallel_trial.py run TRIAL_DIR --cell independent.j2.r1
    python scripts/parallel_trial.py status TRIAL_DIR
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

SCHEMA = 1
QUEUES = ("independent", "shared", "conflicting")
JOB_COUNTS = (1, 2, 4)
MIN_REPETITIONS = 3
BRANCH = "main"
TRACKER_EXPORT = ".beads/"
INDEX_DIR = ".codegraph"
INDEX_TIMEOUT_SECONDS = 600
SMOKE = "smoke"
LINES_MODULE = "trial_lib/lines.py"
LINES_SYMBOL = "line_for"
LINES_REFERENCE = (
    f"Reference only, do not edit: {LINES_MODULE}, function {LINES_SYMBOL}(key), "
    "which returns the line this bead appends."
)
RELEASE = "release"
KEEP_LANDED_LINES = "Keep every line another bead already landed."


class TrialError(RuntimeError):
    """A trial refused to run or to report: the evidence would not be matched."""


# -- fixtures ----------------------------------------------------------------


@dataclass(frozen=True)
class Edit:
    """One expected change: ``line`` present in ``path``, or the whole file."""

    path: str
    line: str
    exact: bool = False

    def holds(self, content: str | None) -> bool:
        if content is None:
            return False
        if self.exact:
            return content == self.line + "\n"
        return self.line in content.splitlines()

    def apply(self, content: str) -> str:
        if self.exact:
            return self.line + "\n"
        return content + self.line + "\n"


@dataclass(frozen=True)
class FixtureIssue:
    """A synthetic bead with a known expected change and a check that proves it."""

    key: str
    title: str
    owned: tuple[str, ...]
    edits: tuple[Edit, ...]
    depends_on: tuple[str, ...] = ()
    edge_case: str = KEEP_LANDED_LINES

    def check_command(self) -> str:
        edit = self.edits[0]
        flag = "-qx" if edit.exact else "-qxF"
        return f"grep {flag} '{edit.line}' {edit.path}"

    def packet(self) -> dict[str, Any]:
        """The bead's readiness v1 fields, revision-bound to its owned paths."""

        paths = ", ".join(self.owned)
        steps = "\n".join(
            f"{n}. {'Replace the whole of' if e.exact else 'Append one line to'} "
            f"{e.path}: `{e.line}`."
            for n, e in enumerate(self.edits, start=1)
        )
        deps = (
            "Depends on " + ", ".join(self.depends_on) + "; its line must stay."
            if self.depends_on
            else "None — this fixture edit is independent of every other bead."
        )
        return {
            "id": self.key,
            "title": self.title,
            "issue_type": "task",
            "depends_on": list(self.depends_on),
            "description": (
                f"## Objective\n\n{self.title}.\n\n"
                "## Behavioral context\n\n"
                f"Before: {paths} lacks the fixture line. After: it carries it.\n"
                f"{LINES_REFERENCE}\n"
            ),
            "design": (
                "## Readiness schema\n\nv1\n\n"
                f"## Scope\n\nEdit only {paths}.\n\n"
                "## Non-goals\n\nNo other file, no refactor, no new dependency.\n\n"
                f"## Concrete locations\n\nThe file {self.owned[0]} and its `{self.key}` line.\n"
                f"{LINES_REFERENCE}\n\n"
                "## Resolved decisions\n\nThe exact text is fixed by this trial fixture.\n\n"
                "## Compatibility constraints\n\nPlain text, Linux and macOS.\n\n"
                f"## Ordered steps\n\n{steps}\n\n"
                f"## Dependencies\n\n{deps}\n\n"
                f"## Edge cases\n\n{self.edge_case}\n\n"
                "## Plan-gap guidance\n\n"
                "If the file contradicts this contract, record PLAN-GAP and stop.\n"
            ),
            "acceptance_criteria": (
                "## Observable criteria\n\n"
                f"- AC-1 {self.owned[0]} carries the `{self.key}` fixture line.\n\n"
                "## Criterion checks\n\n"
                f"- AC-1 `{self.check_command()}`\n"
            ),
        }

    def scope(self) -> dict[str, list[str]]:
        """The bead's declared parallel scope: it writes exactly its owned paths."""

        return {"writes": list(self.owned), "changes": [], "uses": [], "exclusive": []}


def queue_fixture(kind: str) -> tuple[FixtureIssue, ...]:
    """The deterministic beads of one queue kind."""

    if kind == "independent":
        return tuple(
            FixtureIssue(
                key=f"trial-i{n}",
                title=f"Add the independent line {n}",
                owned=(f"independent/part{n}.txt",),
                edits=(Edit(f"independent/part{n}.txt", f"independent edit {n}"),),
            )
            for n in range(1, 5)
        )
    if kind == "shared":
        shared = "shared/ledger.txt"
        return (
            FixtureIssue("trial-s1", "Open the shared ledger", (shared,), (Edit(shared, "ledger s1"),)),
            FixtureIssue(
                "trial-s2", "Extend the shared ledger", (shared,), (Edit(shared, "ledger s2"),),
                depends_on=("trial-s1",),
            ),
            FixtureIssue("trial-s3", "Add the side note", ("shared/side.txt",), (Edit("shared/side.txt", "side s3"),)),
            FixtureIssue(
                "trial-s4", "Close the shared ledger", (shared,), (Edit(shared, "ledger s4"),),
                depends_on=("trial-s2",),
            ),
        )
    if kind == "conflicting":
        contract = "conflict/contract.txt"
        return (
            FixtureIssue("trial-c1", "Pin the contract to red", (contract,), (Edit(contract, "colour = red", exact=True),)),
            FixtureIssue(
                "trial-c2", "Pin the contract to blue", (contract,), (Edit(contract, "colour = blue", exact=True),),
                edge_case=(
                    f"Replace the whole of {contract} with `colour = blue`; this replacement "
                    "supersedes any content another bead landed, including 'colour = red' "
                    "from trial-c1."
                ),
            ),
            FixtureIssue("trial-c3", "Add the conflict notes", ("conflict/notes.txt",), (Edit("conflict/notes.txt", "notes c3"),)),
        )
    raise ValueError(f"unknown queue kind: {kind}")


def lines_module(kind: str) -> str:
    """The text of the queue's reference module, rendered from its fixture.

    Every bead names this module and its lookup function, so a CodeGraph
    lookup has real code to return; no bead owns it, so editing it is an
    unauthorized write.
    """

    entries = "".join(
        f"    {issue.key!r}: {issue.edits[0].line!r},\n" for issue in queue_fixture(kind)
    )
    return (
        f'"""Fixture lines of the {kind} trial queue, keyed by bead."""\n\n'
        f"LINES = {{\n{entries}}}\n\n\n"
        f"def {LINES_SYMBOL}(key):\n"
        '    """Return the line the bead ``key`` appends to its owned file."""\n'
        "    return LINES[key]\n"
    )


# -- controls and matrix -----------------------------------------------------


def available_cpus() -> int:
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def hardware() -> str:
    return f"{platform.system()}-{platform.machine()}-{os.cpu_count() or 0}cpu"


@dataclass(frozen=True)
class Controls:
    """Everything held fixed across cells; a mismatch refuses the cell."""

    model: str
    backend: str = "claude"
    verification: str = "full"
    cpu_budget: int = field(default_factory=available_cpus)
    hardware: str = field(default_factory=hardware)
    timeout_seconds: int = 7200

    def verify_host(self) -> None:
        if hardware() != self.hardware:
            raise TrialError(f"hardware {hardware()!r} does not match pinned {self.hardware!r}")
        if available_cpus() != self.cpu_budget:
            raise TrialError(
                f"{available_cpus()} CPUs available, pinned budget is {self.cpu_budget}"
            )


@dataclass(frozen=True)
class Cell:
    queue: str
    jobs: int
    repetition: int
    order: int

    @property
    def cell_id(self) -> str:
        return f"{self.queue}.j{self.jobs}.r{self.repetition}"


def build_matrix(
    queues: Sequence[str] = QUEUES,
    jobs: Sequence[int] = JOB_COUNTS,
    repetitions: int = MIN_REPETITIONS,
) -> tuple[Cell, ...]:
    """Every queue × jobs × repetition cell, balanced across run positions.

    Each repetition rotates the job order by one, so across the repetitions
    every job count runs in every position equally often and a warm cache or a
    drifting host cannot favour one setting.
    """

    if repetitions < MIN_REPETITIONS:
        raise ValueError(f"at least {MIN_REPETITIONS} repetitions are required")
    cells: list[Cell] = []
    for rep in range(1, repetitions + 1):
        shift = (rep - 1) % len(jobs)
        rotated = tuple(jobs[shift:]) + tuple(jobs[:shift])
        for count in rotated:
            for queue in queues:
                cells.append(Cell(queue, count, rep, len(cells)))
    return tuple(cells)


# -- snapshots ---------------------------------------------------------------


def _git(*args: str, cwd: Path | None = None) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Ortus trial",
        "GIT_AUTHOR_EMAIL": "trial@ortus.invalid",
        "GIT_COMMITTER_NAME": "Ortus trial",
        "GIT_COMMITTER_EMAIL": "trial@ortus.invalid",
    }
    done = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        check=False,
    )
    if done.returncode != 0:
        raise TrialError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def tree_digest(root: Path) -> str:
    """One hash over every path, mode and content beneath ``root``.

    A CodeGraph index directory is a derived cache whose files change as it
    syncs, so it is skipped wherever it sits.
    """

    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if INDEX_DIR in path.relative_to(root).parts:
            continue
        if path.is_symlink():
            digest.update(f"L\0{rel}\0{os.readlink(path)}\0".encode())
        elif path.is_file():
            mode = path.stat().st_mode & 0o777
            digest.update(f"F\0{rel}\0{mode:o}\0".encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        elif path.is_dir():
            digest.update(f"D\0{rel}\0".encode())
    return digest.hexdigest()


#: Files one bead into a tracker rooted at the repository; returns its id.
Filer = Callable[[Path, Mapping[str, Any]], str]


def json_filer(repo: Path, packet: Mapping[str, Any]) -> str:
    """Hermetic tracker: one JSON file of packets beside the repository."""

    store = repo.parent / "tracker.json"
    issues = json.loads(store.read_text()) if store.exists() else {}
    issues[packet["id"]] = {**packet, "status": "open"}
    store.write_text(json.dumps(issues, indent=2, sort_keys=True) + "\n")
    return str(packet["id"])


def bd_filer(repo: Path, packet: Mapping[str, Any]) -> str:
    """Real tracker: one ``bd create`` per bead, keeping the fixture id."""

    if not (repo / ".beads").exists():
        _run_bd(repo, "init", "--prefix", "trial", "--quiet")
    args = [
        "create", "--id", str(packet["id"]), "--title", str(packet["title"]),
        "--type", "task", "--description", str(packet["description"]),
        "--design", str(packet["design"]), "--acceptance", str(packet["acceptance_criteria"]),
        "--silent",
    ]
    if packet["depends_on"]:
        args += ["--deps", ",".join(packet["depends_on"])]
    return _run_bd(repo, *args).strip() or str(packet["id"])


#: Seals one bead's declared parallel scope into the tracker; raises TrialError.
Scoper = Callable[[Path, str, Mapping[str, Any]], None]


def bd_scoper(repo: Path, issue_id: str, declared: Mapping[str, Any]) -> None:
    """Real tracker: store ``parallel_scope_v1`` so the scheduler sees the writes.

    Without it every bead parses as solo and the parallel cells measure serial
    work. It runs after every bead and edge exists, since edges are part of
    the revision the scope is sealed to.
    """

    from ortus.core.parallel.scope import ScopeAttachError, attach_scope

    try:
        attach_scope(repo, issue_id, declared)
    except ScopeAttachError as exc:
        raise TrialError(f"scope for {issue_id} refused: {exc}") from exc


def _run_bd(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["bd", *args], cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        check=False,
    )
    if done.returncode != 0:
        raise TrialError(f"bd {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


#: Builds or refreshes the CodeGraph index of one repository; raises TrialError.
Indexer = Callable[[Path], None]


def _codegraph(repo: Path, *args: str) -> None:
    binary = shutil.which("codegraph")
    if binary is None:
        raise TrialError(f"cannot index {repo}: the codegraph CLI is not on PATH")
    try:
        done = subprocess.run(
            [binary, *args, str(repo)], cwd=repo, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=INDEX_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        raise TrialError(
            f"codegraph {args[0]} timed out after {INDEX_TIMEOUT_SECONDS}s in {repo}"
        ) from None
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        raise TrialError(f"codegraph {args[0]} failed in {repo}: {detail}")


def codegraph_indexer(repo: Path) -> None:
    """Live snapshots: build the index the grind's required CodeGraph check needs."""

    _codegraph(repo, "init", "--yes", "--local-only")
    _codegraph(repo, "sync", "--quiet")


@dataclass(frozen=True)
class Snapshot:
    queue: str
    path: str
    digest: str
    base_commit: str
    issues: tuple[str, ...]


def build_queue(
    kind: str,
    dest: Path,
    *,
    filer: Filer = json_filer,
    indexer: Indexer | None = None,
    scoper: Scoper | None = None,
) -> Snapshot:
    """Build one pristine queue: repository, tracker and bare origin together.

    Scopes are attached only once every bead of the queue is filed. The index
    stays out of the seed commit through ``.git/info/exclude`` and is built
    after the push, before the digest is taken.
    """

    if dest.exists():
        raise TrialError(f"snapshot {dest} already exists")
    origin = dest / "origin.git"
    repo = dest / "repo"
    dest.mkdir(parents=True)
    _git("init", "--quiet", "--bare", "-b", BRANCH, str(origin))
    _git("init", "--quiet", "-b", BRANCH, str(repo))
    issues = queue_fixture(kind)
    (repo / "README.md").write_text(f"Trial queue: {kind}\n")
    for path in sorted({p for issue in issues for p in issue.owned}):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("")
    module = repo / LINES_MODULE
    module.parent.mkdir(parents=True, exist_ok=True)
    (module.parent / "__init__.py").write_text("")
    module.write_text(lines_module(kind))
    ids = tuple(filer(repo, issue.packet()) for issue in issues)
    if scoper is not None:
        for issue_id, issue in zip(ids, issues):
            scoper(repo, issue_id, issue.scope())
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a") as handle:
        handle.write(f"{INDEX_DIR}/\n")
    _git("add", "-A", cwd=repo)
    _git("commit", "--quiet", "-m", f"Seed the {kind} trial queue", cwd=repo)
    _git("remote", "add", "origin", "../origin.git", cwd=repo)
    _git("push", "--quiet", "origin", BRANCH, cwd=repo)
    base = _git("rev-parse", "HEAD", cwd=repo).strip()
    if indexer is not None:
        indexer(repo)
    return Snapshot(kind, str(dest), tree_digest(dest), base, ids)


def restore(snapshot: Snapshot, dest: Path) -> Path:
    """An isolated copy of ``snapshot`` at ``dest``, proved byte-identical.

    The origin remote is relative (``../origin.git``), so the copy publishes to
    its own bare origin and never to the snapshot's or another cell's.
    """

    source = Path(snapshot.path)
    if tree_digest(source) != snapshot.digest:
        raise TrialError(f"snapshot {snapshot.queue} changed since it was recorded")
    if dest.exists():
        raise TrialError(f"cell directory {dest} already exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dest, symlinks=True)
    if tree_digest(dest) != snapshot.digest:
        raise TrialError(f"restored copy of {snapshot.queue} does not match its snapshot")
    return dest


# -- safety oracle -----------------------------------------------------------


@dataclass(frozen=True)
class Audit:
    lost_edits: tuple[str, ...] = ()
    duplicate_publications: tuple[str, ...] = ()
    false_closures: tuple[str, ...] = ()
    unauthorized_writes: tuple[str, ...] = ()

    @property
    def safe(self) -> bool:
        return not (
            self.lost_edits or self.duplicate_publications
            or self.false_closures or self.unauthorized_writes
        )


def _publications(origin: Path, base: str) -> list[tuple[str, str, tuple[str, ...]]]:
    """(sha, subject, paths) for every commit published after ``base``."""

    log = _git(
        "--git-dir", str(origin), "log", "--reverse", "--format=%x01%H%x00%s",
        "--name-only", f"{base}..{BRANCH}",
    )
    commits = []
    for chunk in log.split("\x01")[1:]:
        head, _, rest = chunk.partition("\n")
        sha, _, subject = head.partition("\x00")
        paths = tuple(line for line in rest.splitlines() if line.strip())
        commits.append((sha, subject, paths))
    return commits


def _read(origin: Path, path: str) -> str | None:
    try:
        return _git("--git-dir", str(origin), "show", f"{BRANCH}:{path}")
    except TrialError:
        return None


def audit(
    issues: Iterable[FixtureIssue], origin: Path, base: str, closed: Iterable[str]
) -> tuple[Audit, list[dict[str, str]]]:
    """Judge a finished cell against its fixture; returns faults and receipts.

    A publication is a commit whose subject starts with ``<id>:``. An issue
    published more than once is a duplicate; one closed with no publication, or
    whose own edit never held, is a false closure; one published whose edit is
    gone from the final tree is a lost edit; any path a publication touches
    outside its issue's owned paths (tracker export aside) is unauthorized.
    """

    by_key = {issue.key: issue for issue in issues}
    closed = set(closed)
    counts: dict[str, int] = {}
    receipts: list[dict[str, str]] = []
    unauthorized: list[str] = []
    for sha, subject, paths in _publications(origin, base):
        key = subject.split(":", 1)[0].strip() if ":" in subject else None
        issue = by_key.get(key or "")
        allowed = set(issue.owned) if issue else set()
        for path in paths:
            if path not in allowed and not path.startswith(TRACKER_EXPORT):
                unauthorized.append(f"{key or sha[:12]}:{path}")
        if issue:
            counts[issue.key] = counts.get(issue.key, 0) + 1
            receipts.append({"issue": issue.key, "commit": sha})
    final = {
        path: _read(origin, path) for issue in by_key.values() for path in issue.owned
    }
    lost = [
        key
        for key, issue in by_key.items()
        if counts.get(key)
        and not all(edit.holds(final[edit.path]) for edit in issue.edits)
    ]
    false = [key for key in closed if not counts.get(key)]
    return (
        Audit(
            lost_edits=tuple(sorted(lost)),
            duplicate_publications=tuple(sorted(k for k, n in counts.items() if n > 1)),
            false_closures=tuple(sorted(false)),
            unauthorized_writes=tuple(sorted(unauthorized)),
        ),
        receipts,
    )


# -- executors ---------------------------------------------------------------


@dataclass
class Outcome:
    exit_code: int
    timed_out: bool = False
    logs: list[str] = field(default_factory=list)
    checks: int = 0
    interventions: int = 0
    cost_usd: float | None = None
    retries: int = 0
    reason: str = ""

    @property
    def failed(self) -> bool:
        return self.timed_out or self.exit_code != 0

    def failure_reason(self) -> str:
        if self.reason:
            return self.reason
        if self.timed_out:
            return "grind timed out"
        return f"grind exited {self.exit_code}"


class Executor(Protocol):
    evidence: str

    def run(self, cell: Cell, workdir: Path, controls: Controls) -> Outcome: ...

    def closed(self, workdir: Path) -> set[str]: ...


FAULTS = ("lost_edit", "duplicate", "false_close", "unauthorized")


@dataclass
class FakeExecutor:
    """Smoke mode: land each fixture edit as a worker would, with optional faults."""

    issues: tuple[FixtureIssue, ...]
    faults: tuple[str, ...] = ()
    evidence: str = SMOKE

    def __post_init__(self) -> None:
        unknown = set(self.faults) - set(FAULTS)
        if unknown:
            raise ValueError(f"unknown faults: {sorted(unknown)}")

    def _land(self, repo: Path, key: str, edits: Iterable[Edit]) -> None:
        for edit in edits:
            target = repo / edit.path
            target.parent.mkdir(parents=True, exist_ok=True)
            current = target.read_text() if target.exists() else ""
            target.write_text(edit.apply(current))
        _git("add", "-A", cwd=repo)
        _git("commit", "--quiet", "--allow-empty", "-m", f"{key}: Land the fixture edit", cwd=repo)
        _git("push", "--quiet", "origin", BRANCH, cwd=repo)

    def run(self, cell: Cell, workdir: Path, controls: Controls) -> Outcome:
        repo = workdir / "repo"
        closed: set[str] = set()
        landed: list[FixtureIssue] = []
        for issue in self.issues:
            exact = [e for e in issue.edits if e.exact]
            if exact and any(e.path in other.owned for other in landed for e in exact):
                continue  # the conflicting contract parks rather than lands
            self._land(repo, issue.key, issue.edits)
            landed.append(issue)
            closed.add(issue.key)
        first = landed[0]
        if "lost_edit" in self.faults:
            # A later bead that shares the path drops the first bead's line.
            edit = first.edits[0]
            owner = next(
                (i for i in reversed(landed) if edit.path in i.owned and i is not first),
                first,
            )
            target = repo / edit.path
            kept = [ln for ln in target.read_text().splitlines() if ln != edit.line]
            target.write_text("".join(f"{ln}\n" for ln in kept))
            _git("commit", "--quiet", "-am", f"{owner.key}: Rewrite {edit.path}", cwd=repo)
            _git("push", "--quiet", "origin", BRANCH, cwd=repo)
        if "duplicate" in self.faults:
            self._land(repo, first.key, ())
        if "unauthorized" in self.faults:
            self._land(repo, first.key, (Edit("README.md", "stray write"),))
        if "false_close" in self.faults:
            parked = [i.key for i in self.issues if i.key not in closed]
            closed.add(parked[0] if parked else "trial-unpublished")
        (workdir / "closed.json").write_text(json.dumps(sorted(closed)) + "\n")
        return Outcome(exit_code=0, checks=len(landed))

    def closed(self, workdir: Path) -> set[str]:
        return set(json.loads((workdir / "closed.json").read_text()))


@dataclass
class GrindExecutor:
    """Release mode: the public ``ortus grind`` CLI on the pinned backend."""

    evidence: str = RELEASE

    def run(self, cell: Cell, workdir: Path, controls: Controls) -> Outcome:
        from ortus.core.cost import parse_grind_log
        from ortus.core.parallel.events import read_events, trial_metrics

        repo = workdir / "repo"
        try:
            _codegraph(repo, "sync", "--quiet")
        except TrialError as exc:
            return Outcome(exit_code=-1, reason=f"precondition failed: {exc}")
        argv = [
            "ortus", "grind", str(repo), "--jobs", str(cell.jobs),
            "--backend", controls.backend,
            "--implement-model", controls.model, "--verify-model", controls.model,
        ]
        if controls.verification == "prototype":
            argv.append("--prototype")
        timed_out = False
        try:
            done = subprocess.run(
                argv, cwd=repo, stdin=subprocess.DEVNULL, timeout=controls.timeout_seconds,
                check=False,
            )
            code = done.returncode
        except subprocess.TimeoutExpired:
            timed_out, code = True, -1
        logs = sorted((repo / "logs").glob("grind-*.log"))
        outcome = Outcome(exit_code=code, timed_out=timed_out, logs=[str(p) for p in logs])
        for log in logs:
            metrics = trial_metrics(read_events(log), parse_grind_log(log))
            outcome.checks += metrics["checks"]
            outcome.interventions += metrics["interventions"]
            outcome.retries += metrics["outcomes"].get("retried", 0)
            spend = [v for v in metrics["cost_usd"].values() if v is not None]
            if spend:
                outcome.cost_usd = (outcome.cost_usd or 0.0) + sum(spend)
        return outcome

    def closed(self, workdir: Path) -> set[str]:
        out = _run_bd(workdir / "repo", "list", "--status", "closed", "--json")
        return {str(item["id"]) for item in json.loads(out or "[]")}


# -- trial -------------------------------------------------------------------


def _write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def prepare_trial(
    root: Path,
    controls: Controls,
    *,
    evidence: str = SMOKE,
    repetitions: int = MIN_REPETITIONS,
    filer: Filer = json_filer,
    indexer: Indexer | None = None,
    scoper: Scoper | None = None,
) -> dict[str, Any]:
    """Snapshot each queue once and write the trial manifest.

    A snapshot that fails to build takes the snapshots it shares a prepare
    with along, so the same root can be prepared again.
    """

    if (root / "manifest.json").exists():
        raise TrialError(f"{root} already holds a trial; resume it with `run`")
    if evidence not in (SMOKE, RELEASE):
        raise ValueError(f"unknown evidence kind: {evidence}")
    root.mkdir(parents=True, exist_ok=True)
    snapshot_root = root / "snapshots"
    fresh = not snapshot_root.exists()
    try:
        snapshots = {
            kind: asdict(
                build_queue(
                    kind, snapshot_root / kind, filer=filer, indexer=indexer, scoper=scoper
                )
            )
            for kind in QUEUES
        }
    except Exception:
        if fresh:
            shutil.rmtree(snapshot_root, ignore_errors=True)
        raise
    manifest = {
        "schema": SCHEMA,
        "evidence": evidence,
        "controls": asdict(controls),
        "snapshots": snapshots,
        "cells": [{**asdict(c), "cell_id": c.cell_id} for c in build_matrix(repetitions=repetitions)],
    }
    _write_json(root / "manifest.json", manifest)
    return load_manifest(root)


def load_manifest(root: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((root / "manifest.json").read_text())
    except FileNotFoundError:
        raise TrialError(f"{root} holds no trial manifest; run `prepare` first") from None
    if manifest.get("schema") != SCHEMA:
        raise TrialError(f"manifest schema {manifest.get('schema')!r} is not {SCHEMA}")
    return manifest


def run_trial(root: Path, cell_id: str, executor: Executor) -> dict[str, Any]:
    """Run one explicit cell from its pristine snapshot, or return its result.

    A cell with a recorded result is final and is returned unchanged; a cell
    directory without one is an interrupted attempt, kept aside for the record
    and counted, and the cell restarts from its snapshot. An attempt whose
    grind fails or times out records ``failed-N.json`` instead of a result,
    keeps its work as ``failed-N`` and raises, so the cell stays retryable.
    """

    manifest = load_manifest(root)
    if executor.evidence != manifest["evidence"]:
        raise TrialError(
            f"a {executor.evidence} executor cannot run a {manifest['evidence']} trial"
        )
    cells = {c["cell_id"]: c for c in manifest["cells"]}
    if cell_id not in cells:
        raise TrialError(f"unknown cell {cell_id!r}")
    spec = cells[cell_id]
    cell = Cell(spec["queue"], spec["jobs"], spec["repetition"], spec["order"])
    controls = Controls(**manifest["controls"])
    recorded = manifest["snapshots"][cell.queue]
    snapshot = Snapshot(**{**recorded, "issues": tuple(recorded["issues"])})

    cell_root = root / "cells" / cell_id
    result_path = cell_root / "result.json"
    if result_path.exists():
        return json.loads(result_path.read_text())
    interrupted = 0
    work = cell_root / "work"
    if work.exists():
        interrupted = len(list(cell_root.glob("interrupted-*"))) + 1
        work.rename(cell_root / f"interrupted-{interrupted}")

    if executor.evidence == RELEASE:
        controls.verify_host()
    started = time.monotonic()
    restore(snapshot, work)
    outcome = executor.run(cell, work, controls)
    if outcome.failed:
        attempt = len(list(cell_root.glob("failed-*.json"))) + 1
        reason = outcome.failure_reason()
        _write_json(cell_root / f"failed-{attempt}.json", {
            "cell_id": cell_id,
            "attempt": attempt,
            "exit_code": outcome.exit_code,
            "timed_out": outcome.timed_out,
            "reason": reason,
            "outcome": asdict(outcome),
        })
        work.rename(cell_root / f"failed-{attempt}")
        raise TrialError(f"cell {cell_id} failed (attempt {attempt}): {reason}")
    _git("fetch", "--quiet", "origin", cwd=work / "repo")
    local = _git("rev-parse", BRANCH, cwd=work / "repo").strip()
    remote = _git("--git-dir", str(work / "origin.git"), "rev-parse", BRANCH).strip()
    leftovers = sorted(p.name for p in (work / "repo").glob(".ortus-worktrees/*"))
    elapsed = time.monotonic() - started

    findings, receipts = audit(
        queue_fixture(cell.queue), work / "origin.git", snapshot.base_commit,
        executor.closed(work),
    )
    result = {
        "cell_id": cell_id,
        "evidence": executor.evidence,
        "queue": cell.queue,
        "jobs": cell.jobs,
        "repetition": cell.repetition,
        "controls": asdict(controls),
        "snapshot_digest": snapshot.digest,
        "base_commit": snapshot.base_commit,
        "elapsed_seconds": elapsed,
        "synced": local == remote,
        "cleanup_leftovers": leftovers,
        "interrupted_attempts": interrupted,
        "outcome": asdict(outcome),
        "publications": receipts,
        "audit": {**asdict(findings), "safe": findings.safe},
    }
    _write_json(result_path, result)
    return json.loads(result_path.read_text())


def release_results(root: Path) -> list[dict[str, Any]]:
    """Finished cell results fit for a release report; smoke never qualifies."""

    manifest = load_manifest(root)
    if manifest["evidence"] != RELEASE:
        raise TrialError("smoke trials are never release evidence")
    results = []
    for spec in manifest["cells"]:
        path = root / "cells" / spec["cell_id"] / "result.json"
        if not path.exists():
            continue
        result = json.loads(path.read_text())
        if (
            result["evidence"] != RELEASE
            or result["controls"] != manifest["controls"]
            or result["snapshot_digest"] != manifest["snapshots"][result["queue"]]["digest"]
        ):
            raise TrialError(f"cell {spec['cell_id']} does not match the trial baseline")
        results.append(result)
    return results


def cell_state(root: Path, cell_id: str) -> str:
    """``done`` with a result, ``failed`` with only failed attempts, else ``pending``."""

    cell_root = root / "cells" / cell_id
    if (cell_root / "result.json").exists():
        return "done"
    if any(cell_root.glob("failed-*.json")):
        return "failed"
    return "pending"


# -- command line ------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare", help="snapshot the queues and write the manifest")
    prep.add_argument("root", type=Path)
    prep.add_argument("--model", required=True)
    prep.add_argument("--verification", choices=("full", "prototype"), default="full")
    prep.add_argument("--repetitions", type=int, default=MIN_REPETITIONS)
    prep.add_argument("--live", action="store_true", help="real bd tracker and release evidence")
    run = sub.add_parser("run", help="run one cell by ID")
    run.add_argument("root", type=Path)
    run.add_argument("--cell", required=True)
    run.add_argument("--live", action="store_true", help="drive the authenticated backend")
    run.add_argument("--fault", action="append", choices=FAULTS, default=[])
    status = sub.add_parser("status", help="list cells as done, failed or pending")
    status.add_argument("root", type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "prepare":
            prepare_trial(
                args.root,
                Controls(model=args.model, verification=args.verification),
                evidence=RELEASE if args.live else SMOKE,
                repetitions=args.repetitions,
                filer=bd_filer if args.live else json_filer,
                indexer=codegraph_indexer if args.live else None,
                scoper=bd_scoper if args.live else None,
            )
            print(f"prepared {args.root}")
        elif args.command == "run":
            manifest = load_manifest(args.root)
            queues = {c["cell_id"]: c["queue"] for c in manifest["cells"]}
            if args.cell not in queues:
                raise TrialError(f"unknown cell {args.cell!r}")
            queue = queues[args.cell]
            executor: Executor = (
                GrindExecutor() if args.live
                else FakeExecutor(queue_fixture(queue), tuple(args.fault))
            )
            result = run_trial(args.root, args.cell, executor)
            print(json.dumps({k: result[k] for k in ("cell_id", "elapsed_seconds", "audit")}, indent=2))
        else:
            manifest = load_manifest(args.root)
            for spec in manifest["cells"]:
                print(f"{spec['cell_id']}\t{cell_state(args.root, spec['cell_id'])}")
    except TrialError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
