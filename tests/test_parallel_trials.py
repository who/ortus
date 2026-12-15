"""Matched-queue release trial runner (scripts/parallel_trial.py).

Hermetic: every trial here is a smoke trial on the fake executor, with a JSON
tracker beside each queue and local bare origins. Nothing authenticates.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

from ortus.core.readiness import validate_issue

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "parallel_trial.py"
_spec = importlib.util.spec_from_file_location("parallel_trial", _SCRIPT)
trial = importlib.util.module_from_spec(_spec)
sys.modules["parallel_trial"] = trial
_spec.loader.exec_module(trial)


def _prepare(root: Path) -> dict:
    return trial.prepare_trial(root, trial.Controls(model="pinned-model"))


def _fake(queue: str, *faults: str):
    return trial.FakeExecutor(trial.queue_fixture(queue), tuple(faults))


def test_matrix(tmp_path: Path) -> None:
    manifest = _prepare(tmp_path / "trial")
    cells = manifest["cells"]

    assert len(cells) == 27
    combos = Counter((c["queue"], c["jobs"], c["repetition"]) for c in cells)
    assert set(combos.values()) == {1}
    assert {q for q, _, _ in combos} == set(trial.QUEUES)
    assert {j for _, j, _ in combos} == {1, 2, 4}
    assert {r for _, _, r in combos} == {1, 2, 3}
    assert len({c["cell_id"] for c in cells}) == 27
    assert [c["order"] for c in cells] == list(range(27))

    # Balanced: every job count holds every within-repetition slot once.
    slots: dict[int, set[int]] = {}
    for rep in (1, 2, 3):
        order = list(dict.fromkeys(c["jobs"] for c in cells if c["repetition"] == rep))
        for slot, jobs in enumerate(order):
            slots.setdefault(slot, set()).add(jobs)
    assert all(found == {1, 2, 4} for found in slots.values())

    with pytest.raises(ValueError):
        trial.build_matrix(repetitions=2)
    assert len(trial.build_matrix(repetitions=4)) == 36

    # Fixtures are executable readiness v1 beads bound to their owned paths.
    for queue in trial.QUEUES:
        for issue in trial.queue_fixture(queue):
            report = validate_issue(issue.packet())
            assert report.ready, report.diagnostic()
            assert all(edit.path in issue.owned for edit in issue.edits)

    saved = json.loads((tmp_path / "trial" / "manifest.json").read_text())
    assert saved == manifest
    with pytest.raises(trial.TrialError):
        _prepare(tmp_path / "trial")


def test_restore(tmp_path: Path) -> None:
    root = tmp_path / "trial"
    manifest = _prepare(root)
    snap = manifest["snapshots"]["independent"]
    pristine = trial.tree_digest(Path(snap["path"]))
    assert pristine == snap["digest"]

    first = trial.run_trial(root, "independent.j1.r1", _fake("independent"))
    second = trial.run_trial(root, "independent.j4.r1", _fake("independent"))

    # Cells never write back to the snapshot, and each starts from it.
    assert trial.tree_digest(Path(snap["path"])) == pristine
    for result in (first, second):
        assert result["snapshot_digest"] == pristine
        assert result["base_commit"] == snap["base_commit"]
        assert result["controls"] == manifest["controls"]
        assert result["synced"] is True
        assert len(result["publications"]) == 4
        assert result["elapsed_seconds"] > 0
        assert result["evidence"] == trial.SMOKE
    snapshot_head = trial._git(
        "--git-dir", str(Path(snap["path"]) / "origin.git"), "rev-parse", "main"
    ).strip()
    assert snapshot_head == snap["base_commit"]

    # Isolated local remotes: each cell published only to its own origin.
    cell_one = root / "cells" / "independent.j1.r1" / "work"
    cell_two = root / "cells" / "independent.j4.r1" / "work"
    head_one = trial._git("--git-dir", str(cell_one / "origin.git"), "rev-parse", "main")
    head_two = trial._git("--git-dir", str(cell_two / "origin.git"), "rev-parse", "main")
    assert head_one.strip() != snap["base_commit"]
    assert head_two.strip() != snap["base_commit"]

    # Resume by immutable cell ID: a recorded cell is final.
    again = trial.run_trial(root, "independent.j1.r1", _fake("independent", "duplicate"))
    assert again == first

    # An interrupted attempt is kept aside and counted; the cell restarts clean.
    trial.restore(trial.Snapshot(**{**snap, "issues": tuple(snap["issues"])}),
                  root / "cells" / "shared.j2.r1" / "work")
    resumed = trial.run_trial(root, "shared.j2.r1", _fake("shared"))
    assert resumed["interrupted_attempts"] == 1
    assert (root / "cells" / "shared.j2.r1" / "interrupted-1").is_dir()
    assert resumed["snapshot_digest"] == manifest["snapshots"]["shared"]["digest"]

    # Mismatched baselines are refused.
    (Path(manifest["snapshots"]["conflicting"]["path"]) / "repo" / "README.md").write_text("drift\n")
    with pytest.raises(trial.TrialError, match="changed since"):
        trial.run_trial(root, "conflicting.j1.r1", _fake("conflicting"))
    with pytest.raises(trial.TrialError):
        trial.run_trial(root, "independent.j2.r1", trial.GrindExecutor())
    with pytest.raises(trial.TrialError, match="never release evidence"):
        trial.release_results(root)
    with pytest.raises(trial.TrialError, match="unknown cell"):
        trial.run_trial(root, "independent.j3.r1", _fake("independent"))

    pinned = trial.Controls(model="m", cpu_budget=trial.available_cpus() + 1)
    with pytest.raises(trial.TrialError, match="pinned budget"):
        pinned.verify_host()


def test_audit(tmp_path: Path) -> None:
    root = tmp_path / "trial"
    _prepare(root)

    for queue in trial.QUEUES:
        clean = trial.run_trial(root, f"{queue}.j1.r1", _fake(queue))
        assert clean["audit"]["safe"] is True, clean["audit"]
    conflicting = json.loads((root / "cells" / "conflicting.j1.r1" / "result.json").read_text())
    assert {p["issue"] for p in conflicting["publications"]} == {
        "trial-c1", "trial-c2", "trial-c3"
    }

    lost = trial.run_trial(root, "shared.j2.r1", _fake("shared", "lost_edit"))
    assert "trial-s1" in lost["audit"]["lost_edits"]
    assert lost["audit"]["safe"] is False

    dup = trial.run_trial(root, "independent.j2.r1", _fake("independent", "duplicate"))
    assert dup["audit"]["duplicate_publications"] == ["trial-i1"]

    false = trial.run_trial(root, "conflicting.j2.r1", _fake("conflicting", "false_close"))
    # Every conflicting bead lands, so the fault closes an unpublished id.
    assert false["audit"]["false_closures"] == ["trial-unpublished"]

    stray = trial.run_trial(root, "independent.j4.r1", _fake("independent", "unauthorized"))
    assert stray["audit"]["unauthorized_writes"] == ["trial-i1:README.md"]

    for result in (lost, dup, false, stray):
        assert result["audit"]["safe"] is False
        assert result["evidence"] == trial.SMOKE

    with pytest.raises(ValueError):
        _fake("independent", "unknown_fault")


def _fake_indexer(calls: list[Path]):
    def index(repo: Path) -> None:
        calls.append(repo)
        (repo / ".codegraph").mkdir()
        (repo / ".codegraph" / "codegraph.db").write_bytes(b"index v1")

    return index


def test_snapshot_indexed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    root = tmp_path / "trial"
    manifest = trial.prepare_trial(
        root, trial.Controls(model="pinned-model"), indexer=_fake_indexer(calls)
    )
    snapshots = manifest["snapshots"]
    assert sorted(calls) == sorted(Path(s["path"]) / "repo" for s in snapshots.values())
    for snap in snapshots.values():
        assert (Path(snap["path"]) / "repo" / ".codegraph" / "codegraph.db").is_file()
        assert trial.tree_digest(Path(snap["path"])) == snap["digest"]

    # Smoke prepare indexes nothing; live prepare wires the real indexer.
    seen: dict = {}
    monkeypatch.setattr(trial, "prepare_trial", lambda *a, **kw: seen.update(kw))
    assert trial.main(["prepare", str(tmp_path / "live"), "--model", "m", "--live"]) == 0
    assert seen["indexer"] is trial.codegraph_indexer
    assert trial.main(["prepare", str(tmp_path / "smoke"), "--model", "m"]) == 0
    assert seen["indexer"] is None
    monkeypatch.undo()

    # A missing CLI fails prepare and leaves the root preparable again.
    monkeypatch.setattr(trial.shutil, "which", lambda name: None)
    broken = tmp_path / "broken"
    with pytest.raises(trial.TrialError, match="codegraph CLI is not on PATH"):
        trial.prepare_trial(
            broken, trial.Controls(model="m"), indexer=trial.codegraph_indexer
        )
    assert not (broken / "manifest.json").exists()
    assert not (broken / "snapshots").exists()
    monkeypatch.undo()
    assert trial.prepare_trial(broken, trial.Controls(model="m"))["snapshots"]


def test_index_not_in_digest(tmp_path: Path) -> None:
    calls: list[Path] = []
    snap = trial.build_queue(
        "independent", tmp_path / "snap", indexer=_fake_indexer(calls)
    )
    repo = tmp_path / "snap" / "repo"
    tracked = trial._git("ls-files", cwd=repo).split()
    assert tracked and not any(p.startswith(".codegraph") for p in tracked)
    assert trial._git("status", "--porcelain", cwd=repo) == ""
    assert ".codegraph/" in (repo / ".git" / "info" / "exclude").read_text()

    # The index may change as it syncs without moving the digest.
    (repo / ".codegraph" / "codegraph.db").write_bytes(b"index v2")
    (repo / ".codegraph" / "wal").write_text("more")
    assert trial.tree_digest(tmp_path / "snap") == snap.digest
    copy = trial.restore(snap, tmp_path / "copy")
    assert (copy / "repo" / ".codegraph" / "wal").is_file()

    # Anything outside the index still moves it.
    (repo / "README.md").write_text("drift\n")
    assert trial.tree_digest(tmp_path / "snap") != snap.digest


def _is_devnull(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "DEVNULL"
        and isinstance(node.value, ast.Name)
        and node.value.id == "subprocess"
    )


def test_subprocess_stdin() -> None:
    tree = ast.parse(_SCRIPT.read_text())
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    ]
    assert len(calls) >= 4
    for call in calls:
        stdin = [kw.value for kw in call.keywords if kw.arg == "stdin"]
        assert stdin and _is_devnull(stdin[0]), f"line {call.lineno} lacks stdin=DEVNULL"


class _Flaky:
    """Fails with each scripted outcome in turn, then lands like the fake executor."""

    evidence = trial.SMOKE

    def __init__(self, queue: str, failures: list) -> None:
        self.inner = _fake(queue)
        self.failures = list(failures)

    def run(self, cell, workdir, controls):
        if self.failures:
            return self.failures.pop(0)
        return self.inner.run(cell, workdir, controls)

    def closed(self, workdir):
        return self.inner.closed(workdir)


def test_failed_cell_retryable(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "trial"
    _prepare(root)
    cell = "independent.j2.r1"
    cell_root = root / "cells" / cell
    flaky = _Flaky("independent", [
        trial.Outcome(exit_code=1),
        trial.Outcome(exit_code=-1, timed_out=True),
    ])

    with pytest.raises(trial.TrialError, match="grind exited 1"):
        trial.run_trial(root, cell, flaky)
    assert not (cell_root / "result.json").exists()
    assert not (cell_root / "work").exists()
    first = json.loads((cell_root / "failed-1.json").read_text())
    assert first["exit_code"] == 1 and first["reason"] == "grind exited 1"
    assert (cell_root / "failed-1").is_dir()

    assert trial.main(["status", str(root)]) == 0
    states = dict(line.split("\t") for line in capsys.readouterr().out.splitlines())
    assert states[cell] == "failed"
    assert states["shared.j1.r1"] == "pending"

    with pytest.raises(trial.TrialError, match="timed out"):
        trial.run_trial(root, cell, flaky)
    second = json.loads((cell_root / "failed-2.json").read_text())
    assert second["timed_out"] is True
    assert first == json.loads((cell_root / "failed-1.json").read_text())

    result = trial.run_trial(root, cell, flaky)
    assert result["audit"]["safe"] is True
    assert result["interrupted_attempts"] == 0
    assert trial.cell_state(root, cell) == "done"

    # The command line exits nonzero on a failed cell.
    def failing(self, cell, workdir, controls):
        return trial.Outcome(exit_code=2)

    monkeypatch.setattr(trial.FakeExecutor, "run", failing)
    assert trial.main(["run", str(root), "--cell", "shared.j1.r1"]) == 1
    assert "grind exited 2" in capsys.readouterr().err
    assert trial.cell_state(root, "shared.j1.r1") == "failed"


def test_seeded_source(tmp_path: Path) -> None:
    manifest = _prepare(tmp_path / "trial")
    for queue in trial.QUEUES:
        repo = Path(manifest["snapshots"][queue]["path"]) / "repo"
        text = (repo / trial.LINES_MODULE).read_text()
        assert text == trial.lines_module(queue)
        assert (repo / "trial_lib" / "__init__.py").read_text() == ""
        tree = ast.parse(text)
        assert not any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(tree))
        namespace: dict = {}
        exec(compile(tree, trial.LINES_MODULE, "exec"), namespace)
        issues = trial.queue_fixture(queue)
        assert set(namespace["LINES"]) == {issue.key for issue in issues}
        for issue in issues:
            assert namespace[trial.LINES_SYMBOL](issue.key) == issue.edits[0].line
        # The module is in the seed commit and never an owned path.
        tracked = trial._git("ls-files", cwd=repo).split()
        assert trial.LINES_MODULE in tracked
        assert all(trial.LINES_MODULE not in issue.owned for issue in issues)


def test_bead_names_symbol() -> None:
    for queue in trial.QUEUES:
        for issue in trial.queue_fixture(queue):
            packet = issue.packet()
            assert validate_issue(packet).ready, validate_issue(packet).diagnostic()
            locations = packet["design"].split("## Concrete locations", 1)[1]
            locations = locations.split("## ", 1)[0]
            assert trial.LINES_MODULE in locations
            assert trial.LINES_SYMBOL in locations
            context = packet["description"].split("## Behavioral context", 1)[1]
            assert trial.LINES_MODULE in context and trial.LINES_SYMBOL in context
            assert f"## Scope\n\nEdit only {', '.join(issue.owned)}." in packet["design"]
            assert f"- AC-1 `{issue.check_command()}`" in packet["acceptance_criteria"]
            steps = packet["design"].split("## Ordered steps\n\n", 1)[1].split("\n\n", 1)[0]
            assert steps.startswith("1. ") and trial.LINES_MODULE not in steps


def test_scope_declarations() -> None:
    writes = {
        queue: {issue.key: issue.scope()["writes"] for issue in trial.queue_fixture(queue)}
        for queue in trial.QUEUES
    }
    for queue in trial.QUEUES:
        for issue in trial.queue_fixture(queue):
            scope = issue.scope()
            assert scope == {
                "writes": list(issue.owned), "changes": [], "uses": [], "exclusive": []
            }
            assert {e.path for e in issue.edits} <= set(scope["writes"])

    independent = [set(w) for w in writes["independent"].values()]
    assert len(independent) == 4
    for n, left in enumerate(independent):
        for right in independent[n + 1:]:
            assert not left & right

    ledger = "shared/ledger.txt"
    shared = writes["shared"]
    assert {k for k, w in shared.items() if ledger in w} == {"trial-s1", "trial-s2", "trial-s4"}
    assert shared["trial-s3"] == ["shared/side.txt"]
    contract = "conflict/contract.txt"
    conflicting = writes["conflicting"]
    assert {k for k, w in conflicting.items() if contract in w} == {"trial-c1", "trial-c2"}
    assert conflicting["trial-c3"] == ["conflict/notes.txt"]


def test_scope_attached_after_filing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple] = []

    def filer(repo: Path, packet: dict) -> str:
        events.append(("file", packet["id"]))
        return trial.json_filer(repo, packet)

    def scoper(repo: Path, issue_id: str, declared: dict) -> None:
        assert (repo / declared["writes"][0]).is_file()
        events.append(("scope", issue_id, tuple(declared["writes"])))

    manifest = trial.prepare_trial(
        tmp_path / "trial", trial.Controls(model="m"), filer=filer, scoper=scoper
    )
    for queue in trial.QUEUES:
        issues = trial.queue_fixture(queue)
        mine = [e for e in events if e[1] in {i.key for i in issues}]
        # Every bead and its edges exist before the first scope is sealed.
        assert [e[0] for e in mine] == ["file"] * len(issues) + ["scope"] * len(issues)
        assert mine[len(issues):] == [("scope", i.key, i.owned) for i in issues]
        assert manifest["snapshots"][queue]["issues"] == [i.key for i in issues]

    # Live prepare wires the real scoper; smoke prepare attaches nothing.
    seen: dict = {}
    monkeypatch.setattr(trial, "prepare_trial", lambda *a, **kw: seen.update(kw))
    assert trial.main(["prepare", str(tmp_path / "live"), "--model", "m", "--live"]) == 0
    assert seen["scoper"] is trial.bd_scoper and seen["filer"] is trial.bd_filer
    assert trial.main(["prepare", str(tmp_path / "smoke"), "--model", "m"]) == 0
    assert seen["scoper"] is None


def test_scope_refusal_fails_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ortus.core.parallel import scope as scope_module

    calls: list[tuple] = []

    def attach(repo, issue_id, declared):
        calls.append((issue_id, dict(declared)))
        if issue_id == "trial-i2":
            raise scope_module.ScopeAttachError("forecast is invalid; nothing was written")
        return declared

    monkeypatch.setattr(scope_module, "attach_scope", attach)
    trial.bd_scoper(tmp_path, "trial-i1", {"writes": ["a"], "changes": [], "uses": [], "exclusive": []})
    assert calls == [("trial-i1", {"writes": ["a"], "changes": [], "uses": [], "exclusive": []})]

    root = tmp_path / "trial"
    with pytest.raises(trial.TrialError, match="scope for trial-i2 refused"):
        trial.prepare_trial(root, trial.Controls(model="m"), scoper=trial.bd_scoper)
    assert not (root / "manifest.json").exists()
    assert not (root / "snapshots").exists()


def test_c1_c2_line_edits_both_hold() -> None:
    contract = "conflict/contract.txt"
    issues = {issue.key: issue for issue in trial.queue_fixture("conflicting")}
    lines = {"trial-c1": "colour = red", "trial-c2": "shade = blue"}
    for key, line in lines.items():
        issue = issues[key]
        assert issue.owned == (contract,)
        assert issue.edits == (trial.Edit(contract, line),)
        assert not issue.edits[0].exact
        assert issue.check_command() == f"grep -qxF '{line}' {contract}"
        packet = issue.packet()
        assert validate_issue(packet).ready, validate_issue(packet).diagnostic()
        assert f"1. Append one line to {contract}: `{line}`." in packet["design"]
    for issue in issues.values():
        packet = issue.packet()
        assert trial.KEEP_LANDED_LINES in packet["design"]
        assert "supersedes" not in json.dumps(packet)

    # c2 appends after c1 on the seeded empty file; both edits then hold.
    final = ""
    for key in ("trial-c1", "trial-c2"):
        final = issues[key].edits[0].apply(final)
    assert final == "colour = red\nshade = blue\n"
    for key in lines:
        assert all(edit.holds(final) for edit in issues[key].edits)
