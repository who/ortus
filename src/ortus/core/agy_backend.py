"""Preflight probes for the agy (Antigravity CLI) worker backend.

Two bounded subprocess calls, neither of which writes to disk: `agy models`
proves the account can see the pinned model, and a one-line headless prompt
proves the CLI is signed in. Route preparation runs only the first; the
second spends a real call and is reserved for `ortus check --backend agy`.
"""

from __future__ import annotations

import subprocess
from typing import Any

SIGN_IN_REMEDIATION = "run agy once in a terminal and sign in"
PLAN_REMEDIATION = (
    "the account may not be on Google AI Pro or Ultra; pick a listed model "
    "with profiles.agy.<phase>.model"
)


#: agy's workspace MCP file. agy reads `.agents/` from the workspace folder up
#: to the repository root, so this file is the project-scoped registration a
#: headless worker launched in the repo picks up without any trust grant.
AGY_MCP_CONFIG_FILE = ".agents/mcp_config.json"
#: The server name Ortus owns under `mcpServers` in that file. agy presents
#: every MCP tool through one `call_mcp_tool` step that names this server.
AGY_MCP_SERVER = "codegraph"


def agy_mcp_entry() -> dict[str, Any]:
    """The `mcpServers.<AGY_MCP_SERVER>` entry of `.agents/mcp_config.json`.

    A stdio server agy launches itself, named by the bare `codegraph`
    executable so the file stays portable across machines. A fresh dict each
    call: callers merge it into a document they go on to mutate.
    """
    return {"command": "codegraph", "args": ["serve", "--mcp"]}


class AgyPreflightError(RuntimeError):
    """An agy preflight verdict: a stable kind, a message and a plain fix."""

    def __init__(self, kind: str, message: str, remediation: str) -> None:
        super().__init__(f"{message} — {remediation}")
        self.kind = kind
        self.message = message
        self.remediation = remediation


def pinned_model_slug(model: str, effort: str) -> str:
    """The slug `agy models` lists for one model at one effort."""
    return f"{model}-{effort}"


def listed_model_slugs(table: str) -> tuple[str, ...]:
    """The slug that leads each line of an `agy models` table.

    agy prints one model per line, a slug followed by a display name such as
    `Gemini 4 Neon (High)`. Splitting the whole table on whitespace reported
    every word of those names as a model of its own, so the parse keeps only
    the first field of each non-blank line.
    """
    slugs: list[str] = []
    for line in table.splitlines():
        fields = line.split(maxsplit=1)
        if fields:
            slugs.append(fields[0])
    return tuple(slugs)


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def probe_agy_models(
    binary: str, model: str, effort: str, *, timeout: float = 20.0
) -> tuple[str, ...]:
    """The slugs `agy models` lists, once the pinned slug is among them.

    Raises `models-failed` when the command cannot run, times out or exits
    nonzero, and `model-missing` when it answers without the slug.
    """
    try:
        proc = _run([binary, "models"], timeout)
    except subprocess.TimeoutExpired:
        raise AgyPreflightError(
            "models-failed",
            f"`agy models` timed out after {timeout:g}s",
            SIGN_IN_REMEDIATION,
        ) from None
    except OSError as exc:
        raise AgyPreflightError(
            "models-failed", f"`agy models` failed to run: {exc}", SIGN_IN_REMEDIATION
        ) from None
    if proc.returncode != 0:
        detail = " ".join((proc.stderr or proc.stdout or "").split())[:200]
        raise AgyPreflightError(
            "models-failed",
            f"`agy models` exited {proc.returncode}"
            + (f": {detail}" if detail else ""),
            SIGN_IN_REMEDIATION,
        )
    listed = listed_model_slugs(proc.stdout or "")
    slug = pinned_model_slug(model, effort)
    if slug not in listed:
        raise AgyPreflightError(
            "model-missing",
            f"agy does not list model {slug!r}; listed: {', '.join(listed) or 'none'}",
            PLAN_REMEDIATION,
        )
    return listed


def probe_agy_signed_in(binary: str, model: str, *, timeout: float = 60.0) -> None:
    """One tiny headless prompt; raises `signed-out` when agy cannot answer it."""
    argv = [
        binary,
        "-p",
        "Reply with exactly: PONG",
        "--model",
        model,
        "--effort",
        "low",
        "--output-format",
        "json",
        "--print-timeout",
        "60s",
    ]
    try:
        proc = _run(argv, timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgyPreflightError(
            "signed-out", f"agy sign-in probe failed: {exc}", SIGN_IN_REMEDIATION
        ) from None
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0 or "authentication required" in text.lower():
        raise AgyPreflightError(
            "signed-out",
            f"agy is not signed in (exit {proc.returncode})",
            SIGN_IN_REMEDIATION,
        )
