"""Validate a quiescent supervisor result before admitting it to preparation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ortus.core.checks import parse_criterion_checks
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import Assignment, WorkerResult
from ortus.core.parallel.state import Run, StateError, _canonical, _sync_directory
from ortus.core.parallel.worker import WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace


class HandoffError(ValueError):
    """Leave the private workspace and journal intact for inspection."""


@dataclass(frozen=True)
class CandidateReceipt:
    assignment: Assignment
    candidate_oid: str
    arrival: int
    evidence_sha256: str
    patch_sha256: str


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise HandoffError(message)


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


def _regular(path: Path) -> Path:
    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and path.resolve(strict=True) == path,
        "unsafe private Git file",
    )
    return path


def _branch(source: Path, ref: str, oid: str) -> None:
    _require(not os.path.lexists(source / "commondir"), "redirected private repository")
    head = _regular(source / "HEAD").read_bytes()
    _require(head == f"ref: {ref}\n".encode(), "wrong private HEAD")
    loose = source / ref
    if os.path.lexists(loose):
        _require(
            _regular(loose).read_bytes() == f"{oid}\n".encode(), "wrong branch tip"
        )
    else:
        packed = _regular(source / "packed-refs").read_bytes().splitlines()
        rows = [row for row in packed if row.endswith(b" " + ref.encode())]
        _require(rows == [f"{oid} {ref}".encode()], "wrong packed branch tip")


def _git(repo: Path, *args: str, worktree: Path | None = None) -> bytes:
    # Never discover a repository in the checkout or inherit worker/global
    # configuration, object replacements, alternates, hooks or filter drivers.
    command = ["git", "--git-dir=.", "-c", "core.hooksPath=/dev/null"]
    if worktree:
        command.append(f"--work-tree={worktree}")
    process = subprocess.run(
        [*command, *args],
        cwd=repo,
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ALLOW_PROTOCOL": "",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
    )
    # Status can otherwise succeed after warning it could not read a directory.
    _require(
        process.returncode == 0 and not (worktree and process.stderr),
        f"private Git {args[0]} failed",
    )
    return process.stdout


def _ingest(repo: Path, source: Path, ref: str, oid: str) -> None:
    """Import only object data. Even a local fetch would run upload-pack in source."""
    _branch(source, ref, oid)
    fmt = "sha1" if len(oid) == 40 else "sha256"
    _git(repo, "init", "--bare", "--template=", f"--object-format={fmt}")
    objects = source / "objects"
    _require(objects.resolve(strict=True) == objects, "linked object store")
    for directory in objects.iterdir():
        if directory.name == "pack":
            pattern = rf"pack-[0-9a-f]{{{len(oid)}}}\.(pack|idx)"
        elif re.fullmatch("[0-9a-f]{2}", directory.name):
            pattern = rf"[0-9a-f]{{{len(oid) - 2}}}"
        else:
            continue
        _require(directory.resolve(strict=True) == directory, "linked object directory")
        dest = repo / "objects" / directory.name
        dest.mkdir(exist_ok=True)
        for path in directory.iterdir():
            if re.fullmatch(pattern, path.name):
                shutil.copyfile(_regular(path), dest / path.name)
    _git(repo, "update-ref", ref, oid)
    _git(repo, "symbolic-ref", "HEAD", ref)
    _git(repo, "fsck", "--full", "--no-reflogs", "--no-dangling")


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
