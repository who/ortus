"""Close one tested, owned issue and commit its sanitized export with it, once.

Publication is the only step that changes the shared tracker, so it runs
serially behind the coordinator with admissions paused. Every irreversible
effect is journaled through ``RunStore.intent`` before it happens and
``RunStore.receipt`` after it is proven:

- ``close``: a guarded close of exactly the owned issue, carrying a unique
  token. Only that token, read back from the tracker, proves a close whose
  reply was lost.
- ``export``: the canonical tracker's scrubbed export. Only the export path
  may change in the primary checkout. Any other edit is the operator's and
  publication halts with it preserved.
- ``commit``: one single-parent commit built in the coordinator's disposable
  checkout from the tested tree plus that export, pinned under a private ref
  named by the token so a restart can find it. The primary branch and its
  code stay untouched until the confirmation fast-forward.

Nothing is reopened, pushed, staged in the primary index or credited here.
Once the close intent is written, any failure leaves the attempt in the
``publishing`` phase. That durable record is what blocks further claims and
integrations until recovery confirms both syncs.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal
from uuid import uuid4

from ortus.core.bd import PROTECTED_TERMS_FILE, BdClient, BdError
from ortus.core.git import GitClient
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.prepare import PreparedCandidate, _bounded, _env, _names
from ortus.core.parallel.state import Run, StateError, _canonical
from ortus.core.parallel.verify import CombinedVerification
from ortus.core.worker_guard import SUBJECT_LIMIT, commit_subject

EXPORT_PATH = ".beads/issues.jsonl"
#: Files the export itself writes. Publication never commits them, and a
#: repository whose ignore rules do not cover them is not dirty because of them.
EXPORT_OWNED: frozenset[str] = frozenset({PROTECTED_TERMS_FILE})
PUBLICATION_REFS = "refs/ortus/publication/"
MESSAGE_LIMIT = 8_000

Outcome = Literal["committed", "refused", "pending"]
#: Regenerate the scrubbed export inside ``repo``. Returns "" or the reason.
Exporter = Callable[[Path], str]


def export_tracker(repo: Path) -> str:
    """The refresh `ortus export` performs: scrubbed and atomic."""
    client = BdClient(repo=repo)
    if not client.supports_export():
        return "this bd cannot regenerate its export on demand"
    return client.export_issues()


@dataclass(frozen=True)
class Publication:
    """What happened to one issue, and what an operator does next if stuck."""

    outcome: Outcome
    issue_id: str
    reason: str = ""
    final_oid: str = ""
    path: str = ""
    next_action: str = ""


class _Halt(Exception):
    def __init__(self, reason: str, *, path: str = "", next_action: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.path = path
        self.next_action = next_action


def pending_publications(run: Run) -> tuple[str, ...]:
    """Issues whose close may have landed but whose syncs are not confirmed.

    While this is non-empty no new claim or integration may start.
    """
    return tuple(c.issue_id for c in run.claims if c.current.phase == "publishing")


def message_problem(message: str, issue_id: str) -> str | None:
    """Why ``message`` breaks the repository commit-message rules, or None."""
    subject = commit_subject(message)
    if not subject.startswith(f"{issue_id}: ") or subject == f"{issue_id}:":
        return f"subject must start with '{issue_id}: '"
    if len(subject) > SUBJECT_LIMIT:
        return f"subject is {len(subject)} characters; the limit is {SUBJECT_LIMIT}"
    if subject.endswith(".") or "..." in subject:
        return "subject ends with a period or carries '...'"
    body = message.strip().split("\n", 1)[1] if "\n" in message.strip() else ""
    paragraphs = [p for p in body.split("\n\n") if p.strip()]
    if len(paragraphs) < 2:
        return "body needs at least two paragraphs"
    if len(message) >= MESSAGE_LIMIT:
        return f"message is not under {MESSAGE_LIMIT} characters"
    if body.count("`") < 2:
        return "body names no function, class or file in backticks"
    return None


def _digest(path: Path) -> str:
    """sha256 of the file, or "absent"."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "absent"


def _git(
    cwd: Path,
    *args: str,
    data: bytes | None = None,
    index: Path | None = None,
    identity: dict[str, str] | None = None,
) -> str:
    """Hook-free local plumbing. Raises _Halt with git's own reason."""
    env = _env(network=False)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    env.update(identity or {})
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        env=env,
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        capture_output=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise _Halt(f"git {args[0]} failed: {_bounded(proc.stderr)}")
    return proc.stdout.decode().strip()


class Publisher:
    """Serialize guarded close, export and the one local publication commit."""

    def __init__(
        self, claims: ClaimManager, run_id: str, *, export: Exporter = export_tracker
    ):
        self.claims = claims
        self.store = claims.store
        self.run_id = run_id
        self.export = export

    # -- entry point -------------------------------------------------------

    def commit_tested(
        self,
        prepared: PreparedCandidate,
        verification: CombinedVerification,
        message: str,
    ) -> Publication:
        """Publish one tested candidate locally, or resume its journal.

        ``refused`` means nothing was written: the attempt is still
        ``prepared``. ``pending`` means the close intent exists and the
        attempt must be replayed or inspected before any other dispatch.
        ``committed`` carries the pinned publication OID awaiting sync.
        """
        key = prepared.receipt.assignment.attempt_id
        run = self.store.load(self.run_id)
        claim = run.owner(key)
        issue = claim.issue_id
        attempt = claim.current
        if attempt.phase == "prepared":
            try:
                self._guard(run, prepared, verification, message)
            except _Halt as halt:
                return Publication(
                    "refused",
                    issue,
                    halt.reason,
                    path=halt.path,
                    next_action="refresh and prepare the candidate again",
                )
            facts = {
                "token": str(uuid4()),
                "issue": issue,
                "branch": run.branch,
                "parent": prepared.parent_oid,
                "tested": prepared.combined_oid,
                "tree": prepared.tree_oid,
                "message": message,
            }
            run = self.store.intent(run, key, "close", _canonical(facts).decode())
        elif attempt.phase != "publishing":
            return Publication("refused", issue, f"attempt is {attempt.phase}")
        try:
            return self._resume(run, key, prepared)
        except _Halt as halt:
            return Publication(
                "pending",
                issue,
                halt.reason,
                path=halt.path,
                next_action=halt.next_action
                or "inspect the tracker and checkout, then replay publication",
            )
        except (BdError, OSError, StateError, subprocess.SubprocessError) as exc:
            return Publication(
                "pending",
                issue,
                f"publication interrupted: {exc}",
                next_action="inspect the tracker and checkout, then replay publication",
            )

    # -- pre-close guard ---------------------------------------------------

    def _guard(
        self,
        run: Run,
        prepared: PreparedCandidate,
        verification: CombinedVerification,
        message: str,
    ) -> None:
        key = prepared.receipt.assignment.attempt_id
        attempt = run.owner(key).current
        if not verification.passed:
            raise _Halt(f"verification did not pass: {verification.reason}")
        if not (
            verification.combined_oid == prepared.combined_oid == attempt.tested_oid
            and verification.parent_oid == prepared.parent_oid
            and verification.tree_oid == prepared.tree_oid
            and verification.head_oid == prepared.parent_oid
        ):
            raise _Halt("verification is for a different or stale commit")
        problem = message_problem(message, run.owner(key).issue_id)
        if problem:
            raise _Halt(f"commit message: {problem}")
        self._primary_at_parent(run, prepared, allowed=frozenset())
        check = self.claims.check(run, key)
        if check.status != "owned":
            raise _Halt(check.reason or f"claim {check.status}")

    def _primary_at_parent(
        self, run: Run, prepared: PreparedCandidate, *, allowed: frozenset[str]
    ) -> None:
        """The primary is on the branch, at the tested parent, dirty only in ``allowed``."""
        git = GitClient(self.store.repo)
        if git.current_branch() != run.branch:
            raise _Halt(f"primary checkout is not on {run.branch}")
        tip = git.branch_tip(run.branch)
        if tip != prepared.parent_oid:
            raise _Halt(f"integration head moved from {prepared.parent_oid} to {tip}")
        dirty = git.dirty_paths()
        if dirty is None:
            raise _Halt("cannot read the primary checkout")
        unexpected = sorted(dirty - allowed - EXPORT_OWNED)
        if unexpected:
            raise _Halt(
                "primary checkout has edits outside the export",
                path=unexpected[0],
                next_action="leave the edits in place and resolve them by hand",
            )

    # -- journal replay ----------------------------------------------------

    def _resume(self, run: Run, key: str, prepared: PreparedCandidate) -> Publication:
        claim = run.owner(key)
        facts = json.loads(claim.current.actions[0].intent)
        token = facts["token"]
        if prepared.combined_oid != facts["tested"]:
            raise _Halt("prepared candidate differs from the journaled one")

        last = claim.current.actions[-1]
        if last.name == "close" and last.receipt is None:
            try:
                self.claims.bd.close_owned(claim.issue_id, claim.actor, token)
            except BdError as exc:
                raise _Halt(
                    f"close of {claim.issue_id} not confirmed: {exc.stderr or exc}",
                    next_action="read the issue: never reopen it; replay publication",
                ) from exc
            run = self.store.receipt(run, key, "close", f"closed with token {token}")

        target = self.store.repo / EXPORT_PATH
        names = [a.name for a in run.owner(key).current.actions]
        if "export" not in names:
            self._primary_at_parent(run, prepared, allowed=frozenset())
            intent = {"path": EXPORT_PATH, "before": _digest(target)}
            run = self.store.intent(run, key, "export", _canonical(intent).decode())
        last = run.owner(key).current.actions[-1]
        if last.name == "export" and last.receipt is None:
            run = self._export(run, key, prepared, json.loads(last.intent), target)

        exported = json.loads(
            next(
                a.receipt for a in run.owner(key).current.actions if a.name == "export"
            )
            or "{}"
        )
        ref = PUBLICATION_REFS + token
        if "commit" not in [a.name for a in run.owner(key).current.actions]:
            intent = {
                "ref": ref,
                "parent": facts["parent"],
                "tree": facts["tree"],
                "export_sha256": exported["sha256"],
            }
            run = self.store.intent(run, key, "commit", _canonical(intent).decode())
        current = run.owner(key).current
        if current.final_oid is None:
            oid = self._commit(prepared, facts, ref, target, exported["sha256"])
            receipt = {"oid": oid, "ref": ref, "sync": "pending"}
            run = self.store.receipt(
                run, key, "commit", _canonical(receipt).decode(), final_oid=oid
            )
            current = run.owner(key).current
        return Publication(
            "committed",
            claim.issue_id,
            final_oid=current.final_oid or "",
            path=ref,
            next_action="confirm tracker and Git sync",
        )

    def _export(
        self,
        run: Run,
        key: str,
        prepared: PreparedCandidate,
        intent: dict[str, str],
        target: Path,
    ) -> Run:
        if _digest(target) != intent["before"]:
            raise _Halt(
                "export changed by another writer before it was regenerated",
                path=EXPORT_PATH,
                next_action="preserve the file, compare it with the tracker by hand",
            )
        reason = self.export(self.store.repo)
        if reason:
            raise _Halt(f"export failed: {reason}", path=EXPORT_PATH)
        # A tracker hook or a concurrent editor may have touched more.
        self._primary_at_parent(run, prepared, allowed=frozenset({EXPORT_PATH}))
        after = _digest(target)
        if after == "absent":
            raise _Halt("export produced no file", path=EXPORT_PATH)
        receipt = {"path": EXPORT_PATH, "sha256": after}
        return self.store.receipt(run, key, "export", _canonical(receipt).decode())

    # -- the one commit ----------------------------------------------------

    def _commit(
        self,
        prepared: PreparedCandidate,
        facts: dict[str, str],
        ref: str,
        target: Path,
        export_sha256: str,
    ) -> str:
        checkout = prepared.checkout
        primary = self.store.repo
        existing = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=primary,
            env=_env(network=False),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if existing.returncode == 0:
            oid = existing.stdout.strip()
            self._prove(checkout, oid, facts, export_sha256)
            return oid

        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest() != export_sha256:
            raise _Halt(
                "export changed after it was journaled",
                path=EXPORT_PATH,
                next_action="preserve the file and regenerate the export by hand",
            )
        tested_tree = _git(checkout, "rev-parse", f"{facts['tested']}^{{tree}}")
        if tested_tree != facts["tree"]:
            raise _Halt("tested commit does not carry the tested tree")
        scratch = Path(tempfile.mkdtemp(prefix="publish-", dir=checkout.parent))
        try:
            index = scratch / "index"
            _git(checkout, "read-tree", tested_tree, index=index)
            blob = _git(checkout, "hash-object", "-w", "--stdin", data=data)
            _git(
                checkout,
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{EXPORT_PATH}",
                index=index,
            )
            tree = _git(checkout, "write-tree", index=index)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        oid = _git(
            checkout,
            "commit-tree",
            tree,
            "-p",
            facts["parent"],
            data=facts["message"].encode(),
            identity=self._identity(),
        )
        self._prove(checkout, oid, facts, export_sha256)
        _git(checkout, "update-ref", ref, oid)
        # Pin in the primary too: the disposable checkout may not survive.
        _git(
            primary,
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            str(checkout),
            f"+{ref}:{ref}",
        )
        if _git(primary, "rev-parse", "--verify", ref) != oid:
            raise _Halt("publication ref did not pin the commit", path=ref)
        return oid

    def _prove(
        self, checkout: Path, oid: str, facts: dict[str, str], export_sha256: str
    ) -> None:
        """Exactly one parent, the tested tree, and only the export changed."""
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", oid).split()
        if parents != [oid, facts["parent"]]:
            raise _Halt("publication commit has the wrong parent", path=oid)
        changed = subprocess.run(
            [
                "git",
                "diff-tree",
                "-r",
                "-z",
                "--no-renames",
                "--name-only",
                facts["tree"],
                f"{oid}^{{tree}}",
            ],
            cwd=checkout,
            env=_env(network=False),
            capture_output=True,
            timeout=120,
        )
        if changed.returncode != 0 or _names(changed.stdout) not in (
            (),
            (EXPORT_PATH,),
        ):
            raise _Halt("publication changes more than the export", path=oid)
        entry = _git(checkout, "ls-tree", oid, "--", EXPORT_PATH).split()
        if len(entry) < 3 or entry[0] != "100644":
            raise _Halt("publication export is not a regular file", path=EXPORT_PATH)
        blob = subprocess.run(
            ["git", "cat-file", "blob", entry[2]],
            cwd=checkout,
            env=_env(network=False),
            capture_output=True,
            timeout=120,
        ).stdout
        if hashlib.sha256(blob).hexdigest() != export_sha256:
            raise _Halt("publication export differs from the journaled one", path=oid)
        if _git(checkout, "log", "-1", "--format=%B", oid) != facts["message"].strip():
            raise _Halt("publication commit carries another message", path=oid)

    def _identity(self) -> dict[str, str]:
        """The operator's configured identity, else the coordinator's."""
        git = GitClient(self.store.repo)
        name, email = git.config_value("user.name"), git.config_value("user.email")
        if not (name and email):
            return {}
        return {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        }


__all__ = [
    "EXPORT_OWNED",
    "EXPORT_PATH",
    "PUBLICATION_REFS",
    "Publication",
    "Publisher",
    "export_tracker",
    "message_problem",
    "pending_publications",
]
