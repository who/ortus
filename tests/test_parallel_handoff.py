"""Coordinator validation of real private histories after supervisor exit."""

import hashlib
import json
from contextlib import nullcontext
from dataclasses import asdict, replace

import pytest

from ortus.core.codegraph import CodeGraphMode, CodeGraphProbe
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import ContractError, WorkerSpec
from ortus.core.parallel.handoff import HandoffError, validate_candidate
from ortus.core.parallel.state import StateError
from ortus.core.parallel.worker import WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig, git

pytestmark = pytest.mark.integration


@pytest.fixture
def private(tmp_path, monkeypatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        claims = ClaimManager(rig.store, rig.tracker)
        rig.tracker.seed("one")
        base = git(rig.repo, "rev-parse", "HEAD")
        claim = claims.claim(rig.run, rig.tracker.show("one"), base_oid=base)
        key = claim.attempt_id
        ws = AttemptWorkspace(rig.store, key)
        ws.allocate(codegraph=CodeGraphMode.OFF)
        launch = claims.before_launch(rig.run, key)
        spec = WorkerSpec.from_run(
            launch.run, key, CodeGraphProbe(CodeGraphMode.OFF, False, False, False)
        )
        rig.store.advance(
            rig.run, key, "running", pid=123, pgid=123, start_token="birth"
        )
        (ws.checkout / "file").write_bytes(b"private\x00data")
        git(ws.checkout, "add", "file")
        git(ws.checkout, "commit", "-qm", "Private work")
        yield rig, claims, ws, spec


def _packet(ws, spec):
    oid = git(ws.checkout, "rev-parse", "HEAD")
    return {
        "assignment": asdict(spec.assignment),
        "outcome": "candidate",
        "candidate_oid": oid,
        "checked_oid": oid,
        "checks": [
            dict(criterion_id=c.criterion_id, command=c.command, exit_code=0)
            for c in spec.checks
        ],
        "changed_paths": {"file": "add data"},
        "diagnostics": "",
    }


def _handoff(rig, ws, spec, data):
    spec.result_path.write_text(json.dumps(data))
    result = spec.read_result()
    rig.store.advance(
        rig.run,
        ws.attempt_id,
        "handed_off",
        candidate_oid=result.candidate_oid,
        arrival=1,
        checks=(result.digest(),),
    )
    return WorkerEvent(ws.attempt_id, "candidate", result=result)


@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "packed",
        "merge",
        "unrelated",
        "empty",
        "revert",
        "staged",
        "unstaged",
        "untracked",
        "rename",
        "hidden",
        "detached",
        "moved",
        "linked",
    ],
)
def test_ancestry(private, case, monkeypatch, tmp_path):
    rig, claims, ws, spec = private
    repo = ws.checkout
    if case == "merge":
        git(repo, "checkout", "-qb", "other", spec.assignment.base_oid)
        (repo / "other").touch()
        git(repo, "add", "other")
        git(repo, "commit", "-qm", "Other work")
        git(repo, "checkout", "-q", ws.branch)
        git(repo, "merge", "--no-edit", "other")
    elif case == "unrelated":
        root = git(repo, "commit-tree", "HEAD^{tree}", "-m", "Orphan")
        git(repo, "reset", "--hard", root)
    elif case == "empty":
        git(repo, "commit", "--allow-empty", "-qm", "No changes")
    elif case == "revert":
        git(repo, "revert", "--no-edit", "HEAD")
    elif case == "packed":
        git(repo, "gc", "--quiet")
    elif case == "clean":
        (repo / "more").write_text("second change")
        git(repo, "add", "more")
        git(repo, "commit", "-qm", "Another change")
    data = _packet(ws, spec)
    if case in ("merge", "clean"):
        data["changed_paths"]["other" if case == "merge" else "more"] = "extra"
    event = _handoff(rig, ws, spec, data)
    if case in ("staged", "unstaged", "hidden"):
        if case == "hidden":
            git(repo, "update-index", "--skip-worktree", "file")
        (repo / "file").write_text("not checked")
        if case == "staged":
            git(repo, "add", "file")
            (repo / "file").write_bytes(b"private\x00data")
    elif case == "untracked":
        (repo / "extra\nname").touch()
    elif case == "rename":
        git(repo, "mv", "file", "new\nname")
    elif case == "detached":
        git(repo, "checkout", "--detach", "-q")
    elif case == "moved":
        git(repo, "commit", "--allow-empty", "-qm", "Later")
    elif case == "linked":
        index = repo / ".git/index"
        index.rename(repo / ".git/saved")
        index.symlink_to("saved")

    before = rig.run
    if case not in ("clean", "packed"):
        with pytest.raises(HandoffError):
            validate_candidate(claims, rig.run_id, event)
        assert rig.run == before and not (ws.root / "handoff").exists()
        return

    marker = tmp_path / "ran"
    hook = tmp_path / "fsmonitor"
    hook.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    hook.chmod(0o700)
    git(repo, "config", "core.fsmonitor", str(hook))
    with monkeypatch.context() as env:
        env.setenv("GIT_CONFIG_GLOBAL", str(repo / ".git/config"))
        env.setenv("GIT_DIR", str(repo / ".git"))
        receipt = validate_candidate(claims, rig.run_id, event)
    assert not marker.exists()
    assert receipt.candidate_oid == data["candidate_oid"]
    assert rig.run.owner(ws.attempt_id).current.phase == "preparing"
    assert git(rig.repo, "rev-parse", "HEAD") == spec.assignment.base_oid
    git(repo, "reset", "--hard", spec.assignment.base_oid)
    frozen = ws.root / "handoff"
    assert git(frozen / "candidate.git", "rev-parse", "HEAD") == receipt.candidate_oid
    patch = (frozen / "candidate.patch").read_bytes()
    assert b"GIT binary patch" in patch
    assert hashlib.sha256(patch).hexdigest() == receipt.patch_sha256
    assert json.loads((frozen / "receipt.json").read_bytes()) == asdict(receipt)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "failed",
        "wrong_commit",
        "spoof",
        "duplicate",
        "wrong_id",
        "changed_result",
        "wrong_paths",
        "valid",
    ],
)
def test_evidence(private, case):
    rig, claims, ws, spec = private
    data = _packet(ws, spec)
    records = data["checks"]
    if case == "missing":
        records.pop()
    elif case == "failed":
        records[0]["exit_code"] = 1
    elif case == "wrong_commit":
        data["checked_oid"] = spec.assignment.base_oid
    elif case == "spoof":
        records[0]["command"] = "true"
    elif case == "duplicate":
        records.append(records[0])
    elif case == "wrong_id":
        records[0]["criterion_id"] = "AC-3"
    elif case == "wrong_paths":
        data["changed_paths"] = {"unrelated": "invented"}

    if case not in ("valid", "changed_result", "wrong_paths"):
        with pytest.raises(ContractError):
            spec.parse_result(json.dumps(data).encode())
        assert rig.run.owner(ws.attempt_id).current.phase == "running"
        return
    event = _handoff(rig, ws, spec, data)
    if case == "changed_result":
        event = replace(event, result=replace(event.result, diagnostics="replaced"))
    if case != "valid":
        with pytest.raises(HandoffError):
            validate_candidate(claims, rig.run_id, event)
        assert not (ws.root / "handoff").exists()
        return
    receipt = validate_candidate(claims, rig.run_id, event)
    spec.result_path.write_bytes(b"replaced")
    evidence = (ws.root / "handoff/evidence.json").read_bytes()
    assert hashlib.sha256(evidence).hexdigest() == receipt.evidence_sha256
    assert json.loads(evidence)["checks"] == records
    assert json.loads(evidence)["checked_oid"] == receipt.candidate_oid


@pytest.mark.parametrize("interruption", ["none", "journal", "damaged"])
def test_late(private, monkeypatch, interruption):
    rig, claims, ws, spec = private
    key = ws.attempt_id
    event = _handoff(rig, ws, spec, _packet(ws, spec))
    original = rig.run
    for change in (dict(actor="another"), dict(epoch=2), dict(revision="stale")):
        stale = replace(event.result, assignment=replace(spec.assignment, **change))
        with pytest.raises(HandoffError):
            validate_candidate(claims, rig.run_id, replace(event, result=stale))
    rig.tracker.external("one", "closed", "elsewhere")
    with pytest.raises(HandoffError, match="no longer owned"):
        validate_candidate(claims, rig.run_id, event)
    assert rig.run == original
    rig.tracker.external("one", "in_progress", spec.assignment.actor)
    if interruption != "none":

        def fail_write(*args, **kwargs):
            raise OSError("journal interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(rig.store, "advance", fail_write)
            with pytest.raises(HandoffError, match="journal interrupted"):
                validate_candidate(claims, rig.run_id, event)
        assert rig.run == original
        saved = ws.root / "handoff/candidate.patch"
        assert saved.is_file()
        if interruption == "damaged":
            saved.chmod(0o600)
            saved.write_bytes(b"damaged")
            with pytest.raises(HandoffError, match="conflicting handoff artifact"):
                validate_candidate(claims, rig.run_id, event)
            assert rig.run == original and saved.read_bytes() == b"damaged"
            return
    receipt = validate_candidate(claims, rig.run_id, event)
    accepted = rig.run
    assert validate_candidate(claims, rig.run_id, event) is None
    changed = replace(event.result, candidate_oid="b" * 40)
    with pytest.raises(HandoffError):
        validate_candidate(claims, rig.run_id, replace(event, result=changed))
    assert rig.run == accepted
    retry = rig.store.retry(accepted, key, spec.assignment.base_oid)
    with pytest.raises(StateError, match="superseded"):
        validate_candidate(claims, rig.run_id, event)
    assert rig.run == retry
    assert json.loads((ws.root / "handoff/receipt.json").read_bytes()) == asdict(
        receipt
    )
