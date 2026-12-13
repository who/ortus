"""Validate a quiescent supervisor result before admitting it to preparation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ortus.core.checks import parse_criterion_checks
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import Assignment, WorkerResult
from ortus.core.parallel.monitor import observe_changes
from ortus.core.parallel.private_git import HandoffError, _git, _ingest, _regular, _require
from ortus.core.parallel.state import Run, StateError, _canonical, _sync_directory
from ortus.core.parallel.worker import WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace


@dataclass(frozen=True)
class CandidateReceipt:
    assignment: Assignment
    candidate_oid: str
    arrival: int
    evidence_sha256: str
    patch_sha256: str


def _packet(run: Run, event: WorkerEvent) -> WorkerResult:
    claim = run.owner(event.attempt_id)
    attempt = claim.current
    result = event.result
    if event.outcome != "candidate" or not result or result.outcome != "candidate":
        raise HandoffError("missing candidate")
    _require(
        result.assignment == Assignment.from_run(run, event.attempt_id)
        and result.candidate_oid == result.checked_oid == attempt.candidate_oid,
        "stale assignment or wrong checked commit",
    )
    if not claim.spec_json:
        raise HandoffError("missing work spec")
    checks, errors = parse_criterion_checks(
        json.loads(claim.spec_json)["acceptance_criteria"]
    )
    expected = {c.criterion_id: c.command for c in checks}
    _require(bool(expected) and not errors, "invalid criterion checks")
    for row in result.checks:
        _require(
            expected.pop(row.criterion_id, None) == row.command
            and type(row.exit_code) is int
            and row.exit_code == 0,
            "unexpected or failed check",
        )
    _require(not expected, "missing checks")
    _require(
        attempt.checks == (result.digest(),), "packet differs from supervisor evidence"
    )
    return result


def _clean(repo: Path, checkout: Path) -> None:
    # Compare staged entries separately. Discard all worker stat data,
    # assume-unchanged / skip-worktree bits and untracked-cache extensions
    # before examining the actual worktree.
    index = repo / "index"
    shutil.copyfile(_regular(checkout / ".git/index"), index)
    staged = _git(repo, "ls-files", "--stage", "-z")
    index.unlink()
    _git(repo, "read-tree", "HEAD")
    expected = _git(repo, "ls-files", "--stage", "-z")
    _require(staged == expected, "dirty private index")
    _require(
        not any(row.startswith(b"160000 ") for row in expected.split(b"\0")),
        "cannot verify private submodule cleanliness",
    )
    dirty = _git(
        repo,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=all",
        worktree=checkout,
    )
    _require(not dirty, "dirty private worktree")


def _patch(repo: Path, result: WorkerResult) -> bytes:
    base = result.assignment.base_oid
    parent = base.encode()
    tree = _git(repo, "rev-parse", f"{base}^{{tree}}").strip()
    history = _git(repo, "log", "--reverse", "--format=%H %T %P", f"{base}..HEAD")
    for commit in history.splitlines():
        oid, new_tree, parents = commit.split(b" ", 2)
        _require(parents == parent, "candidate is not a linear descendant")
        _require(new_tree != tree, "empty private commit")
        parent, tree = oid, new_tree
    _require(
        bool(history) and parent.decode() == result.candidate_oid, "no new commits"
    )
    diff = (
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        base,
        "HEAD",
        "--",
    )
    paths = _git(repo, "diff", "--name-only", "-z", *diff)
    actual = {os.fsdecode(path) for path in paths.split(b"\0") if path}
    _require(
        bool(actual) and actual == set(dict(result.changed_paths)),
        "wrong changed paths",
    )
    return _git(repo, "diff", "--binary", "--full-index", *diff)


def _freeze(stage: Path, artifacts: dict[str, bytes]) -> None:
    for name, data in artifacts.items():
        path = stage / name
        path.write_bytes(data)
        path.chmod(0o400)
    # The journal must never outlive the refs or object data it identifies.
    for root, _, files in os.walk(stage, topdown=False):
        for name in files:
            with (Path(root) / name).open("rb") as stream:
                os.fsync(stream.fileno())
        _sync_directory(Path(root))


def _verify_saved(destination: Path, artifacts: dict[str, bytes], oid: str) -> None:
    # A crash may have interrupted the journal write after rename. Reuse only
    # a complete copy of the same handoff. Never replace a conflicting receipt.
    for name, data in artifacts.items():
        _require(
            _regular(destination / name).read_bytes() == data,
            f"conflicting handoff artifact {name}",
        )
    repo = destination / "candidate.git"
    _require(_git(repo, "rev-parse", "HEAD").strip() == oid.encode(), "wrong saved tip")
    _git(repo, "fsck", "--full", "--no-reflogs", "--no-dangling")


def validate_candidate(
    claims: ClaimManager, run_id: str, event: WorkerEvent
) -> CandidateReceipt | None:
    """Under grind_flock, admit only the first verified handoff for an attempt.

    The supervisor alone records handed_off after reaping the entire group.
    A rejected packet stays quarantined there. A duplicate earns no queue entry.
    """
    store = claims.store
    run = store.load(run_id)
    key = event.attempt_id
    attempt = run.owner(key).current
    if attempt.phase != "handed_off":
        if (
            attempt.candidate_oid
            and event.result
            and event.result.digest() in attempt.checks
        ):
            return None
        raise HandoffError("no current, quiescent handoff")
    result = _packet(run, event)
    oid = attempt.candidate_oid
    assert oid and attempt.arrival
    ws = AttemptWorkspace(store, key)
    destination = ws.root / "handoff"
    try:
        with tempfile.TemporaryDirectory(dir=ws.root) as temp:
            stage = Path(temp) / "handoff"
            repo = stage / "candidate.git"
            repo.mkdir(parents=True, mode=0o700)
            _ingest(repo, ws.checkout / ".git", f"refs/heads/{ws.branch}", oid)
            observation = observe_changes(ws, attempt, snapshot=repo)
            observation.require_safe()
            _clean(repo, ws.checkout)
            patch = _patch(repo, result)
            receipt = CandidateReceipt(
                result.assignment,
                oid,
                attempt.arrival,
                result.digest(),
                hashlib.sha256(patch).hexdigest(),
            )
            raw = _canonical(asdict(receipt))
            artifacts = {
                "candidate.patch": patch,
                "evidence.json": result.evidence(),
                "receipt.json": raw,
            }
            saved = destination.exists()
            if saved:
                _verify_saved(destination, artifacts, oid)
            else:
                _freeze(stage, artifacts)
            check = claims.check(run, key)
            _require(check.status == "owned", check.reason)
            if not saved:
                stage.rename(destination)
            _sync_directory(ws.root)
            store.advance(
                run, key, "preparing", checks=(hashlib.sha256(raw).hexdigest(),)
            )
            return receipt
    except (OSError, subprocess.TimeoutExpired, StateError) as exc:
        raise HandoffError(f"cannot freeze private candidate: {exc}") from exc
