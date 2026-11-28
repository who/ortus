#!/usr/bin/env python3
"""Fake agy shim for the AgyRunner tests.

Writes its argv as JSON to ``FAKE_AGY_ARGV`` when set, replays the PONG
stream-json fixture on stdout, and exits ``FAKE_AGY_EXIT`` (default 0).
``FAKE_AGY_DENY=notice`` adds agy's stderr soft-deny notice,
``FAKE_AGY_DENY=result`` replaces the final result with one carrying
``denied_actions``, and ``FAKE_AGY_MODE_WARNING=1`` adds the harmless
``--mode auto`` stderr warning. ``agy models`` prints ``FAKE_AGY_MODELS``
(default ``gemini-4-neon-high``) one slug per line and exits
``FAKE_AGY_MODELS_EXIT`` (default 0).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "agy-stream-events.jsonl"
NOTICE = (
    'jetski: no output produced — a tool required the "command" permission '
    "that headless mode cannot prompt for, so it was auto-denied."
)


def main() -> int:
    argv_path = os.environ.get("FAKE_AGY_ARGV")
    if argv_path:
        Path(argv_path).write_text(json.dumps(sys.argv[1:]))
    if sys.argv[1:2] == ["models"]:
        for slug in os.environ.get("FAKE_AGY_MODELS", "gemini-4-neon-high").split():
            print(slug)
        return int(os.environ.get("FAKE_AGY_MODELS_EXIT", "0"))
    deny = os.environ.get("FAKE_AGY_DENY", "")
    if os.environ.get("FAKE_AGY_MODE_WARNING"):
        print(
            "warning: --mode auto is not available for this account; "
            "continuing in the default mode.",
            file=sys.stderr,
            flush=True,
        )
    lines = FIXTURE.read_text().splitlines()
    for line in lines[:-1]:
        print(line, flush=True)
    final = json.loads(lines[-1])
    if deny == "result":
        final["result"]["response"] = ""
        final["result"]["denied_actions"] = [
            {"action": "command", "display_name": "Bash"}
        ]
    print(json.dumps(final), flush=True)
    if deny == "notice":
        print(NOTICE, file=sys.stderr, flush=True)
    return int(os.environ.get("FAKE_AGY_EXIT", "0"))


if __name__ == "__main__":
    raise SystemExit(main())
