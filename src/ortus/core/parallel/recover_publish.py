"""Replay a publication a crash separated from its receipts, before anything else.

A coordinator can die between any durable intent and the receipt proving its
effect. While any attempt is ``publishing`` no claim or integration may start,
so a new coordinator runs ``resume_publication`` first, under ``grind_flock``,
and resumes each pending publication from its earliest unproven effect:

- ``close``: the tracker decides. Closed with the journaled token by the
  claim's actor is a lost reply; still in progress for that actor is a close
  that never ran. Any other state, including a close without the token, is
  someone else's and halts for review. Nothing is ever reopened.
- ``export``: a regenerated export that reproduces the bytes already on disk
  proves a lost reply. Different bytes are another writer's and are restored.
- ``commit``: the private ref named by the token is found before another
  commit is built, and ``Publisher`` proves it is the journaled one.
- ``tracker``, ``git``, ``confirmation``: ``confirm_publication`` reads the
  remote before it retries a lost push.

A remote that advanced without the commit cannot take a non-force push. The
original tested change is reapplied onto the new remote head, every check is
rerun under a closed-token guard (the issue stays closed by this publication),
the export is regenerated, and the replacement commit is journaled with a link
to the one it supersedes. Both stay pinned until confirmation.

Every failure leaves the attempt ``publishing``, so the freeze holds and the
report names the issue, commit, workspace and recovery command. A replay never
spends the worker retry.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Literal

from ortus.core.bd import BdError
from ortus.core.git import GitClient
from ortus.core.parallel import sync
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.prepare import PreparedCandidate, _bounded, _env, _names
from ortus.core.parallel.publish import (
    EXPORT_OWNED,
    EXPORT_PATH,
    Exporter,
    Publisher,
    export_tracker,
    pending_publications,
)
from ortus.core.parallel.state import Run, StateError, _canonical
from ortus.core.parallel.sync import (
    TrackerPush,
    TrackerTarget,
    confirm_publication,
    push_tracker,
    tracker_target,
)
from ortus.core.parallel.verify import CombinedVerification

RECOVERY_COMMAND = "ortus grind . --jobs 2"
REPLACEMENT_REFS = "refs/ortus/replacement/"
#: Rerun every check on a reconstructed combined commit, under the suite lease.
Recheck = Callable[[PreparedCandidate], CombinedVerification]

Outcome = Literal["clear", "confirmed", "pending"]


@dataclass(frozen=True)
class Recovery:
    """What replay settled, and for a stuck publication what an operator needs."""

    outcome: Outcome
    confirmed: tuple[str, ...] = ()
    issue_id: str = ""
    reason: str = ""
    final_oid: str = ""
    workspace: str = ""
    next_action: str = ""
    command: str = RECOVERY_COMMAND

    @property
    def frozen(self) -> bool:
        """True while claims and integrations must stay paused."""
        return self.outcome == "pending"

    def report(self) -> str:
        if not self.frozen:
            return ""
        lines = [
            f"pending publication of {self.issue_id}: {self.reason}",
            f"commit: {self.final_oid or 'not yet built'}",
            f"workspace: {self.workspace}",
        ]
        if self.next_action:
            lines.append(f"next: {self.next_action}")
        lines.append(f"recover with: {self.command}")
        return "\n".join(lines)


class _Halt(Exception):
    def __init__(self, reason: str, *, next_action: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.next_action = next_action


_REVIEW = "preserve the journal and candidate, then route to planning or review"


def _plan_gap(interface: str, evidence: str) -> _Halt:
    return _Halt(f"PLAN-GAP: {interface}: {evidence}", next_action=_REVIEW)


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


def _succeeds(cwd: Path, *args: str) -> bool:
    return sync._git(cwd, *args).returncode == 0


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore(path: Path, data: bytes | None) -> None:
    if data is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(data)


def _candidate(
    key: str,
    parent: str,
    tree: str,
    oid: str,
    checkout: Path,
    paths: tuple[str, ...] = (),
) -> PreparedCandidate:
    """A tested candidate rebuilt from the journal, keyed by its attempt."""
    receipt: Any = SimpleNamespace(assignment=SimpleNamespace(attempt_id=key))
    return PreparedCandidate(receipt, parent, tree, oid, "", paths, (), checkout)


def resume_publication(
    claims: ClaimManager,
    run_id: str,
    *,
    recheck: Recheck,
    export: Exporter = export_tracker,
    push: TrackerPush = push_tracker,
    target: TrackerTarget = tracker_target,
) -> Recovery:
    """Finish every pending publication of ``run_id`` before any other work.

    ``clear`` means nothing was pending. ``confirmed`` lists what replay
    finished. ``pending`` keeps the freeze: the named attempt is still
    publishing and the report says where to look. Replaying again is always
    safe; a finished publication is never closed, committed or pushed twice.
    """
    store = claims.store
    confirmed: list[str] = []
    for issue in pending_publications(store.load(run_id)):
        run = store.load(run_id)
        attempt = next(c for c in run.claims if c.issue_id == issue).current
        replay = _Replay(claims, run_id, attempt.attempt_id, recheck, export)
        try:
            replay.resume(push, target)
        except _Halt as halt:
            reason, action = halt.reason, halt.next_action
        except (BdError, OSError, StateError, subprocess.SubprocessError) as exc:
            reason, action = f"recovery interrupted: {exc}", ""
        else:
            confirmed.append(issue)
            continue
        return Recovery(
            "pending",
            tuple(confirmed),
            issue,
            reason,
            final_oid=store.load(run_id).owner(attempt.attempt_id).current.final_oid
            or "",
            workspace=attempt.workspace,
            next_action=action
            or "inspect the tracker, remote and journal, then replay",
        )
    return Recovery("confirmed" if confirmed else "clear", tuple(confirmed))


class _Replay:
    def __init__(
        self,
        claims: ClaimManager,
        run_id: str,
        key: str,
        recheck: Recheck,
        export: Exporter,
    ):
        self.claims = claims
        self.store = claims.store
        self.repo = claims.store.repo
        self.run_id = run_id
        self.key = key
        self.recheck = recheck
        self.export = export
        self.run = self.store.load(run_id)
        claim = self.run.owner(key)
        self.issue = claim.issue_id
        self.actor = claim.actor
        try:
            self.facts: dict[str, str] = json.loads(claim.current.actions[0].intent)
            self.token = self.facts["token"]
        except (ValueError, KeyError, TypeError) as exc:
            raise _plan_gap("close intent", f"unreadable ({exc})") from exc
        if (
            self.facts.get("issue") != self.issue
            or self.facts.get("branch") != self.run.branch
        ):
            raise _plan_gap("close intent", "names another issue or branch")

    # -- journal -------------------------------------------------------------

    def _reload(self) -> Run:
        self.run = self.store.load(self.run_id)
        return self.run

    def _actions(self):
        return self.run.owner(self.key).current.actions

    def _unreceipted(self, name: str) -> dict[str, str] | None:
        last = self._actions()[-1]
        if last.name == name and last.receipt is None:
            return json.loads(last.intent)
        return None

    # -- the replay ----------------------------------------------------------

    def resume(self, push: TrackerPush, target: TrackerTarget) -> None:
        self._close()
        self._export()
        self._commit()
        first = self._confirm(push, target)
        if first.outcome == "confirmed":
            return
        tip = self._advanced_tip()
        if not tip:
            raise _Halt(first.reason, next_action=first.next_action)
        self._reconstruct(tip)
        again = self._confirm(push, target)
        if again.outcome != "confirmed":
            raise _Halt(again.reason, next_action=again.next_action)

    def _close(self) -> None:
        if self._unreceipted("close") is None:
            return
        row = self.claims.bd.show(self.issue)
        if not self._closed_by_us(row):
            status, owner = row.get("status"), row.get("assignee")
            if status == "closed":
                raise _plan_gap(
                    f"close of {self.issue}", "closed without this publication's token"
                )
            if status != "in_progress" or owner != self.actor:
                raise _Halt(
                    f"{self.issue} is {status} for {owner or 'nobody'}; "
                    "it is no longer owned by this publication",
                    next_action="read the issue: never reopen it; route to review",
                )
            try:
                self.claims.bd.close_owned(self.issue, self.actor, self.token)
            except BdError as exc:
                raise _Halt(
                    f"close of {self.issue} not confirmed: {exc.stderr or exc}",
                    next_action="read the issue: never reopen it; replay publication",
                ) from exc
            if not self._closed_by_us(self.claims.bd.show(self.issue)):
                raise _Halt(f"tracker does not show {self.issue} closed by this token")
        self.store.receipt(
            self._reload(), self.key, "close", f"closed with token {self.token}"
        )
        self._reload()

    def _closed_by_us(self, row: dict[str, Any]) -> bool:
        metadata = row.get("metadata")
        return (
            row.get("status") == "closed"
            and row.get("assignee") == self.actor
            and isinstance(metadata, dict)
            and metadata.get("ortus_publication") == self.token
        )

    def _require_closed(self) -> None:
        """The recovery guard: the issue stays closed by exactly this publication."""
        if not self._closed_by_us(self.claims.bd.show(self.issue)):
            raise _Halt(
                f"tracker no longer shows {self.issue} closed by this publication",
                next_action="read the issue: never reopen it; route to review",
            )

    def _export(self) -> None:
        """Supply a lost export receipt only when the tracker reproduces the bytes."""
        intent = self._unreceipted("export")
        if intent is None:
            return
        target = self.repo / EXPORT_PATH
        before = _read(target)
        digest = "absent" if before is None else hashlib.sha256(before).hexdigest()
        if digest == intent["before"]:
            return  # Never ran: Publisher regenerates it under its own guard.
        reason = self.export(self.repo)
        after = _read(target)
        if reason or after != before or after is None:
            _restore(target, before)
            raise _Halt(
                f"export failed: {reason}"
                if reason
                else "export changed by another writer; this publication cannot claim it",
                next_action="preserve the file, compare it with the tracker by hand",
            )
        self._primary_at(self.facts["parent"], allowed={EXPORT_PATH})
        receipt = {"path": EXPORT_PATH, "sha256": hashlib.sha256(after).hexdigest()}
        self.store.receipt(self.run, self.key, "export", _canonical(receipt).decode())
        self._reload()

    def _commit(self) -> None:
        if self.run.owner(self.key).current.final_oid is not None:
            return
        checkout = self._tested_objects()
        facts = self.facts
        prepared = _candidate(
            self.key, facts["parent"], facts["tree"], facts["tested"], checkout
        )
        # Unused once publishing: the close intent already froze what passed.
        stub = CombinedVerification(
            "passed",
            "journaled",
            self.facts["tested"],
            self.facts["parent"],
            self.facts["tree"],
            head_oid=self.facts["parent"],
        )
        result = Publisher(self.claims, self.run_id, export=self.export).commit_tested(
            prepared, stub, self.facts["message"]
        )
        self._reload()
        if result.outcome != "committed":
            raise _Halt(result.reason, next_action=result.next_action)

    def _tested_objects(self) -> Path:
        """A repository holding the tested commit: its checkout, else the primary.

        ``Publisher`` proves a pinned commit against the tested tree, which
        only a repository holding the tested commit can supply.
        """
        workspace = Path(self.run.owner(self.key).current.workspace)
        tested = f"{self.facts['tested']}^{{commit}}"
        for checkout in (*sorted(workspace.glob("*/checkout")), self.repo):
            if _succeeds(checkout, "cat-file", "-e", tested):
                return checkout
        raise _Halt(
            f"tested commit {self.facts['tested']} is no longer available",
            next_action=_REVIEW,
        )

    def _confirm(self, push: TrackerPush, target: TrackerTarget) -> sync.Confirmation:
        result = confirm_publication(
            self.store, self.run_id, self.key, self.claims.bd, push=push, target=target
        )
        self._reload()
        return result

    # -- an advanced remote --------------------------------------------------

    def _advanced_tip(self) -> str:
        """origin's tip when it advanced without the unpushed commit, else ""."""
        actions = self._actions()
        if [a.name for a in actions] != ["close", "export", "commit", "tracker", "git"]:
            return ""
        if actions[-1].receipt is not None:
            return ""
        git_intent = json.loads(actions[-1].intent)
        if git_intent.get("mode") != "remote":
            return ""
        ref = f"refs/heads/{self.run.branch}"
        listed = sync._remote_git(self.repo, "ls-remote", "--refs", "origin", ref)
        if listed.returncode != 0:
            return ""
        tips = [
            line.split()[0]
            for line in listed.stdout.decode().splitlines()
            if line.split()[1:] == [ref]
        ]
        if not tips:
            raise _Halt(
                f"origin {ref} disappeared during publication",
                next_action="restore the remote branch by hand, then replay",
            )
        fetched = sync._remote_git(
            self.repo,
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            "origin",
            f"+{ref}:refs/remotes/origin/{self.run.branch}",
        )
        if fetched.returncode != 0:
            return ""
        tip, oid = tips[0], self.run.owner(self.key).current.final_oid or ""
        if _succeeds(self.repo, "merge-base", "--is-ancestor", oid, tip):
            return ""
        if _succeeds(self.repo, "merge-base", "--is-ancestor", tip, oid):
            return ""
        return tip

    def _primary_at(self, oid: str, *, allowed: set[str]) -> None:
        git = GitClient(self.repo)
        if git.current_branch() != self.run.branch:
            raise _Halt(f"primary checkout is not on {self.run.branch}")
        tip = git.branch_tip(self.run.branch)
        if tip != oid:
            raise _Halt(
                f"integration head moved from {oid} to {tip}",
                next_action="leave the branch in place and resolve it by hand",
            )
        dirty = git.dirty_paths()
        if dirty is None:
            raise _Halt("cannot read the primary checkout")
        foreign = sorted(dirty - allowed - EXPORT_OWNED)
        if foreign:
            raise _Halt(
                f"primary checkout has operator edits: {foreign[0]}",
                next_action="leave the edits in place and resolve them by hand",
            )

    def _reconstruct(self, tip: str) -> None:
        """Reapply the tested change onto ``tip``, retest it and journal a replacement."""
        current = self.run.owner(self.key).current
        old = current.final_oid or ""
        old_ref = json.loads(self._actions()[2].receipt or "{}").get("ref", "")
        parent = self.facts["parent"]
        self._primary_at(parent, allowed={EXPORT_PATH})
        if not _succeeds(self.repo, "merge-base", "--is-ancestor", parent, tip):
            raise _Halt(
                f"origin {self.run.branch} no longer descends from {parent}",
                next_action="never force-push; reconcile the remote history by hand",
            )
        self._require_closed()
        # The tested change, without the export the replacement regenerates.
        patch = subprocess.run(
            [
                "git",
                "diff",
                "--binary",
                "--no-renames",
                "--full-index",
                parent,
                old,
                "--",
                ".",
                f":(exclude){EXPORT_PATH}",
            ],
            cwd=self.repo,
            env=_env(network=False),
            capture_output=True,
            timeout=120,
        )
        if patch.returncode != 0:
            raise _Halt(f"cannot read the tested change: {_bounded(patch.stderr)}")

        workspace = Path(current.workspace)
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="recovery-", dir=workspace))
        try:
            checkout = self._combine(scratch, tip, patch.stdout)
            combined = _git(checkout, "rev-parse", "HEAD")
            tree = _git(checkout, "rev-parse", "HEAD^{tree}")
            paths = _names(
                subprocess.run(
                    ["git", "diff", "--name-only", "-z", "--no-renames", tip, combined],
                    cwd=checkout,
                    env=_env(network=False),
                    capture_output=True,
                    timeout=120,
                ).stdout
            )
            prepared = _candidate(self.key, tip, tree, combined, checkout, paths)
            verdict = self.recheck(prepared)
            if not verdict.passed:
                raise _Halt(
                    f"reconstructed commit failed its checks: "
                    f"{verdict.reason or verdict.verdict}",
                    next_action=_REVIEW,
                )
            if (verdict.combined_oid, verdict.parent_oid, verdict.tree_oid) != (
                combined,
                tip,
                tree,
            ):
                raise _Halt("checks ran on a different commit than the reconstruction")
            self._require_closed()
            new, sha = self._replacement(checkout, tip, combined)
            ref = REPLACEMENT_REFS + self.token
            _git(checkout, "update-ref", ref, new)
            _git(
                self.repo,
                "fetch",
                "-q",
                "--no-tags",
                "--no-write-fetch-head",
                str(checkout),
                f"+{ref}:{ref}",
            )
            if _git(self.repo, "rev-parse", "--verify", ref) != new:
                raise _Halt("replacement ref did not pin the commit")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        detail = {
            "export_sha256": sha,
            "oid": new,
            "parent": tip,
            "ref": ref,
            "replaced_ref": old_ref,
            "replaces": old,
            "sync": "pending",
        }
        self.store.replace_publication(
            self.run, self.key, _canonical(detail).decode(), final_oid=new
        )
        self._reload()

    def _combine(self, scratch: Path, tip: str, patch: bytes) -> Path:
        common = GitClient(self.repo).common_dir()
        if common is None:
            raise _Halt("cannot resolve the primary object store")
        checkout = scratch / "checkout"
        fmt = "sha1" if len(tip) == 40 else "sha256"
        _git(
            scratch,
            "init",
            "-q",
            "--template=",
            f"--object-format={fmt}",
            str(checkout),
        )
        alternates = checkout / ".git" / "objects" / "info" / "alternates"
        alternates.parent.mkdir(parents=True, exist_ok=True)
        alternates.write_text(f"{(common / 'objects').resolve()}{os.linesep}")
        _git(checkout, "checkout", "-q", "--detach", tip)
        if patch:
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "apply",
                    "--3way",
                    "--binary",
                    "--whitespace=nowarn",
                    "-",
                ],
                cwd=checkout,
                env=_env(network=False),
                input=patch,
                capture_output=True,
                timeout=120,
            )
            if proc.returncode != 0:
                raise _Halt(
                    "the tested change conflicts with origin: "
                    + (_bounded(proc.stderr + proc.stdout) or "patch did not apply"),
                    next_action="resolve the post-close conflict by hand; "
                    "the worker retry is not spent",
                )
        tree = _git(checkout, "write-tree")
        message = f"{self.issue}: recovered candidate on {tip}\n"
        combined = _git(checkout, "commit-tree", tree, "-p", tip, data=message.encode())
        _git(checkout, "update-ref", "refs/ortus/combined", combined)
        _git(checkout, "checkout", "-q", "--detach", combined)
        return checkout

    def _replacement(self, checkout: Path, tip: str, combined: str) -> tuple[str, str]:
        """Commit the rechecked tree plus a fresh export on ``tip``; prove its shape."""
        target = self.repo / EXPORT_PATH
        before = _read(target)
        reason = self.export(self.repo)
        if reason:
            _restore(target, before)
            raise _Halt(f"export failed: {reason}")
        self._primary_at(self.facts["parent"], allowed={EXPORT_PATH})
        data = _read(target)
        if data is None:
            raise _Halt("export produced no file")
        sha = hashlib.sha256(data).hexdigest()
        index = Path(tempfile.mkdtemp(prefix="index-", dir=checkout.parent)) / "index"
        _git(checkout, "read-tree", f"{combined}^{{tree}}", index=index)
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
        identity = Publisher(self.claims, self.run_id)._identity()
        new = _git(
            checkout,
            "commit-tree",
            tree,
            "-p",
            tip,
            data=self.facts["message"].encode(),
            identity=identity,
        )
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", new).split()
        changed = subprocess.run(
            [
                "git",
                "diff-tree",
                "-r",
                "-z",
                "--no-renames",
                "--name-only",
                combined,
                new,
            ],
            cwd=checkout,
            env=_env(network=False),
            capture_output=True,
            timeout=120,
        )
        if (
            parents != [new, tip]
            or changed.returncode != 0
            or _names(changed.stdout) not in ((), (EXPORT_PATH,))
        ):
            raise _Halt("replacement commit changes more than the export")
        return new, sha


__all__ = [
    "RECOVERY_COMMAND",
    "REPLACEMENT_REFS",
    "Recovery",
    "resume_publication",
]
