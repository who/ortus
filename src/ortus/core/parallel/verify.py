"""Verify one prepared combined commit before anything may publish it.

A worker's passing checks describe its own base. Once preparation applies the
candidate onto a newer integration head, those results say nothing about the
combined tree, so this module runs the work spec's criterion checks, its
declared targeted tests and the affected-module expansion of ``docs/testing.md``
against the exact combined commit.

Every command runs under a confinement — by default an offline
``WorkerSandbox`` around a disposable, independent clone inside the attempt's
runtime directory — and under the caller's ``SuiteLease``. Nothing here runs
candidate code directly on the host, downgrades the verification mode, or
reaches the network suites.

The verdict is typed:

- ``passed``: every selected command passed on the combined commit, and the
  integration branch and its remote still point at the commit's parent.
- ``failed``: a command genuinely failed on the combined tree.
- ``infrastructure``: the verification itself could not be trusted — missing
  packets or programs, an unprepared environment, a timeout, an unusable
  suite exit. Fail closed, and blame no candidate.
- ``stale``: the integration head moved while verifying. The verdict is void
  and preparation plus every check must run again; this costs no retry.
- ``incompatible``: a prototype run cannot verify a combined commit.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from ortus.core import readiness
from ortus.core.checks import (
    DEFAULT_TIMEOUT_SECONDS,
    VERDICT_PASS,
    VERDICT_TIMEOUT,
    CheckRunResult,
    Confinement,
    _execute,
    _materialize_tree,
    check_programs,
    parse_criterion_checks,
    run_checks,
)
from ortus.core.codegraph import CodeGraphMode, CodeGraphProbe
from ortus.core.config import VERIFICATION_FULL, VERIFICATION_PROTOTYPE
from ortus.core.git import GitClient
from ortus.core.parallel.budget import SuiteLease
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.isolation import IsolationError, WorkerSandbox
from ortus.core.parallel.prepare import (
    _COMBINED_REF,
    PreparedCandidate,
    _names,
    _origin_url,
    _run,
    _Stop,
)
from ortus.core.parallel.state import StateError, _canonical
from ortus.core.parallel.workspace import AttemptWorkspace

Verdict = Literal["passed", "failed", "infrastructure", "stale", "incompatible"]

#: The fresh-verifier flags of ``docs/testing.md``; selection never narrows them.
SUITE_FLAGS = ("-n", "auto", "--test-timeout=180")
#: Shared core or prompts expand to the whole hermetic group.
SHARED_EXPRESSION = "fast or integration"
_SHARED_ROOTS = ("src/ortus/core/", "src/ortus/prompts/")
_TARGETED_HEADING = readiness._section("targeted_tests").heading
#: pytest's "tests failed" exit. Anything else non-zero indicts the run itself.
_PYTEST_FAILED = 1
#: The shell's "command not found": a missing tool, never a verdict on code.
_NOT_FOUND = 127
#: Where WorkerSandbox mounts the host tools it lends a confined process.
_SANDBOX_BIN = "/run/ortus/bin"
_OUTPUT_LIMIT = 4_000


@dataclass(frozen=True)
class SuiteRun:
    """One targeted or affected test command run on the combined tree."""

    label: Literal["targeted", "affected"]
    command: str
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    output: str


@dataclass(frozen=True)
class CombinedVerification:
    """Durable, typed evidence of one combined-commit verification."""

    verdict: Verdict
    reason: str
    combined_oid: str
    parent_oid: str
    tree_oid: str
    head_oid: str = ""
    commands: tuple[str, ...] = ()
    criteria: CheckRunResult | None = None
    suites: tuple[SuiteRun, ...] = ()
    evidence: Path | None = None

    @property
    def passed(self) -> bool:
        return self.verdict == "passed"

    def record(self) -> dict[str, object]:
        criteria = self.criteria
        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "combined_oid": self.combined_oid,
            "parent_oid": self.parent_oid,
            "tree_oid": self.tree_oid,
            "head_oid": self.head_oid,
            "commands": list(self.commands),
            "criteria": None
            if criteria is None
            else {
                "environment": None
                if criteria.environment is None
                else criteria.environment.reason,
                "packet_failures": [f.message for f in criteria.packet_failures],
                "results": [
                    {
                        "criterion_id": r.criterion_id,
                        "command": r.command,
                        "kind": r.kind,
                        "verdict": r.verdict,
                        "exit_code": r.exit_code,
                        "base_exit_code": r.base_exit_code,
                        "output": r.output,
                    }
                    for r in criteria.results
                ],
            },
            "suites": [
                {
                    "label": s.label,
                    "command": s.command,
                    "exit_code": s.exit_code,
                    "timed_out": s.timed_out,
                    "output": s.output,
                }
                for s in self.suites
            ],
        }


def affected_commands(
    tree: Path, paths: Iterable[str], *, pytest: str = "uv run pytest"
) -> tuple[str, ...]:
    """The verifier expansion of ``docs/testing.md`` for these changed paths.

    Shared core or prompts select the whole ``fast or integration`` group,
    which subsumes every narrower selection. Otherwise a command module maps
    to its ``tests/test_<verb>.py`` and a changed test module selects itself,
    each only when the combined tree has it. Every selection keeps the full
    fresh-verifier flags.
    """
    paths = sorted(set(paths))
    if any(path.startswith(_SHARED_ROOTS) for path in paths):
        expression = shlex.quote(SHARED_EXPRESSION)
        return (f"{pytest} -m {expression} {' '.join(SUITE_FLAGS)}",)
    modules: set[str] = set()
    for path in paths:
        name = Path(path).name
        if path.startswith("src/ortus/commands/") and name.endswith(".py"):
            candidate = f"tests/test_{Path(name).stem}.py"
        elif path.startswith("tests/") and name.startswith("test_"):
            candidate = path
        else:
            continue
        if name.endswith(".py") and (tree / candidate).is_file():
            modules.add(candidate)
    if not modules:
        return ()
    selected = " ".join(shlex.quote(module) for module in sorted(modules))
    return (f"{pytest} {selected} {' '.join(SUITE_FLAGS)}",)


def _ok(cwd: Path, *args: str) -> str:
    proc = _run(cwd, *args)
    if proc.returncode != 0:
        raise _Stop("stop", f"git {args[0]} failed: {proc.stderr.decode()[:400]}")
    return proc.stdout.decode().strip()


def _check_inputs(prepared: PreparedCandidate) -> None:
    """Refuse a combined commit that no longer matches what preparation pinned."""
    checkout = prepared.checkout
    manifest = checkout.parent / "manifest.json"
    try:
        recorded = json.loads(manifest.read_bytes())
    except (OSError, ValueError) as exc:
        raise _Stop("stop", f"unreadable combined manifest: {exc}") from exc
    if manifest.stat().st_mode & 0o222 or recorded != {
        "attempt_id": prepared.receipt.assignment.attempt_id,
        "candidate_oid": prepared.receipt.candidate_oid,
        "combined_oid": prepared.combined_oid,
        "parent_oid": prepared.parent_oid,
        "patch_sha256": prepared.patch_sha256,
        "paths": list(prepared.paths),
        "tree_oid": prepared.tree_oid,
        "verified": list(prepared.verified),
    }:
        raise _Stop("stop", "combined manifest differs from the prepared candidate")
    combined = prepared.combined_oid
    if (
        _ok(checkout, "rev-parse", "--verify", _COMBINED_REF) != combined
        or _ok(checkout, "rev-parse", "--verify", f"{combined}^{{tree}}")
        != prepared.tree_oid
        or _ok(checkout, "rev-parse", "--verify", f"{combined}^1")
        != prepared.parent_oid
    ):
        raise _Stop("stop", "combined commit differs from its manifest")
    listed = _run(
        checkout, "diff", "--name-only", "-z", "--no-renames",
        prepared.parent_oid, combined, "--",
    )
    if listed.returncode != 0 or _names(listed.stdout) != prepared.paths:
        raise _Stop("stop", "combined paths differ from the manifest")


def _independent_source(prepared: PreparedCandidate, target: Path) -> Path:
    """A clone that owns every object it needs, so a sandbox can read it whole.

    The prepared checkout borrows the primary object store, which a confined
    process cannot see; fetching over ``file://`` packs the combined history
    into the clone's own store instead.
    """
    _ok(target.parent, "init", "-q", "--template=", str(target))
    _ok(
        target,
        "fetch",
        "-q",
        "--no-tags",
        f"file://{prepared.checkout.resolve()}",
        f"+{_COMBINED_REF}:{_COMBINED_REF}",
    )
    if _ok(target, "rev-parse", "--verify", _COMBINED_REF) != prepared.combined_oid:
        raise _Stop("stop", "independent clone fetched another combined commit")
    return target


def _sandboxed(workspace: AttemptWorkspace) -> Confinement:
    """The offline worker profile, proven by its canary before any check runs."""
    sandbox = WorkerSandbox(workspace)
    prefix, env = sandbox._profile()
    asyncio.run(sandbox._check((prefix, env)))
    return Confinement(tuple(prefix), env)


def _unavailable(commands: Iterable[str], confinement: Confinement) -> list[str]:
    """Programs the confined PATH cannot start, counting tools the sandbox lends."""
    path = confinement.env.get("PATH", os.defpath)
    lent = _SANDBOX_BIN in path.split(os.pathsep)
    return sorted({
        program
        for command in commands
        for program in check_programs(command)
        if shutil.which(program, path=path) is None
        and not (lent and program == "uv" and shutil.which("uv"))
    })


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return _run(repo, "merge-base", "--is-ancestor", older, newer).returncode == 0


def _integration_head(
    repo: Path, branch: str, parent: str, objects: Path
) -> tuple[str, str]:
    """Reread the branch and its remote: (newest head, reason it moved or "").

    Ancestry is asked of ``objects``, the prepared checkout, because only it
    holds the fetched upstream history the parent may come from. An unknown
    remote tip cannot be an ancestor there, so it reads as moved.
    """
    git = GitClient(repo)
    local = git.branch_tip(branch)
    if not local:
        return "", f"missing integration branch {branch}"
    if not git.has_remote():
        moved = "" if local == parent else f"{branch} advanced to {local}"
        return local, moved
    url = _origin_url(git, repo)
    listed = _run(repo, "ls-remote", url, f"refs/heads/{branch}", network=True)
    if listed.returncode != 0 or not url:
        raise _Stop("stop", f"cannot reread origin {branch}")
    fields = listed.stdout.decode().split()
    remote = fields[0] if fields else ""
    if remote == parent and (local == parent or _is_ancestor(objects, local, parent)):
        return parent, ""
    if local == parent and remote and _is_ancestor(objects, remote, parent):
        return parent, ""
    newest = remote if remote and remote != parent else local
    return newest, f"{branch} moved from {parent} to {newest}"


def _suite_commands(
    acceptance_criteria: object, tree: Path, paths: Iterable[str], pytest: str
) -> tuple[tuple[Literal["targeted", "affected"], str], ...]:
    selected: list[tuple[Literal["targeted", "affected"], str]] = []
    section = readiness.section_text(acceptance_criteria, _TARGETED_HEADING)
    targeted = readiness.targeted_test_command(section) if section else None
    if targeted:
        selected.append(("targeted", targeted))
    for command in affected_commands(tree, paths, pytest=pytest):
        if command != targeted:
            selected.append(("affected", command))
    return tuple(selected)


def _classify(
    criteria: CheckRunResult | None, suites: tuple[SuiteRun, ...]
) -> tuple[Verdict, str]:
    if criteria is None:
        return "infrastructure", "criterion checks did not run"
    genuine = [
        r.criterion_id
        for r in criteria.results
        if r.verdict not in (VERDICT_PASS, VERDICT_TIMEOUT)
        and _NOT_FOUND not in (r.exit_code, r.base_exit_code)
    ]
    genuine += [s.command for s in suites if s.exit_code == _PYTEST_FAILED]
    if genuine:
        return "failed", "failed on the combined commit: " + ", ".join(genuine)
    if criteria.environment is not None:
        return "infrastructure", criteria.environment.reason
    if criteria.packet_failures or not criteria.results:
        return "infrastructure", "work spec has no runnable criterion checks"
    broken = [r.criterion_id for r in criteria.results if r.verdict != VERDICT_PASS]
    broken += [s.command for s in suites if s.timed_out or s.exit_code != 0]
    if broken:
        return "infrastructure", "unusable verification run: " + ", ".join(broken)
    return "passed", "criteria and affected tests passed on the combined commit"


def _write_evidence(result: CombinedVerification, root: Path) -> Path:
    """Persist the verdict beside the manifest, read-only, replacing atomically."""
    target = root / "verification.json"
    fd, temp = tempfile.mkstemp(dir=root, prefix=".verification-")
    with os.fdopen(fd, "wb") as stream:
        stream.write(_canonical(result.record()))
    os.chmod(temp, 0o400)
    os.replace(temp, target)
    return target


def verify_combined(
    claims: ClaimManager,
    run_id: str,
    prepared: PreparedCandidate,
    *,
    lease: SuiteLease,
    codegraph: CodeGraphProbe,
    mode: str = VERIFICATION_FULL,
    confinement: Confinement | None = None,
    pytest: str = "uv run pytest",
    sync_command: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> CombinedVerification:
    """Run criterion, targeted and affected checks on the exact combined commit.

    Call from ``SuiteBudget.run`` so the lease covers every command. Tagged
    criteria take their merge base against the combined commit's parent. The
    branch and remote are reread afterwards, and a moved head voids the
    verdict. The returned evidence is also written beside the prepared
    manifest.
    """
    fixed = dict(
        combined_oid=prepared.combined_oid,
        parent_oid=prepared.parent_oid,
        tree_oid=prepared.tree_oid,
    )
    if mode == VERIFICATION_PROTOTYPE:
        return CombinedVerification(
            "incompatible", "prototype verification cannot check a combined commit",
            **fixed,
        )
    if mode != VERIFICATION_FULL:
        return CombinedVerification(
            "infrastructure", f"unknown verification mode {mode!r}", **fixed
        )
    if codegraph.mode is CodeGraphMode.REQUIRED and not codegraph.available:
        return CombinedVerification(
            "infrastructure",
            f"CodeGraph required for the verifier: {codegraph.reason or 'unavailable'}",
            **fixed,
        )
    store = claims.store
    key = prepared.receipt.assignment.attempt_id
    workspace = AttemptWorkspace(store, key)
    scratch: Path | None = None
    criteria: CheckRunResult | None = None
    suites: list[SuiteRun] = []
    commands: tuple[str, ...] = ()
    try:
        try:
            run = store.load(run_id)
            spec = json.loads(run.owner(key).spec_json or "")
        except (StateError, ValueError) as exc:
            raise _Stop("stop", f"missing durable work spec: {exc}") from exc
        acceptance = spec.get("acceptance_criteria") if isinstance(spec, dict) else None
        checks, failures = parse_criterion_checks(acceptance)
        if failures or not checks:
            raise _Stop("stop", "work spec has no runnable criterion checks")
        _check_inputs(prepared)
        if confinement is None:
            confinement = _sandboxed(workspace)
        scratch = Path(tempfile.mkdtemp(prefix="verify-", dir=workspace.runtime))
        source = _independent_source(prepared, scratch / "source")
        selected = _suite_commands(acceptance, prepared.checkout, prepared.paths, pytest)
        commands = (*(c.command for c in checks), *(c for _, c in selected))
        missing = _unavailable(commands, confinement)
        if missing:
            raise _Stop("stop", "unavailable programs: " + ", ".join(missing))
        criteria = run_checks(
            source,
            acceptance,
            prepared.combined_oid,
            base_ref=prepared.parent_oid,
            timeout_seconds=timeout_seconds,
            sync_command=sync_command,
            scratch_root=scratch,
            spill_dir=scratch.parent / "spill",
            lease=lease,
            confinement=confinement,
        )
        if criteria.ok and selected:
            tree = scratch / "suites"
            env = lease.environment(confinement.env, scratch)
            failure = _materialize_tree(
                GitClient(source),
                prepared.combined_oid,
                tree,
                scratch / "suites.environment.log",
                sync_command=sync_command,
                timeout_seconds=timeout_seconds,
                output_limit=_OUTPUT_LIMIT,
                env=env,
                confinement=confinement,
            )
            if failure is not None:
                criteria = CheckRunResult(
                    ref=criteria.ref, results=criteria.results, environment=failure
                )
            else:
                for index, (label, command) in enumerate(selected):
                    outcome = _execute(
                        command,
                        tree,
                        scratch / f"suite-{index}.log",
                        timeout_seconds=timeout_seconds,
                        output_limit=_OUTPUT_LIMIT,
                        spill_dir=scratch.parent / "spill",
                        env=env,
                        confinement=confinement,
                    )
                    suites.append(
                        SuiteRun(
                            label,
                            command,
                            outcome.exit_code,
                            outcome.timed_out,
                            outcome.duration_seconds,
                            outcome.output,
                        )
                    )
        verdict, reason = _classify(criteria, tuple(suites))
        head, moved = _integration_head(
            store.repo, run.branch, prepared.parent_oid, prepared.checkout
        )
        if moved:
            verdict, reason = "stale", f"integration head moved: {moved}"
    except _Stop as stop:
        verdict, reason, head = "infrastructure", stop.result.reason, ""
    except (IsolationError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        verdict, reason, head = "infrastructure", f"verification failed: {exc}", ""
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    result = CombinedVerification(
        verdict,
        reason,
        head_oid=head,
        commands=commands,
        criteria=criteria,
        suites=tuple(suites),
        **fixed,
    )
    try:
        evidence = _write_evidence(result, prepared.checkout.parent)
    except OSError as exc:
        return CombinedVerification(
            "infrastructure", f"cannot record evidence: {exc}", **fixed
        )
    return replace(result, evidence=evidence)
