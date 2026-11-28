"""Layered .ortusrc resolution (FR-026).

Precedence (later wins on per-key basis):
  1. Built-in defaults (DEFAULTS)
  2. User config:    ~/.ortusrc
  3. Project config: <repo>/.ortusrc

Nested tables are recursively merged, so a project can override one profile
field without discarding the rest of its user-level profile. Missing layers
are silently skipped.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ortus.core.grind_loop import DEFAULT_INTEGRATION_BRANCH
from ortus.core.local_backend import LOCAL_TABLE_BACKENDS, parse_local_table
from ortus.core.profiles import (
    BACKEND_NAMES_PROSE,
    PINNED_DEFAULT_PROFILES,
    AgentProfile,
    Phase,
    ProfileError,
    SUPPORTED_EFFORTS,
    validate_profile_values,
)

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - py3.10 fallback
    import tomli as tomllib


# CodeGraph is a prerequisite of an Ortus project, not an enhancement: a repo
# that omits the key inherits `required` and fails at the probe with actionable
# remediation rather than silently running every verb without an index. `off`
# stays the escape hatch for a repository CodeGraph cannot index.
DEFAULT_CODEGRAPH_MODE = "required"

# Seconds. Used when `.ortusrc` omits `merge_gate_timeout`.
DEFAULT_MERGE_GATE_TIMEOUT = 1800

# The bar `ortus grind` holds each issue to before the worker may session-close
# it. `full` is the issue's criterion-check commands; `prototype` is the
# project's linter plus a syntax/compile gate and nothing behavioural, so an
# issue closes on a clean lint pass. Full is the default, and a `.ortusrc`
# without the key resolves to it, so no existing project changes bar.
VERIFICATION_FULL = "full"
VERIFICATION_PROTOTYPE = "prototype"
VERIFICATION_MODES: tuple[str, ...] = (VERIFICATION_FULL, VERIFICATION_PROTOTYPE)
DEFAULT_VERIFICATION_MODE = VERIFICATION_FULL

# `ortus init --backend all` provisions every backend but always pins one
# concrete run backend; `all` must therefore never survive into a resolved
# run configuration, whatever layer tries to smuggle it in.
INIT_ONLY_BACKEND_MESSAGE = (
    f"backend must be {BACKEND_NAMES_PROSE}; "
    "'all' is an init provisioning option, not a run backend"
)

DEFAULTS: dict[str, Any] = {
    "owner": None,
    "prefix": None,
    "condition": None,
    "backend": "claude",
    "codegraph": DEFAULT_CODEGRAPH_MODE,
    "codegraph_refresh_blocking": False,
    # The agent reviewer is a policy step, not architecture: verification is
    # the machine pipeline, and this flag adds a read-only agent review after
    # a green machine run. Off by default per the escape-rate reversal
    # threshold in prd/PRD-lean-pipeline.md — one config line turns it back on.
    "reviewer": False,
    # Wait for the issue branch's forge checks before fast-forwarding the
    # integration branch. Off by default: the wait is minutes per landing and
    # the operator opts in. A timeout is a blocker, never a pass.
    "merge_gate": False,
    # Seconds to wait for those checks. DEFAULT_MERGE_GATE_TIMEOUT covers a
    # typical hermetic matrix; the workflow itself has no shorter job
    # timeout to inherit.
    "merge_gate_timeout": DEFAULT_MERGE_GATE_TIMEOUT,
    # What a grind worker must prove before it session-closes an issue: the
    # issue's criterion checks (`full`) or only the project's lint and
    # syntax gate (`prototype`). `ortus grind --prototype` overrides it for
    # one run.
    "verification": DEFAULT_VERIFICATION_MODE,
    # Which variant of the two worker-facing prompt texts a run serves: the
    # legacy bundles (off) or the audited rewrite. On by default since the
    # hello-world comparison adopted the audited arm: it held the control's
    # close rate of 1.0 and finished in 684 seconds against 1030, which the
    # operator took over the 2.0027 against 1.6794 it spent per closed bead.
    # Both variants still resolve, and `ORTUS_PROMPT_AUDIT=0` restores the
    # legacy text for a single run without editing a tracked file.
    "prompt_audit": True,
    # Whether a worker prompt puts its per-bead segments behind every segment
    # that is identical across the beads of a run. On by default since the
    # hello-world comparison adopted the reordered arm: it held the control's
    # close rate of 1.0 while spending 1.5581 against 1.6794 per closed bead,
    # with the cache hit rate flat at 0.9565 against 0.9574. Both orderings
    # still compose, and `ORTUS_STABLE_PREFIX=0` restores the legacy one for a
    # single run without editing a tracked file.
    "stable_prompt_prefix": True,
    # Branch `grind` pins the working tree to and re-asserts each iteration.
    # "main" fits a fresh `ortus init`; a repo whose default branch is named
    # something else (e.g. "master") pins it here instead of passing
    # --integration-branch on every invocation.
    "integration_branch": DEFAULT_INTEGRATION_BRANCH,
}


@dataclass(frozen=True)
class LoadedLayer:
    """A single config layer that contributed to the final Config."""

    source: str  # "defaults" | "user" | "project"
    path: Path | None
    data: dict[str, Any]


@dataclass
class Config:
    """Resolved configuration. Iterate `.layers` for provenance."""

    values: dict[str, Any] = field(default_factory=dict)
    layers: list[LoadedLayer] = field(default_factory=list)

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def resolve_profile(
        self,
        backend: str,
        phase: Phase,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AgentProfile:
        """Resolve CLI field overrides over project, user, then pinned or
        provider defaults.

        A backend in `PINNED_DEFAULT_PROFILES` fills each field the CLI and
        the profile tables both left unset from its pin, one field at a time.
        """
        table = self.values.get("profiles", {}).get(backend, {}).get(phase.value, {})
        resolved_model = model if model is not None else table.get("model")
        resolved_effort = (
            reasoning_effort
            if reasoning_effort is not None
            else table.get("reasoning_effort")
        )
        pinned = PINNED_DEFAULT_PROFILES.get(backend)
        if pinned is not None:
            if resolved_model is None:
                resolved_model = pinned[0]
            if resolved_effort is None:
                resolved_effort = pinned[1]
        return validate_profile_values(
            backend,
            phase,
            model=resolved_model,
            reasoning_effort=resolved_effort,
        )


def _load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return tomllib.load(fh)


# The init facts `ortus init` records into a project `.ortusrc` and must
# preserve on a forced re-init. Every one is a string except `stealth`, a bool,
# and `stealth_extra_excludes`, a list of exclude patterns. A non-stealth init
# writes neither. The extras are a top-level key rather than a `[stealth]`
# table because TOML cannot hold a `stealth` bool and a `stealth` table at once.
RECORDED_INIT_KEYS: tuple[str, ...] = (
    "prefix",
    "project_type",
    "backend",
    "codegraph",
    "stealth",
    "commit_issue_ref",
    "tracker_remote",
    "stealth_extra_excludes",
)

#: How a commit names the bd issue it lands: not at all, in a trailer, or as
#: the `<issue-id>: ` subject prefix grind has always written.
COMMIT_ISSUE_REF_CHOICES: tuple[str, ...] = ("none", "trailer", "subject")


def resolve_commit_issue_ref(config: Any, stealth: bool) -> str:
    """The commit issue-reference style for a repository.

    An explicit `commit_issue_ref` wins. Otherwise a stealth repository names
    no issue at all, because an upstream maintainer has no use for an id from
    a tracker they cannot see, and every other repository keeps the subject
    prefix. `config` is a `Config` or any mapping with a `get`.
    """
    value = config.get("commit_issue_ref")
    if value is None:
        return "none" if stealth else "subject"
    if value not in COMMIT_ISSUE_REF_CHOICES:
        raise ValueError(
            f"commit_issue_ref = {value!r} is not recognized; "
            f"choices: {', '.join(COMMIT_ISSUE_REF_CHOICES)}"
        )
    return value


def read_recorded_facts(repo: Path) -> dict[str, Any]:
    """Raw recorded init facts from the project `.ortusrc`, without layering.

    Deliberately not `load_config`: defaults and `~/.ortusrc` are preferences,
    not project facts, and must never be re-recorded into the project file as
    if the repo had pinned them. Missing file means an empty mapping; malformed
    TOML propagates for the caller to translate into an operator-facing error.
    """
    path = repo / ".ortusrc"
    if not path.is_file():
        return {}
    data = _load_toml(path)
    return {key: data[key] for key in RECORDED_INIT_KEYS if key in data}


def read_recorded_local(repo: Path) -> dict[str, Any]:
    """Raw `[local]` table from the project `.ortusrc`, without layering.

    Same rationale as `read_recorded_facts`: the served model is a project
    fact a forced re-init must preserve, never something to re-record from
    `~/.ortusrc`. A missing file, a missing table, or a `local` key that is
    not a table all mean an empty mapping; `load_config` is where the last
    of those becomes an error.
    """
    path = repo / ".ortusrc"
    if not path.is_file():
        return {}
    table = _load_toml(path).get("local")
    return dict(table) if isinstance(table, dict) else {}



def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> None:
    """Recursively merge TOML tables while replacing scalar leaves."""
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def _validate_backend(values: dict[str, Any]) -> None:
    if values.get("backend") == "all":
        raise ProfileError(INIT_ONLY_BACKEND_MESSAGE)


def _validate_verification(values: dict[str, Any]) -> None:
    """Reject a verification mode that names neither bar.

    The mode decides what a worker may skip before closing an issue, so a
    typo must fail here with the accepted values named rather than resolve
    to either bar by accident.
    """
    mode = values.get("verification", DEFAULT_VERIFICATION_MODE)
    if mode not in VERIFICATION_MODES:
        raise ProfileError(
            f"invalid verification mode {mode!r}; expected "
            + " or ".join(VERIFICATION_MODES)
        )


def _validate_prompt_audit(values: dict[str, Any]) -> None:
    """Reject a `prompt_audit` value that is not a boolean.

    The key selects which prompt text every worker in the run is served, so a
    string that merely looks true (`prompt_audit = "yes"`) fails here instead
    of resolving to the legacy arm and quietly spoiling an A/B.
    """
    value = values.get("prompt_audit", False)
    if not isinstance(value, bool):
        raise ProfileError(
            f"invalid prompt_audit {value!r}; expected true or false"
        )


def _validate_stable_prompt_prefix(values: dict[str, Any]) -> None:
    """Reject a `stable_prompt_prefix` value that is not a boolean.

    The key decides which prompt ordering every worker in the run is served,
    and the A/B it exists for compares cache hit rates between the two
    orderings. A string that merely looks true would resolve to the control
    arm and spoil the comparison silently, so it fails here instead.
    """
    value = values.get("stable_prompt_prefix", False)
    if not isinstance(value, bool):
        raise ProfileError(
            f"invalid stable_prompt_prefix {value!r}; expected true or false"
        )


def _validate_profiles(values: dict[str, Any]) -> None:
    profiles = values.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ProfileError("invalid profiles configuration: expected a TOML table")
    for backend, phases in profiles.items():
        if backend not in SUPPORTED_EFFORTS:
            raise ProfileError(
                f"invalid profile backend {backend!r}; expected {BACKEND_NAMES_PROSE}"
            )
        if not isinstance(phases, dict):
            raise ProfileError(f"invalid profiles.{backend}: expected a TOML table")
        for phase_name, table in phases.items():
            try:
                phase = Phase(phase_name)
            except ValueError as exc:
                raise ProfileError(
                    f"invalid phase profiles.{backend}.{phase_name}; expected "
                    + ", ".join(member.value for member in Phase)
                ) from exc
            if not isinstance(table, dict):
                raise ProfileError(
                    f"invalid profiles.{backend}.{phase_name}: expected a TOML table"
                )
            unknown = set(table) - {"model", "reasoning_effort"}
            if unknown:
                raise ProfileError(
                    f"invalid profiles.{backend}.{phase_name} field(s): "
                    f"{', '.join(sorted(unknown))}; expected model or reasoning_effort"
                )
            validate_profile_values(
                backend,
                phase,
                model=table.get("model"),
                reasoning_effort=table.get("reasoning_effort"),
            )


#: Built-in values for the `[dream]` table, the layer under it and the CLI.
#: Kept apart from DEFAULTS so a project's `[dream]` table merges into a copy
#: rather than into this shared dict.
DREAM_DEFAULTS: dict[str, Any] = {
    "max_beads": 40,
    "budget_tokens": 1_500_000,
    "min_beads": 2,
    "cut_bytes": 8192,
    "reader_chunk_tokens": 100_000,
    "orchestrator_max_tokens": 400_000,
    "since": None,
}

#: The smallest value each integer `[dream]` key accepts.
DREAM_INT_MINIMUMS: dict[str, int] = {
    "max_beads": 1,
    "budget_tokens": 1,
    "min_beads": 2,
    "cut_bytes": 1024,
    "reader_chunk_tokens": 1000,
    "orchestrator_max_tokens": 1000,
}

#: `since` is an age: a count of days or hours, compared to a log's mtime.
DREAM_SINCE = re.compile(r"^\d+[dh]$")


def _validate_dream(values: dict[str, Any]) -> None:
    """Reject a malformed `[dream]` table, naming the key at fault.

    Every key is optional; an unknown one fails rather than being ignored, so
    a misspelt cap cannot silently leave Dream running on the default.
    """
    table = values.get("dream")
    if table is None:
        return
    if not isinstance(table, dict):
        raise ProfileError("invalid dream configuration: expected a TOML table")
    unknown = set(table) - set(DREAM_DEFAULTS)
    if unknown:
        raise ProfileError(
            f"invalid [dream] field(s): {', '.join(sorted(unknown))}; expected "
            + ", ".join(DREAM_DEFAULTS)
        )
    for key, minimum in DREAM_INT_MINIMUMS.items():
        if key not in table:
            continue
        value = table[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ProfileError(
                f"invalid dream.{key} {value!r}; expected an integer >= {minimum}"
            )
    since = table.get("since")
    if since is not None and (not isinstance(since, str) or not DREAM_SINCE.match(since)):
        raise ProfileError(
            f"invalid dream.since {since!r}; expected <N>d or <N>h, e.g. \"7d\""
        )


def dream_settings(config: Config) -> dict[str, Any]:
    """The `[dream]` table over its built-in defaults."""
    return {**DREAM_DEFAULTS, **config.values.get("dream", {})}


def _validate_local(values: dict[str, Any]) -> None:
    """Reject a malformed `[local]` table, or a missing one under a backend that needs it.

    Both `local` and `opencode` pin the served model there. A config without
    the table is otherwise left alone: the table is opt-in, and every existing
    `.ortusrc` must load exactly as it did before the table existed.
    """
    table = values.get("local")
    if table is None and values.get("backend") not in LOCAL_TABLE_BACKENDS:
        return
    parse_local_table(table)


# Jev, the TypeSafe judge, is gone from Ortus, but other repositories still pin
# its `[judge]` table and `jev_*` keys and must keep loading. This shim is the
# one place in `src/` allowed to name that config, and only to drop it before
# validation and say so once on stderr.
LEGACY_JUDGE_TABLE = "judge"
LEGACY_JEV_KEY_PREFIX = "jev_"
LEGACY_ENV_PREFIXES: tuple[str, ...] = ("ORTUS_JUDGE_", "ORTUS_JEV_")
_legacy_judge_warned = False


def _drop_legacy_judge(values: dict[str, Any], source: Path) -> list[str]:
    """Pop a `[judge]` table and every `jev_*` key from one config layer.

    Returns one description naming the file and the keys it dropped, or an
    empty list when the layer carried none. Never raises: a legacy key in some
    other bot's `.ortusrc` must not turn into a config error.
    """
    dropped: list[str] = []
    if LEGACY_JUDGE_TABLE in values:
        values.pop(LEGACY_JUDGE_TABLE)
        dropped.append(f"[{LEGACY_JUDGE_TABLE}]")
    for key in sorted(k for k in values if k.startswith(LEGACY_JEV_KEY_PREFIX)):
        values.pop(key)
        dropped.append(key)
    return [f"{source}: {', '.join(dropped)}"] if dropped else []


def _warn_legacy_judge(ignored: list[str]) -> None:
    """Name the dropped keys and any legacy env vars once per process."""
    global _legacy_judge_warned
    env = sorted(
        name for name in os.environ if name.startswith(LEGACY_ENV_PREFIXES)
    )
    if _legacy_judge_warned or not (ignored or env):
        return
    _legacy_judge_warned = True
    from ortus import __version__
    from ortus.core.output import warn

    parts = list(ignored)
    if env:
        parts.append(f"env {', '.join(env)}")
    warn(
        f"ignoring legacy Jev config (removed in {__version__}): "
        + "; ".join(parts)
    )


def load_config(
    *,
    repo: Path | None = None,
    home: Path | None = None,
) -> Config:
    """Load layered config. Project overrides user overrides defaults."""
    if home is None:
        home = Path.home()
    cfg = Config()
    ignored: list[str] = []
    cfg.values.update(DEFAULTS)
    cfg.layers.append(LoadedLayer("defaults", None, dict(DEFAULTS)))

    user_path = home / ".ortusrc"
    if user_path.is_file():
        data = _load_toml(user_path)
        ignored.extend(_drop_legacy_judge(data, user_path))
        _merge(cfg.values, data)
        cfg.layers.append(LoadedLayer("user", user_path, data))

    if repo is not None:
        project_path = repo / ".ortusrc"
        if project_path.is_file():
            data = _load_toml(project_path)
            ignored.extend(_drop_legacy_judge(data, project_path))
            _merge(cfg.values, data)
            cfg.layers.append(LoadedLayer("project", project_path, data))

    _validate_backend(cfg.values)
    _validate_verification(cfg.values)
    _validate_prompt_audit(cfg.values)
    _validate_stable_prompt_prefix(cfg.values)
    _validate_profiles(cfg.values)
    _validate_local(cfg.values)
    _validate_dream(cfg.values)
    _warn_legacy_judge(ignored)
    return cfg
