"""Disposable parallel grind runs. Only the test coordinator owns the controls."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import signal
import sqlite3
import subprocess
from contextlib import ExitStack, closing, contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

import pytest

from ortus.core.bd import BdClient, BdError
from ortus.core.parallel.state import Attempt, Run, RunStore

_TIMEOUT = 15
REQUIRE_ISOLATION = "ORTUS_REQUIRE_WORKER_ISOLATION"


def skip_or_fail_isolation(reason: str) -> None:
    """Fail when CI requires the worker-isolation proof, otherwise skip with why."""
    message = f"unavailable: worker isolation unsupported on this host ({reason})"
    if os.environ.get(REQUIRE_ISOLATION) == "1":
        pytest.fail(f"{REQUIRE_ISOLATION}=1 but {message}")
    pytest.skip(message)


def stub_tools(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put bd and claude stubs that only answer --version first on PATH."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("bd", "claude"):
        binary = directory / name
        binary.write_text('#!/bin/sh\ntest "$1" = --version\n')
        binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=_TIMEOUT,
    ).stdout.strip()


def _identity(repo: Path) -> None:
    git(repo, "config", "user.name", "Parallel Tests")
    git(repo, "config", "user.email", "parallel@example.invalid")


class Clock:
    """Inject as the coordinator's monotonic time source."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("cannot turn back time")
        self.now += seconds


class Tracker:
    """Serialize guards and writes together, even across coordinator death."""

    def __init__(self, path: Path):
        self.path = path
        with self._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS issues (id TEXT PRIMARY KEY, body TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS history (op TEXT, id TEXT, value TEXT)"
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def seed(self, issue_id: str, *, blockers: tuple[str, ...] = ()) -> None:
        from tests.test_readiness import ready_issue

        issue = dict(
            ready_issue(issue_id),
            title=issue_id,
            priority=1,
            status="open",
            labels=[],
            assignee="",
            dependencies=[{"id": key, "dependency_type": "blocks"} for key in blockers],
        )
        with self._transaction() as db:
            db.execute(
                "INSERT INTO issues VALUES (?, ?)", (issue_id, json.dumps(issue))
            )

    @staticmethod
    def _read(db: sqlite3.Connection, key: str) -> dict[str, Any]:
        row = db.execute("SELECT body FROM issues WHERE id=?", (key,)).fetchone()
        if not row:
            raise BdError(["show", key], 1, "unknown issue")
        issue = json.loads(row[0])
        for dep in issue["dependencies"]:
            (body,) = db.execute(
                "SELECT body FROM issues WHERE id=?", (dep["id"],)
            ).fetchone()
            dep["status"] = json.loads(body)["status"]
        return issue

    def show(self, issue_id: str) -> dict[str, Any]:
        with self._transaction() as db:
            return self._read(db, issue_id)

    def list_ready(
        self, *, exclude_labels: tuple[str, ...] = ()
    ) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = (
                self._read(db, key)
                for (key,) in db.execute("SELECT id FROM issues ORDER BY rowid")
            )
            return [
                row
                for row in rows
                if row["status"] == "open"
                and not set(exclude_labels).intersection(row["labels"])
                and all(d["status"] == "closed" for d in row["dependencies"])
            ]

    def _change(
        self,
        op: str,
        key: str,
        status: str,
        actor: str,
        expected: tuple[str, str] | None,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            row = self._read(db, key)
            if expected is not None:
                if (row["status"], row["assignee"]) != expected or not actor:
                    raise BdError([op, key], 1, "ownership changed")
                if op != "release" and (
                    "human" in row["labels"]
                    or any(d["status"] != "closed" for d in row["dependencies"])
                ):
                    raise BdError([op, key], 1, "blocked")
            row.update(status=status, assignee="" if op == "release" else actor)
            db.execute("UPDATE issues SET body=? WHERE id=?", (json.dumps(row), key))
            db.execute("INSERT INTO history VALUES (?, ?, ?)", (op, key, actor))
            return row

    def claim(self, issue_id: str, actor: str) -> dict[str, Any]:
        return self._change("claim", issue_id, "in_progress", actor, ("open", ""))

    def release_claim(self, issue_id: str, expected_assignee: str) -> None:
        self._change(
            "release",
            issue_id,
            "open",
            expected_assignee,
            ("in_progress", expected_assignee),
        )

    def close(self, issue_id: str, actor: str) -> None:
        self._change("close", issue_id, "closed", actor, ("in_progress", actor))

    def external(self, issue_id: str, status: str, actor: str) -> None:
        """Inject a competing writer while the coordinator is at a barrier."""
        self._change(f"external:{status}", issue_id, status, actor, None)

    def sync(self, issue_id: str) -> str:
        receipt = str(uuid4())
        with self._transaction() as db:
            db.execute("INSERT INTO history VALUES ('sync', ?, ?)", (issue_id, receipt))
        return receipt

    def history(self) -> list[tuple[str, str, str]]:
        with self._transaction() as db:
            return list(db.execute("SELECT * FROM history ORDER BY rowid"))


class Checkpoints:
    """Child end of a private pipe. Hold only the named boundaries."""

    def __init__(self, pipe: Connection, holds: tuple[str, ...]):
        self.pipe = pipe
        self.holds = holds

    def __call__(self, name: str) -> None:
        if name in self.holds:
            self.pipe.send(name)
            if not self.pipe.poll(_TIMEOUT) or self.pipe.recv() != name:
                raise TimeoutError(name)

    def effect(self, name: str, action: Callable[[], Any]) -> Any:
        self("before:" + name)
        result = action()
        self("after:" + name)
        return result


def _child(points: Checkpoints, target: Callable, args: tuple) -> None:
    os.setsid()
    points.pipe.send("started")
    points.pipe.send(target(points, *args))


class Child:
    def __init__(self, target: Callable, args: tuple, holds: tuple[str, ...]):
        ctx = multiprocessing.get_context("spawn")
        self.pipe, other = ctx.Pipe()
        self.process = ctx.Process(
            target=_child, args=(Checkpoints(other, holds), target, args)
        )
        self.process.start()
        other.close()
        self.held: str | None = None

    def receive(self) -> Any:
        if not self.pipe.poll(_TIMEOUT):
            raise TimeoutError(f"child {self.process.pid} did not respond")
        return self.pipe.recv()

    def wait(self, name: str) -> None:
        assert self.held is None
        actual = self.receive()
        assert actual == name
        self.held = name

    def release(self) -> None:
        assert self.held is not None
        self.pipe.send(self.held)
        self.held = None

    def join(self, expected: int = 0) -> None:
        self.process.join(_TIMEOUT)
        assert self.process.exitcode == expected

    def kill(self) -> None:
        self.cleanup()
        assert self.process.exitcode == -signal.SIGKILL

    def cleanup(self) -> None:
        if self.process.is_alive():
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:  # teardown before setsid
                self.process.kill()
        self.process.join(_TIMEOUT)
        self.pipe.close()
        assert not self.process.is_alive()


def _worker(points: Checkpoints, attempt: Attempt, mode: str) -> tuple[str, str]:
    path = Path(attempt.workspace)
    os.chdir(path)
    points("ready")
    if mode == "fail":
        raise SystemExit(1)
    if mode == "hang":
        points("hung")
        raise TimeoutError("hung worker released")

    def commit() -> str:
        (path / attempt.attempt_id).write_text(f"{attempt.epoch}\n")
        git(path, "add", "--", attempt.attempt_id)
        git(path, "commit", "-qm", f"Candidate {attempt.attempt_id}")
        return git(path, "rev-parse", "HEAD")

    oid = points.effect("commit", commit)
    points("before:handoff")
    return attempt.attempt_id, oid


class ParallelRig(ExitStack):
    """Use 'with ParallelRig(tmp_path)' and reconnect with the saved run_id."""

    def __init__(
        self,
        root: Path,
        *,
        run_id: str | None = None,
        origin: bool = True,
        real_bd: bool = False,
    ):
        super().__init__()
        self.root = root.resolve()
        self.repo = self.root / "repo"
        self.origin = self.root / "origin.git"
        database = self.root / "tracker.sqlite"
        self.clock = Clock()
        if run_id is None:
            if real_bd:
                from tests.conftest import copy_bd_workspace

                copy_bd_workspace(self.repo)
            else:
                git(self.root, "init", "-q", "-b", "main", str(self.repo))
                _identity(self.repo)
                git(self.repo, "commit", "--allow-empty", "-qm", "Baseline")
            if origin:
                git(self.root, "init", "--bare", "-q", "-b", "main", str(self.origin))
                git(self.repo, "remote", "add", "origin", str(self.origin))
                git(self.repo, "push", "-qu", "origin", "main")
        self.store = RunStore(self.repo)
        if run_id is None:
            run_id = self.store.start(
                "main", ("ortus", "grind", ".", "--jobs", "2")
            ).run_id
        else:
            if not any(run.run_id == run_id for run in self.store.runs()):
                raise ValueError(f"unknown run {run_id}")
            # A fake tracker can also have a .beads export after publication.
            real_bd = (
                self.repo / ".beads" / "hooks"
            ).is_dir() and not database.exists()
            if not real_bd and not database.is_file():
                raise ValueError("missing fixture tracker")
        self.run_id = run_id
        self.tracker = BdClient(self.repo) if real_bd else Tracker(database)

    @property
    def run(self) -> Run:
        return next(run for run in self.store.runs() if run.run_id == self.run_id)

    def claim(self, key: str) -> Attempt:
        issue = self.tracker.show(key)
        actor = str(uuid4())
        run = self.store.reserve(
            self.run,
            issue,
            actor=actor,
            spec_digest=hashlib.sha256(
                json.dumps(issue, sort_keys=True).encode()
            ).hexdigest(),
            base_oid=git(self.repo, "rev-parse", "main"),
        )
        attempt = run.claims[-1].current
        self.tracker.claim(key, actor)
        run = self.store.advance(run, attempt.attempt_id, "claimed")
        return run.owner(attempt.attempt_id).current

    def spawn(self, target: Callable, *args: Any, holds: tuple[str, ...]) -> Child:
        child = Child(target, args, holds)
        self.callback(child.cleanup)
        assert child.receive() == "started"
        return child

    def worker(
        self, attempt: Attempt, mode: str = "commit", *, holds: tuple[str, ...] = ()
    ) -> Child:
        if mode not in {"commit", "fail", "late", "hang"}:
            raise ValueError(mode)
        path = Path(attempt.workspace)
        key = attempt.attempt_id
        run = self.store.advance(self.run, key, "launching")
        git(self.repo, "clone", "--no-local", "-q", str(self.repo), str(path))
        git(path, "remote", "remove", "origin")
        git(path, "checkout", "-qb", key, attempt.base_oid)
        _identity(path)
        if mode == "late":
            holds += ("before:handoff",)
        child = self.spawn(_worker, attempt, mode, holds=("ready", "hung", *holds))
        pid = child.process.pid
        self.store.advance(run, key, "running", pid=pid, pgid=pid, start_token=key)
        return child

    def assert_replay(
        self,
        *,
        commits: list[str],
        claims: dict[str, str],
        workspaces: dict[str, str],
        writes: list[tuple[str, str, str]],
    ) -> None:
        """Compare actual history and surviving checkouts, including extra effects."""
        history = git(self.repo, "rev-list", "--reverse", "main").splitlines()
        assert history[1:] == commits
        if self.origin.exists():
            assert (
                git(self.origin, "rev-list", "--reverse", "main").splitlines()
                == history
            )
        assert {c.issue_id: c.actor for c in self.run.claims} == claims
        assert isinstance(self.tracker, Tracker)
        assert self.tracker.history() == writes
        assert {
            path.name: git(path, "rev-parse", "HEAD")
            for path in (self.store.root / "workspaces").glob("*")
        } == workspaces
