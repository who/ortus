"""Read-only startup checks for the coordinator holding the repository lock."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

from ortus.core import output
from ortus.core.bd import BdClient
from ortus.core.codegraph import CodeGraphAdapter, CodeGraphMode
from ortus.core.config import VERIFICATION_FULL
from ortus.core.git import GitClient
from ortus.core.grind_loop import OrphanPolicy
from ortus.core.parallel.isolation import probe_isolation
from ortus.core.parallel.state import RunStore
from ortus.core.parallel.transport import TransportError, probe_transport


class StartupError(RuntimeError):
    """The coordinator cannot safely start a new run."""


def check_recovery(repo: Path, *, parallel: bool) -> None:
    """A pending publication can itself account for a dirty checkout."""
    # Serial previews also support standalone Beads workspaces without Git.
    if (
        not parallel
        and not (repo / ".git").exists()
        and not GitClient(repo).is_git_repo()
    ):
        return
    pending = RunStore(repo).unfinished()
    if not pending:
        return
    run = pending[0]
    if parallel:
        raise StartupError(
            f"unfinished parallel run {run.run_id} requires recovery; a dry run "
            "never recovers.\nRecover with ortus grind . --jobs 2"
        )
    raise StartupError(
        f"unfinished parallel run {run.run_id}\nRecover with ortus grind . --jobs 2"
    )


def check_options(
    *,
    backend: str,
    condition: str | None,
    iterations: int,
    tasks: int,
    orphan_policy: OrphanPolicy,
    docker: bool,
    stealth: bool,
    verification: str,
) -> None:
    if backend != "claude":
        raise StartupError(f"parallel grind requires claude; unsupported backend {backend}")
    if condition is not None:
        raise StartupError("parallel grind does not support --condition")
    if iterations:
        raise StartupError("parallel grind requires --iterations 0")
    if tasks < 0:
        raise StartupError("parallel grind requires nonnegative --tasks")
    if orphan_policy != OrphanPolicy.REVERT:
        raise StartupError("parallel grind requires --orphan-policy revert")
    if docker:
        raise StartupError("parallel grind does not support --docker")
    if stealth:
        raise StartupError("parallel grind does not support stealth mode")
    if verification != VERIFICATION_FULL:
        raise StartupError("parallel grind requires full verification. Disable prototype mode.")


def check_start(
    git: GitClient,
    bd: BdClient,
    branch: str,
    graph: CodeGraphAdapter,
    mode: CodeGraphMode,
    *,
    isolation_probe: Callable[[Path], bool] | None = None,
) -> None:
    """Probe a fresh parallel start without selecting or claiming an issue."""
    if not git.has_commits():
        raise StartupError("parallel grind requires a committed HEAD")
    current = git.current_branch()
    if not current or current != branch:
        raise StartupError(
            f"parallel grind requires branch {branch!r}; found {current or 'detached HEAD'}"
        )
    dirty = git.dirty_paths()
    if dirty is None:
        raise StartupError("parallel grind cannot determine Git status")
    if dirty:
        raise StartupError(
            f"parallel grind requires a clean checkout. Dirty path {min(dirty)!r}"
        )
    if not git.publication_remote_ready():
        raise StartupError("parallel grind requires a configured origin or no Git remotes")

    # Per-issue check programs can only be resolved at dispatch.
    for program in (bd.binary, "claude"):
        if shutil.which(program) is None:
            raise StartupError(f"parallel grind requires {program} on PATH")
    bd.require_parallel_guards()
    output.progress("grind", f"CodeGraph probe (mode={mode.value})")
    graph.probe(git.repo, mode, backend="claude")
    output.progress("grind", "probing worker isolation in a disposable clone (may take a minute)")
    probe = isolation_probe if isolation_probe is not None else probe_isolation
    if not probe(git.repo):
        raise StartupError(
            "parallel grind requires worker isolation. Unsupported host or failed confinement probe."
        )
    try:
        probe_transport()
    except TransportError as exc:
        raise StartupError(str(exc)) from None
