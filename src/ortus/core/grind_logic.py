"""Pure-logic helpers for `ortus grind` — condition builder + flock holder.

The IO orchestration lives in commands/grind.py; this module is what
the unit tests pin behavior on.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from typing import Iterator, Optional

import portalocker
from portalocker.exceptions import LockException

from ortus.core.git import GitClient


CONDITION_CEILING = 4000
CONDITIONS_PACKAGE = "ortus.prompts.conditions"


class ConditionTooLong(ValueError):
    """The built condition exceeds the FR-004 4000-char ceiling."""


class CanonicalConditionMissing(FileNotFoundError):
    """The canonical condition file is absent or still a TODO placeholder."""


def _read_canonical() -> str:
    res = files(CONDITIONS_PACKAGE).joinpath("queue-zero.txt")
    if not res.is_file():
        raise CanonicalConditionMissing(
            f"canonical condition file missing in {CONDITIONS_PACKAGE}"
        )
    text = res.read_text(encoding="utf-8")
    if text.lstrip().startswith("TODO PLACEHOLDER"):
        raise CanonicalConditionMissing("canonical condition is still a TODO placeholder")
    return text


@dataclass(frozen=True)
class BuiltCondition:
    text: str

    def __post_init__(self) -> None:
        if len(self.text) > CONDITION_CEILING:
            raise ConditionTooLong(
                f"built condition is {len(self.text)} chars; "
                f"FR-004 ceiling is {CONDITION_CEILING}"
            )


def build_condition(
    custom: Optional[str] = None,
    *,
    max_tasks: int = 0,
    max_iters: int = 0,
) -> BuiltCondition:
    """Compose the /goal condition.

    Mirrors goal.sh build_condition(): custom verbatim if supplied;
    otherwise canonical text with early-stop clauses trimmed per the
    presence/absence of max_tasks/max_iters and the <NTASKS>/<NITERS>
    placeholders substituted.
    """
    if custom:
        return BuiltCondition(custom)

    body = _read_canonical()
    has_tasks = max_tasks > 0
    has_iters = max_iters > 0

    if not has_tasks and not has_iters:
        # Drop the whole "You may stop early if EITHER" block and collapse
        # the now-adjacent blank lines.
        body = _drop_block(body)
    elif has_tasks and not has_iters:
        body = _drop_b_line(body)
    elif not has_tasks and has_iters:
        body = _drop_a_line(body)
    # Both: leave intact.

    body = body.replace("<NTASKS>", str(max_tasks))
    body = body.replace("<NITERS>", str(max_iters))
    return BuiltCondition(body)


_BLOCK_START = "You may stop early if EITHER:"
_BLOCK_END_PREFIX = "(b) you have used"


def _drop_block(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if not inside and line.strip() == _BLOCK_START:
            inside = True
            continue
        if inside:
            if line.startswith(_BLOCK_END_PREFIX):
                inside = False  # line itself dropped
                continue
            continue
        out.append(line)
    # Collapse runs of blank lines.
    collapsed: list[str] = []
    prev_blank = False
    for line in out:
        if not line.strip():
            if prev_blank:
                continue
            prev_blank = True
        else:
            prev_blank = False
        collapsed.append(line)
    return "\n".join(collapsed).rstrip("\n") + "\n"


def _drop_b_line(text: str) -> str:
    """Remove the (b) line; rewrite (a)'s trailing ', OR' → '.'."""
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith(_BLOCK_END_PREFIX):
            continue
        if "issues in this session" in line and line.rstrip().endswith(", OR"):
            line = line[: line.rfind(", OR")] + "."
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _drop_a_line(text: str) -> str:
    """Remove the (a) line; (b) is already terminated with a period."""
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("(a) you have closed") and "OR" in line:
            continue
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


# --- flock --------------------------------------------------------------


class FlockError(RuntimeError):
    """The repository lock cannot be used safely."""


class FlockBusy(FlockError):
    """Another exclusive operation holds the repository lock."""

    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"flock is actively held at {path}{_holder_detail(path)}")


def _holder_detail(path: Path) -> str:
    """A contender may see an older client, or a write still in progress."""
    try:
        with path.open("rb") as stream:
            data = stream.read(8192)
        if len(data) == 8192:
            return ""
        record = json.loads(data)
        pid = record["pid"]
        operation = record["operation"]
        started = record["started_at"]
        root = record["root"]
        if (
            type(pid) is int
            and pid > 0
            and isinstance(operation, str)
            and operation
            and operation.isprintable()
            and root == str(path.parent.parent)
            and isinstance(started, str)
            and started.isprintable()
            and datetime.fromisoformat(started).tzinfo is not None
        ):
            return f" (pid {pid}, operation {operation}, root {root}, started {started})"
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return ""


def _open_lock(path: str, flags: int) -> int:
    # Rewriting the record must never truncate a symlink target.
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


@contextlib.contextmanager
def grind_flock(
    repo: Path, operation: str = "grind", *, parallel: bool = False
) -> Iterator[Path]:
    """Take the main checkout's nonblocking lock, shared by all worktrees."""
    repo = repo.resolve()
    root = GitClient(repo).main_checkout()
    if root is None:
        if parallel or (repo / ".git").exists():
            raise FlockError(f"cannot identify the main checkout for {repo}")
        root = repo  # Standalone bd-only repositories have no Git identity.
    lockfile = root / ".beads" / "ortus.flock"
    lock = portalocker.Lock(
        str(lockfile),
        mode="a+b",
        opener=_open_lock,
        flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        fail_when_locked=True,
    )
    try:
        lockfile.parent.mkdir(parents=True, exist_ok=True)
        stream = lock.acquire()
    except LockException as exc:
        raise FlockBusy(lockfile) from exc
    except OSError as exc:
        raise FlockError(f"cannot open {lockfile}: {exc}") from exc
    try:
        if parallel and repo != root:
            raise FlockError(f"parallel grind requires the main checkout at {root}")
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FlockError(f"unsafe lock file at {lockfile}")
        record = {
            "pid": os.getpid(),
            "operation": operation,
            "root": str(root),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        stream.truncate(0)
        stream.write(json.dumps(record).encode("ascii"))
        stream.flush()
        yield lockfile
    finally:
        lock.release()
