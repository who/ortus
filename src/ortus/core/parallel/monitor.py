"""Observe private work under the coordinator lock, without touching the worker index."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Mapping

from ortus.core import output
from ortus.core.codegraph import CodeGraphAdapter, CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel.conflicts import conflict_graph
from ortus.core.parallel.private_git import (
    HandoffError,
    _git,
    _ingest,
    _regular,
    _require,
    _tip,
)
from ortus.core.parallel.scheduler import Batch, Eligibility, Reservations, select_batch
from ortus.core.parallel.scope import WorkScope, collision_key
from ortus.core.parallel.state import (
    Attempt,
    Run,
    RunStore,
    _canonical,
    _sync_directory,
)
from ortus.core.parallel.workspace import AttemptWorkspace


def _paths(raw: bytes, *, status: bool) -> set[str]:
    """Parse raw diff or porcelain v1. Neither -z format quotes pathnames."""
    fields = raw.split(b"\0")
    _require(fields.pop() == b"", "truncated Git output")
    records = iter(fields)
    paths = set()
    for row in records:
        if status:
            _require(
                bool(re.match(rb"(?:\?\?|[ MADRCT]{2}) .", row, re.S)),
                "invalid or unmerged status",
            )
            code, path = row[:2], row[3:]
        else:
            match = re.fullmatch(rb":\d+ \d+ [0-9a-f]+ [0-9a-f]+ ([ACDMRT])\d*", row)
            _require(match is not None, "invalid or unmerged raw diff")
            code, path = match[1], next(records, b"")
        names = (path, next(records, b"")) if b"R" in code or b"C" in code else (path,)
        for name in names:
            _require(
                all(p not in (b"", b".", b"..") for p in name.split(b"/")),
                "missing or ambiguous Git path",
            )
            paths.add(os.fsdecode(name))
    return paths


def _scan(repo: Path, checkout: Path, base: str) -> tuple[bytes, ...]:
    diff = (
        "diff",
        "--raw",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
        "--find-renames",
        "--find-copies-harder",
    )

    def read(*args: str) -> bytes:
        return _git(repo, *args, "--", worktree=checkout)

    # Refresh only our disposable stat cache before reading the raw object IDs.
    status = read("status", "--porcelain=v1", "-z", "--untracked-files=all")
    return (
        read(*diff, base, "HEAD"),
        read(*diff, "--cached", base),
        read(*diff, base),
        status,
    )


def _collect(
    repo: Path, ws: AttemptWorkspace, attempt: Attempt, paths: set[str], *, live: bool
) -> None:
    source = ws.checkout / ".git"
    ref = f"refs/heads/{ws.branch}"
    oid = _tip(source, ref)
    if attempt.candidate_oid:
        _require(oid == attempt.candidate_oid, "candidate moved")
    if live:
        _ingest(repo, source, ref, oid, live=True)

    # Rebuild from stage entries only. A worker can hide edits in stat data,
    # skip-worktree bits, or untracked-cache extensions in its own index.
    index = _regular(source / "index")
    original = index.read_bytes()
    copy = repo / "index"
    copy.write_bytes(original)
    entries = _git(repo, "ls-files", "--stage", "-z")
    _require(
        not any(s.startswith(b"160000 ") for s in entries.split(b"\0")),
        "cannot monitor submodules",
    )
    copy.unlink()
    _git(repo, "update-index", "-z", "--index-info", data=entries)
    first = _scan(repo, ws.checkout, attempt.base_oid)
    second = _scan(repo, ws.checkout, attempt.base_oid)
    for sample in (first, second):
        for i, raw in enumerate(sample):
            paths.update(_paths(raw, status=i == 3))
    _require(
        first == second
        and _tip(source, ref) == oid
        and _regular(index).read_bytes() == original
        and not os.path.lexists(source / "index.lock"),
        "unstable private checkout",
    )


def _protected(store: RunStore, paths: frozenset[str]) -> frozenset[str]:
    roots = {".beads", ".git", ".ortus", ".githooks", "parallel-grind"}
    # Read the publisher's configuration, never the private clone's overrides.
    config = subprocess.run(
        ["git", "config", "--path", "--get", "core.hooksPath"],
        cwd=store.repo,
        capture_output=True,
        timeout=10,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )
    _require(
        config.returncode in (0, 1) and not config.stderr, "unknown publication hooks"
    )
    if config.returncode == 0:
        hooks = (store.repo / os.fsdecode(config.stdout.removesuffix(b"\n"))).resolve()
        if hooks.is_relative_to(store.repo):
            roots.add(collision_key(str(hooks.relative_to(store.repo))))

    def protected(path: str) -> bool:
        return (
            ".git" in path.split("/")
            or "." in roots
            or any(path == root or path.startswith(root + "/") for root in roots)
        )

    return frozenset(path for path in paths if protected(path))


@dataclass(frozen=True)
class Observation:
    paths: frozenset[str]
    protected: frozenset[str]
    error: str = ""

    @classmethod
    def from_paths(
        cls, store: RunStore, paths: Iterable[str], error: str = ""
    ) -> Observation:
        names = frozenset(paths)
        return cls(
            names, _protected(store, frozenset(map(collision_key, names))), error
        )

    @property
    def writes(self) -> frozenset[str]:
        return frozenset(map(collision_key, self.paths))

    def require_safe(self) -> None:
        if self.protected:
            raise HandoffError(f"park protected edits: {sorted(self.protected)!r}")
        if self.error:
            raise HandoffError(self.error)


def _saved(ws: AttemptWorkspace) -> set[str]:
    record = ws.root / "observed.json"
    if not os.path.lexists(record):
        return set()
    names = json.loads(_regular(record).read_bytes())
    _require(
        isinstance(names, list) and all(isinstance(n, str) and n for n in names),
        "invalid observed paths",
    )
    return set(names)


def observe_changes(
    ws: AttemptWorkspace, attempt: Attempt, *, snapshot: Path | None = None
) -> Observation:
    """Persist a monotone union outside worker reach, even across restarts.

    Handoff can reuse the isolated repository it has just imported. A live
    poll uses disposable Git metadata and never refreshes the worker index.
    """
    _require(ws.attempt_id == attempt.attempt_id, "wrong workspace")
    previous = _saved(ws)
    paths = previous.copy()
    error = ""
    try:
        # Private clones have no hook templates or coordinator state. Git
        # status never reports files inside its own metadata directory.
        for name in ("hooks", "parallel-grind", "objects/info/alternates"):
            internal = ws.checkout / ".git" / name
            if internal.is_symlink() or internal.is_file():
                paths.add(f".git/{name}")
            elif internal.is_dir():
                paths.update(
                    str(child.relative_to(ws.checkout)) for child in internal.iterdir()
                )
        if snapshot is not None:
            _collect(snapshot, ws, attempt, paths, live=False)
        else:
            with tempfile.TemporaryDirectory(dir=ws.root) as temp:
                _collect(Path(temp), ws, attempt, paths, live=True)
    except (OSError, subprocess.TimeoutExpired, HandoffError) as exc:
        error = f"cannot observe {ws.attempt_id}: {exc}"
    if paths != previous:
        with tempfile.NamedTemporaryFile(dir=ws.root, delete=False) as stream:
            stream.write(_canonical(sorted(paths)))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, ws.root / "observed.json")
        _sync_directory(ws.root)
    return Observation.from_paths(ws.store, paths, error)


@dataclass(frozen=True)
class Expansion:
    issue_id: str
    attempt_id: str
    base_oid: str
    predicted: frozenset[str]
    observed: frozenset[str]
    overlaps: tuple[tuple[str, str], ...]
    protected: frozenset[str]

    @property
    def unexpected(self) -> frozenset[str]:
        return self.observed - self.predicted


class ChangeMonitor:
    """One coordinator writer. Poll on ticks and recheck before every admission."""

    def __init__(self, store: RunStore, log: Callable[[str], None] = output.warn):
        self.store = store
        self.log = log
        self.records: dict[str, Expansion] = {}

    def poll(self, run: Run, scopes: Mapping[str, WorkScope]) -> dict[str, WorkScope]:
        """Return one complete scope snapshot or withhold all admissions."""
        active = Reservations.from_run(run).active
        widened = dict(scopes)
        samples = {}
        for claim in run.claims:
            key = claim.issue_id
            if key not in active:
                continue
            attempt = claim.current
            ws = AttemptWorkspace(self.store, attempt.attempt_id)
            if attempt.phase in ("running", "handed_off"):
                sample = observe_changes(ws, attempt)
            else:
                sample = Observation.from_paths(self.store, _saved(ws))
            for prior in claim.attempts[:-1]:
                paths = sample.paths.union(
                    _saved(AttemptWorkspace(self.store, prior.attempt_id))
                )
                sample = Observation.from_paths(self.store, paths, sample.error)
            scope = scopes[key]
            widened[key] = replace(scope, writes=scope.writes | sample.writes)
            samples[key] = attempt, sample

        records = {}
        for key, (attempt, sample) in sorted(samples.items()):
            overlaps = tuple(
                sorted(
                    (peer, path)
                    for peer in active - {key}
                    for path in sample.writes & widened[peer].writes
                )
            )
            record = Expansion(
                key,
                attempt.attempt_id,
                attempt.base_oid,
                scopes[key].writes,
                sample.writes,
                overlaps,
                sample.protected,
            )
            if record != self.records.get(key) and record.observed:
                self.log(
                    f"{key} attempt={record.attempt_id} base={record.base_oid} "
                    f"predicted={sorted(record.predicted)!r} observed={sorted(record.observed)!r} "
                    f"overlaps={overlaps!r} protected={sorted(record.protected)!r}"
                )
            records[key] = record
        self.records = records
        for _, sample in samples.values():
            sample.require_safe()
        return widened

    def select(
        self,
        run: Run,
        queue: Iterable[Eligibility],
        scopes: Mapping[str, WorkScope],
        *,
        integration_oid: str,
        adapter: CodeGraphAdapter,
        mode: CodeGraphMode,
        jobs: int,
        tasks: int,
    ) -> Batch:
        """Only the first dispatch is current. Refresh after every claim."""
        queue = tuple(queue)
        for entry in queue:
            if entry.reason == "eligible" and entry.issue["id"] not in scopes:
                raise HandoffError("missing scheduling scope")
        widened = self.poll(run, scopes)
        edges = conflict_graph(
            GitClient(self.store.repo),
            integration_oid,
            widened,
            adapter=adapter,
            mode=mode,
            log=self.log,
        )
        return select_batch(
            queue, edges, Reservations.from_run(run), jobs=jobs, tasks=tasks
        )
