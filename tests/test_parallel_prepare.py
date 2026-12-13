"""Prepare a frozen candidate on the newest safe head without touching primary state."""

import json
from contextlib import nullcontext
from dataclasses import asdict, replace

import pytest

from ortus.core.codegraph import CodeGraphMode, CodeGraphProbe
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import WorkerSpec
from ortus.core.parallel.handoff import validate_candidate
from ortus.core.parallel.prepare import prepare_candidate
from ortus.core.parallel.state import work_revision
from ortus.core.parallel.worker import WorkerEvent
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig, git

pytestmark = pytest.mark.integration

_WHO = ("-c", "user.name=Upstream", "-c", "user.email=upstream@example.invalid")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    with ParallelRig(tmp_path) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        (rig.repo / "shared").write_text("one\ntwo\nthree\n")
        git(rig.repo, "add", "shared")
        git(rig.repo, "commit", "-qm", "Shared")
        git(rig.repo, "push", "-q", "origin", "main")
        rig.tracker.seed("one")
        yield rig


def _edit(rig, key, **fields):
    with rig.tracker._transaction() as db:
        (body,) = db.execute("SELECT body FROM issues WHERE id=?", (key,)).fetchone()
        issue = dict(json.loads(body), **fields)
        db.execute("UPDATE issues SET body=? WHERE id=?", (json.dumps(issue), key))


def _forecast(rig, writes):
    scope = dict(writes=writes, changes=[], uses=[], exclusive=[])
    scope["revision"] = work_revision(rig.tracker.show("one"))
    _edit(rig, "one", metadata={"parallel_scope_v1": scope})


def _candidate(rig, files):
    """Drive one attempt through a real private commit and validated handoff."""
    claims = ClaimManager(rig.store, rig.tracker)
    base = git(rig.repo, "rev-parse", "HEAD")
    key = claims.claim(rig.run, rig.tracker.show("one"), base_oid=base).attempt_id
    ws = AttemptWorkspace(rig.store, key)
    ws.allocate(codegraph=CodeGraphMode.OFF)
    launch = claims.before_launch(rig.run, key)
    spec = WorkerSpec.from_run(
        launch.run, key, CodeGraphProbe(CodeGraphMode.OFF, False, False, False)
    )
    rig.store.advance(rig.run, key, "running", pid=123, pgid=123, start_token="birth")
    for name, text in files.items():
        if text is None:
            git(ws.checkout, "rm", "-q", name)
            continue
        path = ws.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(ws.checkout, "add", name)
    git(ws.checkout, "commit", "-qm", "Private work")
    oid = git(ws.checkout, "rev-parse", "HEAD")
    packet = {
        "assignment": asdict(spec.assignment),
        "outcome": "candidate",
        "candidate_oid": oid,
        "checked_oid": oid,
        "checks": [
            dict(criterion_id=c.criterion_id, command=c.command, exit_code=0)
            for c in spec.checks
        ],
        "changed_paths": {name: f"edit {name}" for name in files},
        "diagnostics": "",
    }
    spec.result_path.write_text(json.dumps(packet))
    result = spec.read_result()
    rig.store.advance(
        rig.run,
        key,
        "handed_off",
        candidate_oid=oid,
        arrival=1,
        checks=(result.digest(),),
    )
    event = WorkerEvent(key, "candidate", result=result)
    return claims, ws, validate_candidate(claims, rig.run_id, event)


def _upstream(rig, tmp_path, name, text):
    """Advance origin from another clone; the primary checkout never sees it."""
    other = tmp_path / "other"
    if not other.exists():
        git(rig.root, "clone", "-q", str(rig.origin), str(other))
    git(other, "pull", "-q", "--ff-only")
    (other / name).write_text(text)
    git(other, "add", name)
    git(other, *_WHO, "commit", "-qm", f"Upstream {name}")
    git(other, "push", "-q", "origin", "main")
    return git(other, "rev-parse", "HEAD")


def _primary(rig):
    """Everything preparation must leave alone: refs, tree, tracker, run record."""
    return (
        git(rig.repo, "for-each-ref"),
        git(rig.repo, "status", "--porcelain", "--untracked-files=all"),
        git(rig.repo, "rev-parse", "HEAD"),
        git(rig.repo, "stash", "list"),
        rig.tracker.history(),
        rig.run,
    )


def _leftovers(ws):
    return sorted(p.name for p in ws.root.glob("combined-*"))


@pytest.mark.parametrize(
    "change", ["none", "owner", "revision", "label", "blocker", "receipt", "epoch"]
)
def test_assignment(rig, change):
    if change == "blocker":
        rig.tracker.seed("dep")
        rig.tracker.external("dep", "closed", "elsewhere")
        _edit(rig, "one", dependencies=[{"id": "dep", "dependency_type": "blocks"}])
    _forecast(rig, ["feature"])
    claims, ws, receipt = _candidate(rig, {"feature": "new\n"})
    if change == "owner":
        rig.tracker.external("one", "in_progress", "another")
    elif change == "revision":
        _edit(rig, "one", title="Rewritten after claim")
    elif change == "label":
        _edit(rig, "one", labels=["human"])
    elif change == "blocker":
        rig.tracker.external("dep", "open", "")
    elif change == "receipt":
        receipt = replace(receipt, candidate_oid="b" * 40)
    elif change == "epoch":
        receipt = replace(receipt, assignment=replace(receipt.assignment, epoch=2))
    before = _primary(rig)

    result = prepare_candidate(claims, rig.run_id, receipt)

    assert _primary(rig) == before
    if change == "none":
        assert result.outcome == "prepared", result.reason
        return
    assert result.outcome == "stop" and result.candidate is None
    assert result.reason
    assert _leftovers(ws) == []
    assert (ws.root / "handoff/candidate.patch").is_file()


@pytest.mark.parametrize("head", ["fast_forward", "local", "diverged"])
def test_clean_tree(rig, tmp_path, head):
    _forecast(rig, ["feature", "shared"])
    claims, ws, receipt = _candidate(rig, {"feature": "new\n", "shared": None})
    local = git(rig.repo, "rev-parse", "main")
    newest = local
    if head in ("fast_forward", "diverged"):
        newest = _upstream(rig, tmp_path, "upstream", "remote work\n")
    if head == "diverged":
        (rig.repo / "operator").write_text("local only\n")
        git(rig.repo, "add", "operator")
        git(rig.repo, "commit", "-qm", "Unpublished local work")
    before = _primary(rig)

    result = prepare_candidate(claims, rig.run_id, receipt)

    assert _primary(rig) == before
    assert git(rig.repo, "rev-parse", "refs/remotes/origin/main") == local
    if head == "diverged":
        assert result.outcome == "stop" and "diverged" in result.reason
        assert _leftovers(ws) == []
        return
    assert result.outcome == "prepared", result.reason
    prepared = result.candidate
    assert result.head_oid == prepared.parent_oid == newest
    assert prepared.paths == ("feature", "shared")
    assert prepared.verified == ()
    checkout = prepared.checkout
    assert git(checkout, "rev-parse", "HEAD") == prepared.combined_oid
    assert git(checkout, "rev-parse", "HEAD^") == newest
    assert git(checkout, "rev-parse", "HEAD^{tree}") == prepared.tree_oid
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert (checkout / "feature").read_text() == "new\n"
    assert not (checkout / "shared").exists()
    assert (checkout / "upstream").exists() is (head == "fast_forward")
    manifest = json.loads((checkout.parent / "manifest.json").read_bytes())
    assert manifest["combined_oid"] == prepared.combined_oid
    assert manifest["paths"] == ["feature", "shared"]
    assert manifest["patch_sha256"] == receipt.patch_sha256


@pytest.mark.parametrize(
    "case", ["protected", "unverified", "rejected", "unbound", "verified", "solo"]
)
def test_expansion(rig, case):
    files = {"feature": "new\n", "extra": "helper\n"}
    if case == "protected":
        files = {"feature": "new\n", "tools/hooks/pre-commit": "#!/bin/sh\n"}
    if case != "solo":
        _forecast(rig, ["feature"])
    claims, ws, receipt = _candidate(rig, files)
    if case == "protected":
        # Publication hooks configured after handoff still guard the landing.
        git(rig.repo, "config", "core.hooksPath", "tools/hooks")
    requests = []

    def verifier(request):
        requests.append(request)
        oid = request.candidate_oid
        digest = "0" * 64 if case == "unbound" else request.patch_sha256
        rows = [
            dict(path=path, in_scope=case != "rejected", reason="needed by the spec")
            for path, _ in request.paths
        ]
        return {"candidate_oid": oid, "patch_sha256": digest, "verdicts": rows}

    before = _primary(rig)
    result = prepare_candidate(
        claims, rig.run_id, receipt, verifier=None if case == "unverified" else verifier
    )

    assert _primary(rig) == before
    if case == "protected":
        assert result.outcome == "park"
        assert result.paths == ("tools/hooks/pre-commit",)
        assert requests == []
    elif case in ("unverified", "rejected"):
        assert result.outcome == "park" and result.paths == ("extra",)
    elif case == "unbound":
        assert result.outcome == "stop" and "PLAN-GAP" in result.reason
    if result.outcome != "prepared":
        assert result.candidate is None and _leftovers(ws) == []
        return
    expected = ("extra", "feature") if case == "solo" else ("extra",)
    assert result.candidate.verified == expected
    (request,) = requests
    assert request.full_diff is (case == "solo")
    assert request.paths == tuple((p, f"edit {p}") for p in expected)
    assert request.candidate_oid == receipt.candidate_oid
    assert json.loads(request.issue_json)["id"] == "one"
    assert b"GIT binary patch" in request.patch or b"+helper" in request.patch


def test_conflict(rig, tmp_path):
    _forecast(rig, ["shared"])
    claims, ws, receipt = _candidate(rig, {"shared": "one\nmine\nthree\n"})
    newest = _upstream(rig, tmp_path, "shared", "one\ntheirs\nthree\n")
    before = _primary(rig)

    result = prepare_candidate(claims, rig.run_id, receipt)

    assert result.outcome == "conflict" and result.candidate is None
    assert result.paths == ("shared",)
    assert result.head_oid == newest
    assert result.reason
    # No retry is spent and nothing outside the attempt changed.
    assert _primary(rig) == before
    assert rig.run.owner(ws.attempt_id).current.phase == "preparing"
    assert (rig.repo / "shared").read_text() == "one\ntwo\nthree\n"
    assert _leftovers(ws) == []
    assert (ws.root / "handoff/candidate.patch").is_file()

    # The same receipt prepares cleanly once the conflicting change is gone.
    _upstream(rig, tmp_path, "shared", "one\ntwo\nthree\n")
    again = prepare_candidate(claims, rig.run_id, receipt)
    assert again.outcome == "prepared", again.reason
    assert (again.candidate.checkout / "shared").read_text() == "one\nmine\nthree\n"
