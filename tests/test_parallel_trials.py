"""Matched-queue release trial runner (scripts/parallel_trial.py).

Hermetic: every trial here is a smoke trial on the fake executor, with a JSON
tracker beside each queue and local bare origins. Nothing authenticates.
"""

from __future__ import annotations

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
    assert {p["issue"] for p in conflicting["publications"]} == {"trial-c1", "trial-c3"}

    lost = trial.run_trial(root, "shared.j2.r1", _fake("shared", "lost_edit"))
    assert "trial-s1" in lost["audit"]["lost_edits"]
    assert lost["audit"]["safe"] is False

    dup = trial.run_trial(root, "independent.j2.r1", _fake("independent", "duplicate"))
    assert dup["audit"]["duplicate_publications"] == ["trial-i1"]

    false = trial.run_trial(root, "conflicting.j2.r1", _fake("conflicting", "false_close"))
    assert false["audit"]["false_closures"] == ["trial-c2"]

    stray = trial.run_trial(root, "independent.j4.r1", _fake("independent", "unauthorized"))
    assert stray["audit"]["unauthorized_writes"] == ["trial-i1:README.md"]

    for result in (lost, dup, false, stray):
        assert result["audit"]["safe"] is False
        assert result["evidence"] == trial.SMOKE

    with pytest.raises(ValueError):
        _fake("independent", "unknown_fault")
