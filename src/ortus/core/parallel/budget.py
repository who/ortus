"""One FIFO of worker and integration requests on the coordinator event loop."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from ortus.core.parallel.scope import WorkScope

_T = TypeVar("_T")


def worker_ceiling(capacity: int, jobs: int) -> int:
    """Each implementation worker's CPU share, so ``jobs`` workers fit at once."""
    if jobs < 1:
        raise ValueError("jobs must be positive")
    return max(1, capacity // jobs)


@dataclass(frozen=True)
class CpuGate:
    """How many more workers the budget grants now, and which issues it refuses."""

    room: int
    refused: frozenset[str] = frozenset()


def available_cpus() -> int:
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


@dataclass(frozen=True, eq=False)
class SuiteLease:
    budget: SuiteBudget
    scope: WorkScope
    slots: int

    def release(self) -> None:
        self.budget._release(self)

    def environment(self, base: Mapping[str, str], parent: Path) -> dict[str, str]:
        """Install the standalone pytest plugin inside the private writable tree."""
        if self not in self.budget._live:
            raise RuntimeError("expired suite lease")
        root = Path(tempfile.mkdtemp(dir=parent, prefix="suite-")).resolve()
        plugin = Path(__file__).with_name("_ortus_suite_guard.py")
        shutil.copyfile(plugin, root / plugin.name)
        tmp = root / "tmp"
        tmp.mkdir()
        env = dict(base)
        for key, value, separator in (
            ("PYTHONPATH", str(root), os.pathsep),
            ("PYTEST_PLUGINS", plugin.stem, ","),
        ):
            env[key] = separator.join(filter(None, (value, env.get(key))))
        env.update(
            TMPDIR=str(tmp),
            TEMP=str(tmp),
            TMP=str(tmp),
            PYTEST_DEBUG_TEMPROOT=str(tmp),
            ORTUS_SUITE_SLOTS=str(self.slots),
            PYTEST_XDIST_AUTO_NUM_WORKERS=str(self.slots),
            MAKEFLAGS=f"-j{self.slots}",
            CMAKE_BUILD_PARALLEL_LEVEL=str(self.slots),
            CARGO_BUILD_JOBS=str(self.slots),
            UV_CONCURRENT_BUILDS=str(self.slots),
            RAYON_NUM_THREADS=str(self.slots),
            # Each xdist process can load its own numerical runtime.
            OMP_NUM_THREADS="1",
            OPENBLAS_NUM_THREADS="1",
            MKL_NUM_THREADS="1",
            NUMEXPR_NUM_THREADS="1",
            VECLIB_MAXIMUM_THREADS="1",
        )
        return env


@dataclass
class _Request:
    scope: WorkScope
    limit: int
    ready: asyncio.Future[SuiteLease]


class SuiteBudget:
    """Share free CPUs among waiting suites without changing any live grant."""

    def __init__(self) -> None:
        self.capacity = available_cpus()
        self._live: set[SuiteLease] = set()
        self._queue: deque[_Request] = deque()

    @property
    def available(self) -> int:
        return self.capacity - sum(lease.slots for lease in self._live)

    def admissible(self, scope: WorkScope, slots: int) -> bool:
        """True only when ``acquire(scope, slots=slots)`` is granted without waiting."""
        if type(slots) is not int or slots < 1:
            raise ValueError("expected a positive suite limit")
        if self._queue or self.available < slots:
            return False
        return not any(
            scope.solo_reason
            or live.scope.solo_reason
            or scope.exclusive & live.scope.exclusive
            for live in self._live
        )

    def gate(self, scopes: Mapping[str, WorkScope], slots: int) -> CpuGate:
        """Sample admission for each issue scope at the worker ceiling ``slots``."""
        room = 0 if self._queue else self.available // slots
        refused = frozenset(
            key for key, scope in scopes.items() if not self.admissible(scope, slots)
        )
        return CpuGate(room, refused)

    async def acquire(
        self, scope: WorkScope, *, slots: int | None = None
    ) -> SuiteLease:
        """Queue a request with an optional ceiling. The caller owns release."""
        if slots is not None and (type(slots) is not int or slots < 1):
            raise ValueError("expected a positive suite limit")
        loop = asyncio.get_running_loop()
        request = _Request(scope, slots or self.capacity, loop.create_future())
        self._queue.append(request)
        # Count siblings submitted in this event-loop turn before dividing.
        if len(self._queue) == 1:
            loop.call_soon(self._grant)
        try:
            return await request.ready
        except asyncio.CancelledError:
            if request.ready.cancelled():
                self._queue.remove(request)
                self._grant()
            else:
                # Granted, but cancelled before the waiting task resumed.
                request.ready.result().release()
            raise

    def _grant(self) -> None:
        free = self.available
        while self._queue and free:
            head = self._queue[0]
            # Never bypass a blocked head, even for a smaller request.
            if head.ready.cancelled() or any(
                head.scope.solo_reason
                or live.scope.solo_reason
                or head.scope.exclusive & live.scope.exclusive
                for live in self._live
            ):
                return
            count = 1 if head.scope.solo_reason else len(self._queue)
            slots = min(head.limit, (free + count - 1) // count)
            lease = SuiteLease(self, head.scope, slots)
            self._live.add(lease)
            free -= slots
            self._queue.popleft().ready.set_result(lease)

    def _release(self, lease: SuiteLease) -> None:
        self._live.remove(lease)
        self._grant()

    async def run(self, scope: WorkScope, suite: Callable[[SuiteLease], _T]) -> _T:
        """Run blocking verification off-loop. Cancellation cannot stop its thread."""
        lease = await self.acquire(scope)
        try:
            work = asyncio.get_running_loop().run_in_executor(None, suite, lease)
        except BaseException:
            lease.release()
            raise
        # Even if the coordinator stops waiting, hold capacity through process exit.
        work.add_done_callback(lambda _: lease.release())
        return await asyncio.shield(work)
