"""Crash boundaries and the on-disk parallel coordinator contract."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import signal
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from ortus.core.parallel.state import Run, RunStore, StateError, work_revision

pytestmark = pytest.mark.integration

ISSUE = {
    "id": "../../opaque",
    "title": "Keep the candidate",
    "issue_type": "task",
    "priority": 1,
    "description": "before and after",
    "design": "plan",
    "acceptance_criteria": "checks",
    "labels": ["z", "a"],
    "dependencies": [
        {"id": "b", "dependency_type": "blocks", "status": "open"},
        {"id": "a", "dependency_type": "related"},
    ],
}
BASE = "1" * 40
SPEC = "a" * 64
COMMAND = ("ortus", "grind", ".", "--jobs", "2")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "repo"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _reserve(store: RunStore) -> Run:
    run = store.start("main", COMMAND)
    return store.reserve(run, ISSUE, actor="first", spec_digest=SPEC, base_oid=BASE)


def _prepare(store: RunStore, run: Run) -> Run:
    key = run.claims[0].current.attempt_id
    run = store.advance(run, key, "launching")
    run = store.advance(run, key, "running", pid=12, pgid=11, start_token="boot:12")
    run = store.advance(
        run,
        key,
        "handed_off",
        candidate_oid="2" * 40,
        arrival=1,
        checks=("candidate passed",),
    )
    return store.advance(run, key, "preparing")


def _kill_at_replace(repo: Path, after: bool) -> None:
    store = RunStore(repo)
    (run,) = store.unfinished()
    original = os.replace

    def interrupt(source: Path, destination: Path) -> None:
        assert source.parent == destination.parent == store.root
        if after:
            original(source, destination)
        os.kill(os.getpid(), signal.SIGKILL)

    with patch("os.replace", interrupt):
        store.retry(run, run.claims[0].current.attempt_id, "3" * 40)


@pytest.mark.parametrize("after", [False, True])
def test_atomic_replace(repo: Path, after: bool) -> None:
    store = RunStore(repo)
    run = _reserve(store)
    run = _prepare(
        store, store.advance(run, run.claims[0].current.attempt_id, "claimed")
    )
    original = run.claims[0].current
    child = multiprocessing.get_context("spawn").Process(
        target=_kill_at_replace, args=(repo, after)
    )
    child.start()
    try:
        child.join(10)
        assert child.exitcode == -signal.SIGKILL
    finally:
        if child.is_alive():
            child.kill()
            child.join()

    (saved,) = RunStore(repo).runs()
    if not after:
        assert saved == run
        assert list(store.root.glob(".*.tmp"))
    else:
        (claim,) = saved.claims
        assert claim.retries == 1
        old, new = claim.attempts
        assert old.phase == "retried" and old.candidate_oid == original.candidate_oid
        assert old.attempt_id == original.attempt_id != new.attempt_id
        assert new.phase == "claimed" and new.base_oid == "3" * 40
        assert not list(store.root.glob(".*.tmp"))


def test_snapshot_sync_order(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RunStore(repo)
    run = _reserve(store)
    events = []
    sync, rename = os.fsync, os.replace

    def record_sync(fd: int) -> None:
        sync(fd)
        events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")

    def record_replace(source: Path, destination: Path) -> None:
        rename(source, destination)
        events.append("replace")

    monkeypatch.setattr(os, "fsync", record_sync)
    monkeypatch.setattr(os, "replace", record_replace)
    store.advance(run, run.claims[0].current.attempt_id, "claimed")
    assert events == ["file", "replace", "directory"]


def test_restart_state(repo: Path) -> None:
    store = RunStore(repo)
    assert store.runs() == () and not store.root.exists()
    run = _reserve(store)
    assert store.root == repo / ".git" / "parallel-grind" / "v1"
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.root.parent.stat().st_mode) == 0o700
    path = store.root / f"{run.run_id}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert RunStore(repo).unfinished() == (run,)
    first = run.claims[0].current
    assert first.phase == "reserved"
    assert Path(first.workspace) == store.root / "workspaces" / first.attempt_id
    run = store.advance(run, first.attempt_id, "claimed")
    run = _prepare(store, run)
    assert RunStore(repo).unfinished() == (run,)
    run = store.retry(run, first.attempt_id, "3" * 40, checks=("merge conflict",))
    store = RunStore(repo)
    (saved,) = store.unfinished()
    assert saved == run
    (claim,) = saved.claims
    assert (claim.issue_id, claim.actor, claim.spec_digest) == (
        ISSUE["id"],
        "first",
        SPEC,
    )
    assert claim.revision == work_revision(ISSUE)
    assert claim.retries == 1 and claim.current.epoch == 2
    assert claim.attempts[0].checks == ("candidate passed", "merge conflict")
    assert claim.current.workspace != first.workspace
    key = claim.current.attempt_id
    with pytest.raises(StateError, match="superseded"):
        store.advance(saved, first.attempt_id, "parked")
    run = _prepare(store, saved)
    with pytest.raises(StateError, match="retry unavailable"):
        store.retry(run, key, BASE)
    run = store.advance(
        run, key, "prepared", tested_oid="4" * 40, checks=("combined passed",)
    )
    with pytest.raises(StateError, match="out-of-order"):
        store.intent(run, key, "commit", "before close")
    for name in ("close", "export", "commit", "tracker", "git", "confirmation"):
        with pytest.raises(StateError, match="no matching intent"):
            store.receipt(run, key, name, "without intent")
        run = store.intent(run, key, name, f"intend {name}")
        store = RunStore(repo)
        (pending,) = store.unfinished()
        assert pending == run
        action = pending.owner(key).current.actions[-1]
        assert action.name == name and action.receipt is None
        with pytest.raises(StateError):
            store.intent(pending, key, name, "duplicate")
        with pytest.raises(StateError):
            store.advance(pending, key, "parked")
        run = store.receipt(
            pending,
            key,
            name,
            f"{name} succeeded",
            final_oid="5" * 40 if name == "commit" else None,
        )
        assert RunStore(repo).runs() == (run,)
    assert run.owner(key).current.final_oid == "5" * 40
    assert run.owner(key).current.phase == "confirmed"
    assert RunStore(repo).unfinished() == ()


def _snapshot_metadata(path: Path) -> tuple[int, ...]:
    """Return the fields validation must preserve, excluding access time."""
    info = path.lstat()
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@pytest.mark.parametrize(
    "damage",
    [
        "truncated",
        "unknown-version",
        "changed",
        "unsafe-workspace",
        "bad-phase",
        "retry-count",
        "wrong-id",
        "unreadable",
        "symlink",
        "unsafe-root",
        "new-format",
    ],
)
def test_invalid_record(repo: Path, damage: str) -> None:
    store = RunStore(repo)
    run = _reserve(store)
    path = store.root / f"{run.run_id}.json"
    original = path.read_bytes()
    if damage == "truncated":
        path.write_bytes(original[:20])
    elif damage == "changed":
        path.write_bytes(original.replace(b"first", b"other"))
    elif damage == "unreadable":
        path.chmod(0)
    elif damage == "wrong-id":
        path = path.rename(store.root / f"{run.claims[0].current.attempt_id}.json")
    elif damage == "symlink":
        target = path.rename(repo / "snapshot")
        path.symlink_to(target)
    elif damage == "unsafe-root":
        target = store.root.rename(repo / "snapshots")
        store.root.symlink_to(target, target_is_directory=True)
    elif damage == "new-format":
        (store.root.parent / "v2").mkdir()
    else:
        # Exercise schema checks even with a valid checksum.
        envelope = json.loads(original)
        data = envelope["run"]
        claim = data["claims"][0]
        attempt = claim["attempts"][0]
        if damage == "unknown-version":
            data["version"] += 1
        elif damage == "unsafe-workspace":
            attempt["workspace"] = str(repo / "..")
        elif damage == "bad-phase":
            attempt["phase"] = "confirmed"
        elif damage == "retry-count":
            claim["retries"] = 1
        payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        envelope["sha256"] = hashlib.sha256(payload).hexdigest()
        path.write_text(json.dumps(envelope, sort_keys=True, separators=(",", ":")))
        if damage == "unsafe-workspace":
            # Let a validation read advance atime even on relatime mounts.
            os.utime(path, ns=(0, path.lstat().st_mtime_ns), follow_symlinks=False)
    before = _snapshot_metadata(path)
    with pytest.raises(StateError):
        RunStore(repo).unfinished()
    assert _snapshot_metadata(path) == before


def test_revision_binds_only_work() -> None:
    issue = dict(
        ISSUE,
        status="closed",
        assignee="another",
        metadata={"x": 3},
        revision=8,
        updated_at="later",
        labels=["a", "z"],
        dependencies=[
            ISSUE["dependencies"][1],
            dict(ISSUE["dependencies"][0], status="closed"),
        ],
    )
    assert work_revision(issue) == work_revision(ISSUE)
    for key in ISSUE:
        changed = dict(ISSUE)
        changed[key] = {"labels": ["z"], "dependencies": [], "priority": 2}.get(
            key, "new"
        )
        assert work_revision(changed) != work_revision(ISSUE)
    for field in ("id", "dependency_type"):
        changed = [
            dict(ISSUE["dependencies"][0], **{field: "new"}),
            ISSUE["dependencies"][1],
        ]
        assert work_revision(dict(ISSUE, dependencies=changed)) != work_revision(ISSUE)


def test_multiple_claims_and_stale_writer(repo: Path) -> None:
    store = RunStore(repo)
    old = _reserve(store)
    first = old.claims[0].current.attempt_id
    run = store.reserve(
        old, dict(ISSUE, id="second"), actor="other", spec_digest=SPEC, base_oid=BASE
    )
    second = run.claims[1].current.attempt_id
    with pytest.raises(StateError, match="stale"):
        store.advance(old, first, "claimed")
    with pytest.raises(StateError):
        store.advance(run, first, "running")
    with pytest.raises(StateError):
        store.intent(run, first, "close", "too early")
    run = store.advance(run, first, "unclaimed")
    assert run.unfinished
    for phase in ("claimed", "releasing", "released"):
        run = store.advance(run, second, phase)
    assert not run.unfinished
    new = _reserve(store)
    assert set(store.runs()) == {run, new}
    assert store.unfinished() == (new,)


def test_linked_checkout_shares_run(repo: Path) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
        cwd=repo,
        check=True,
    )
    linked = repo.parent / "linked"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(linked)], cwd=repo, check=True
    )
    run = _reserve(RunStore(repo))
    assert RunStore(linked).unfinished() == (run,)
