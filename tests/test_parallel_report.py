"""Release report statistics and verdict (scripts/parallel_report.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.fast

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "parallel_report.py"
_spec = importlib.util.spec_from_file_location("parallel_report", _SCRIPT)
report = importlib.util.module_from_spec(_spec)
sys.modules["parallel_report"] = report
_spec.loader.exec_module(report)

CONTROLS = {"model": "pinned", "backend": "claude", "verification": "full"}
# Elapsed seconds per (queue, jobs), one value per repetition.
ELAPSED = {
    ("independent", 1): (3600.0, 1800.0, 7200.0),
    ("independent", 2): (1800.0, 1200.0, 3600.0),
    ("independent", 4): (900.0, 1200.0, 1800.0),
    ("shared", 1): (3600.0, 3600.0, 3600.0),
    ("shared", 2): (4800.0, 4800.0, 4800.0),
    ("shared", 4): (3600.0, 3600.0, 3600.0),
    ("conflicting", 1): (3600.0, 3600.0, 3600.0),
    ("conflicting", 2): (7200.0, 7200.0, 7200.0),
    ("conflicting", 4): (3600.0, 3600.0, 3600.0),
}


def _cell(queue: str, jobs: int, rep: int, elapsed: float, **overrides) -> dict:
    keys = [f"trial-{queue[0]}{n}" for n in range(1, 5)]
    result = {
        "cell_id": f"{queue}.j{jobs}.r{rep}",
        "evidence": "release",
        "queue": queue,
        "jobs": jobs,
        "repetition": rep,
        "controls": CONTROLS,
        "elapsed_seconds": elapsed,
        "synced": True,
        "outcome": {"exit_code": 0, "cost_usd": 2.0, "retries": 0, "checks": 4},
        "publications": [{"issue": k, "commit": f"sha-{k}"} for k in keys],
        "audit": {
            "lost_edits": [], "duplicate_publications": [],
            "false_closures": [], "unauthorized_writes": [], "safe": True,
        },
    }
    result.update(overrides)
    return result


def _results(**patch) -> list[dict]:
    return [
        _cell(q, j, rep + 1, t, **patch.get(f"{q}.j{j}.r{rep + 1}", {}))
        for (q, j), times in ELAPSED.items()
        for rep, t in enumerate(times)
    ]


def test_statistics() -> None:
    _, verdict = report.render_report(_results())
    group = verdict["groups"]["independent.j1"]
    # 4 integrations over 3600, 1800, 7200 seconds -> 4, 8, 2 per hour.
    assert group["throughput"] == {"median": 4.0, "low": 2.0, "high": 8.0, "undefined": 0}
    assert group["integrations"] == 12
    assert group["total_cost_usd"] == 6.0
    assert group["cost_per_integration_usd"] == pytest.approx(0.5)
    assert verdict["groups"]["independent.j2"]["throughput"]["median"] == 8.0
    assert verdict["speedups"]["independent"]["j2"] == 2.0

    # A recovered commit republished for the same issue counts once.
    recovered = _cell("independent", 1, 1, 3600.0)
    recovered["publications"].append({"issue": "trial-i1", "commit": "sha-again"})
    assert report.throughput(recovered) == 4.0

    # A zero denominator is undefined, not zero; unknown cost is not fabricated.
    zero = _results(**{
        "independent.j4.r1": {"elapsed_seconds": 0.0},
        "shared.j1.r1": {"outcome": {"exit_code": 0, "cost_usd": None}},
        "conflicting.j1.r1": {"publications": []},
        "conflicting.j1.r2": {"publications": []},
        "conflicting.j1.r3": {"publications": []},
    })
    _, verdict = report.render_report(zero)
    assert verdict["groups"]["independent.j4"]["throughput"]["undefined"] == 1
    assert verdict["groups"]["shared.j1"]["total_cost_usd"] is None
    assert verdict["groups"]["shared.j1"]["cost_per_integration_usd"] is None
    assert verdict["groups"]["conflicting.j1"]["cost_per_integration_usd"] is None
    assert verdict["speedups"]["conflicting"]["j2"] is None


def test_verdict(tmp_path: Path) -> None:
    text, verdict = report.render_report(_results())
    assert verdict["passed"], verdict["reasons"]
    assert "**Verdict: PASS**" in text

    for field in report.SAFETY_FIELDS:
        audit = {name: [] for name in report.SAFETY_FIELDS}
        audit[field] = ["trial-i1"]
        _, bad = report.render_report(_results(**{"shared.j2.r2": {"audit": audit}}))
        assert not bad["passed"]
        assert bad["safety"][field] == 1

    missing = [r for r in _results() if r["cell_id"] != "conflicting.j4.r3"]
    _, bad = report.render_report(missing)
    assert not bad["passed"]
    assert any("conflicting.j4" in reason for reason in bad["reasons"])

    _, bad = report.render_report(
        _results(**{
            f"independent.j2.r{n}": {"elapsed_seconds": 7200.0} for n in (1, 2, 3)
        })
    )
    assert not bad["passed"]
    assert any("independent two-job" in reason for reason in bad["reasons"])

    _, bad = report.render_report(_results(**{"shared.j1.r1": {"evidence": "smoke"}}))
    assert not bad["passed"]
    _, bad = report.render_report(
        _results(**{"shared.j1.r1": {"controls": {**CONTROLS, "model": "other"}}})
    )
    assert not bad["passed"]

    # A smoke trial cannot pass, and the report is still written.
    (tmp_path / "manifest.json").write_text(json.dumps({
        "schema": 1, "evidence": "smoke", "controls": CONTROLS,
        "snapshots": {}, "cells": [],
    }))
    verdict = report.write_report(tmp_path)
    assert not verdict["passed"]
    assert "FAIL" in (tmp_path / "report.md").read_text()
    assert json.loads((tmp_path / "verdict.json").read_text())["passed"] is False


def test_slowdowns() -> None:
    results = _results(**{
        "shared.j2.r1": {"outcome": {
            "exit_code": 0, "cost_usd": 1.0, "delays": 3, "forecast_overlaps": 2,
            "observed_conflicts": 1,
        }},
    })
    text, verdict = report.render_report(results)
    slow = {(s["queue"], s["jobs"]): s["speedup"] for s in verdict["slowdowns"]}
    assert slow[("shared", "j2")] == pytest.approx(0.75)
    assert slow[("conflicting", "j2")] == pytest.approx(0.5)
    assert ("independent", "j2") not in slow
    assert "mixed j2: speedup 0.750" in text
    assert "conflicting j2: speedup 0.500" in text
    assert "## Predicted versus observed" in text
    # Only one of three runs recorded the counts, so the group total is missing.
    shared = verdict["groups"]["shared.j2"]
    assert shared["delays"] is None and shared["observed_conflicts"] is None
    assert "not measured" in text

    all_runs = _results(**{
        f"conflicting.j4.r{n}": {"outcome": {
            "exit_code": 0, "cost_usd": 1.0, "delays": 2, "forecast_overlaps": 3,
            "observed_conflicts": 1,
        }}
        for n in (1, 2, 3)
    })
    text, verdict = report.render_report(all_runs)
    group = verdict["groups"]["conflicting.j4"]
    assert (group["delays"], group["forecast_overlaps"], group["observed_conflicts"]) == (6, 9, 3)
    assert "| conflicting | 4 | 6 | 9 | 3 |" in text
