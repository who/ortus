"""Freeze one validated candidate onto the newest safe integration head.

Preparation never writes to the primary checkout, its refs or the tracker. It
rechecks the assignment, explains every changed path, and applies the frozen
base-to-candidate patch with a three-way apply inside a disposable clone that
borrows the primary object store. The caller receives either a pinned combined
commit with its exact path manifest or a classified result:

- ``stop``: the assignment, receipt or integration branch can no longer be
  trusted. Nothing was applied, and nothing should be retried automatically.
- ``park``: protected or unexplained edits. Preserve the candidate for review.
- ``conflict``: the patch does not apply to the newest head. This is the only
  outcome that may spend a retry; a recorded overlap alone never does.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

from ortus.core.codegraph import CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.contract import Assignment
from ortus.core.parallel.handoff import CandidateReceipt
from ortus.core.parallel.monitor import Observation, _saved
from ortus.core.parallel.private_git import HandoffError, _git, _regular
from ortus.core.parallel.scope import collision_key, parse_scope
from ortus.core.parallel.state import StateError, _canonical
from ortus.core.parallel.workspace import AttemptWorkspace

Outcome = Literal["prepared", "conflict", "park", "stop"]

_LOCAL_REF = "refs/ortus/local"
_UPSTREAM_REF = "refs/ortus/upstream"
_COMBINED_REF = "refs/ortus/combined"
_IDENTITY = {
    "GIT_AUTHOR_NAME": "Ortus coordinator",
    "GIT_AUTHOR_EMAIL": "ortus@localhost",
    "GIT_COMMITTER_NAME": "Ortus coordinator",
    "GIT_COMMITTER_EMAIL": "ortus@localhost",
}
# Never let the coordinator's own environment redirect the disposable clone.
_LOCATORS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
)
_DIAGNOSTIC_LIMIT = 4_000


@dataclass(frozen=True)
class ScopeRequest:
    """What a fresh read-only verifier reviews against the immutable spec.

    ``full_diff`` is set when the issue carried no usable forecast, so every
    changed path is under review rather than only the expansions.
    """

    issue_json: str
    candidate_oid: str
    patch_sha256: str
    patch: bytes
    paths: tuple[tuple[str, str], ...]
    full_diff: bool


# Returns ``{"candidate_oid", "patch_sha256", "verdicts": [{"path",
# "in_scope", "reason"}]}`` naming exactly the requested paths.
ScopeVerifier = Callable[[ScopeRequest], Mapping[str, Any]]


@dataclass(frozen=True)
class PreparedCandidate:
    receipt: CandidateReceipt
    parent_oid: str
    tree_oid: str
    combined_oid: str
    patch_sha256: str
    paths: tuple[str, ...]
    verified: tuple[str, ...]
    checkout: Path


@dataclass(frozen=True)
class Preparation:
    outcome: Outcome
    reason: str = ""
    paths: tuple[str, ...] = ()
    head_oid: str = ""
    candidate: PreparedCandidate | None = None


class _Stop(Exception):
    def __init__(self, outcome: Outcome, reason: str, paths=(), head: str = ""):
        super().__init__(reason)
        self.result = Preparation(outcome, reason, tuple(paths), head)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bounded(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace").strip()
    return text[:_DIAGNOSTIC_LIMIT]


def _names(raw: bytes) -> tuple[str, ...]:
    return tuple(sorted(os.fsdecode(name) for name in raw.split(b"\0") if name))


def _env(*, network: bool) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _LOCATORS}
    if not network:
        # Local plumbing ignores user configuration, filters and replacements.
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ATTR_NOSYSTEM="1",
            GIT_NO_REPLACE_OBJECTS="1",
        )
    env.update(_IDENTITY)
    return env


def _run(
    cwd: Path, *args: str, data: bytes | None = None, network: bool = False
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        env=_env(network=network),
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        capture_output=True,
        timeout=600 if network else 120,
    )


def _ok(cwd: Path, *args: str, data: bytes | None = None) -> bytes:
    proc = _run(cwd, *args, data=data)
    if proc.returncode != 0:
        raise _Stop("stop", f"git {args[0]} failed: {_bounded(proc.stderr)}")
    return proc.stdout


def _is_ancestor(cwd: Path, older: str, newer: str) -> bool:
    proc = _run(cwd, "merge-base", "--is-ancestor", older, newer)
    if proc.returncode not in (0, 1):
        raise _Stop("stop", f"cannot compare {older} and {newer}")
    return proc.returncode == 0


def _origin_url(git: GitClient, repo: Path) -> str:
    url = git.config_value("remote.origin.url")
    scp = re.match(r"^[^/]+:", url) is not None
    if url and "://" not in url and not scp and not os.path.isabs(url):
        url = str((repo / url).resolve())
    return url


def _frozen(
    ws: AttemptWorkspace, receipt: CandidateReceipt
) -> tuple[bytes, dict[str, str], tuple[str, ...]]:
    """Reread the handoff journal and bind every artifact to the receipt."""
    frozen = ws.root / "handoff"
    try:
        patch = _regular(frozen / "candidate.patch").read_bytes()
        saved = _regular(frozen / "receipt.json").read_bytes()
        evidence = _regular(frozen / "evidence.json").read_bytes()
        _require_bound(
            saved == _canonical(asdict(receipt))
            and _sha256(patch) == receipt.patch_sha256
            and _sha256(evidence) == receipt.evidence_sha256
        )
        explanations = {
            str(path): str(reason)
            for path, reason in json.loads(evidence)["changed_paths"]
        }
        # --no-renames names both endpoints of a rename, and deletions too.
        listed = _git(
            frozen / "candidate.git",
            "diff",
            "--name-only",
            "-z",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            receipt.assignment.base_oid,
            receipt.candidate_oid,
            "--",
        )
    except (OSError, ValueError, KeyError, TypeError, HandoffError) as exc:
        raise _Stop("stop", f"unusable frozen handoff: {exc}") from exc
    paths = _names(listed)
    if not paths or set(paths) != set(explanations):
        raise _Stop("stop", "frozen patch differs from the handoff evidence")
    return patch, explanations, paths


def _require_bound(condition: bool) -> None:
    if not condition:
        raise ValueError("frozen handoff differs from its receipt")


def _verdicts(request: ScopeRequest, verdict: Mapping[str, Any]) -> dict[str, bool]:
    """Accept only a complete verdict for this exact candidate and path set."""
    if not isinstance(verdict, Mapping) or set(verdict) != {
        "candidate_oid",
        "patch_sha256",
        "verdicts",
    }:
        raise ValueError("invalid verifier verdict")
    if (
        verdict["candidate_oid"] != request.candidate_oid
        or verdict["patch_sha256"] != request.patch_sha256
    ):
        raise ValueError("verifier verdict is bound to another candidate")
    rows = verdict["verdicts"]
    if not isinstance(rows, list):
        raise ValueError("invalid verifier verdict rows")
    decided: dict[str, bool] = {}
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or set(row) != {"path", "in_scope", "reason"}
            or not isinstance(row["path"], str)
            or type(row["in_scope"]) is not bool
            or not isinstance(row["reason"], str)
            or not row["reason"].strip()
            or row["path"] in decided
        ):
            raise ValueError("invalid verifier verdict row")
        decided[row["path"]] = row["in_scope"]
    if set(decided) != {path for path, _ in request.paths}:
        raise ValueError("verifier verdict does not cover the requested paths")
    return decided


def _explain(
    claims: ClaimManager,
    issue_json: str,
    receipt: CandidateReceipt,
    patch: bytes,
    explanations: dict[str, str],
    paths: tuple[str, ...],
    verifier: ScopeVerifier | None,
) -> tuple[str, ...]:
    """Mechanically compare to the forecast, then review what it cannot explain."""
    scope = parse_scope(claims.store.repo, json.loads(issue_json))
    full = scope.solo_reason is not None
    if full:
        unexplained = paths
    else:
        forecast = scope.writes | {
            change.partition("::")[0] for change in scope.changes
        }
        unexplained = tuple(p for p in paths if collision_key(p) not in forecast)
    if not unexplained:
        return ()
    bare = tuple(p for p in unexplained if not explanations.get(p, "").strip())
    if bare:
        raise _Stop("park", "expansion without per-path evidence", bare)
    if verifier is None:
        raise _Stop("park", "unverified scope expansion", unexplained)
    request = ScopeRequest(
        issue_json,
        receipt.candidate_oid,
        receipt.patch_sha256,
        patch,
        tuple((p, explanations[p]) for p in unexplained),
        full,
    )
    try:
        decided = _verdicts(request, verifier(request))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        raise _Stop(
            "stop", f"PLAN-GAP: no bound scope verdict: {exc}", unexplained
        ) from exc
    rejected = tuple(p for p in unexplained if not decided[p])
    if rejected:
        raise _Stop("park", "verifier found out-of-scope edits", rejected)
    return unexplained


def _integration_head(git: GitClient, checkout: Path, branch: str, repo: Path) -> str:
    """The newest safe head: local, or a clean fast-forward to fetched origin."""
    local = git.branch_tip(branch)
    if not local:
        raise _Stop("stop", f"missing integration branch {branch}")
    _ok(checkout, "update-ref", _LOCAL_REF, local)
    if not git.has_remote():
        return local
    url = _origin_url(git, repo)
    if not url:
        raise _Stop("stop", "remote configured without an origin URL", head=local)
    fetched = _run(
        checkout,
        "fetch",
        "-q",
        "--no-tags",
        "--no-recurse-submodules",
        url,
        f"+refs/heads/{branch}:{_UPSTREAM_REF}",
        network=True,
    )
    if fetched.returncode != 0:
        reason = f"cannot fetch origin {branch}: {_bounded(fetched.stderr)}"
        raise _Stop("stop", reason, head=local)
    upstream = _ok(checkout, "rev-parse", "--verify", _UPSTREAM_REF).decode().strip()
    if _is_ancestor(checkout, local, upstream):
        return upstream
    if _is_ancestor(checkout, upstream, local):
        return local
    raise _Stop("stop", f"{branch} diverged from origin", head=local)


def _combine(
    claims: ClaimManager,
    root: Path,
    branch: str,
    receipt: CandidateReceipt,
    patch: bytes,
    paths: tuple[str, ...],
) -> tuple[str, str, str, Path]:
    """Apply the patch with three-way fallback in a clean disposable clone."""
    store = claims.store
    git = GitClient(store.repo)
    common = git.common_dir()
    if common is None:
        raise _Stop("stop", "cannot resolve the primary object store")
    checkout = root / "checkout"
    fmt = "sha1" if len(receipt.candidate_oid) == 40 else "sha256"
    _ok(root, "init", "-q", "--template=", f"--object-format={fmt}", str(checkout))
    alternates = checkout / ".git/objects/info/alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(f"{(common / 'objects').resolve()}\n", encoding="utf-8")

    head = _integration_head(git, checkout, branch, store.repo)
    base = receipt.assignment.base_oid
    if not _is_ancestor(checkout, base, head):
        raise _Stop(
            "stop", "candidate base is not on the integration branch", head=head
        )
    _ok(checkout, "checkout", "-q", "--detach", head)
    applied = _run(
        checkout, "apply", "--3way", "--binary", "--whitespace=nowarn", "-", data=patch
    )
    if applied.returncode != 0:
        unmerged = _run(checkout, "diff", "--name-only", "-z", "--diff-filter=U")
        conflicted = _names(unmerged.stdout) if unmerged.returncode == 0 else ()
        raise _Stop(
            "conflict",
            _bounded(applied.stderr + applied.stdout) or "patch did not apply",
            conflicted or paths,
            head,
        )
    tree = _ok(checkout, "write-tree").decode().strip()
    message = (
        f"{receipt.assignment.issue_id}: combined candidate "
        f"{receipt.candidate_oid} on {head}\n"
    )
    combined = (
        _ok(checkout, "commit-tree", tree, "-p", head, data=message.encode())
        .decode()
        .strip()
    )
    manifest = _ok(
        checkout, "diff", "--name-only", "-z", "--no-renames", head, combined, "--"
    )
    if _names(manifest) != paths:
        raise _Stop(
            "stop", "combined tree differs from the candidate patch", paths, head
        )
    _ok(checkout, "update-ref", _COMBINED_REF, combined)
    _ok(checkout, "checkout", "-q", "--detach", combined)
    status = _ok(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status:
        raise _Stop("stop", "combined checkout is not clean", head=head)
    return head, tree, combined, checkout


def _codegraph(checkout: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(
            ["codegraph", *args, str(checkout)],
            cwd=checkout,
            env=_env(network=False),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=900,
        )
    except FileNotFoundError as exc:
        raise _Stop("stop", "codegraph CLI is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise _Stop("stop", f"codegraph {args[0]} timed out") from exc
    if proc.returncode != 0:
        detail = _bounded(proc.stderr + proc.stdout) or f"exit {proc.returncode}"
        raise _Stop("stop", f"codegraph {args[0]} failed: {detail}")
    return proc.stdout


def index_combined(checkout: Path, mode: CodeGraphMode) -> None:
    """Build the combined checkout's own CodeGraph index, matching its commit.

    The index is an untracked, excluded cache: it never reaches the pinned
    tree or the published commit. A valid index left by an earlier pass over
    the same checkout is refreshed rather than refused; a linked or foreign
    one stops preparation with the real error.
    """
    if mode is CodeGraphMode.OFF:
        return
    index = checkout / ".codegraph"
    exclude = checkout / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    rule = "/.codegraph/"
    if rule not in (exclude.read_text().splitlines() if exclude.is_file() else ()):
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write(f"{rule}\n")
    reused = os.path.lexists(index)
    if not reused:
        _codegraph(checkout, "init", "--yes", "--local-only")
    if index.is_symlink() or not index.is_dir() or index.resolve() != index:
        raise _Stop("stop", "missing or unsafe combined CodeGraph index")
    for path in index.rglob("*"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            stat.S_ISREG(info.st_mode) and info.st_nlink != 1
        ):
            raise _Stop("stop", "linked combined CodeGraph index content")
    if reused:
        _codegraph(checkout, "sync")
    try:
        status = json.loads(_codegraph(checkout, "status", "--json"))
    except ValueError as exc:
        raise _Stop("stop", f"unreadable codegraph status: {exc}") from exc
    if (
        not isinstance(status, dict)
        or status.get("initialized") is not True
        or status.get("projectPath") != str(checkout)
        or status.get("indexPath") != str(index)
        or status.get("worktreeMismatch")
    ):
        raise _Stop("stop", "wrong CodeGraph checkout or index for the combined commit")
    if _ok(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise _Stop("stop", "CodeGraph index leaked into the combined tree")


def prepare_candidate(
    claims: ClaimManager,
    run_id: str,
    receipt: CandidateReceipt,
    *,
    verifier: ScopeVerifier | None = None,
    codegraph: CodeGraphMode = CodeGraphMode.OFF,
) -> Preparation:
    """Under grind_flock, revalidate one receipt and pin its combined commit.

    Writes nothing to the run store, the tracker or the primary checkout. A
    prepared result keeps its disposable clone, indexed for CodeGraph unless
    ``codegraph`` is off, for combined verification; every other outcome
    removes it and leaves the frozen handoff intact.
    """
    store = claims.store
    key = receipt.assignment.attempt_id
    try:
        run = store.load(run_id)
        claim = run.owner(key)
        current = Assignment.from_run(run, key)
    except StateError as exc:
        return Preparation("stop", f"stale attempt: {exc}")
    attempt = claim.current
    if (
        attempt.phase != "preparing"
        or attempt.candidate_oid != receipt.candidate_oid
        or _sha256(_canonical(asdict(receipt))) not in attempt.checks
        or current != receipt.assignment
        or not claim.spec_json
    ):
        return Preparation("stop", "stale assignment or receipt")
    check = claims.check(run, key)
    if check.status != "owned":
        return Preparation("stop", check.reason or f"claim {check.status}")

    ws = AttemptWorkspace(store, key)
    root: Path | None = None
    try:
        patch, explanations, paths = _frozen(ws, receipt)
        try:
            seen = Observation.from_paths(store, {*paths, *_saved(ws)})
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise _Stop("stop", f"cannot classify changed paths: {exc}") from exc
        if seen.protected:
            raise _Stop("park", "protected edits", sorted(seen.protected))
        verified = _explain(
            claims, claim.spec_json, receipt, patch, explanations, paths, verifier
        )
        dirty = GitClient(store.repo).dirty_paths()
        if dirty is None:
            raise _Stop("stop", "cannot read the operator checkout")
        touched = {collision_key(p) for p in paths}
        clash = sorted(p for p in dirty if collision_key(p) in touched)
        if clash:
            raise _Stop("stop", "operator edits overlap the candidate", clash)
        root = Path(tempfile.mkdtemp(prefix="combined-", dir=ws.root))
        head, tree, combined, checkout = _combine(
            claims, root, run.branch, receipt, patch, paths
        )
        index_combined(checkout, codegraph)
    except _Stop as stop:
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        return stop.result
    except (OSError, subprocess.SubprocessError):
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        raise
    prepared = PreparedCandidate(
        receipt,
        head,
        tree,
        combined,
        receipt.patch_sha256,
        paths,
        verified,
        checkout,
    )
    record = root / "manifest.json"
    record.write_bytes(
        _canonical(
            {
                "attempt_id": key,
                "candidate_oid": receipt.candidate_oid,
                "combined_oid": combined,
                "parent_oid": head,
                "patch_sha256": receipt.patch_sha256,
                "paths": list(paths),
                "tree_oid": tree,
                "verified": list(verified),
            }
        )
    )
    record.chmod(0o400)
    return Preparation("prepared", head_oid=head, candidate=prepared)
