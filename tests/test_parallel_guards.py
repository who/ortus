"""Parallel transitions against disposable copies of the local tracker."""

from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest

from ortus.core.bd import BdClient, BdError
from ortus.core.parallel.state import RunStore
from tests.conftest import copy_bd_workspace, run_bd

ACTOR = "worker-1"


@pytest.mark.fast
@pytest.mark.parametrize(
    "missing",
    [
        "--claim",
        "--if-assignee",
        "--if-status",
        "--set-metadata",
        "--status",
        "--actor",
        "--assignee",
        "open children",
        "live blocker",
        "unclaim",
    ],
)
def test_guard_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    update = (
        "--claim\n--if-assignee\n--if-status\n--set-metadata\n--actor\n"
        "-s, --status\n-a, --assignee\n--force  override open children or a live blocker\n"
        "usage mentions --claim --if-status --if-assignee"
    )
    client = BdClient(tmp_path)
    probe = Mock(
        side_effect=[
            (update.replace(missing, "", 1), None),
            ("" if missing == "unclaim" else "--if-assignee", None),
        ]
    )
    monkeypatch.setattr(client, "_run", probe)
    with pytest.raises(BdError, match="missing parallel guards"):
        client.require_parallel_guards()
    assert [call.args for call in probe.call_args_list] == [
        ("update", "--help"),
        ("unclaim", "--help"),
    ]


@pytest.fixture
def tracker(tmp_path: Path) -> BdClient:
    return BdClient(copy_bd_workspace(tmp_path / "repo").path)


@pytest.mark.integration
@pytest.mark.parametrize("lost_reply", [False, True])
def test_real_close(
    tracker: BdClient, monkeypatch: pytest.MonkeyPatch, lost_reply: bool
) -> None:
    tracker.require_parallel_guards()
    issue = tracker.create(title="Publish", issue_type="epic")
    tracker.claim(issue, ACTOR)
    token = str(uuid4())
    blocker = tracker.create(title="Block publication")
    run_bd(tracker.repo, "dep", "add", issue, blocker)
    with pytest.raises(BdError, match="block"):
        tracker.close_owned(issue, ACTOR, token)
    current = tracker.show(issue)
    assert current["status"] == "in_progress"
    assert "ortus_publication" not in current.get("metadata", {})
    tracker.close(blocker)

    child = run_bd(
        tracker.repo, "create", "--silent", "--parent", issue, "--title", "Child"
    )
    with pytest.raises(BdError, match="child"):
        tracker.close_owned(issue, ACTOR, token)
    current = tracker.show(issue)
    assert current["status"] == "in_progress"
    assert "ortus_publication" not in current.get("metadata", {})
    tracker.close(child)

    # Exercise both an acknowledged write and recovery from its receipt.
    original = tracker._run
    writes: list[tuple[str, ...]] = []

    def record_write(*args: str, **kwargs: Any) -> tuple[str, Any]:
        result = original(*args, **kwargs)
        if "--set-metadata" in args:
            writes.append(args)
            if lost_reply:
                raise BdError(list(args), 1, "lost reply")
        return result

    monkeypatch.setattr(tracker, "_run", record_write)
    with tracker.snapshot():
        assert tracker.status(issue) == "in_progress"
        closed = tracker.close_owned(issue, ACTOR, token)
        assert closed["metadata"]["ortus_publication"] == token
        assert tracker.status(issue) == "closed"
        assert tracker.close_owned(issue, ACTOR, token) == closed
    assert len(writes) == 1
    assert "--force" not in writes[0]


def _release_intent(tracker: BdClient, issue: str) -> tuple[str, Path]:
    store = RunStore(tracker.repo)
    run = store.start("main", ("ortus", "grind", "."))
    run = store.reserve(
        run, tracker.show(issue), actor=ACTOR, spec_digest="a" * 64, base_oid="1" * 40
    )
    attempt = run.claims[0].current
    tracker.claim(issue, ACTOR)
    run = store.advance(run, attempt.attempt_id, "claimed")
    store.advance(run, attempt.attempt_id, "releasing")
    return attempt.attempt_id, Path(attempt.workspace)


@pytest.mark.integration
@pytest.mark.parametrize("race", ["reassigned", "closed", "workspace"])
def test_real_races(tracker: BdClient, race: str) -> None:
    issue = tracker.create(title="Owned work")
    attempt, workspace = _release_intent(tracker, issue)
    recovered = BdClient(tracker.repo)
    if race == "workspace":
        _check_workspace_recovery(recovered, issue, attempt, workspace)
        return
    with recovered.snapshot():
        assert recovered.show(issue)["assignee"] == ACTOR
        if race == "reassigned":
            tracker.release_claim(issue, ACTOR)
            tracker.claim(issue, "worker-2")
        else:
            # Another process can close under the same actor. Only the
            # status guard distinguishes this case from a live claim.
            run_bd(tracker.repo, "--actor", ACTOR, "close", issue)
            assert tracker.show(issue)["assignee"] == ACTOR
        before = tracker.show(issue)
        with pytest.raises(BdError) as close:
            recovered.close_owned(issue, ACTOR, str(uuid4()))
        assert close.value.returncode == 13
        with pytest.raises(BdError) as release:
            recovered.release_recovered(issue, ACTOR, attempt_id=attempt)
        assert release.value.returncode == 13
        assert recovered.show(issue) == before


def _check_workspace_recovery(
    recovered: BdClient, issue: str, attempt: str, workspace: Path
) -> None:
    with pytest.raises(BdError, match="no matching release intent"):
        recovered.release_recovered(issue, ACTOR, attempt_id=str(uuid4()))
    workspace.mkdir()
    candidate = workspace / ".candidate"
    candidate.write_text("preserve me")
    with pytest.raises(BdError, match="workspace is not empty"):
        recovered.release_recovered(issue, ACTOR, attempt_id=attempt)
    assert candidate.read_text() == "preserve me"
    candidate.unlink()
    with recovered.snapshot():
        assert recovered.status(issue) == "in_progress"
        recovered.release_recovered(issue, ACTOR, attempt_id=attempt)
        assert recovered.status(issue) == "open"
        assert not recovered.show(issue).get("assignee")
