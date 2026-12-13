#!/usr/bin/env python3
"""Release report for a matched-queue parallel grind trial.

Reads the finished cell results that ``scripts/parallel_trial.py`` recorded,
aggregates the nine queue × jobs groups, and writes a Markdown report plus a
machine-readable verdict. Every group is reported, slowdowns included, and
the report is written even when the verdict fails.

Throughput for one run is ``3600 × unique confirmed issue IDs ÷ full elapsed
seconds``: an issue whose commit was recovered and republished still counts
once, and a failed run keeps its full elapsed time in the denominator. A zero
denominator is undefined, never zero or infinite.

    python scripts/parallel_report.py TRIAL_DIR [--out DIR]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

QUEUES = ("independent", "shared", "conflicting")
QUEUE_LABELS = {"independent": "independent", "shared": "mixed", "conflicting": "conflicting"}
JOB_COUNTS = (1, 2, 4)
MIN_RUNS = 3
RELEASE = "release"
SAFETY_FIELDS = (
    "lost_edits", "duplicate_publications", "false_closures", "unauthorized_writes",
)
# Measurements an executor may or may not record; absent ones are reported as
# missing rather than guessed.
OPTIONAL_COUNTS = (
    "delays", "forecast_overlaps", "observed_conflicts", "failed_checks",
    "regressions", "parked", "pending",
)


@dataclass(frozen=True)
class Spread:
    """Median and range of a sample; ``None`` everywhere when it is empty."""

    median: float | None
    low: float | None
    high: float | None
    undefined: int = 0

    @classmethod
    def of(cls, values: Iterable[float | None]) -> "Spread":
        values = list(values)
        known = [v for v in values if v is not None]
        undefined = len(values) - len(known)
        if not known:
            return cls(None, None, None, undefined)
        return cls(statistics.median(known), min(known), max(known), undefined)


@dataclass
class Group:
    queue: str
    jobs: int
    runs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.queue}.j{self.jobs}"


def confirmed_issues(result: Mapping[str, Any]) -> set[str]:
    """Distinct issue IDs with a published receipt; recovered commits count once."""

    return {str(r["issue"]) for r in result.get("publications", []) if r.get("issue")}


def throughput(result: Mapping[str, Any]) -> float | None:
    """Integrations per full wall-clock hour, or ``None`` on a zero denominator."""

    elapsed = float(result.get("elapsed_seconds") or 0.0)
    if elapsed <= 0:
        return None
    return 3600.0 * len(confirmed_issues(result)) / elapsed


def _safety(result: Mapping[str, Any]) -> dict[str, int]:
    audit = result.get("audit") or {}
    return {name: len(audit.get(name) or ()) for name in SAFETY_FIELDS}


def _optional(result: Mapping[str, Any], name: str) -> int | None:
    value = (result.get("outcome") or {}).get(name)
    return None if value is None else int(value)


def _sum_or_none(values: Iterable[int | None]) -> int | None:
    values = list(values)
    if not values or any(v is None for v in values):
        return None
    return sum(v for v in values if v is not None)


def group_stats(group: Group) -> dict[str, Any]:
    """Every number the report shows for one queue × jobs group."""

    runs = group.runs
    integrations = sum(len(confirmed_issues(r)) for r in runs)
    costs = [(r.get("outcome") or {}).get("cost_usd") for r in runs]
    total_cost = (
        None if not runs or any(c is None for c in costs) else float(sum(costs))
    )
    cost_per = (
        None if total_cost is None or integrations == 0 else total_cost / integrations
    )
    safety = {name: 0 for name in SAFETY_FIELDS}
    for r in runs:
        for name, count in _safety(r).items():
            safety[name] += count
    outcome = [r.get("outcome") or {} for r in runs]
    stats: dict[str, Any] = {
        "queue": group.queue,
        "jobs": group.jobs,
        "runs": len(runs),
        "throughput": Spread.of(throughput(r) for r in runs).__dict__,
        "elapsed_seconds": Spread.of(float(r.get("elapsed_seconds") or 0.0) for r in runs).__dict__,
        "integrations": integrations,
        "total_cost_usd": total_cost,
        "cost_per_integration_usd": cost_per,
        "retries": sum(int(o.get("retries") or 0) for o in outcome),
        "checks": sum(int(o.get("checks") or 0) for o in outcome),
        "interventions": sum(int(o.get("interventions") or 0) for o in outcome),
        "failed_runs": sum(1 for o in outcome if o.get("exit_code") or o.get("timed_out")),
        "unsynced_runs": sum(1 for r in runs if not r.get("synced", False)),
        "safety": safety,
    }
    for name in OPTIONAL_COUNTS:
        stats[name] = _sum_or_none(_optional(r, name) for r in runs)
    return stats


def _speedup(base: float | None, other: float | None) -> float | None:
    if base is None or other is None or base == 0:
        return None
    return other / base


def evaluate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate cell results into groups, slowdowns and a release verdict."""

    reasons: list[str] = []
    groups = {(q, j): Group(q, j) for q in QUEUES for j in JOB_COUNTS}
    controls = {json.dumps(r.get("controls"), sort_keys=True) for r in results}
    if len(controls) > 1:
        reasons.append("controls differ across cells")
    seen: set[str] = set()
    for r in results:
        cell = str(r.get("cell_id"))
        if cell in seen:
            reasons.append(f"cell {cell} appears more than once")
            continue
        seen.add(cell)
        if r.get("evidence") != RELEASE:
            reasons.append(f"cell {cell} is {r.get('evidence')!r} evidence, not release")
        if "audit" not in r or "publications" not in r:
            reasons.append(f"cell {cell} carries no Git/tracker oracle result")
        key = (r.get("queue"), r.get("jobs"))
        if key not in groups:
            reasons.append(f"cell {cell} belongs to no known group")
            continue
        groups[key].runs.append(dict(r))

    stats: dict[str, dict[str, Any]] = {}
    for (queue, jobs), group in groups.items():
        distinct = {r.get("repetition") for r in group.runs}
        if len(distinct) < MIN_RUNS:
            reasons.append(
                f"group {group.key} has {len(distinct)} distinct matched runs, "
                f"{MIN_RUNS} required"
            )
        stats[group.key] = group_stats(group)

    totals = {name: 0 for name in SAFETY_FIELDS}
    for s in stats.values():
        for name, count in s["safety"].items():
            totals[name] += count
    for name, count in totals.items():
        if count:
            reasons.append(f"{count} {name.replace('_', ' ')}")

    speedups: dict[str, dict[str, float | None]] = {}
    for queue in QUEUES:
        base = stats[f"{queue}.j1"]["throughput"]["median"]
        speedups[queue] = {
            f"j{jobs}": _speedup(base, stats[f"{queue}.j{jobs}"]["throughput"]["median"])
            for jobs in JOB_COUNTS
            if jobs != 1
        }
    independent = speedups["independent"]["j2"]
    if independent is None:
        reasons.append("independent two-job speedup is undefined")
    elif independent <= 1.0:
        reasons.append(
            f"independent two-job median speedup {independent:.3f} is not above 1"
        )
    slowdowns = [
        {"queue": queue, "jobs": label, "speedup": value}
        for queue, by_jobs in speedups.items()
        for label, value in by_jobs.items()
        if value is not None and value < 1.0
    ]
    return {
        "schema": 1,
        "passed": not reasons,
        "reasons": reasons,
        "safety": totals,
        "groups": stats,
        "speedups": speedups,
        "slowdowns": slowdowns,
    }


def _fmt(value: float | int | None, spec: str = ".2f") -> str:
    if value is None:
        return "undefined"
    return format(value, spec)


def _measured(value: int | None) -> str:
    return "not measured" if value is None else str(value)


def render_report(results: Sequence[Mapping[str, Any]]) -> tuple[str, dict[str, Any]]:
    """The Markdown release report and its verdict for a set of cell results."""

    verdict = evaluate(results)
    groups = verdict["groups"]
    lines = [
        "# Parallel grind release report",
        "",
        f"**Verdict: {'PASS' if verdict['passed'] else 'FAIL'}**",
        "",
    ]
    if verdict["reasons"]:
        lines += ["Reasons:", ""] + [f"- {reason}" for reason in verdict["reasons"]] + [""]
    lines += [
        "## Throughput",
        "",
        "Integrations per full wall-clock hour (unique confirmed issue IDs).",
        "",
        "| Queue | Jobs | Runs | Median | Min | Max | Undefined | Speedup vs j1 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for queue in QUEUES:
        for jobs in JOB_COUNTS:
            s = groups[f"{queue}.j{jobs}"]
            t = s["throughput"]
            speed = "—" if jobs == 1 else _fmt(verdict["speedups"][queue][f"j{jobs}"], ".3f")
            lines.append(
                f"| {QUEUE_LABELS[queue]} | {jobs} | {s['runs']} | {_fmt(t['median'])} "
                f"| {_fmt(t['low'])} | {_fmt(t['high'])} | {t['undefined']} | {speed} |"
            )
    lines += ["", "## Slowdowns", ""]
    if verdict["slowdowns"]:
        lines += [
            f"- {QUEUE_LABELS[s['queue']]} {s['jobs']}: speedup {s['speedup']:.3f}"
            for s in verdict["slowdowns"]
        ]
    else:
        lines.append("- none observed")
    lines += [
        "",
        "## Cost",
        "",
        "| Queue | Jobs | Integrations | Total USD | USD per integration |",
        "|---|---|---|---|---|",
    ]
    for queue in QUEUES:
        for jobs in JOB_COUNTS:
            s = groups[f"{queue}.j{jobs}"]
            lines.append(
                f"| {QUEUE_LABELS[queue]} | {jobs} | {s['integrations']} "
                f"| {_fmt(s['total_cost_usd'], '.4f')} "
                f"| {_fmt(s['cost_per_integration_usd'], '.4f')} |"
            )
    lines += [
        "",
        "## Predicted versus observed",
        "",
        "Delays are predicted overlaps the scheduler held back; they are not failures.",
        "",
        "| Queue | Jobs | Delays | Forecast overlaps | Observed conflicts "
        "| Retries | Failed checks | Interventions | Regressions | Parked | Pending "
        "| Failed runs |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for queue in QUEUES:
        for jobs in JOB_COUNTS:
            s = groups[f"{queue}.j{jobs}"]
            lines.append(
                f"| {QUEUE_LABELS[queue]} | {jobs} | {_measured(s['delays'])} "
                f"| {_measured(s['forecast_overlaps'])} | {_measured(s['observed_conflicts'])} "
                f"| {s['retries']} | {_measured(s['failed_checks'])} | {s['interventions']} "
                f"| {_measured(s['regressions'])} | {_measured(s['parked'])} "
                f"| {_measured(s['pending'])} | {s['failed_runs']} |"
            )
    lines += [
        "",
        "## Safety",
        "",
        *[
            f"- {name.replace('_', ' ')}: {count}"
            for name, count in verdict["safety"].items()
        ],
        "",
    ]
    return "\n".join(lines), verdict


def _load_trial_module() -> Any:
    path = Path(__file__).resolve().with_name("parallel_trial.py")
    spec = importlib.util.spec_from_file_location("parallel_trial", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("parallel_trial", module)
    spec.loader.exec_module(module)
    return module


def write_report(root: Path, out: Path | None = None) -> dict[str, Any]:
    """Load the trial's release results, then write report.md and verdict.json."""

    trial = _load_trial_module()
    reasons: list[str] = []
    try:
        results = trial.release_results(root)
    except trial.TrialError as exc:
        results, reasons = [], [str(exc)]
    report, verdict = render_report(results)
    if reasons:
        verdict["passed"] = False
        verdict["reasons"] = reasons + verdict["reasons"]
        report = report.replace("**Verdict: PASS**", "**Verdict: FAIL**")
        report += "\n## Evidence errors\n\n" + "".join(f"- {r}\n" for r in reasons)
    out = out or root
    out.mkdir(parents=True, exist_ok=True)
    for name, text in (
        ("report.md", report),
        ("verdict.json", json.dumps(verdict, indent=2, sort_keys=True) + "\n"),
    ):
        tmp = out / f"{name}.tmp"
        tmp.write_text(text)
        os.replace(tmp, out / name)
    return verdict


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    verdict = write_report(args.root, args.out)
    print("PASS" if verdict["passed"] else "FAIL")
    for reason in verdict["reasons"]:
        print(f"  {reason}", file=sys.stderr)
    return 0 if verdict["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
