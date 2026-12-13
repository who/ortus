"""Optional scheduling evidence from a full bd show packet."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping
from unicodedata import normalize

from ortus.core.parallel.state import work_revision

SoloReason = Literal["missing", "invalid", "stale"]
_FIELDS = ("writes", "changes", "uses", "exclusive")


@dataclass(frozen=True)
class WorkScope:
    """Only scopes with no solo reason may run alongside other work."""

    solo_reason: SoloReason | None
    writes: frozenset[str] = frozenset()
    changes: frozenset[str] = frozenset()
    uses: frozenset[str] = frozenset()
    exclusive: frozenset[str] = frozenset()
    # CodeGraph resolves exact spellings. Equality still compares collision keys.
    change_spellings: frozenset[str] = field(default=frozenset(), compare=False, repr=False)


def collision_key(value: str) -> str:
    """Compare declared and observed names conservatively across filesystems."""
    return normalize("NFC", normalize("NFC", value).casefold())


def _entries(parent: Path) -> dict[str, str | None]:
    """Index one directory, marking any colliding spellings as ambiguous."""
    names: dict[str, str | None] = {}
    try:
        for entry in parent.iterdir():
            key = collision_key(entry.name)
            names[key] = None if key in names else entry.name
    except FileNotFoundError:
        # A declaration may introduce an entire new subtree.
        pass
    return names


class _Paths:
    def __init__(self, repo: Path):
        self.root = repo.resolve(strict=True)
        self.directories: dict[Path, dict[str, str | None]] = {}

    def path(self, value: str) -> str:
        if "::" in value or not value.isprintable() or any(c in value for c in "\\*?["):
            raise ValueError("invalid repository path")
        parent = self.root
        for part in value.split("/"):
            key = collision_key(part)
            if key in ("", ".", "..", ".git") or part != part.strip():
                raise ValueError("expected a relative path without traversal")
            if parent not in self.directories:
                self.directories[parent] = _entries(parent)
            # Remember new components too, across writes, changes and uses.
            name = self.directories[parent].setdefault(key, part)
            if name is None or normalize("NFC", name) != normalize("NFC", part):
                raise ValueError("ambiguous path spelling")
            parent = parent / name
            # Even an in-tree link would give its target a second key.
            if parent.is_symlink():
                raise ValueError("symlink alias")
        return collision_key(value)

    def symbol(self, value: str) -> str:
        path, _, symbol = value.partition("::")
        if not all(part.isidentifier() for part in symbol.split(".")):
            raise ValueError("expected path::qualified.symbol")
        return f"{self.path(path)}::{collision_key(symbol)}"


def parse_scope(repo: Path, issue: Mapping[str, Any]) -> WorkScope:
    """Isolate missing or unreliable forecasts without changing readiness."""
    metadata = issue.get("metadata", {})
    if not isinstance(metadata, dict):
        return WorkScope("invalid")
    if "parallel_scope_v1" not in metadata:
        return WorkScope("missing")
    raw = metadata["parallel_scope_v1"]
    if not isinstance(raw, dict) or raw.keys() != {"revision", *_FIELDS}:
        return WorkScope("invalid")
    for field in _FIELDS:
        values = raw[field]
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            return WorkScope("invalid")
    if not any(raw[field] for field in _FIELDS):
        return WorkScope("invalid")
    if any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", v)
        for v in raw["exclusive"]
    ):
        return WorkScope("invalid")
    try:
        if not re.fullmatch("[0-9a-f]{64}", raw["revision"]):
            return WorkScope("invalid")
        if raw["revision"] != work_revision(issue):
            return WorkScope("stale")
        paths = _Paths(repo)
        return WorkScope(
            solo_reason=None,
            writes=frozenset(map(paths.path, raw["writes"])),
            changes=frozenset(map(paths.symbol, raw["changes"])),
            uses=frozenset(map(paths.symbol, raw["uses"])),
            exclusive=frozenset(map(collision_key, raw["exclusive"])),
            change_spellings=frozenset(raw["changes"]),
        )
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        # Incomplete tracker data or an unresolvable path invalidates all keys.
        return WorkScope("invalid")
