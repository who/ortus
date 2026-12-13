"""Optional scheduling evidence from a full bd show packet."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence
from unicodedata import normalize

from ortus.core import output
from ortus.core.bd import BdClient, BdError
from ortus.core.parallel.state import work_revision

SoloReason = Literal["missing", "invalid", "stale"]
_FIELDS = ("writes", "changes", "uses", "exclusive")
_KEY = "parallel_scope_v1"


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
    if _KEY not in metadata:
        return WorkScope("missing")
    raw = metadata[_KEY]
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


class ScopeAttachError(ValueError):
    """The forecast was refused, or the tracker did not store it faithfully."""


def attach_scope(
    repo: Path,
    issue_id: str,
    declared: Mapping[str, Any],
    *,
    client: BdClient | None = None,
) -> dict[str, Any]:
    """Seal a forecast to the issue's current revision and store it.

    Call it after every dependency edge exists, because edges are part of the
    revision. Other metadata keys survive, and an identical forecast already
    in place is left untouched.
    """
    if not isinstance(declared, Mapping) or set(declared) != set(_FIELDS):
        raise ScopeAttachError(
            "expected exactly the lists " + ", ".join(_FIELDS) + " (no revision)"
        )
    bd = client or BdClient(repo)
    issue = bd.show(issue_id)
    if issue.get("id") != issue_id:
        raise ScopeAttachError(f"bd show answered for {issue.get('id')!r}")
    metadata = issue.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ScopeAttachError("existing metadata is not an object")
    scope = {"revision": work_revision(issue), **{f: declared[f] for f in _FIELDS}}
    candidate = dict(issue, metadata={**metadata, _KEY: scope})
    reason = parse_scope(repo, candidate).solo_reason
    if reason is not None:
        raise ScopeAttachError(f"forecast is {reason}; nothing was written")
    if metadata.get(_KEY) == scope:
        output.progress("plan", f"{issue_id}: identical scope already attached")
        return scope

    output.progress("plan", f"{issue_id}: attaching {_KEY}")
    bd.merge_metadata(issue_id, {_KEY: scope})
    stored = bd.show(issue_id).get("metadata") or {}
    others = {k: v for k, v in metadata.items() if k != _KEY}
    if not isinstance(stored, dict) or stored.get(_KEY) != scope:
        raise ScopeAttachError("tracker did not round-trip the nested scope")
    if {k: v for k, v in stored.items() if k != _KEY} != others:
        raise ScopeAttachError("tracker changed unrelated metadata keys")
    if parse_scope(repo, bd.show(issue_id)).solo_reason is not None:
        # Someone edited the issue between the read and the write.
        raise ScopeAttachError("issue changed during attachment; scope is stale")
    output.progress("plan", f"done ({issue_id} scope bound to {scope['revision'][:12]})")
    return scope


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m ortus.core.parallel.scope REPO ID JSON`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        print(
            "usage: python -m ortus.core.parallel.scope REPO ID "
            "'{\"writes\": [], \"changes\": [], \"uses\": [], \"exclusive\": []}'",
            file=sys.stderr,
        )
        return 2
    repo, issue_id, raw = args
    try:
        scope = attach_scope(Path(repo), issue_id, json.loads(raw))
    except (ScopeAttachError, BdError, json.JSONDecodeError, OSError) as exc:
        print(f"parallel scope not attached: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(scope, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
