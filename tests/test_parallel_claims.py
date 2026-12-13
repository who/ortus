"""Claim transitions against isolated local Beads databases and real run files."""

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from ortus.core.bd import BdClient, BdError
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.state import RunStore, StateError, work_revision
from tests.conftest import copy_bd_workspace, run_bd

pytestmark = pytest.mark.integration
BASE = "1" * 40


@pytest.fixture
def manager(tmp_path: Path) -> ClaimManager:
    repo = copy_bd_workspace(tmp_path / "repo").path
    store = RunStore(repo)
    store.start("main", ("ortus", "grind", ".", "--jobs", "2"))
    return ClaimManager(store, BdClient(repo))


@pytest.mark.parametrize("interrupted", [False, True])
def test_unique_claim(
    manager: ClaimManager, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    bd, store = manager.bd, manager.store
    first = bd.show(bd.create(title="First", description="Full packet"))
    second = bd.show(bd.create(title="Second"))
    original = bd._run
    actors = []

    def lose_first_reply(*args: str, **kwargs: Any) -> tuple[str, Any]:
        if interrupted and actors and args[0] == "show":
            raise BdError(list(args), 1, "tracker unavailable")
        if "--claim" not in args:
            return original(*args, **kwargs)
        (run,) = RunStore(bd.repo).unfinished()
        intent = run.claims[-1]
        assert intent.current.phase == "reserved"
        assert args[-1] == intent.issue_id
        assert args[1] == intent.actor
        prefix = f"ortus-{run.run_id}-"
        assert intent.actor.startswith(prefix)
        assert UUID(intent.actor.removeprefix(prefix)).version == 4
        assert json.loads(intent.spec_json) == (first if not actors else second)
        assert (
            hashlib.sha256(intent.spec_json.encode()).hexdigest() == intent.spec_digest
        )
        actors.append(intent.actor)
        result = original(*args, **kwargs)
        if len(actors) == 1:
            raise BdError(list(args), 1, "lost claim reply")
        return result

    monkeypatch.setattr(bd, "_run", lose_first_reply)
    with bd.snapshot():
        assert bd.show(first["id"])["status"] == "open"
        result = manager.claim(store.runs()[0], first, base_oid=BASE)
        if interrupted:
            assert result.outcome == "review"
            (saved,) = RunStore(bd.repo).unfinished()
            assert saved.owner(result.attempt_id).current.phase == "reserved"
            recovered = ClaimManager(RunStore(bd.repo), BdClient(bd.repo))
            result = recovered.reconcile(saved, result.attempt_id)
            assert result.outcome == "claimed"
            assert result.run.owner(result.attempt_id).actor == actors[0]
            assert recovered.bd.show(first["id"])["assignee"] == actors[0]
            assert len(actors) == 1
            return
        assert result.outcome == "claimed"
        assert bd.show(first["id"])["assignee"] == actors[0]
    first["description"] = "Caller mutated its packet"
    other = manager.claim(result.run, second, base_oid=BASE)
    assert other.outcome == "claimed"
    assert len(actors) == len(set(actors)) == 2
    assert result.attempt_id != other.attempt_id
    launched = manager.before_launch(other.run, result.attempt_id)
    assert launched.outcome == "launching"
    run = store.advance(
        launched.run, result.attempt_id, "running", pid=11, pgid=11, start_token="start"
    )
    run = store.advance(
        run, result.attempt_id, "handed_off", arrival=1, candidate_oid="2" * 40
    )
    run = store.advance(run, result.attempt_id, "preparing")
    run = store.retry(run, result.attempt_id, "3" * 40)
    retry = run.claims[0]
    assert retry.actor == actors[0]
    assert retry.current.attempt_id != result.attempt_id
    with pytest.raises(StateError, match="superseded"):
        manager.before_launch(run, result.attempt_id)
    assert manager.before_launch(run, retry.current.attempt_id).outcome == "launching"
    assert len(actors) == 2


@pytest.mark.parametrize("race", ["claim", "closed", "reassigned", "release"])
def test_external_race(
    manager: ClaimManager, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    bd, store = manager.bd, manager.store
    key = bd.create(title="Contested")
    issue = bd.show(key)
    other = BdClient(bd.repo)
    if race == "claim":
        other.claim(key, "outside")
    result = manager.claim(store.runs()[0], issue, base_oid=BASE)
    if race == "claim":
        assert result.outcome == "refresh"
        assert result.run.claims[0].current.phase == "unclaimed"
    else:
        assert result.outcome == "claimed"
        with bd.snapshot():
            actor = bd.show(key)["assignee"]
            if race == "closed":
                run_bd(bd.repo, "--actor", actor, "close", key)
            elif race == "reassigned":
                bd.release_claim(key, actor)
                other.claim(key, "outside")
            else:
                run_bd(bd.repo, "update", key, "--title", "Changed")
                release = bd.release_recovered

                def reassign(issue_id: str, owner: str, *, attempt_id: str) -> dict:
                    assert (
                        store.runs()[0].owner(attempt_id).current.phase == "releasing"
                    )
                    bd.release_claim(key, actor)
                    other.claim(key, "outside")
                    return release(issue_id, owner, attempt_id=attempt_id)

                monkeypatch.setattr(bd, "release_recovered", reassign)
            result = manager.before_launch(result.run, result.attempt_id)
            assert result.outcome == ("review" if race == "release" else "refresh")
    attempt = store.runs()[0].owner(result.attempt_id).current
    assert attempt.pid is None and not attempt.actions
    final = other.show(key)
    if race == "closed":
        assert final["status"] == "closed" and final["assignee"] == actor
    else:
        assert final["status"] == "in_progress" and final["assignee"] == "outside"


@pytest.mark.parametrize(
    "change",
    ["timestamps", "selection", "work", "scope", "blocker", "human", "workspace"],
)
def test_revision(manager: ClaimManager, change: str) -> None:
    bd, store = manager.bd, manager.store
    key = bd.create(title="Stable")
    blocker = bd.create(title="Dependency")
    run_bd(bd.repo, "dep", "add", key, blocker)
    bd.close(blocker)
    run_bd(
        bd.repo, "update", key, "--metadata", '{"parallel_scope_v1":{"writes":["a"]}}'
    )
    issue = bd.show(key)
    if change == "selection":
        run_bd(bd.repo, "update", key, "--title", "Edited before claim")
        stale = manager.claim(store.runs()[0], issue, base_oid=BASE)
        assert stale.outcome == "refresh"
        assert stale.run.owner(stale.attempt_id).current.phase == "released"
        assert bd.show(key)["status"] == "open"
        return
    result = manager.claim(store.runs()[0], issue, base_oid=BASE)
    assert result.outcome == "claimed"
    claim = result.run.owner(result.attempt_id)
    assert claim.revision == work_revision(bd.show(key))
    assert json.loads(claim.scope_json) == issue["metadata"]
    with bd.snapshot():
        bd.show(key)
        assert bd.show(blocker)["status"] == "closed"
        if change == "timestamps":
            run_bd(bd.repo, "update", key, "--notes", "Lifecycle change")
        elif change == "scope":
            run_bd(
                bd.repo,
                "update",
                key,
                "--metadata",
                '{"parallel_scope_v1":{"writes":["b"]}}',
            )
        elif change == "blocker":
            run_bd(bd.repo, "reopen", blocker)
        elif change == "human":
            run_bd(bd.repo, "label", "add", key, "human")
        else:
            run_bd(bd.repo, "update", key, "--title", "Changed")
            if change == "workspace":
                root = Path(claim.current.workspace)
                root.mkdir()
                (root / "work").write_text("preserve")
        checked = manager.before_launch(store.runs()[0], result.attempt_id)
    current = bd.show(key)
    if change == "timestamps":
        assert checked.outcome == "launching"
        assert current["assignee"] == claim.actor
    elif change == "workspace":
        assert checked.outcome == "review"
        assert current["assignee"] == claim.actor
        assert (root / "work").read_text() == "preserve"
    else:
        assert checked.outcome == "refresh"
        assert checked.run.owner(result.attempt_id).current.phase == "released"
        assert current["status"] == "open" and not current.get("assignee")
