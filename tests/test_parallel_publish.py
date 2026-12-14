"""Guarded close, sanitized export and the one publication commit."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ortus.core.bd import PROTECTED_TERMS_FILE, BdError
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel import sync
from ortus.core.parallel.events import EventLog, read_events
from ortus.core.parallel.pool import Coordinator, Integrated
from ortus.core.parallel.prepare import PreparedCandidate
from ortus.core.parallel.publish import (
    EXPORT_PATH,
    PUBLICATION_REFS,
    Publisher,
    message_problem,
    pending_publications,
)
from ortus.core.parallel.sync import confirm_publication
from ortus.core.parallel.verify import CombinedVerification
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_pool import Workers, _intake, _validate

pytestmark = pytest.mark.integration

ISSUE = "pub-1"
MESSAGE = (
    f"{ISSUE}: Print the candidate greeting\n\n"
    "`x.py` now prints the candidate line instead of the baseline one.\n\n"
    "Nothing else changes; the module stays importable on its own.\n"
)


def _export(rig: ParallelRig):
    """Write the fixture tracker's rows the way a scrubbed export would."""

    def run(repo: Path) -> str:
        with rig.tracker._transaction() as db:
            rows = [json.loads(b) for (b,) in db.execute("SELECT body FROM issues")]
        lines = [json.dumps(r, sort_keys=True) for r in sorted(rows, key=str)]
        (repo / EXPORT_PATH).write_text("\n".join(lines) + "\n", encoding="utf-8")
        return ""

    return run


def _guarded(rig: ParallelRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the fixture tracker the token-guarded close the real bd provides."""
    tracker = rig.tracker
    monkeypatch.setattr(tracker, "no_snapshot", nullcontext, raising=False)

    def close_owned(issue_id: str, actor: str, token: str) -> dict[str, Any]:
        row = tracker.show(issue_id)
        if (
            row["status"] == "closed"
            and row.get("metadata", {}).get("ortus_publication") == token
        ):
            return row
        tracker.close(issue_id, actor)
        with tracker._transaction() as db:
            row = tracker._read(db, issue_id)
            row["metadata"] = {"ortus_publication": token}
            db.execute(
                "UPDATE issues SET body=? WHERE id=?", (json.dumps(row), issue_id)
            )
        return row

    monkeypatch.setattr(tracker, "close_owned", close_owned, raising=False)


def _prepared(rig: ParallelRig, manager: ClaimManager, *, track_export: bool = True):
    """A claimed attempt in the prepared phase, with a real combined checkout."""
    (rig.repo / ".beads").mkdir()
    (rig.repo / "x.py").write_text("print('baseline')\n", encoding="utf-8")
    if track_export:
        (rig.repo / EXPORT_PATH).write_text("{}\n", encoding="utf-8")
        git(rig.repo, "add", "--", EXPORT_PATH)
    git(rig.repo, "add", "--", "x.py")
    git(rig.repo, "commit", "-qm", "Seed")
    parent = git(rig.repo, "rev-parse", "main")

    rig.tracker.seed(ISSUE)
    claimed = manager.claim(rig.run, rig.tracker.show(ISSUE), base_oid=parent)
    assert claimed.outcome == "claimed", claimed.reason
    key = claimed.attempt_id
    store = rig.store
    run = store.advance(store.load(rig.run_id), key, "launching")
    run = store.advance(run, key, "running", pid=1, pgid=1, start_token="t")
    run = store.advance(run, key, "handed_off", arrival=1, candidate_oid=parent)
    run = store.advance(run, key, "preparing")

    checkout = Path(run.owner(key).current.workspace) / "combined" / "checkout"
    checkout.parent.mkdir(parents=True)
    git(rig.repo, "clone", "-q", str(rig.repo), str(checkout))
    git(checkout, "checkout", "-q", "--detach", parent)
    (checkout / "x.py").write_text("print('candidate')\n", encoding="utf-8")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "c")
    combined = git(checkout, "rev-parse", "HEAD")
    tree = git(checkout, "rev-parse", "HEAD^{tree}")
    store.advance(run, key, "prepared", checks=("passed",), tested_oid=combined)

    receipt = SimpleNamespace(assignment=SimpleNamespace(attempt_id=key))
    prepared = PreparedCandidate(
        receipt, parent, tree, combined, "0" * 64, ("x.py",), (), checkout
    )
    verification = CombinedVerification(
        "passed", "", combined, parent, tree, head_oid=parent
    )
    return key, prepared, verification


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        _guarded(rig, monkeypatch)
        rig.manager = ClaimManager(rig.store, rig.tracker)
        yield rig


def _closes(rig: ParallelRig) -> list[str]:
    return [op for op, *_ in rig.tracker.history() if op == "close"]


@pytest.mark.parametrize("race", ["reassigned", "blocker", "dirty", "moved"])
def test_guard(rig: ParallelRig, race: str) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    if race == "reassigned":
        rig.tracker.external(ISSUE, "in_progress", "someone-else")
    elif race == "blocker":
        rig.tracker.seed("pub-0")
        with rig.tracker._transaction() as db:
            row = rig.tracker._read(db, ISSUE)
            row["dependencies"] = [{"id": "pub-0", "dependency_type": "blocks"}]
            db.execute("UPDATE issues SET body=? WHERE id=?", (json.dumps(row), ISSUE))
    elif race == "dirty":
        (rig.repo / "notes.txt").write_text("operator\n", encoding="utf-8")
    else:
        git(rig.repo, "commit", "--allow-empty", "-qm", "Elsewhere")

    result = Publisher(rig.manager, rig.run_id, export=_export(rig)).commit_tested(
        prepared, verification, MESSAGE
    )

    assert result.outcome == "refused", result
    assert _closes(rig) == []
    assert rig.tracker.show(ISSUE)["status"] == "in_progress"
    attempt = rig.run.owner(key).current
    assert attempt.phase == "prepared" and attempt.actions == ()
    assert pending_publications(rig.run) == ()
    if race == "dirty":
        assert (rig.repo / "notes.txt").read_text() == "operator\n"


def test_guard_rejects_stale_verification_and_bad_message(rig: ParallelRig) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    publisher = Publisher(rig.manager, rig.run_id, export=_export(rig))
    stale = CombinedVerification(
        "stale", "moved", prepared.combined_oid, prepared.parent_oid, prepared.tree_oid
    )
    assert publisher.commit_tested(prepared, stale, MESSAGE).outcome == "refused"
    short = f"{ISSUE}: Print it.\n\nOne paragraph only.\n"
    assert message_problem(short, ISSUE)
    assert publisher.commit_tested(prepared, verification, short).outcome == "refused"
    assert _closes(rig) == [] and rig.run.owner(key).current.phase == "prepared"


def test_single_commit(rig: ParallelRig) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    publisher = Publisher(rig.manager, rig.run_id, export=_export(rig))

    result = publisher.commit_tested(prepared, verification, MESSAGE)

    assert result.outcome == "committed", result
    oid = result.final_oid
    parent = prepared.parent_oid
    assert result.path.startswith(PUBLICATION_REFS)
    # Pinned in the primary, which still sits at the untouched parent.
    assert git(rig.repo, "rev-parse", result.path) == oid
    assert git(rig.repo, "rev-parse", "main") == parent
    assert git(rig.repo, "rev-list", "--parents", "-n", "1", oid).split() == [
        oid,
        parent,
    ]
    assert git(rig.repo, "rev-list", "--count", f"{parent}..{oid}") == "1"
    # Tested code plus exactly the post-close export, nothing else.
    changed = git(prepared.checkout, "diff", "--name-only", prepared.combined_oid, oid)
    assert changed.splitlines() == [EXPORT_PATH]
    published = git(rig.repo, "show", f"{oid}:{EXPORT_PATH}") + "\n"
    assert published == (rig.repo / EXPORT_PATH).read_text(encoding="utf-8")
    rows = [json.loads(line) for line in published.splitlines()]
    assert [r["status"] for r in rows if r["id"] == ISSUE] == ["closed"]
    assert git(rig.repo, "show", f"{oid}:x.py") == "print('candidate')"
    assert git(rig.repo, "log", "-1", "--format=%B", oid) == MESSAGE.strip()
    # The receipt records the pending sync; the run blocks dispatch until then.
    attempt = rig.run.owner(key).current
    assert attempt.final_oid == oid
    assert [a.name for a in attempt.actions] == ["close", "export", "commit"]
    assert json.loads(attempt.actions[-1].receipt)["sync"] == "pending"
    assert pending_publications(rig.run) == (ISSUE,)

    # Replaying after a crash finds the same commit and closes nothing again.
    again = publisher.commit_tested(prepared, verification, MESSAGE)
    assert again.outcome == "committed" and again.final_oid == oid
    assert _closes(rig) == ["close"]


def test_commit_replay_finds_the_pinned_ref(rig: ParallelRig) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    publisher = Publisher(rig.manager, rig.run_id, export=_export(rig))
    store = rig.store
    original = store.receipt

    def crash(run, attempt_id, name, detail, **kwargs):
        if name == "commit":
            raise OSError("coordinator killed")
        return original(run, attempt_id, name, detail, **kwargs)

    store.receipt = crash  # type: ignore[method-assign]
    assert publisher.commit_tested(prepared, verification, MESSAGE).outcome == "pending"
    store.receipt = original  # type: ignore[method-assign]
    refs = git(rig.repo, "for-each-ref", "--format=%(objectname)", PUBLICATION_REFS)

    result = publisher.commit_tested(prepared, verification, MESSAGE)

    assert result.outcome == "committed" and result.final_oid == refs
    assert len(refs.split()) == 1 and _closes(rig) == ["close"]


@pytest.mark.parametrize("failure", ["export", "operator", "commit", "close"])
def test_pending(
    rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    exporter = _export(rig)

    def export(repo: Path) -> str:
        if failure == "export":
            return "tracker is locked"
        reason = exporter(repo)
        if failure == "operator":
            (repo / "notes.txt").write_text("operator\n", encoding="utf-8")
        return reason

    if failure == "commit":
        shutil.move(prepared.checkout, prepared.checkout.with_name("moved"))
    if failure == "close":

        def lost(issue_id: str, actor: str, token: str) -> dict[str, Any]:
            raise BdError(["update", issue_id], 1, "connection reset")

        monkeypatch.setattr(rig.tracker, "close_owned", lost, raising=False)

    result = Publisher(rig.manager, rig.run_id, export=export).commit_tested(
        prepared, verification, MESSAGE
    )

    assert result.outcome == "pending", result
    assert result.issue_id == ISSUE and result.reason and result.next_action
    attempt = rig.run.owner(key).current
    assert attempt.phase == "publishing" and attempt.final_oid is None
    stuck = {"close": "close", "export": "export", "operator": "export"}
    assert attempt.actions[-1].name == stuck.get(failure, "commit")
    assert attempt.actions[-1].receipt is None
    assert pending_publications(rig.run) == (ISSUE,)
    assert git(rig.repo, "rev-parse", "main") == prepared.parent_oid
    assert git(rig.repo, "for-each-ref", PUBLICATION_REFS) == ""
    if failure == "operator":
        assert result.path == "notes.txt"
        assert (rig.repo / "notes.txt").read_text() == "operator\n"


def test_pending_halts_dispatch(tmp_path: Path, monkeypatch) -> None:
    with ParallelRig(tmp_path, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        manager = ClaimManager(rig.store, rig.tracker)
        workers = Workers(rig, manager)
        for key in ("a", "b", "c"):
            rig.tracker.seed(key)
        workers.finish.update({"a", "b", "c"})
        integrated: list[str] = []

        async def integrate(receipt) -> str:
            integrated.append(receipt.assignment.issue_id)
            return "pending"

        coordinator = Coordinator(
            manager,
            rig.run_id,
            workers=workers,
            intake=_intake(rig),
            integrate=integrate,
            base_oid=lambda: "a" * 40,
            events=EventLog(tmp_path / "grind.log", run=rig.run_id),
            jobs=2,
            tasks=0,
            validate=_validate,
            interval=0.01,
        )
        result = asyncio.run(asyncio.wait_for(coordinator.run(), 20))

    assert result.pending == ("a",)
    # b was already running and handed off durably, but never integrated;
    # c was never claimed.
    assert integrated == ["a"]
    assert workers.started == ["a", "b"]


def _with_protected_terms(exporter):
    """Export the way `BdClient.export_issues` does: it also writes the terms file."""

    def run(repo: Path) -> str:
        reason = exporter(repo)
        (repo / PROTECTED_TERMS_FILE).write_text("/home/operator\n", encoding="utf-8")
        return reason

    return run


@pytest.mark.parametrize("earlier_export", [False, True])
def test_protected_terms_unignored_publishes_and_confirms(
    rig: ParallelRig, monkeypatch: pytest.MonkeyPatch, earlier_export: bool
) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    terms = rig.repo / PROTECTED_TERMS_FILE
    if earlier_export:
        # A second publication in one run finds the first export's terms file.
        terms.write_text("/home/operator\n", encoding="utf-8")
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", PROTECTED_TERMS_FILE], cwd=rig.repo
    )
    assert ignored.returncode == 1, "this repository must not ignore the terms file"

    publisher = Publisher(
        rig.manager, rig.run_id, export=_with_protected_terms(_export(rig))
    )
    result = publisher.commit_tested(prepared, verification, MESSAGE)

    assert result.outcome == "committed", result
    oid = result.final_oid
    published = git(rig.repo, "ls-tree", "-r", "--name-only", oid).split()
    assert PROTECTED_TERMS_FILE not in published
    assert sorted(published) == sorted([EXPORT_PATH, "x.py"])

    def forbidden(*args: object, **kwargs: object):
        raise AssertionError(f"remote command in a local-only repo: {args}")

    monkeypatch.setattr(sync, "_remote_git", forbidden)
    confirmed = confirm_publication(
        rig.store, rig.run_id, key, rig.tracker, push=forbidden, target=forbidden
    )

    assert confirmed.outcome == "confirmed", confirmed
    assert rig.run.owner(key).current.phase == "confirmed"
    assert git(rig.repo, "rev-parse", "main") == oid
    assert terms.read_text(encoding="utf-8") == "/home/operator\n"
    status = git(rig.repo, "status", "--porcelain", "--untracked-files=all")
    assert status.splitlines() == [f"?? {PROTECTED_TERMS_FILE}"]


def test_protected_terms_tolerance_leaves_other_edits_unexpected(
    rig: ParallelRig,
) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    exporter = _with_protected_terms(_export(rig))

    def export(repo: Path) -> str:
        (repo / ".beads" / "notes.txt").write_text("operator\n", encoding="utf-8")
        return exporter(repo)

    result = Publisher(rig.manager, rig.run_id, export=export).commit_tested(
        prepared, verification, MESSAGE
    )

    assert result.outcome == "pending", result
    assert result.path == ".beads/notes.txt"
    assert rig.run.owner(key).current.actions[-1].name == "export"


def _pending_event(tmp_path: Path, monkeypatch, outcome: Integrated):
    """Run one integration that ends ``outcome`` and return its pending event."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    with ParallelRig(tmp_path, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        manager = ClaimManager(rig.store, rig.tracker)
        workers = Workers(rig, manager)
        rig.tracker.seed("a")
        workers.finish.add("a")

        async def integrate(receipt) -> Integrated:
            return outcome

        log = tmp_path / "grind.log"
        coordinator = Coordinator(
            manager,
            rig.run_id,
            workers=workers,
            intake=_intake(rig),
            integrate=integrate,
            base_oid=lambda: "a" * 40,
            events=EventLog(log, run=rig.run_id),
            jobs=1,
            tasks=0,
            validate=_validate,
            interval=0.01,
        )
        result = asyncio.run(asyncio.wait_for(coordinator.run(), 20))

    assert result.pending == ("a",)
    return [e for e in read_events(log) if e.action == "pending"]


def test_pending_reason_of_publication_reaches_the_event(
    rig: ParallelRig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, prepared, verification = _prepared(rig, rig.manager)
    exporter = _export(rig)

    def export(repo: Path) -> str:
        exporter(repo)
        (repo / "notes.txt").write_text("operator\n", encoding="utf-8")
        return ""

    published = Publisher(rig.manager, rig.run_id, export=export).commit_tested(
        prepared, verification, MESSAGE
    )
    assert published.outcome == "pending", published

    events = _pending_event(
        tmp_path / "pool",
        monkeypatch,
        Integrated("pending", published.reason, published.path),
    )

    assert len(events) == 1 and events[0].evidence == "pending"
    assert events[0].reason == "primary checkout has edits outside the export: notes.txt"


def test_pending_reason_absent_stays_null(tmp_path: Path, monkeypatch) -> None:
    (event,) = _pending_event(tmp_path, monkeypatch, Integrated("pending"))
    assert event.reason is None
