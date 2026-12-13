"""Poll real private clones without launching workers or enabling the pool."""

from pathlib import Path

import pytest

from ortus.core.codegraph import CodeGraphAdapter, CodeGraphMode
from ortus.core.parallel import monitor
from ortus.core.parallel.handoff import HandoffError, validate_candidate
from ortus.core.parallel.monitor import ChangeMonitor, observe_changes
from ortus.core.parallel.scheduler import Eligibility
from ortus.core.parallel.scope import WorkScope
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig, git
from tests.test_parallel_handoff import _handoff, _packet, private as private

pytestmark = pytest.mark.integration


def _start(rig, key):
    rig.tracker.seed(key)
    attempt = rig.claim(key)
    ws = AttemptWorkspace(rig.store, attempt.attempt_id)
    ws.allocate(codegraph=CodeGraphMode.OFF)
    rig.store.advance(rig.run, ws.attempt_id, "launching")
    pid = len(rig.run.claims) + 100
    rig.store.advance(
        rig.run, ws.attempt_id, "running", pid=pid, pgid=pid, start_token="birth"
    )
    return ws


def test_diffs(tmp_path: Path):
    with ParallelRig(tmp_path, origin=False) as rig:
        for path in ("old name", "case", "delete", "stage", "work", "source", "hidden"):
            (rig.repo / path).write_text(path)
        git(rig.repo, "add", ".")
        git(rig.repo, "commit", "-qm", "Base files")
        ws = _start(rig, "a")
        repo = ws.checkout
        git(repo, "mv", "old name", "new name")
        (repo / "copy").write_text("source")
        git(repo, "add", "copy")
        git(repo, "commit", "-qm", "Rename and copy")
        git(repo, "mv", "case", "temp")
        git(repo, "mv", "temp", "CASE")
        (repo / "stage").write_text("staged")
        git(repo, "add", "stage")
        (repo / "stage").write_text("stage")
        (repo / "delete").unlink()
        (repo / "work").write_text("unstaged")
        git(repo, "update-index", "--skip-worktree", "hidden")
        (repo / "hidden").write_text("hidden edit")
        (repo / "logs").mkdir()
        (repo / "logs/a\nb").touch()
        (ws.runtime / "tmp/scratch").touch()
        original = (repo / ".git/index").read_bytes()
        sample = observe_changes(ws, rig.run.owner(ws.attempt_id).current)
        sample.require_safe()
        assert sample.paths == {
            "old name",
            "new name",
            "source",
            "copy",
            "stage",
            "work",
            "delete",
            "case",
            "CASE",
            "hidden",
            "logs/a\nb",
        }
        assert sample.writes == sample.paths - {"CASE"}
        assert (repo / ".git/index").read_bytes() == original


def _select(watcher, run, scopes):
    queue = [Eligibility({"id": key, "priority": 1}, "eligible") for key in ("c", "d")]
    return watcher.select(
        run,
        queue,
        scopes,
        integration_oid=run.claims[0].current.base_oid,
        adapter=CodeGraphAdapter(),
        mode=CodeGraphMode.OFF,
        jobs=4,
        tasks=0,
    )


def test_widen(tmp_path: Path):
    with ParallelRig(tmp_path, origin=False) as rig:
        a, b = _start(rig, "a"), _start(rig, "b")
        scopes = {key: WorkScope(None, frozenset({key})) for key in "abcd"}
        messages = []
        watcher = ChangeMonitor(rig.store, messages.append)
        before = rig.run
        assert _select(watcher, before, scopes).dispatch == ("c", "d")
        (a.checkout / "C").touch()
        (b.checkout / "c").touch()
        batch = _select(watcher, before, scopes)
        assert batch.dispatch == ("d",)
        assert batch.decisions[0].reason == "conflict"
        assert batch.decisions[0].evidence[0].key == "c"
        assert watcher.records["a"].overlaps == (("b", "c"),)
        assert watcher.records["b"].unexpected == {"c"}
        assert len(messages) == 2 and "predicted=" in messages[0]
        (a.checkout / "C").unlink()
        (b.checkout / "c").unlink()
        assert _select(watcher, before, scopes) == batch
        assert len(messages) == 2
        assert (
            _select(ChangeMonitor(rig.store, messages.append), rig.run, scopes) == batch
        )
        assert rig.run == before
        assert scopes["a"].writes == {"a"}


@pytest.mark.parametrize("case", ["live", "handoff", "clean"])
def test_protected(private, monkeypatch, case):
    rig, claims, ws, spec = private
    watcher = ChangeMonitor(rig.store, lambda _: None)
    scopes = {key: WorkScope(None, frozenset({key})) for key in ("one", "c", "d")}
    if case == "clean":
        git(ws.checkout, "gc", "--quiet")
        watcher.poll(rig.run, scopes)
        event = _handoff(rig, ws, spec, _packet(ws, spec))
        assert validate_candidate(claims, rig.run_id, event)
        assert watcher.poll(rig.run, scopes)["one"].writes == {"file", "one"}
        return
    if case == "handoff":
        # A last-minute change can appear after the last live poll.
        watcher.poll(rig.run, scopes)
        (ws.checkout / ".beads").mkdir()
        (ws.checkout / ".beads/issues.jsonl").touch()
        git(ws.checkout, "add", ".beads/issues.jsonl")
        git(ws.checkout, "commit", "-qm", "Edit tracker")
        packet = _packet(ws, spec)
        packet["changed_paths"][".beads/issues.jsonl"] = "tracker edit"
        event = _handoff(rig, ws, spec, packet)
        with pytest.raises(HandoffError, match="park protected"):
            validate_candidate(claims, rig.run_id, event)
        return
    index = ws.checkout / ".git/index"
    index.rename(index.with_suffix(".saved"))
    with pytest.raises(HandoffError, match="cannot observe"):
        _select(watcher, rig.run, scopes)
    index.with_suffix(".saved").rename(index)
    scan = monitor._scan

    def unstable(*args):
        result = scan(*args)
        (ws.checkout / "transient").touch()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(monitor, "_scan", unstable)
        with pytest.raises(HandoffError, match="unstable"):
            _select(watcher, rig.run, scopes)
    (ws.checkout / "transient").unlink()
    assert _select(watcher, rig.run, scopes).dispatch == ("c", "d")
    assert "transient" in watcher.records["one"].unexpected

    git(rig.repo, "config", "core.hooksPath", "publish")
    protected = {
        ".beads/issues.jsonl",
        ".git/hooks/pre-push",
        "publish/pre-commit",
        ".ortus/run",
        "parallel-grind/v1/state",
    }
    for name in protected:
        path = ws.checkout / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch()
    with pytest.raises(HandoffError, match="park protected"):
        watcher.poll(rig.run, scopes)
    assert watcher.records["one"].protected == protected
    for name in protected:
        (ws.checkout / name).unlink()
    (ws.checkout / ".git/hooks").rmdir()
    event = _handoff(rig, ws, spec, _packet(ws, spec))
    with pytest.raises(HandoffError, match="park protected"):
        validate_candidate(claims, rig.run_id, event)
    assert rig.run.owner(ws.attempt_id).current.phase == "handed_off"
