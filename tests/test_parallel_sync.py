"""Tracker sync, exact branch reachability and the one confirmation."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ortus.core.parallel import sync
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.pool import Integrated
from ortus.core.parallel.publish import EXPORT_PATH, Publisher, pending_publications
from ortus.core.parallel.scheduler import Reservations
from ortus.core.parallel.sync import LOCAL, confirm_publication
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_publish import (
    ISSUE,
    MESSAGE,
    _export,
    _guarded,
    _pending_event,
    _prepared,
)

pytestmark = pytest.mark.integration

TARGET = "dolt://tracker.example.invalid/ortus"


class Remote:
    """Record every network Git command and the tracker pushes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rig: ParallelRig):
        self.rig = rig
        self.git: list[tuple[str, ...]] = []
        self.tracker_pushes = 0
        self.tracker_failure = ""
        self.lose_push_reply = False
        real = sync._remote_git

        def remote(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
            self.git.append(args)
            proc = real(repo, *args)
            if args[0] == "push" and self.lose_push_reply:
                return subprocess.CompletedProcess(proc.args, 128, b"", b"reset")
            return proc

        monkeypatch.setattr(sync, "_remote_git", remote)

    @property
    def pushes(self) -> int:
        return sum(args[0] == "push" for args in self.git)

    def push(self, repo: Path) -> str:
        if self.tracker_failure:
            return self.tracker_failure
        self.tracker_pushes += 1
        self.rig.tracker.sync(ISSUE)
        return ""

    def confirm(self, key: str):
        rig = self.rig
        return confirm_publication(
            rig.store,
            rig.run_id,
            key,
            rig.tracker,
            push=self.push,
            target=lambda repo: TARGET,
        )


def _published(
    rig: ParallelRig, *, track_export: bool = True
) -> tuple[str, str, str]:
    """A committed, pinned publication awaiting both syncs."""
    manager = ClaimManager(rig.store, rig.tracker)
    key, prepared, verification = _prepared(rig, manager, track_export=track_export)
    result = Publisher(manager, rig.run_id, export=_export(rig)).commit_tested(
        prepared, verification, MESSAGE
    )
    assert result.outcome == "committed", result
    return key, prepared.parent_oid, result.final_oid


def _uncredited(rig: ParallelRig, key: str) -> None:
    run = rig.run
    assert run.owner(key).current.phase == "publishing"
    assert pending_publications(run) == (ISSUE,)
    assert ISSUE not in Reservations.from_run(run).confirmed


def _credited(rig: ParallelRig, key: str, oid: str) -> None:
    run = rig.run
    attempt = run.owner(key).current
    assert attempt.phase == "confirmed"
    assert [a.name for a in attempt.actions][-3:] == ["tracker", "git", "confirmation"]
    assert pending_publications(run) == ()
    assert Reservations.from_run(run).confirmed == frozenset({ISSUE})
    assert git(rig.repo, "rev-parse", "main") == oid
    assert git(rig.repo, "status", "--porcelain") == ""


@pytest.fixture
def remote_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=True) as rig:
        _guarded(rig, monkeypatch)
        yield rig


@pytest.fixture
def local_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        _guarded(rig, monkeypatch)
        yield rig


@pytest.mark.parametrize("failure", ["tracker", "git"])
def test_remote_receipts(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, parent, oid = _published(rig)
    before = git(rig.origin, "rev-parse", "main")
    hook = rig.origin / "hooks" / "pre-receive"
    if failure == "tracker":
        remote.tracker_failure = "dolt remote unreachable"
    else:
        hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

    result = remote.confirm(key)

    assert result.outcome == "pending", result
    assert result.reason and result.next_action
    _uncredited(rig, key)
    assert git(rig.origin, "rev-parse", "main") == before
    assert git(rig.repo, "rev-parse", "main") == parent
    attempt = rig.run.owner(key).current
    last = attempt.actions[-1]
    assert last.receipt is None
    if failure == "tracker":
        # Git alone was never attempted, so it cannot grant credit either.
        assert last.name == "tracker" and remote.pushes == 0
    else:
        # The tracker synced, yet the issue still does not count.
        assert last.name == "git" and remote.tracker_pushes == 1
        assert attempt.actions[-2].receipt and "pushed" in attempt.actions[-2].receipt

    remote.tracker_failure = ""
    hook.unlink(missing_ok=True)
    again = remote.confirm(key)

    assert again.outcome == "confirmed", again
    assert again.final_oid == oid
    _credited(rig, key, oid)
    assert git(rig.origin, "rev-parse", "main") == oid
    assert remote.tracker_pushes == 1
    # Replaying a confirmed attempt changes nothing.
    pushes = remote.pushes
    assert remote.confirm(key).outcome == "confirmed"
    assert remote.pushes == pushes and remote.tracker_pushes == 1


@pytest.mark.parametrize("loss", ["reply", "receipt"])
def test_response_loss(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, _, oid = _published(rig)
    if loss == "reply":
        remote.lose_push_reply = True
        result = remote.confirm(key)
    else:
        store = rig.store
        original = store.receipt

        def crash(run, attempt_id, name, detail, **kwargs):
            if name == "git":
                raise OSError("coordinator killed")
            return original(run, attempt_id, name, detail, **kwargs)

        store.receipt = crash  # type: ignore[method-assign]
        lost = remote.confirm(key)
        assert lost.outcome == "pending", lost
        _uncredited(rig, key)
        store.receipt = original  # type: ignore[method-assign]
        result = remote.confirm(key)

    assert result.outcome == "confirmed", result
    assert remote.pushes == 1
    assert git(rig.origin, "rev-parse", "main") == oid
    _credited(rig, key, oid)


def test_response_loss_hands_advanced_remote_to_recovery(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, parent, _ = _published(rig)
    other = rig.root / "other"
    git(rig.root, "clone", "-q", str(rig.origin), str(other))
    git(
        other,
        "-c",
        "user.name=o",
        "-c",
        "user.email=o@o",
        "commit",
        "--allow-empty",
        "-qm",
        "Other",
    )
    git(other, "push", "-q", "origin", "main")
    elsewhere = git(rig.origin, "rev-parse", "main")

    result = remote.confirm(key)

    assert result.outcome == "pending" and "recovery" in result.next_action
    assert remote.pushes == 0
    assert git(rig.origin, "rev-parse", "main") == elsewhere
    assert git(rig.repo, "rev-parse", "main") == parent
    _uncredited(rig, key)


def test_local(local_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = local_rig

    def forbidden(*args: object, **kwargs: object):
        raise AssertionError(f"remote command in a local-only repo: {args}")

    monkeypatch.setattr(sync, "_remote_git", forbidden)
    key, _, oid = _published(rig)

    result = confirm_publication(
        rig.store, rig.run_id, key, rig.tracker, push=forbidden, target=forbidden
    )

    assert result.outcome == "confirmed", result
    _credited(rig, key, oid)
    actions = {a.name: a for a in rig.run.owner(key).current.actions}
    assert LOCAL in (actions["tracker"].receipt or "")
    assert LOCAL in (actions["git"].receipt or "")
    assert [op for op, *_ in rig.tracker.history() if op == "sync"] == []


@pytest.mark.parametrize("edit", ["notes", "export", "staged"])
def test_operator(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, parent, oid = _published(rig)
    path = rig.repo / ("notes.txt" if edit == "notes" else EXPORT_PATH)
    if edit == "staged":
        (rig.repo / "x.py").write_text("print('operator')\n", encoding="utf-8")
        git(rig.repo, "add", "x.py")
        path = rig.repo / "x.py"
    else:
        path.write_text("operator\n", encoding="utf-8")
    snapshot = path.read_bytes()

    result = remote.confirm(key)

    assert result.outcome == "pending", result
    assert result.path in {"notes.txt", EXPORT_PATH, "x.py"}
    assert path.read_bytes() == snapshot
    assert git(rig.repo, "rev-parse", "main") == parent
    _uncredited(rig, key)
    assert rig.run.owner(key).current.actions[-1].name == "confirmation"
    if edit == "staged":
        assert git(rig.repo, "diff", "--cached", "--name-only") == "x.py"


def test_destination_change_is_a_plan_gap(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, parent, _ = _published(rig)
    remote.tracker_failure = "offline"
    assert remote.confirm(key).outcome == "pending"
    moved = rig.root / "moved.git"
    git(rig.root, "clone", "-q", "--bare", str(rig.origin), str(moved))
    git(rig.repo, "remote", "set-url", "origin", str(moved))
    remote.tracker_failure = ""

    result = remote.confirm(key)

    assert result.outcome == "pending" and result.reason.startswith("PLAN-GAP")
    assert remote.tracker_pushes == 0 and remote.pushes == 0
    assert git(rig.repo, "rev-parse", "main") == parent
    _uncredited(rig, key)


def test_pending_reason_of_failed_tracker_sync_reaches_the_event(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, _, _ = _published(rig)
    remote.tracker_failure = "dolt remote unreachable"

    confirmation = remote.confirm(key)
    assert confirmation.outcome == "pending", confirmation

    events = _pending_event(
        tmp_path / "pool",
        monkeypatch,
        Integrated("pending", confirmation.reason, confirmation.path),
    )

    assert len(events) == 1
    assert events[0].reason and "dolt remote unreachable" in events[0].reason


def _untracked_export(rig: ParallelRig) -> tuple[str, str, str]:
    """A publication whose commit is the first to add the export."""
    key, parent, oid = _published(rig, track_export=False)
    assert git(rig.repo, "ls-files", "--", EXPORT_PATH) == ""
    assert (
        subprocess.run(
            ["git", "cat-file", "-e", f"{parent}:{EXPORT_PATH}"], cwd=rig.repo
        ).returncode
        != 0
    )
    git(rig.repo, "cat-file", "-e", f"{oid}:{EXPORT_PATH}")
    assert (rig.repo / EXPORT_PATH).exists()
    return key, parent, oid


def _lands_with_export(rig: ParallelRig, oid: str) -> None:
    published = git(rig.repo, "show", f"{oid}:{EXPORT_PATH}")
    assert (rig.repo / EXPORT_PATH).read_text(encoding="utf-8").rstrip(
        "\n"
    ) == published


def test_untracked_export_confirms(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, _, oid = _untracked_export(rig)

    result = remote.confirm(key)

    assert result.outcome == "confirmed", result
    assert git(rig.origin, "rev-parse", "main") == oid
    _credited(rig, key, oid)
    _lands_with_export(rig, oid)


def test_untracked_export_replayed_confirmation(
    remote_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = remote_rig
    remote = Remote(monkeypatch, rig)
    key, parent, oid = _untracked_export(rig)
    store = rig.store
    original = store.receipt

    def crash(run, attempt_id, name, detail, **kwargs):
        if name == "confirmation":
            raise OSError("coordinator killed")
        return original(run, attempt_id, name, detail, **kwargs)

    store.receipt = crash  # type: ignore[method-assign]
    lost = remote.confirm(key)
    assert lost.outcome == "pending", lost
    _uncredited(rig, key)
    store.receipt = original  # type: ignore[method-assign]

    result = remote.confirm(key)

    assert result.outcome == "confirmed", result
    assert remote.pushes == 1
    _credited(rig, key, oid)
    _lands_with_export(rig, oid)


def test_untracked_export_local(
    local_rig: ParallelRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = local_rig

    def forbidden(*args: object, **kwargs: object):
        raise AssertionError(f"remote command in a local-only repo: {args}")

    monkeypatch.setattr(sync, "_remote_git", forbidden)
    key, _, oid = _untracked_export(rig)

    result = confirm_publication(
        rig.store, rig.run_id, key, rig.tracker, push=forbidden, target=forbidden
    )

    assert result.outcome == "confirmed", result
    _credited(rig, key, oid)
    _lands_with_export(rig, oid)
