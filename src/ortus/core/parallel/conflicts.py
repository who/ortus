"""Pairwise scheduling evidence for one integration HEAD and scope snapshot."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations, product
from pathlib import Path
from typing import Callable, Mapping

from ortus.core import output
from ortus.core.codegraph import (
    SYNC_FRESH,
    CodeGraphAdapter,
    CodeGraphMode,
    CodeGraphRpcError,
    CodeGraphUnavailable,
)
from ortus.core.git import GitClient
from ortus.core.parallel.scope import WorkScope, collision_key


@dataclass(frozen=True, order=True)
class Conflict:
    kind: str
    key: str
    caller: str = ""


Edges = dict[tuple[str, str], tuple[Conflict, ...]]
_Index = dict[str, set[str]]
_CALLER = re.compile(r"- (.+?) \([^)]+\) - (.+):\d+(?:, \d+)*(?: — via .+)?")
_PAGE_SIZE = 100


def _callers(
    adapter: CodeGraphAdapter, repo: Path, change: str
) -> set[tuple[str, str]] | None:
    """Accept complete, file-scoped MCP answers only. None means unresolved."""
    path, symbol = change.split("::")
    callers: set[tuple[str, str]] = set()
    offset = 0
    total = None
    while True:
        reply = adapter.mcp_tools_call(
            repo,
            change[:119],
            tool="codegraph_callers",
            arguments={
                "file": path,
                "symbol": symbol,
                "limit": _PAGE_SIZE,
                "offset": offset,
            },
        )
        content = reply.get("content")
        if (
            reply.get("isError")
            or not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            raise CodeGraphUnavailable("invalid codegraph_callers response")
        answer = content[0]["text"].strip()
        # A file filter can fall back to a suffix match or all definitions.
        # Neither that nor an ambiguous location establishes independence.
        if not offset and (
            not (repo / path).is_file()
            or answer.startswith(f'Symbol "{symbol}" not found in the codebase')
            or answer.startswith(f"**Callers of {symbol} — ")
            or "\n> **Note:** no definition" in answer
            or "\n> **Note:** Aggregated results" in answer
        ):
            return None
        if not offset and answer == f'No callers found for "{symbol}"':
            return set()
        lines = [line for line in answer.splitlines() if line]
        header = lines.pop(0) if lines else ""
        match = re.fullmatch(
            rf"\*\*Callers of {re.escape(symbol)} \((\d+) found\)\*\*", header
        )
        if not match or not 0 < (count := int(match[1])) <= _PAGE_SIZE:
            raise CodeGraphUnavailable("unrecognized or stale codegraph_callers result")
        end = offset + count
        if len(lines) == count + 1:
            footer = lines.pop()
            prefix = f"callers {offset + 1}-{end}" if offset else str(end)
            suffix = "" if offset else " callers"
            page = re.fullmatch(
                rf"> Showing {prefix} of (\d+){suffix}(?:\.|; pass .+)", footer
            )
            if not page or (total is not None and total != int(page[1])):
                raise CodeGraphUnavailable("inconsistent CodeGraph caller pages")
            total = int(page[1])
        if len(lines) != count or (total is not None and end > total):
            raise CodeGraphUnavailable("incomplete CodeGraph caller list")
        for line in lines:
            row = _CALLER.fullmatch(line)
            if not row:
                raise CodeGraphUnavailable("unrecognized CodeGraph caller")
            callers.add(
                (collision_key(row[2]), collision_key(row[1].replace("::", ".")))
            )
        if total is None or end == total:
            return callers
        offset = end


def _resolve(
    git: GitClient,
    integration_oid: str,
    changes: set[str],
    adapter: CodeGraphAdapter,
    mode: CodeGraphMode,
    log: Callable[[str], None],
) -> dict[str, set[tuple[str, str]]]:
    """Omit unresolved lookups so the graph isolates only their owners."""

    def current() -> bool:
        return (
            bool(integration_oid)
            and git.head_oid() == integration_oid
            and git.is_clean()
        )

    resolved = {}
    try:
        if not current():
            raise CodeGraphUnavailable(
                "integration checkout does not match the expected HEAD"
            )
        probe = adapter.probe(git.repo, mode)
        if not probe.available:
            raise CodeGraphUnavailable(probe.reason or "CodeGraph unavailable")
        sync = adapter.refresh(git.repo, probe)
        if sync.freshness != SYNC_FRESH:
            raise CodeGraphUnavailable(sync.detail or sync.freshness)
        for change in sorted(changes):
            try:
                callers = _callers(adapter, git.repo, change)
            except (CodeGraphRpcError, CodeGraphUnavailable) as exc:
                if mode is CodeGraphMode.REQUIRED:
                    raise CodeGraphUnavailable(
                        f"codegraph_callers failed for {change[:119]}"
                    ) from exc
                log(
                    f"CodeGraph reduced coverage: caller lookup failed for {change[:119]}"
                )
                continue
            if callers is None:
                log(
                    f"CodeGraph reduced coverage: unresolved {change[:119]}, running owner alone"
                )
            else:
                resolved[change] = callers
        if not current():
            raise CodeGraphUnavailable(
                "integration checkout changed during caller lookup"
            )
    except CodeGraphUnavailable as exc:
        if mode is CodeGraphMode.REQUIRED:
            raise
        log(f"CodeGraph reduced coverage: {exc}. Serializing symbol changes.")
        return {}
    return resolved


def conflict_graph(
    git: GitClient,
    integration_oid: str,
    scopes: Mapping[str, WorkScope],
    *,
    adapter: CodeGraphAdapter,
    mode: CodeGraphMode,
    log: Callable[[str], None] = output.warn,
) -> Edges:
    """Return sorted undirected edges for active and proposed work.

    Rebuild the indexes on each snapshot. No result survives a change of
    integration commit, reservations or scope, even at the same issue IDs.
    """
    edges: dict[tuple[str, str], set[Conflict]] = defaultdict(set)
    writes: _Index = defaultdict(set)
    changes: _Index = defaultdict(set)
    uses: _Index = defaultdict(set)
    exclusive: _Index = defaultdict(set)
    spellings: _Index = defaultdict(set)
    methods: _Index = defaultdict(set)

    def add(left: str, right: str, reason: Conflict) -> None:
        if left != right:
            edges[min(left, right), max(left, right)].add(reason)

    def isolate(owner: str, reason: Conflict) -> None:
        for peer in scopes:
            add(owner, peer, reason)

    for owner, scope in scopes.items():
        if scope.solo_reason or not (
            scope.writes or scope.changes or scope.uses or scope.exclusive
        ):
            isolate(owner, Conflict("solo", f"{owner}:{scope.solo_reason or 'empty'}"))
            continue
        for key in scope.writes:
            writes[key].add(owner)
        for key in scope.exclusive:
            exclusive[key].add(owner)
        for key in scope.uses:
            uses[key].add(owner)
        for key in scope.changes:
            changes[key].add(owner)
            path, name = key.split("::")
            # MCP often reports a method without its enclosing class.
            methods[f"{path}::{name.split('.')[-1]}"].add(key)
        original = set()
        for change in scope.change_spellings:
            if collision_key(change) in scope.changes:
                spellings[change].add(owner)
                original.add(collision_key(change))
        for key in scope.changes - original:
            spellings[key].add(owner)

    for kind, index in (
        ("write", writes),
        ("change", changes),
        ("exclusive", exclusive),
    ):
        for key, owners in index.items():
            for left, right in combinations(owners, 2):
                add(left, right, Conflict(kind, key))
    for key in changes.keys() & uses.keys():
        for left, right in product(changes[key], uses[key]):
            add(left, right, Conflict("change-use", key))

    if mode is not CodeGraphMode.OFF and spellings:
        resolved = _resolve(git, integration_oid, set(spellings), adapter, mode, log)
        for change, owners in spellings.items():
            key = collision_key(change)
            if change not in resolved:
                for owner in owners:
                    isolate(owner, Conflict("unresolved", key))
                continue
            for path, name in resolved[change]:
                caller = f"{path}::{name}"
                for owner, peer in product(owners, writes.get(path, ())):
                    add(owner, peer, Conflict("caller", key, caller))
                for symbol in methods.get(caller, {caller}):
                    for owner, peer in product(owners, changes.get(symbol, ())):
                        add(owner, peer, Conflict("caller", key, symbol))

    return {pair: tuple(sorted(edges[pair])) for pair in sorted(edges)}
