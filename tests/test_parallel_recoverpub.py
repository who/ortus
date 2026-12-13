"""Replaying an interrupted publication, including onto an advanced remote."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ortus.core.bd import BdError
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.pool import Coordinator
from ortus.core.parallel.prepare import PreparedCandidate
from ortus.core.parallel.publish import (
    EXPORT_PATH,
    PUBLICATION_REFS,
    Publisher,
    pending_publications,
)
from ortus.core.parallel.recover_publish import (
    REPLACEMENT_REFS,
    RECOVERY_COMMAND,
    resume_publication,
)
from ortus.core.parallel.verify import CombinedVerification
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_pool import Workers, _intake, _validate
from tests.test_parallel_publish import ISSUE, MESSAGE, _export, _guarded, _prepared
from tests.test_parallel_sync import TARGET, Remote, _credited, _published

pytestmark = pytest.mark.integration


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=True) as rig:
        _guarded(rig, monkeypatch)
        yield rig


def _forbidden(prepared: PreparedCandidate) -> CombinedVerification:
    raise AssertionError("an unmoved remote needs no reconstruction")


def _replay(rig: ParallelRig, remote: Remote, recheck=_forbidden, export=None):
    return resume_publication(
        ClaimManager(rig.store, rig.tracker),
        rig.run_id,
        recheck=recheck,
        export=export or _export(rig),
        push=remote.push,
        target=lambda repo: TARGET,
    )


def _closes(rig: ParallelRig) -> int:
    return sum(op == "close" for op, *_ in rig.tracker.history())


def _once(
    owner: object,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    match=lambda *a, **k: True,
    error: Exception | None = None,
) -> None:
    """Make ``owner.name`` raise on its first matching call only."""
    original = getattr(owner, name)
    fired: list[bool] = []

    def patched(*args, **kwargs):
        if not fired and match(*args, **kwargs):
            fired.append(True)
            raise error or OSError("coordinator killed")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, patched, raising=False)


# Each boundary: the effect never ran, or it ran and its receipt was lost.
BOUNDARIES = [
    ("close", "effect"),
    ("close", "receipt"),
    ("export", "effect"),
    ("export", "receipt"),
    ("commit", "effect"),
    ("commit", "receipt"),
    ("tracker", "effect"),
    ("tracker", "receipt"),
    ("git", "receipt"),
    ("confirmation", "receipt"),
]


@pytest.mark.parametrize(("action", "loss"), BOUNDARIES)
def test_boundaries(
    rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, action: str, loss: str
) -> None:
    remote = Remote(monkeypatch, rig)
    manager = ClaimManager(rig.store, rig.tracker)
    key, prepared, verification = _prepared(rig, manager)
    parent = prepared.parent_oid
    exporter = _export(rig)
    failing_export = False

    if loss == "receipt":
        _once(
            rig.store,
            "receipt",
            monkeypatch,
            lambda run, attempt, name, *a, **k: name == action,
        )
    elif action == "close":
        _once(
            rig.tracker,
            "close_owned",
            monkeypatch,
            error=BdError(["close"], 1, "connection reset"),
        )
    elif action == "export":
        failing_export = True
    elif action == "commit":
        _once(Publisher, "_commit", monkeypatch)
    elif action == "tracker":
        remote.tracker_failure = "dolt remote unreachable"

    def export(repo: Path) -> str:
        nonlocal failing_export
        if failing_export:
            failing_export = False
            return "disk full"
        return exporter(repo)

    published = Publisher(manager, rig.run_id, export=export).commit_tested(
        prepared, verification, MESSAGE
    )
    if action in {"close", "export", "commit"}:
        assert published.outcome == "pending", published
    else:
        assert published.outcome == "committed", published
        stalled = remote.confirm(key)
        assert stalled.outcome == "pending", stalled
    remote.tracker_failure = ""
    assert pending_publications(rig.run) == (ISSUE,)

    first = _replay(rig, remote, export=export)
    second = _replay(rig, remote, export=export)

    assert first.outcome == "confirmed" and first.confirmed == (ISSUE,), first
    assert second.outcome == "clear" and not second.frozen, second
    oid = rig.run.owner(key).current.final_oid
    assert oid
    _credited(rig, key, oid)
    assert git(rig.origin, "rev-parse", "main") == oid
    assert git(rig.repo, "rev-list", "--count", f"{parent}..main") == "1"
    assert _closes(rig) == 1
    assert remote.pushes == 1
    assert not git(rig.repo, "for-each-ref", REPLACEMENT_REFS)


def _advance(rig: ParallelRig, parent: str, path: str, content: str) -> str:
    """Another clone publishes first, leaving our pinned commit unpushable."""
    git(rig.repo, "push", "-q", "origin", f"{parent}:refs/heads/main")
    other = rig.root / "other"
    git(rig.root, "clone", "-q", str(rig.origin), str(other))
    (other / path).write_text(content, encoding="utf-8")
    git(other, "add", "--", path)
    git(other, "-c", "user.name=o", "-c", "user.email=o@o", "commit", "-qm", "Other")
    git(other, "push", "-q", "origin", "main")
    return git(rig.origin, "rev-parse", "main")


def _passing(seen: list[PreparedCandidate], files: dict[str, str] | None = None):
    def recheck(prepared: PreparedCandidate) -> CombinedVerification:
        seen.append(prepared)
        for name in files if files is not None else ():
            files[name] = (prepared.checkout / name).read_text(encoding="utf-8")
        return CombinedVerification(
            "passed",
            "",
            prepared.combined_oid,
            prepared.parent_oid,
            prepared.tree_oid,
            head_oid=prepared.parent_oid,
        )

    return recheck


def test_advanced(rig: ParallelRig, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = Remote(monkeypatch, rig)
    key, parent, old = _published(rig)
    token = json.loads(rig.run.owner(key).current.actions[0].intent)["token"]
    elsewhere = _advance(rig, parent, "other.txt", "elsewhere\n")
    seen: list[PreparedCandidate] = []
    files = {"x.py": "", "other.txt": ""}
    exports: list[Path] = []
    exporter = _export(rig)

    def export(repo: Path) -> str:
        exports.append(repo)
        return exporter(repo)

    result = _replay(rig, remote, _passing(seen, files), export)

    assert result.outcome == "confirmed", result.report()
    attempt = rig.run.owner(key).current
    new = attempt.final_oid
    assert new and new != old
    # The tested change was retested on the remote's head, not the old parent.
    assert len(seen) == 1
    assert seen[0].parent_oid == elsewhere
    assert files == {"x.py": "print('candidate')\n", "other.txt": "elsewhere\n"}
    assert exports, "the export was not regenerated"
    receipt = json.loads(attempt.actions[2].receipt or "{}")
    assert receipt["replaces"] == old and receipt["oid"] == new
    assert receipt["ref"] == REPLACEMENT_REFS + token
    # Both commits stay pinned; the old one was never pushed.
    assert git(rig.repo, "rev-parse", PUBLICATION_REFS + token) == old
    assert git(rig.repo, "rev-parse", REPLACEMENT_REFS + token) == new
    assert git(rig.repo, "rev-parse", f"{new}^") == elsewhere
    assert git(rig.repo, "show", f"{new}:x.py") == "print('candidate')"
    assert git(rig.repo, "show", f"{new}:other.txt") == "elsewhere"
    assert git(rig.repo, "log", "-1", "--format=%B", new) == MESSAGE.strip()
    published = git(rig.repo, "show", f"{new}:{EXPORT_PATH}")
    assert published == (rig.repo / EXPORT_PATH).read_text().strip()
    assert git(rig.origin, "rev-parse", "main") == new
    _credited(rig, key, new)
    assert _closes(rig) == 1 and remote.pushes == 1
    assert parent != elsewhere

    again = _replay(rig, remote, _passing(seen), export)
    assert again.outcome == "clear" and len(seen) == 1 and remote.pushes == 1


@pytest.mark.parametrize("failure", ["checks", "conflict", "reopened"])
def test_blocked(
    rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    remote = Remote(monkeypatch, rig)
    key, parent, old = _published(rig)
    if failure == "conflict":
        elsewhere = _advance(rig, parent, "x.py", "print('elsewhere')\n")
    else:
        elsewhere = _advance(rig, parent, "other.txt", "elsewhere\n")
    seen: list[PreparedCandidate] = []
    passing = _passing(seen)

    def recheck(prepared: PreparedCandidate) -> CombinedVerification:
        verdict = passing(prepared)
        if failure == "checks":
            return CombinedVerification(
                "failed",
                "AC-1 exited 1",
                prepared.combined_oid,
                prepared.parent_oid,
                prepared.tree_oid,
            )
        rig.tracker.external(ISSUE, "open", "someone-else")
        return verdict

    result = _replay(rig, remote, recheck)

    assert result.outcome == "pending" and result.frozen, result
    assert result.issue_id == ISSUE and result.final_oid == old
    attempt = rig.run.owner(key).current
    assert result.workspace == attempt.workspace
    report = result.report()
    for fact in (ISSUE, old, attempt.workspace, RECOVERY_COMMAND):
        assert fact in report
    assert len(seen) == (0 if failure == "conflict" else 1)
    # Nothing moved: the publication is still pending and the remote is theirs.
    assert attempt.phase == "publishing" and attempt.final_oid == old
    assert pending_publications(rig.run) == (ISSUE,)
    assert git(rig.origin, "rev-parse", "main") == elsewhere
    assert git(rig.repo, "rev-parse", "main") == parent
    assert (
        git(
            rig.repo,
            "rev-parse",
            PUBLICATION_REFS + json.loads(attempt.actions[0].intent)["token"],
        )
        == old
    )
    assert not git(rig.repo, "for-each-ref", REPLACEMENT_REFS)
    assert remote.pushes == 0

    # The durable freeze holds for a fresh coordinator: no worker launches.
    manager = ClaimManager(rig.store, rig.tracker)
    workers = Workers(rig, manager)
    rig.tracker.seed("next-1")

    async def integrate(receipt) -> str:
        raise AssertionError("integrated during a pending publication")

    coordinator = Coordinator(
        manager,
        rig.run_id,
        workers=workers,
        intake=_intake(rig),
        integrate=integrate,
        base_oid=lambda: parent,
        events=EventLog(tmp_path / "grind.log", run=rig.run_id),
        jobs=2,
        tasks=0,
        validate=_validate,
        interval=0.01,
    )
    pooled = asyncio.run(asyncio.wait_for(coordinator.run(), 20))

    assert workers.started == []
    assert pooled.pending == (ISSUE,)
    assert rig.tracker.show("next-1")["status"] == "open"
