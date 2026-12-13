"""Exercise the parallel harness without enabling parallel dispatch."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ortus.core.bd import BdClient, BdError
from tests.parallel_support import Checkpoints, ParallelRig, Tracker, git

pytestmark = pytest.mark.integration


def test_barrier(tmp_path: Path) -> None:
    with ParallelRig(tmp_path) as rig:
        tracker = rig.tracker
        assert isinstance(tracker, Tracker)
        tracker.seed("one")
        tracker.seed("two")
        first, second = rig.claim("one"), rig.claim("two")
        a, b = rig.worker(first), rig.worker(second)
        a.wait("ready")
        b.wait("ready")
        for child in (a, b):
            assert os.getpgid(child.process.pid) == child.process.pid
        assert a.process.pid != b.process.pid
        for attempt in (first, second):
            assert git(Path(attempt.workspace), "rev-parse", "HEAD") == attempt.base_oid

        b.release()
        b.join()
        key, oid = b.receive()
        assert key == second.attempt_id and oid != second.base_oid
        assert git(Path(second.workspace), "rev-parse", "HEAD") == oid
        assert a.process.is_alive()
        assert git(Path(first.workspace), "rev-parse", "HEAD") == first.base_oid
        a.release()
        a.join()
        assert a.receive() == (
            first.attempt_id,
            git(Path(first.workspace), "rev-parse", "HEAD"),
        )
        assert git(rig.repo, "rev-parse", "main") == first.base_oid


def _close(points: Checkpoints, root: Path, run_id: str, key: str, oid: str) -> None:
    """Crash in the gap between a real intent and its receipt."""
    with ParallelRig(root, run_id=run_id) as rig:
        tracker = rig.tracker
        assert isinstance(tracker, Tracker)
        store = rig.store
        run = store.advance(rig.run, key, "handed_off", candidate_oid=oid, arrival=1)
        run = store.advance(run, key, "preparing")
        run = store.advance(run, key, "prepared", tested_oid=oid, checks=("fixture",))
        run = store.intent(run, key, "close", "close owned claim")
        claim = run.owner(key)
        points.effect("close", lambda: tracker.close(claim.issue_id, claim.actor))
        store.receipt(run, key, "close", "closed")


@pytest.mark.parametrize("boundary", ["before:close", "after:close"])
def test_restart(tmp_path: Path, boundary: str) -> None:
    with ParallelRig(tmp_path) as rig:
        assert isinstance(rig.tracker, Tracker)
        rig.tracker.seed("task")
        attempt = rig.claim("task")
        run_id = rig.run_id
        actor = rig.run.owner(attempt.attempt_id).actor
        worker = rig.worker(attempt)
        worker.wait("ready")
        worker.release()
        worker.join()
        key, oid = worker.receive()
        assert oid != attempt.base_oid
        coordinator = rig.spawn(_close, tmp_path, run_id, key, oid, holds=(boundary,))
        coordinator.wait(boundary)
        coordinator.kill()

    with ParallelRig(tmp_path, run_id=run_id) as resumed:
        saved = resumed.run.owner(key).current
        assert saved.candidate_oid == oid
        assert saved.actions[-1].name == "close"
        assert saved.actions[-1].receipt is None
        writes = [("claim", "task", actor)]
        if boundary == "after:close":
            writes.append(("close", "task", actor))
        row = resumed.tracker.show("task")
        assert row["assignee"] == actor
        assert row["status"] == (
            "closed" if boundary == "after:close" else "in_progress"
        )
        resumed.assert_replay(
            commits=[],
            claims={"task": actor},
            workspaces={key: oid},
            writes=writes,
        )
        assert git(Path(saved.workspace), "show", f"HEAD:{key}") == "1"


def test_tracker_races(tmp_path: Path) -> None:
    with ParallelRig(tmp_path, origin=False) as rig:
        assert not git(rig.repo, "remote")
        tracker = rig.tracker
        assert isinstance(tracker, Tracker)
        tracker.seed("parent")
        tracker.seed("dependent", blockers=("parent",))
        assert [r["id"] for r in tracker.list_ready()] == ["parent"]
        with pytest.raises(BdError, match="blocked"):
            tracker.claim("dependent", "ours")
        tracker.external("parent", "in_progress", "other")
        with pytest.raises(BdError, match="ownership"):
            tracker.claim("parent", "ours")
        tracker.close("parent", "other")
        assert tracker.show("dependent")["dependencies"][0]["status"] == "closed"
        assert [r["id"] for r in tracker.list_ready()] == ["dependent"]
        tracker.claim("dependent", "ours")
        tracker.external("dependent", "in_progress", "other")
        with pytest.raises(BdError, match="ownership"):
            tracker.release_claim("dependent", "ours")
        with pytest.raises(BdError, match="ownership"):
            tracker.close("dependent", "ours")
        assert tracker.show("dependent")["assignee"] == "other"
        receipt = tracker.sync("parent")
        assert Tracker(tracker.path).history()[-1] == ("sync", "parent", receipt)


def test_timeout_and_late_result(tmp_path: Path) -> None:
    with ParallelRig(tmp_path) as rig:
        assert isinstance(rig.tracker, Tracker)
        rig.tracker.seed("slow")
        rig.tracker.seed("late")
        slow = rig.worker(rig.claim("slow"), "hang")
        attempt = rig.claim("late")
        late = rig.worker(attempt, "late")
        for worker in (slow, late):
            worker.wait("ready")
            worker.release()
        slow.wait("hung")
        late.wait("before:handoff")
        rig.clock.advance(100)
        assert rig.clock() == 100
        slow.kill()
        assert late.process.is_alive()
        with ParallelRig(tmp_path, run_id=rig.run_id) as resumed:
            late.release()
            late.join()
            key, oid = late.receive()
            assert key == attempt.attempt_id
            assert oid != attempt.base_oid
            assert resumed.run.owner(key).current.candidate_oid is None


def test_cleanup(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="interrupted"):
        with ParallelRig(tmp_path) as rig:
            assert isinstance(rig.tracker, Tracker)
            rig.tracker.seed("fail")
            failed = rig.worker(rig.claim("fail"), "fail")
            failed.wait("ready")
            failed.release()
            failed.join(1)
            rig.tracker.seed("waiting")
            child = rig.worker(rig.claim("waiting"))
            child.wait("ready")
            raise AssertionError("interrupted")
    assert not child.process.is_alive()


def test_real_tracker_copy(tmp_path: Path) -> None:
    with ParallelRig(tmp_path, real_bd=True, origin=False) as rig:
        assert isinstance(rig.tracker, BdClient)
        assert rig.tracker.list_ready() == []
        assert git(rig.repo, "config", "--local", "core.hooksPath") == str(
            rig.repo / ".beads" / "hooks"
        )
