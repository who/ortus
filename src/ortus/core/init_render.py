"""Render the bundled init templates into a target repo.

Used by `ortus init`. The templates ship as package data under
src/ortus/templates/ and are loaded via importlib.resources so they
survive both editable and wheel installs.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any, Collection

from jinja2 import Environment, StrictUndefined

from ortus import __version__ as ORTUS_VERSION
from ortus.core.agent_files import BlockOutcome, apply_hash_block
from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE, AGY_MCP_SERVER, agy_mcp_entry
from ortus.core.config import DEFAULT_CODEGRAPH_MODE
from ortus.core.local_backend import (
    DEFAULT_LOCAL_BASE_URL,
    OPENCODE_CONFIG_FILE,
    OPENCODE_MCP_SERVER,
    OPENCODE_PROVIDER_ID,
    OPENCODE_SCHEMA_URL,
    LocalConfig,
    opencode_mcp_entry,
    opencode_provider_block,
)


TEMPLATE_PACKAGE = "ortus.templates"

# `AGENTS.md`, `CLAUDE.md`, and `.gitignore` are deliberately absent: they
# belong to the host repo and are written as managed blocks — the markdown
# files by ortus.core.agent_files, `.gitignore` by `merge_gitignore` below —
# never as whole-file renders that would overwrite the repo's own content.
BUNDLED_TEMPLATES: tuple[str, ...] = (
    ".claude/settings.json",
    ".ortusrc",
)

BACKEND_TEMPLATES: dict[str, str] = {
    "claude": ".claude/settings.json",
    "codex": ".codex/config.toml",
    "grok": ".grok/config.toml",
    # `opencode` reads the `[local]` table `.ortusrc` renders and registers
    # the served model in its own project file. That file is host-owned JSON
    # with no room for comment markers, so it is a keyed merge
    # (`merge_opencode_config`) that `render_all` skips, never a whole-file
    # render. `local` is opencode under its older name and shares the file.
    "local": OPENCODE_CONFIG_FILE,
    "opencode": OPENCODE_CONFIG_FILE,
}

#: Backend config files init merges by key instead of rendering whole.
MERGED_CONFIGS: frozenset[str] = frozenset({OPENCODE_CONFIG_FILE})

#: Claude's project settings. It still ships a template, which a fresh init
#: renders, but an existing file is host-owned: `render_all` leaves it alone
#: and `merge_claude_settings` folds the bundled entries into it.
CLAUDE_SETTINGS_FILE = ".claude/settings.json"


# Per-project-type choices for the three stack flags.
PACKAGE_MANAGER_CHOICES: dict[str, tuple[str, ...]] = {
    "python": ("uv", "pip", "none"),
    "typescript": ("bun", "npm", "pnpm", "yarn", "none"),
    "go": ("gomod", "none"),
    "rust": ("cargo", "none"),
    "polyglot": ("none",),
}
PACKAGE_MANAGER_DEFAULTS: dict[str, str] = {
    "python": "uv",
    "typescript": "npm",
    "go": "gomod",
    "rust": "cargo",
    "polyglot": "none",
}

FRAMEWORK_CHOICES: dict[str, tuple[str, ...]] = {
    "python": ("fastapi", "flask", "django", "none"),
    "typescript": ("nextjs", "express", "none"),
    "go": ("gin", "none"),
    "rust": ("actix", "axum", "none"),
    "polyglot": ("none",),
}
FRAMEWORK_DEFAULTS: dict[str, str] = {
    "python": "none",
    "typescript": "none",
    "go": "none",
    "rust": "none",
    "polyglot": "none",
}

LINTER_CHOICES: dict[str, tuple[str, ...]] = {
    "python": ("ruff", "none"),
    "typescript": ("eslint", "none"),
    "go": ("golangci", "none"),
    "rust": ("clippy", "none"),
    "polyglot": ("none",),
}
LINTER_DEFAULTS: dict[str, str] = {
    "python": "ruff",
    "typescript": "eslint",
    "go": "golangci",
    "rust": "clippy",
    "polyglot": "none",
}

PROJECT_TYPES: tuple[str, ...] = tuple(PACKAGE_MANAGER_CHOICES.keys())

# Prototype verification gates (`verification = "prototype"` in `.ortusrc`,
# or `ortus grind --prototype`): the worker proves an issue with the project's
# linter plus a syntax/compile check instead of its behavioural tests. Every
# command is bounded — a lint pass or a type/compile pass, never the build or
# the suite — and the tables are keyed by the same linter and project-type
# choices `ortus init` records, so init and grind never disagree about what a
# project runs.
PROTOTYPE_LINT_COMMANDS: dict[str, str] = {
    "ruff": "ruff check .",
    "eslint": "npx eslint .",
    "golangci": "golangci-lint run ./...",
    "clippy": "cargo clippy --all-targets",
}
PROTOTYPE_SYNTAX_COMMANDS: dict[str, str] = {
    "python": "python -m compileall -q .",
    "typescript": "npx tsc --noEmit",
    "go": "go build ./...",
    "rust": "cargo check",
}
# A `polyglot` project has no single gate: grind resolves the syntax gate of
# every language whose marker file sits at the repository root, in this order.
LANGUAGE_MARKERS: dict[str, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "setup.cfg"),
    "typescript": ("tsconfig.json",),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
}


@dataclass(frozen=True)
class RenderContext:
    prefix: str
    backend: str = "claude"
    project_type: str = "polyglot"
    package_manager: str = "none"
    framework: str = "none"
    linter: str = "none"
    codegraph: str = DEFAULT_CODEGRAPH_MODE
    ortus_version: str = ORTUS_VERSION
    today: str = ""  # filled in if blank
    # The `[local]` table `.ortusrc` renders active under `backend == "local"`
    # and as a commented reference block otherwise. `local_model` is None until
    # an init pins one; the template shows a placeholder in its place.
    local_base_url: str = DEFAULT_LOCAL_BASE_URL
    local_model: str | None = None
    local_api_key_env: str | None = None
    # Rendered into `.ortusrc` only when set, so a repository that never asked
    # for stealth or a commit style gets the file it always got.
    stealth: bool = False
    commit_issue_ref: str | None = None
    tracker_remote: str | None = None
    stealth_extra_excludes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "backend": self.backend,
            "project_type": self.project_type,
            "package_manager": self.package_manager,
            "framework": self.framework,
            "linter": self.linter,
            "codegraph": self.codegraph,
            "ortus_version": self.ortus_version,
            "today": self.today or _dt.date.today().isoformat(),
            "local_base_url": self.local_base_url,
            "local_model": self.local_model,
            "local_api_key_env": self.local_api_key_env,
            "stealth": self.stealth,
            "commit_issue_ref": self.commit_issue_ref,
            "tracker_remote": self.tracker_remote,
            "stealth_extra_excludes": list(self.stealth_extra_excludes),
        }


def _read_template(name: str) -> str:
    """Read a bundled template by relative path (e.g., '.claude/settings.json')."""
    template_path = files(TEMPLATE_PACKAGE)
    parts = (f"{name}.jinja").split("/")
    resource = template_path
    for part in parts:
        resource = resource.joinpath(part)
    return resource.read_text(encoding="utf-8")


def render_template(name: str, ctx: RenderContext) -> str:
    env = Environment(
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    template = env.from_string(_read_template(name))
    return template.render(**ctx.as_dict())


def render_all(
    target: Path,
    ctx: RenderContext,
    backends: tuple[str, ...] | None = None,
    skip: Collection[str] = (),
) -> list[Path]:
    """Render every bundled template into `target`. Returns list of written paths.

    `backends` widens the backend-config slot to several backends at once
    (`ortus init --backend all`); the shared files still render from `ctx`,
    whose `backend` is the concrete run backend `.ortusrc` pins. `skip` names
    relative paths left unwritten, which a stealth init uses for a config
    file upstream already tracks.
    """
    written: list[Path] = []
    selected = backends if backends is not None else (ctx.backend,)
    # `local` and `opencode` share a config file, so widening to every backend
    # would name it twice; the ordered de-duplication renders each file once
    # while keeping the slot order the backends were given in. A merged config
    # has no template and is left to its merge. A backend with no project
    # config at all (`agy` reads `AGENTS.md`) contributes nothing to the slot.
    names: tuple[str, ...] = tuple(
        dict.fromkeys(
            rendered
            for name in BUNDLED_TEMPLATES
            for rendered in (
                tuple(BACKEND_TEMPLATES[b] for b in selected if b in BACKEND_TEMPLATES)
                if name == ".claude/settings.json"
                else (name,)
            )
            if rendered not in MERGED_CONFIGS and rendered not in skip
        )
    )
    for name in names:
        dest = target / name
        if name == CLAUDE_SETTINGS_FILE and _has_content(dest):
            # The operator's allow/deny rules live here; replacing the file
            # would drop them. `merge_claude_settings` owns an existing file.
            continue
        rendered = render_template(name, ctx)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered, encoding="utf-8")
        written.append(dest)
    return written


def _has_content(path: Path) -> bool:
    """True when `path` is a file holding more than whitespace."""
    return path.is_file() and bool(path.read_text(encoding="utf-8").strip())


def read_claude_settings(target: Path) -> dict[str, Any] | None:
    """The parsed `target/.claude/settings.json`, or None when absent or empty.

    Raises `ValueError` naming the file when it is not a JSON object, when
    `permissions` is not an object, or when `permissions.allow` or
    `permissions.deny` is not a list of strings: the merge could only keep
    those rules by guessing, so init refuses before writing anything.
    """
    path = target / CLAUDE_SETTINGS_FILE
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    permissions = data.get("permissions")
    if permissions is None:
        return data
    if not isinstance(permissions, dict):
        raise ValueError(f'{path}: "permissions" is not a JSON object')
    for rule in ("allow", "deny"):
        value = permissions.get(rule)
        if value is not None and not (
            isinstance(value, list) and all(isinstance(v, str) for v in value)
        ):
            raise ValueError(f'{path}: "permissions.{rule}" is not a list of strings')
    return data


def _covers(host: Any, bundled: Any) -> bool:
    """True when `host` already holds everything `bundled` asks for.

    Objects cover key by key and lists element by element, so a host hook
    entry that carries the bundled hook plus one of its own counts as
    present and the bundled entry is not appended a second time.
    """
    if isinstance(host, dict) and isinstance(bundled, dict):
        return all(k in host and _covers(host[k], v) for k, v in bundled.items())
    if isinstance(host, list) and isinstance(bundled, list):
        return all(any(_covers(h, b) for h in host) for b in bundled)
    return bool(host == bundled)


def _merge_settings(host: Any, bundled: Any, where: str) -> Any:
    """Fold the bundled settings value into the host one without losing data.

    Objects merge key by key, keeping host-only keys. Lists are unions in
    host order with missing bundled entries appended. Scalars take the
    bundled value: those are the sandbox and permission switches Ortus
    manages. A host container where the bundled value has another shape
    would have to be deleted to apply it, so that raises instead.
    """
    if isinstance(bundled, dict):
        if not isinstance(host, dict):
            raise ValueError(f'"{where}" is not a JSON object')
        merged = dict(host)
        for key, value in bundled.items():
            path = f"{where}.{key}" if where else key
            merged[key] = (
                json.loads(json.dumps(value))
                if key not in host
                else _merge_settings(host[key], value, path)
            )
        return merged
    if isinstance(bundled, list):
        if not isinstance(host, list):
            raise ValueError(f'"{where}" is not a JSON array')
        merged_list = list(host)
        for item in bundled:
            if not any(_covers(h, item) for h in merged_list):
                merged_list.append(item)
        return merged_list
    if isinstance(host, (dict, list)):
        raise ValueError(f'"{where}" is a JSON container where Ortus sets a value')
    return bundled


def merge_claude_settings(target: Path, ctx: RenderContext) -> BlockOutcome:
    """Fold the bundled Claude settings into `target/.claude/settings.json`.

    Absent or empty file: written from the bundled template (CREATED).
    Existing file: every host `permissions.allow` / `permissions.deny` rule
    and every host-only key is kept, missing bundled rules, hooks, sandbox
    commands, write paths and domains are added, and the managed sandbox and
    `defaultMode` switches are set to the template values. Nothing is written
    when the host file already satisfies all of that (UNCHANGED). A file that
    is not a JSON object, or whose shape would force a host value to be
    deleted, raises `ValueError` and is left as it was.
    """
    path = target / CLAUDE_SETTINGS_FILE
    existing = read_claude_settings(target)
    rendered = render_template(CLAUDE_SETTINGS_FILE, ctx)
    if existing is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
        return BlockOutcome.CREATED
    try:
        merged = _merge_settings(existing, json.loads(rendered), "")
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if merged == existing:
        return BlockOutcome.UNCHANGED
    path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return BlockOutcome.UPDATED


def list_bundled(backend: str = "claude") -> list[str]:
    """Used by tests + ortus check to enumerate what ships in the package.

    A backend whose config is merged rather than rendered ships no template
    for it, so only the shared files are listed.
    """
    names = [
        BACKEND_TEMPLATES[backend] if name == ".claude/settings.json" else name
        for name in BUNDLED_TEMPLATES
    ]
    return [name for name in names if name not in MERGED_CONFIGS]


# `.gitignore` is the third host-owned file. Ortus owns only a section fenced
# by hash-comment markers (gitignore files cannot carry the HTML comments the
# markdown blocks use); every host line outside the fence survives re-init
# byte-for-byte. Bump the schema when the section's meaning changes.
GITIGNORE_BLOCK = "gitignore"
GITIGNORE_SCHEMA = 1


def render_gitignore_section(ctx: RenderContext) -> str:
    """The ortus-owned `.gitignore` section, markers included."""
    begin = (
        f"# BEGIN ortus block={GITIGNORE_BLOCK} schema={GITIGNORE_SCHEMA} "
        f"generated-by=ortus@{ctx.ortus_version}"
    )
    end = f"# END ortus block={GITIGNORE_BLOCK}"
    body = render_template(".gitignore", ctx).strip()
    return f"{begin}\n{body}\n{end}"


def merge_gitignore(target: Path, ctx: RenderContext) -> BlockOutcome:
    """Splice the ortus section into `target/.gitignore`.

    Absent file: created holding just the section. Marked file: only the
    fenced region is rewritten. Pre-marker file: the section is appended and
    no existing line is deleted — init cannot tell a stale ortus render from
    a host's own choice of the same pattern, so it never removes either.
    """
    return apply_hash_block(
        target / ".gitignore",
        GITIGNORE_BLOCK,
        render_gitignore_section(ctx),
        schema=GITIGNORE_SCHEMA,
    )


# `opencode.json` is the fourth host-owned file. JSON carries no comments, so
# the marker fence the other three use cannot fence a region of it; Ortus owns
# exactly two keys instead — `provider.<OPENCODE_PROVIDER_ID>` and
# `mcp.<OPENCODE_MCP_SERVER>` — and a merge rewrites those keys only. Every
# other key the operator wrote (their own providers and `mcp` servers, a
# theme) survives in its original order.


def read_opencode_config(target: Path) -> dict[str, Any] | None:
    """The parsed `target/opencode.json`, or None when absent or empty.

    Raises `ValueError` naming the file when it is not a JSON object or its
    `provider` or `mcp` key is not one: init refuses such a file rather than
    guessing at what the operator meant, and it does so before writing
    anything.
    """
    path = target / OPENCODE_CONFIG_FILE
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    for table in ("provider", "mcp"):
        section = data.get(table)
        if section is not None and not isinstance(section, dict):
            raise ValueError(f'{path}: "{table}" is not a JSON object')
    return data


@dataclass(frozen=True)
class OpenCodeMerge:
    """What one `merge_opencode_config` call did to each key Ortus owns.

    Reported per key rather than per file so init can say which entry it
    created, rewrote, or left alone: an operator whose own `mcp.codegraph`
    was just replaced should hear that, not that the file was "updated".
    `mcp` is None when CodeGraph is off for the repo and the entry was not
    considered at all.
    """

    provider: BlockOutcome
    mcp: BlockOutcome | None

    @property
    def changed(self) -> bool:
        """True when the merge wrote the file."""
        return any(
            outcome is not BlockOutcome.UNCHANGED
            for outcome in (self.provider, self.mcp)
            if outcome is not None
        )


def merge_opencode_config(
    target: Path, local: LocalConfig, *, register_codegraph: bool = True
) -> OpenCodeMerge:
    """Register `local` and the CodeGraph server in `target/opencode.json`.

    Absent (or empty) file: created with the schema reference and the Ortus
    entries. Existing file: each Ortus entry replaced when it differs and
    nothing else touched, and nothing written at all when both are already
    current, so a hand-formatted file is not re-indented for no change.
    `register_codegraph` false (the repo's CodeGraph policy is `off`) leaves
    the `mcp` table exactly as it was, an operator's own `codegraph` entry
    included: init writes no registration that check would not then verify.
    """
    existing = read_opencode_config(target)
    written = BlockOutcome.CREATED if existing is None else BlockOutcome.UPDATED
    data: dict[str, Any] = (
        {"$schema": OPENCODE_SCHEMA_URL} if existing is None else existing
    )

    def own(table: str, key: str, entry: dict[str, Any]) -> BlockOutcome:
        section = data.setdefault(table, {})
        if section.get(key) == entry:
            return BlockOutcome.UNCHANGED
        section[key] = entry
        return written

    merge = OpenCodeMerge(
        provider=own("provider", OPENCODE_PROVIDER_ID, opencode_provider_block(local)),
        mcp=(
            own("mcp", OPENCODE_MCP_SERVER, opencode_mcp_entry())
            if register_codegraph
            else None
        ),
    )
    if merge.changed:
        (target / OPENCODE_CONFIG_FILE).write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
    return merge


def read_agy_mcp_config(target: Path) -> dict[str, Any] | None:
    """The parsed `target/.agents/mcp_config.json`, or None when absent or empty.

    Raises `ValueError` naming the file when it is not a JSON object or its
    `mcpServers` key is not one, for the same reason `read_opencode_config`
    does: init refuses a file it could only clobber, before writing anything.
    """
    path = target / AGY_MCP_CONFIG_FILE
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise ValueError(f'{path}: "mcpServers" is not a JSON object')
    return data


def merge_agy_mcp_config(
    target: Path, *, register_codegraph: bool = True
) -> BlockOutcome | None:
    """Own `mcpServers.codegraph` in `target/.agents/mcp_config.json`.

    The same keyed merge `merge_opencode_config` does for opencode: the file
    is created when absent, the one entry is rewritten when it differs (a
    `"disabled": true` entry included), every other key and server is left
    as it was, and nothing is written when the entry is already current.
    `register_codegraph` false (the repo's CodeGraph policy is `off`) returns
    None without reading or writing the file, an operator's own entry kept.
    """
    if not register_codegraph:
        return None
    existing = read_agy_mcp_config(target)
    data: dict[str, Any] = {} if existing is None else existing
    servers = data.setdefault("mcpServers", {})
    entry = agy_mcp_entry()
    if servers.get(AGY_MCP_SERVER) == entry:
        return BlockOutcome.UNCHANGED
    servers[AGY_MCP_SERVER] = entry
    path = target / AGY_MCP_CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return BlockOutcome.CREATED if existing is None else BlockOutcome.UPDATED
