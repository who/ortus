"""Confirm tracker sync and exact branch reachability before counting an issue.

Publication leaves a pinned local commit and a closed issue. Neither the
tracker push nor the Git push alone is credit: dependents stay held until
both are proven and the primary branch carries the exact commit. Each step
is journaled through ``RunStore.intent`` and ``RunStore.receipt``:

- ``tracker``: ``bd dolt push`` to the destination recorded in the intent,
  repeated idempotently until it succeeds, then the close token read back.
- ``git``: one non-force push of the pinned OID to the integration ref on
  ``origin``. Before any push, and after any ambiguous reply, the remote
  branch is fetched and the exact commit's ancestry decides; a remote that
  advanced without containing the commit is handed to recovery.
- ``confirmation``: a guarded fast-forward of the primary checkout, then the
  token read once more. Only that receipt moves the attempt to ``confirmed``,
  which is what frees its reservation and lets dependents dispatch.

A repository without a Git remote is local-only: both remote steps record a
skip receipt and no remote command runs. A destination whose identity changed
since its intent is a PLAN-GAP, never a guess.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from ortus.core.git import GitClient
from ortus.core.parallel.prepare import _bounded, _env
from ortus.core.parallel.publish import EXPORT_OWNED, EXPORT_PATH
from ortus.core.parallel.state import Run, RunStore, StateError, _canonical

Outcome = Literal["confirmed", "pending", "refused"]
#: Push the tracker to its remote inside ``repo``. Returns "" or the reason.
TrackerPush = Callable[[Path], str]
#: A stable identity for the tracker destination ``TrackerPush`` writes to.
TrackerTarget = Callable[[Path], str]
LOCAL = "local-only"


class Tracker(Protocol):
    def show(self, issue_id: str) -> dict[str, Any]: ...


def push_tracker(repo: Path) -> str:
    """`bd dolt push`: idempotent, so a lost reply is simply repeated."""
    proc = subprocess.run(
        ["bd", "dolt", "push"],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
    )
    if proc.returncode == 0:
        return ""
    return _bounded(proc.stderr) or f"bd dolt push exited {proc.returncode}"


def tracker_target(repo: Path) -> str:
    """The configured Dolt remotes, as bd lists them."""
    proc = subprocess.run(
        ["bd", "dolt", "remote", "list", "--json"],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return ""
    try:
        return _canonical(json.loads(proc.stdout or b"null")).decode()
    except ValueError:
        return ""


def _remote_git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Every network Git command. Local-only confirmation never calls this."""
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        env=dict(_env(network=True), GIT_TERMINAL_PROMPT="0"),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        env=_env(network=False),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
    )


def _out(proc: subprocess.CompletedProcess[bytes]) -> str:
    return proc.stdout.decode().strip() if proc.returncode == 0 else ""


@dataclass(frozen=True)
class Confirmation:
    """Whether one published issue may now count, and what to do if not."""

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


def _plan_gap(interface: str, evidence: str) -> _Halt:
    return _Halt(
        f"PLAN-GAP: {interface} changed since its intent ({evidence})",
        path=interface,
        next_action="preserve the candidate state and route to planning or review",
    )


def confirm_publication(
    store: RunStore,
    run_id: str,
    attempt_id: str,
    bd: Tracker,
    *,
    push: TrackerPush = push_tracker,
    target: TrackerTarget = tracker_target,
) -> Confirmation:
    """Prove both syncs and the local branch, then record one confirmation.

    ``pending`` leaves the attempt publishing, so no dependent dispatches and
    a replay resumes from the last receipt. ``confirmed`` is recorded once
    per issue and token and is the only outcome that grants credit.
    """
    run = store.load(run_id)
    claim = run.owner(attempt_id)
    attempt = claim.current
    if attempt.phase == "confirmed":
        return Confirmation(
            "confirmed", claim.issue_id, final_oid=attempt.final_oid or ""
        )
    if attempt.phase != "publishing" or attempt.final_oid is None:
        return Confirmation(
            "refused",
            claim.issue_id,
            f"attempt is {attempt.phase} without a pinned commit",
            next_action="finish publication before confirming it",
        )
    try:
        return _Sync(store, run, attempt_id, bd, push, target).resume()
    except _Halt as halt:
        return Confirmation(
            "pending",
            claim.issue_id,
            halt.reason,
            final_oid=attempt.final_oid,
            path=halt.path,
            next_action=halt.next_action
            or "inspect tracker and remote, then replay confirmation",
        )
    except (OSError, StateError, subprocess.SubprocessError) as exc:
        return Confirmation(
            "pending",
            claim.issue_id,
            f"confirmation interrupted: {exc}",
            final_oid=attempt.final_oid,
            next_action="inspect tracker and remote, then replay confirmation",
        )


class _Sync:
    def __init__(
        self,
        store: RunStore,
        run: Run,
        key: str,
        bd: Tracker,
        push: TrackerPush,
        target: TrackerTarget,
    ):
        self.store = store
        self.repo = store.repo
        self.run = run
        self.key = key
        self.bd = bd
        self.push = push
        self.target = target
        claim = run.owner(key)
        self.issue = claim.issue_id
        self.actor = claim.actor
        actions = {a.name: a for a in claim.current.actions}
        facts = json.loads(actions["close"].intent)
        self.token: str = facts["token"]
        self.branch: str = facts["branch"]
        self.parent: str = facts["parent"]
        commit = json.loads(actions["commit"].receipt or "{}")
        self.oid: str = claim.current.final_oid or ""
        self.ref: str = commit["ref"]

    # -- journal -------------------------------------------------------------

    def _last(self):
        return self.run.owner(self.key).current.actions[-1]

    def _names(self) -> list[str]:
        return [a.name for a in self.run.owner(self.key).current.actions]

    def _intent(self, name: str, facts: dict[str, str]) -> None:
        self.run = self.store.intent(
            self.run, self.key, name, _canonical(facts).decode()
        )

    def _receipt(self, name: str, facts: dict[str, str]) -> None:
        self.run = self.store.receipt(
            self.run, self.key, name, _canonical(facts).decode()
        )

    def _recorded(self, name: str) -> dict[str, str]:
        action = next(
            a for a in self.run.owner(self.key).current.actions if a.name == name
        )
        return json.loads(action.intent)

    # -- the three steps -----------------------------------------------------

    def resume(self) -> Confirmation:
        self._prove_pin()
        destination = self._destinations()
        if "tracker" not in self._names():
            self._prove_token()
            self._intent("tracker", destination)
        if self._last().name == "tracker" and self._last().receipt is None:
            self._same_destination(self._recorded("tracker"), destination, "tracker")
            self._sync_tracker(destination)

        if "git" not in self._names():
            self._intent(
                "git",
                {
                    "mode": destination["mode"],
                    "remote": destination["git"],
                    "ref": f"refs/heads/{self.branch}",
                    "oid": self.oid,
                },
            )
        if self._last().name == "git" and self._last().receipt is None:
            recorded = self._recorded("git")
            if recorded["remote"] != destination["git"]:
                raise _plan_gap("git remote", "origin push URL differs")
            self._sync_git(destination["mode"])

        if "confirmation" not in self._names():
            self._intent(
                "confirmation",
                {"branch": self.branch, "from": self.parent, "to": self.oid},
            )
        self._advance_primary()
        self._prove_token()
        self._receipt(
            "confirmation", {"issue": self.issue, "token": self.token, "oid": self.oid}
        )
        return Confirmation("confirmed", self.issue, final_oid=self.oid, path=self.ref)

    def _prove_pin(self) -> None:
        pinned = _out(_git(self.repo, "rev-parse", "--verify", "--quiet", self.ref))
        if pinned != self.oid:
            raise _Halt(
                "publication ref no longer pins the committed OID",
                path=self.ref,
                next_action="restore the pinned ref from the journal before syncing",
            )

    def _destinations(self) -> dict[str, str]:
        """Read both configured targets before any effect."""
        remotes = _git(self.repo, "remote")
        if remotes.returncode != 0:
            raise _Halt("cannot read the configured Git remotes")
        names = remotes.stdout.decode().split()
        if not names:
            return {"mode": LOCAL, "git": LOCAL, "tracker": LOCAL}
        if "origin" not in names:
            raise _Halt("Git remotes are configured but none is origin")
        url = _out(_git(self.repo, "remote", "get-url", "--push", "origin"))
        tracker = self.target(self.repo)
        if not url or not tracker:
            raise _Halt(
                "cannot verify the configured Git or tracker destination",
                next_action="restore the origin URL and Dolt remote, then replay",
            )
        return {"mode": "remote", "git": url, "tracker": tracker}

    @staticmethod
    def _same_destination(
        recorded: dict[str, str], current: dict[str, str], interface: str
    ) -> None:
        if recorded != current:
            raise _plan_gap(interface, "destination identity differs")

    def _prove_token(self) -> None:
        row = self.bd.show(self.issue)
        metadata = row.get("metadata")
        if not (
            row.get("status") == "closed"
            and isinstance(metadata, dict)
            and metadata.get("ortus_publication") == self.token
        ):
            raise _Halt(
                f"tracker no longer shows {self.issue} closed by this publication",
                next_action="read the issue: never reopen it; route to recovery",
            )

    def _sync_tracker(self, destination: dict[str, str]) -> None:
        if destination["mode"] == LOCAL:
            self._prove_token()
            self._receipt("tracker", {"skipped": LOCAL, "token": self.token})
            return
        reason = self.push(self.repo)
        if reason:
            raise _Halt(
                f"tracker sync failed: {reason}",
                next_action="replay confirmation; the tracker push is idempotent",
            )
        self._prove_token()
        self._receipt(
            "tracker", {"pushed": destination["tracker"], "token": self.token}
        )

    def _sync_git(self, mode: str) -> None:
        if mode == LOCAL:
            self._receipt("git", {"skipped": LOCAL, "oid": self.oid})
            return
        tip = self._remote_contains()
        if tip is None:
            push = _remote_git(
                self.repo,
                "push",
                "--no-verify",
                "origin",
                f"{self.oid}:refs/heads/{self.branch}",
            )
            # Success or not, only the fetched branch's ancestry decides.
            tip = self._remote_contains()
            if tip is None:
                raise _Halt(
                    "remote branch does not contain the publication: "
                    + (_bounded(push.stderr) or "push reply lost"),
                    path=f"refs/heads/{self.branch}",
                    next_action="replay confirmation; ancestry is checked first",
                )
        self._receipt("git", {"oid": self.oid, "remote_tip": tip})

    def _remote_contains(self) -> str | None:
        """The remote tip when it contains the exact OID, else None.

        Raises for a remote that advanced without the commit: another push
        would be refused anyway, and recovery owns that case.
        """
        ref = f"refs/heads/{self.branch}"
        listed = _remote_git(self.repo, "ls-remote", "--refs", "origin", ref)
        if listed.returncode != 0:
            raise _Halt(
                f"cannot read origin {ref}: {_bounded(listed.stderr)}",
                next_action="replay confirmation once the remote answers",
            )
        tip = next(
            (
                line.split()[0]
                for line in listed.stdout.decode().splitlines()
                if line.split()[1:] == [ref]
            ),
            "",
        )
        if not tip:
            return None
        if _git(self.repo, "cat-file", "-e", f"{tip}^{{commit}}").returncode != 0:
            fetched = _remote_git(
                self.repo,
                "fetch",
                "-q",
                "--no-tags",
                "--no-write-fetch-head",
                "origin",
                f"+{ref}:refs/remotes/origin/{self.branch}",
            )
            if fetched.returncode != 0:
                raise _Halt(
                    f"cannot fetch origin {ref}: {_bounded(fetched.stderr)}",
                    next_action="replay confirmation once the remote answers",
                )
        if (
            _git(self.repo, "merge-base", "--is-ancestor", self.oid, tip).returncode
            == 0
        ):
            return tip
        if (
            _git(self.repo, "merge-base", "--is-ancestor", tip, self.oid).returncode
            == 0
        ):
            return None
        raise _Halt(
            f"origin {ref} advanced to {tip} without the publication",
            path=ref,
            next_action="hand the attempt to recovery; never force-push",
        )

    # -- the local branch ----------------------------------------------------

    def _advance_primary(self) -> None:
        """Fast-forward the primary to the publication without touching operator work."""
        head = _out(_git(self.repo, "rev-parse", "--verify", "HEAD"))
        branch = _out(_git(self.repo, "symbolic-ref", "--short", "-q", "HEAD"))
        if branch != self.branch:
            raise _Halt(f"primary checkout is not on {self.branch}")
        if head not in (self.parent, self.oid):
            raise _Halt(
                f"integration head moved from {self.parent} to {head}",
                next_action="hand the attempt to recovery",
            )
        published = _git(self.repo, "cat-file", "blob", f"{self.oid}:{EXPORT_PATH}")
        if published.returncode != 0:
            raise _Halt("publication carries no export", path=EXPORT_PATH)
        expected = hashlib.sha256(published.stdout).hexdigest()
        self._only_owned_dirt(expected)
        if head == self.oid:
            return
        target = self.repo / EXPORT_PATH
        data = None
        if EXPORT_PATH in self._dirty():
            # Hash guard: reset only the exact bytes this publication owns.
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() != expected:
                raise _Halt("export edited during confirmation", path=EXPORT_PATH)
            self._clear_export(target)
        # Abort on any edit that landed while the export was being reset.
        dirty = self._dirty()
        if dirty:
            if data is not None:
                target.write_bytes(data)
            raise _Halt(
                "primary checkout changed during confirmation",
                path=dirty[0],
                next_action="leave the edits in place and resolve them by hand",
            )
        merged = _git(self.repo, "merge", "--ff-only", self.oid)
        if merged.returncode != 0:
            if data is not None:
                target.write_bytes(data)
            raise _Halt(f"fast-forward failed: {_bounded(merged.stderr)}")
        now = _out(_git(self.repo, "rev-parse", "--verify", "HEAD"))
        if now != self.oid or self._dirty():
            raise _Halt(
                "primary did not land exactly on the publication", path=self.oid
            )

    def _clear_export(self, target: Path) -> None:
        """Return the export to HEAD's state, absent when HEAD does not track it.

        A repository that never committed the export holds the regenerated one
        as an untracked file, which ``git restore --source=HEAD`` cannot reset;
        unstage and remove it instead so the fast-forward can write it.
        """
        tracked = _git(self.repo, "cat-file", "-e", f"HEAD:{EXPORT_PATH}")
        if tracked.returncode == 0:
            restored = _git(
                self.repo,
                "restore",
                "--source=HEAD",
                "--staged",
                "--worktree",
                "--",
                EXPORT_PATH,
            )
            if restored.returncode != 0:
                raise _Halt(f"cannot reset the export: {_bounded(restored.stderr)}")
            return
        _git(self.repo, "rm", "-q", "--cached", "--ignore-unmatch", "--", EXPORT_PATH)
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise _Halt(f"cannot clear the untracked export: {exc}") from exc

    def _dirty(self) -> list[str]:
        dirty = GitClient(self.repo).dirty_paths()
        if dirty is None:
            raise _Halt("cannot read the primary checkout")
        return sorted(dirty - EXPORT_OWNED)

    def _only_owned_dirt(self, expected: str) -> None:
        """Only a byte-identical coordinator export may be dirty."""
        dirty = self._dirty()
        foreign = [p for p in dirty if p != EXPORT_PATH]
        if foreign:
            raise _Halt(
                "primary checkout has operator edits",
                path=foreign[0],
                next_action="leave the edits in place and resolve them by hand",
            )
        if dirty:
            target = self.repo / EXPORT_PATH
            actual = (
                hashlib.sha256(target.read_bytes()).hexdigest()
                if target.exists()
                else "absent"
            )
            if actual != expected:
                raise _Halt(
                    "export differs from the published one",
                    path=EXPORT_PATH,
                    next_action="preserve the file and compare it with the tracker",
                )


__all__ = [
    "Confirmation",
    "LOCAL",
    "confirm_publication",
    "push_tracker",
    "tracker_target",
]
