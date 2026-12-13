"""Read private attempts without running Git in worker-controlled repositories."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path


class HandoffError(ValueError):
    """Leave the private workspace and journal intact for inspection."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise HandoffError(message)


def _regular(path: Path) -> Path:
    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and path.resolve(strict=True) == path,
        "unsafe private Git file",
    )
    return path


def _tip(source: Path, ref: str) -> str:
    _require(not os.path.lexists(source / "commondir"), "redirected private repository")
    head = _regular(source / "HEAD").read_bytes()
    _require(head == f"ref: {ref}\n".encode(), "wrong private HEAD")
    loose = source / ref
    if os.path.lexists(loose):
        raw = _regular(loose).read_bytes()
    else:
        packed = _regular(source / "packed-refs").read_bytes().splitlines()
        rows = [row for row in packed if row.endswith(b" " + ref.encode())]
        _require(len(rows) == 1, "wrong packed branch tip")
        raw = rows[0].removesuffix(b" " + ref.encode()) + b"\n"
    _require(
        bool(re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?\n", raw)), "invalid tip"
    )
    return raw.decode().strip()


def _git(
    repo: Path, *args: str, worktree: Path | None = None, data: bytes | None = None
) -> bytes:
    # Never discover a repository in the checkout or inherit worker/global
    # configuration, object replacements, alternates, hooks or filter drivers.
    command = ["git", "--git-dir=.", "-c", "core.hooksPath=/dev/null"]
    if worktree:
        command.append(f"--work-tree={worktree}")
    process = subprocess.run(
        [*command, *args],
        cwd=repo,
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ALLOW_PROTOCOL": "",
        },
        stdin=subprocess.DEVNULL if data is None else None,
        input=data,
        capture_output=True,
        timeout=120,
    )
    # Status can otherwise succeed after warning it could not read a directory.
    _require(
        process.returncode == 0 and not (worktree and process.stderr),
        f"private Git {args[0]} failed",
    )
    return process.stdout


def _ingest(
    repo: Path, source: Path, ref: str, oid: str, *, live: bool = False
) -> None:
    """Import only object data. Even a local fetch would run upload-pack in source."""
    _require(_tip(source, ref) == oid, "wrong branch tip")
    fmt = "sha1" if len(oid) == 40 else "sha256"
    _git(repo, "init", "--bare", "--template=", f"--object-format={fmt}")
    objects = source / "objects"
    _require(objects.resolve(strict=True) == objects, "linked object store")
    for directory in objects.iterdir():
        if directory.name == "pack":
            pattern = rf"pack-[0-9a-f]{{{len(oid)}}}\.(pack|idx)"
        elif re.fullmatch("[0-9a-f]{2}", directory.name):
            pattern = rf"[0-9a-f]{{{len(oid) - 2}}}"
        else:
            continue
        _require(directory.resolve(strict=True) == directory, "linked object directory")
        dest = repo / "objects" / directory.name
        dest.mkdir(exist_ok=True)
        for path in directory.iterdir():
            if re.fullmatch(pattern, path.name):
                # A disposable poll can read objects in place. Only the frozen
                # handoff needs an independent, fully checked copy of history.
                if live:
                    (dest / path.name).symlink_to(_regular(path))
                else:
                    shutil.copyfile(_regular(path), dest / path.name)
    _git(repo, "update-ref", ref, oid)
    _git(repo, "symbolic-ref", "HEAD", ref)
    if not live:
        _git(repo, "fsck", "--full", "--no-reflogs", "--no-dangling")
