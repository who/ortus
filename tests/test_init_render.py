"""Tests for core/init_render.py — bundled-template rendering (q075.4)."""

from __future__ import annotations

import hashlib
import json
import sys
from importlib.resources import files
from pathlib import Path

import pytest

from ortus.core import agent_files
from ortus.core.agent import GROK_GOAL_MODE
from ortus.core.agent_files import (
    BD_CLAIM_COMMAND,
    BLOCK_SCHEMAS,
    BlockOutcome,
    apply_block,
    begin_marker,
    block_template_source,
    codegraph_section,
    duplicate_headings_message,
    duplicated_headings,
    end_marker,
    gitignore_match,
    read_block,
    render_block,
)
from ortus.core.init_render import (
    BACKEND_TEMPLATES,
    BUNDLED_TEMPLATES,
    CLAUDE_SETTINGS_FILE,
    MERGED_CONFIGS,
    RenderContext,
    list_bundled,
    merge_claude_settings,
    merge_gitignore,
    merge_opencode_config,
    read_opencode_config,
    render_all,
    render_gitignore_section,
    render_template,
)
from ortus.core.local_backend import (
    DEFAULT_LOCAL_BASE_URL,
    OPENCODE_MCP_SERVER,
    OPENCODE_PROVIDER_ID,
    OPENCODE_SCHEMA_URL,
    LocalConfig,
    opencode_mcp_entry,
    opencode_provider_block,
)
from ortus.core.prompts import resolve_prompt

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


# Acceptance #1 — every bundled template is accessible via importlib.resources.
def test_every_bundled_template_ships_in_the_package() -> None:
    pkg = files("ortus.templates")
    available = {p.name for p in pkg.iterdir() if p.is_file()}
    available |= {f"{p.name}/{c.name}" for p in pkg.iterdir() if p.is_dir() for c in p.iterdir()}
    # Every template name should map to a .jinja file in package data.
    # `.gitignore` left BUNDLED_TEMPLATES for the marker merge but still ships.
    for name in (*BUNDLED_TEMPLATES, *BACKEND_TEMPLATES.values(), ".gitignore"):
        jinja_name = f"{name}.jinja"
        if name in MERGED_CONFIGS:
            # Built by a keyed merge, never rendered: no template to ship.
            assert jinja_name not in available, f"{jinja_name} must not ship"
            continue
        assert (
            jinja_name in available or jinja_name.replace("/", "/") in available
        ), f"{jinja_name} not in package data: {available}"


def test_list_bundled_matches_constant() -> None:
    assert list_bundled() == list(BUNDLED_TEMPLATES)


def test_list_bundled_grok_swaps_in_project_config() -> None:
    names = list_bundled("grok")
    assert ".grok/config.toml" in names
    assert ".claude/settings.json" not in names


# Acceptance #2 — rendered settings.json is valid JSON + has excludedCommands.
def test_rendered_settings_json_validates_and_has_excluded_commands() -> None:
    ctx = RenderContext(prefix="myproj", project_type="python")
    text = render_template(".claude/settings.json", ctx)
    data = json.loads(text)
    assert data["sandbox"]["excludedCommands"] == ["bd", "bd *", "ortus", "ortus *"]


# Regression (ortus-5gja) — allowedDomains must include the package registries
# for the selected project_type. The bundled template originally shipped only the
# 6 base domains, so init'd projects couldn't install packages in the sandbox.
BASE_DOMAINS = {
    "api.anthropic.com",
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
}
REGISTRY_DOMAINS = {
    "registry.npmjs.org",
    "pypi.org",
    "files.pythonhosted.org",
    "crates.io",
    "static.crates.io",
    "proxy.golang.org",
    "sum.golang.org",
}


@pytest.mark.parametrize(
    ("project_type", "expected_registries"),
    [
        ("typescript", {"registry.npmjs.org"}),
        ("python", {"pypi.org", "files.pythonhosted.org"}),
        ("rust", {"crates.io", "static.crates.io"}),
        ("go", {"proxy.golang.org", "sum.golang.org"}),
        ("polyglot", REGISTRY_DOMAINS),
    ],
)
def test_allowed_domains_includes_registries_for_project_type(
    project_type: str, expected_registries: set[str]
) -> None:
    ctx = RenderContext(prefix="p", project_type=project_type)
    data = json.loads(render_template(".claude/settings.json", ctx))
    domains = set(data["sandbox"]["network"]["allowedDomains"])
    # Base domains are always present.
    assert BASE_DOMAINS <= domains
    # Exactly the registries for this ecosystem appear (no extras, none missing).
    assert domains - BASE_DOMAINS == expected_registries


# ortus-oxp9 — allowedDomains also reflects the selected --package-manager's
# registry, on top of the project_type defaults. yarn pulls from
# registry.yarnpkg.com (classic mirror) plus the npm registry; bun/npm/pnpm
# use registry.npmjs.org. The npm registry is contributed by both the
# typescript project_type and these managers, so the rendered list must dedupe.
@pytest.mark.parametrize(
    ("package_manager", "expected_registries"),
    [
        ("npm", {"registry.npmjs.org"}),
        ("pnpm", {"registry.npmjs.org"}),
        ("yarn", {"registry.yarnpkg.com", "registry.npmjs.org"}),
        ("bun", {"registry.npmjs.org"}),
    ],
)
def test_allowed_domains_reflects_typescript_package_manager(
    package_manager: str, expected_registries: set[str]
) -> None:
    ctx = RenderContext(
        prefix="p", project_type="typescript", package_manager=package_manager
    )
    listed = json.loads(render_template(".claude/settings.json", ctx))[
        "sandbox"
    ]["network"]["allowedDomains"]
    domains = set(listed)
    assert BASE_DOMAINS <= domains
    # Exactly the registries for this manager appear beyond the base set.
    assert domains - BASE_DOMAINS == expected_registries
    # No duplicate entries even though typescript + the manager both
    # contribute registry.npmjs.org.
    assert len(listed) == len(domains)


# Acceptance #3 — rendered .ortusrc validates as TOML.
def test_rendered_ortusrc_validates_as_toml() -> None:
    ctx = RenderContext(prefix="acme", project_type="go", today="2026-05-16")
    text = render_template(".ortusrc", ctx)
    parsed = tomllib.loads(text)
    assert parsed["prefix"] == "acme"
    assert parsed["project_type"] == "go"
    assert parsed["backend"] == "claude"
    # The policy is pinned explicitly rather than inherited.
    assert parsed["codegraph"] == "required"


def test_rendered_ortusrc_pins_the_selected_codegraph_mode() -> None:
    ctx = RenderContext(prefix="acme", project_type="go", codegraph="off")
    assert tomllib.loads(render_template(".ortusrc", ctx))["codegraph"] == "off"


@pytest.mark.parametrize("backend", ["local", "opencode"])
def test_rendered_ortusrc_local_table_validates(backend: str) -> None:
    """Either operator-served backend renders an active [local] table the loader accepts."""
    ctx = RenderContext(prefix="acme", backend=backend, local_model="m1")
    parsed = tomllib.loads(render_template(".ortusrc", ctx))
    assert parsed["backend"] == backend
    assert parsed["local"] == {"base_url": DEFAULT_LOCAL_BASE_URL, "model": "m1"}
    keyed = RenderContext(
        prefix="acme",
        backend=backend,
        local_model="m1",
        local_base_url="http://127.0.0.1:11434/v1",
        local_api_key_env="LLAMA_API_KEY",
    )
    assert tomllib.loads(render_template(".ortusrc", keyed))["local"] == {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "m1",
        "api_key_env": "LLAMA_API_KEY",
    }


@pytest.mark.parametrize("backend", ["claude", "codex", "grok"])
def test_rendered_ortusrc_keeps_local_commented_for_other_backends(
    backend: str,
) -> None:
    """Other backends get the reference block only: valid TOML, no active table."""
    text = render_template(".ortusrc", RenderContext(prefix="acme", backend=backend))
    assert "local" not in tomllib.loads(text)
    assert "# [local]" in text
    assert "--jinja" in text


def test_list_bundled_local_uses_opencode_config() -> None:
    """`local` is opencode under its older name: the same merged file, no template."""
    assert BACKEND_TEMPLATES["local"] == BACKEND_TEMPLATES["opencode"] == "opencode.json"
    assert list_bundled("local") == list_bundled("opencode") == [".ortusrc"]


def test_list_bundled_opencode_ships_no_config_template() -> None:
    """opencode.json is merged, never rendered, so only the shared file is listed."""
    assert BACKEND_TEMPLATES["opencode"] == "opencode.json"
    assert "opencode.json" in MERGED_CONFIGS
    assert list_bundled("opencode") == [".ortusrc"]


def test_rendered_gitignore_excludes_the_codegraph_index() -> None:
    """The index is local, machine-specific, and must never be committed."""
    ctx = RenderContext(prefix="acme", project_type="go")
    assert ".codegraph/" in render_template(".gitignore", ctx)


def test_rendered_gitignore_excludes_the_dream_cache(tmp_path: Path) -> None:
    """Dream caches are regenerated scratch and must never show as untracked."""
    ctx = RenderContext(prefix="acme")
    assert ".ortus/dream/" in render_gitignore_section(ctx)
    merge_gitignore(tmp_path, ctx)
    assert gitignore_match(tmp_path, ".ortus/dream") is not None


def test_rendered_gitignore_never_hides_the_managed_agent_files(tmp_path: Path) -> None:
    """Ortus manages AGENTS.md and CLAUDE.md as tracked source, not scratch."""
    (tmp_path / ".gitignore").write_text(
        render_template(".gitignore", RenderContext(prefix="acme")), encoding="utf-8"
    )
    for name in ("AGENTS.md", "CLAUDE.md"):
        assert gitignore_match(tmp_path, name) is None


# --- marker-managed .gitignore ----------------------------------------------
#
# `.gitignore` is host-owned like AGENTS.md: ortus owns only the section
# between the hash-comment markers, and every host line outside them must
# survive a re-init byte-for-byte.


def test_merge_gitignore_creates_the_marked_file(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme")
    assert merge_gitignore(tmp_path, ctx) is BlockOutcome.CREATED
    text = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert text.startswith("# BEGIN ortus block=gitignore schema=1 generated-by=ortus@")
    assert "# END ortus block=gitignore" in text
    assert ".codegraph/" in text


def test_merge_gitignore_is_a_no_op_when_current(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme")
    merge_gitignore(tmp_path, ctx)
    before = (tmp_path / ".gitignore").read_bytes()
    assert merge_gitignore(tmp_path, ctx) is BlockOutcome.UNCHANGED
    assert (tmp_path / ".gitignore").read_bytes() == before


def test_merge_gitignore_preserves_host_lines_and_refreshes_section(
    tmp_path: Path,
) -> None:
    ctx = RenderContext(prefix="acme")
    merge_gitignore(tmp_path, ctx)
    path = tmp_path / ".gitignore"
    section = path.read_text(encoding="utf-8")
    host_top = "# ML artifacts\nmodels/\n.pnpm-store/\n\n"
    host_bottom = "\ntest-results/\nplaywright-report/\n"
    stale = section.replace(".codegraph/", ".retired-entry/")
    path.write_text(host_top + stale + host_bottom, encoding="utf-8")
    assert merge_gitignore(tmp_path, ctx) is BlockOutcome.UPDATED
    text = path.read_text(encoding="utf-8")
    assert text.startswith(host_top)
    assert text.endswith(host_bottom)
    assert ".retired-entry/" not in text
    assert ".codegraph/" in text


def test_merge_gitignore_appends_to_a_premarker_file(tmp_path: Path) -> None:
    """A pre-marker `.gitignore` keeps every line and gains the section."""
    path = tmp_path / ".gitignore"
    host = "node_modules/\n*.tsbuildinfo\n"
    path.write_text(host, encoding="utf-8")
    assert merge_gitignore(tmp_path, RenderContext(prefix="acme")) is BlockOutcome.APPENDED
    text = path.read_text(encoding="utf-8")
    assert text.startswith(host)
    assert "# BEGIN ortus block=gitignore" in text
    # markers are comments, so the host's own rules still apply
    assert gitignore_match(tmp_path, "node_modules") is not None


def test_merge_gitignore_fills_an_empty_file(tmp_path: Path) -> None:
    path = tmp_path / ".gitignore"
    path.write_text("", encoding="utf-8")
    assert merge_gitignore(tmp_path, RenderContext(prefix="acme")) is BlockOutcome.CREATED
    assert ".codegraph/" in path.read_text(encoding="utf-8")


def test_merge_gitignore_leaves_a_newer_schema_untouched(tmp_path: Path) -> None:
    path = tmp_path / ".gitignore"
    newer = (
        "# BEGIN ortus block=gitignore schema=99 generated-by=ortus@9.9.9\n"
        "future/\n"
        "# END ortus block=gitignore\n"
    )
    path.write_text(newer, encoding="utf-8")
    assert merge_gitignore(tmp_path, RenderContext(prefix="acme")) is BlockOutcome.AHEAD
    assert path.read_text(encoding="utf-8") == newer


def test_merge_gitignore_refuses_a_dangling_begin_marker(tmp_path: Path) -> None:
    path = tmp_path / ".gitignore"
    mangled = "# BEGIN ortus block=gitignore schema=1\nrules/\n"
    path.write_text(mangled, encoding="utf-8")
    with pytest.raises(agent_files.AgentFileError):
        merge_gitignore(tmp_path, RenderContext(prefix="acme"))
    # never rewrite around a broken fence
    assert path.read_text(encoding="utf-8") == mangled


def test_codex_render_uses_codex_config_and_no_claude_dir(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme", project_type="python", backend="codex")
    written = render_all(tmp_path, ctx)
    assert tmp_path / ".codex" / "config.toml" in written
    assert (tmp_path / ".codex" / "config.toml").is_file()
    assert not (tmp_path / ".claude").exists()
    assert 'backend = "codex"' in (tmp_path / ".ortusrc").read_text()
    # Instruction files are managed blocks, not whole-file renders, so
    # render_all deliberately leaves them to apply_block.
    assert not (tmp_path / "AGENTS.md").exists()


def test_grok_render_uses_grok_config_and_no_claude_dir(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme", project_type="python", backend="grok")
    written = render_all(tmp_path, ctx)
    dest = tmp_path / ".grok" / "config.toml"
    assert dest in written
    assert dest.is_file()
    assert not (tmp_path / ".claude").exists()
    assert 'backend = "grok"' in (tmp_path / ".ortusrc").read_text()
    data = tomllib.loads(dest.read_text())
    assert "codegraph" in data["mcp_servers"]
    assert "sandbox" not in data
    assert "sandbox_mode" not in data


# --- managed AGENTS.md / CLAUDE.md blocks ----------------------------------
#
# The instruction files used to be whole-file Jinja renders. They are now the
# host repo's files with one Ortus-owned block spliced in, so the assertions
# that guarded the template's content moved onto the block it became.

# ortus-xhrj.5 — the always-loaded instructions must state the readiness v1
# authoring contract, or an agent following them faithfully still writes issues
# that `ortus grind` skips as unready. The section is a pointer plus the field
# split, not a copy of `ortus spec` output, so it cannot drift into a stale spec.
AUTHORING_CONTRACT_HEADING = "### Issue authoring contract (readiness v1)"


def test_agents_block_carries_the_authoring_contract() -> None:
    text = render_block("agents")
    # Exactly once: `ortus init --force` refreshes the block, and a duplicated
    # section would double the always-on context cost.
    assert text.count(AUTHORING_CONTRACT_HEADING) == 1
    # The three bd fields that carry the contract, plus the epic exemption.
    for field in ("`description`", "`design`", "`acceptance_criteria`"):
        assert field in text
    assert "Epics" in text
    # The full contract stays generated; the block only names the printer.
    assert "`ortus spec`" in text


def test_session_close_order_in_agents_block() -> None:
    """The close lands before the commit, so the staged export shows it."""
    text = render_block("agents")
    protocol = text[text.index("### Session-close protocol"):]
    assert (
        protocol.index("`git status`")
        < protocol.index("`git add`")
        < protocol.index("`bd close <id>")
        < protocol.index("`git commit`")
        < protocol.index("`git push`")
    )


def test_agents_block_authoring_contract_sits_with_the_bd_guidance() -> None:
    """Authoring fails when the issue is written, not when grind runs it."""
    text = render_block("agents")
    assert (
        text.index("### Issue tracking with bd")
        < text.index(AUTHORING_CONTRACT_HEADING)
        < text.index("### Orchestrator (ortus grind)")
    )


def test_agents_block_names_validate_after_authoring() -> None:
    """A hand-authored bead is checked when written, not rejected at claim.

    `ortus plan` validates every issue it writes and grind enforces at claim;
    the manual-authoring path had no self-check until the block named the
    verb that reports READY or the sections grind would reject.
    """
    text = render_block("agents")
    section = text[
        text.index(AUTHORING_CONTRACT_HEADING) : text.index(
            "### Orchestrator (ortus grind)"
        )
    ]
    validate_step = "`ortus validate <repo> <id>`"
    assert section.count(validate_step) == 1
    # The spec pointer explains the headings; the validate step checks the
    # result, so it follows the pointer it depends on.
    assert section.index("`ortus spec`") < section.index(validate_step)
    # Advisory guidance, not a new gate: grind's claim-time enforcement stays.
    assert "not a gate" in section


def test_agents_block_names_every_plain_prompt_backend() -> None:
    """A project provisioned for any backend reads its own worker shape here.

    The README names Claude and Grok as the `/goal` workers and Codex and
    opencode as the plain-prompt workers, with `local` noted as opencode's
    older name. The always-loaded block must agree, or an agent under one of
    those backends is told the wrong shape for the surface driving it.
    """
    # The block follows the runner: Grok is a /goal worker in prose only
    # while the recorded Q1 finding says `grok -p` expands the slash command.
    # A re-probe that flips this constant must change the sentence with it.
    assert GROK_GOAL_MODE == "EXPANDS"
    text = render_block("agents")
    orchestrator = text[text.index("### Orchestrator (ortus grind)") :]
    goal_at = orchestrator.index("Claude and Grok workers run `/goal`")
    plain_at = orchestrator.index("Codex and opencode")
    assert goal_at < plain_at
    goal_sentence = orchestrator[goal_at:plain_at]
    plain_sentence = orchestrator[plain_at:]
    assert '`claude -p "/goal ..."`' in goal_sentence
    assert "`grok -p`" in goal_sentence
    assert "`grok -p`" not in plain_sentence
    for surface in ("`codex exec`", "`opencode run`"):
        assert surface in plain_sentence
        assert surface not in goal_sentence
    assert "`local` is\nopencode's older name" in plain_sentence
    # opencode has no slash commands at all; the block must not imply that
    # a `/goal` ever reaches it.
    assert "opencode has none" in plain_sentence


def test_blocks_substitute_every_placeholder_and_keep_shell_braces() -> None:
    for block in BLOCK_SCHEMAS:
        text = render_block(block)
        assert "{CLI_VERSION}" not in text
        assert "{BD_CLAIM_COMMAND}" not in text
        assert "{CODEGRAPH_SECTION}" not in text
        assert BD_CLAIM_COMMAND in text
        assert text.startswith(begin_marker(block))
        assert text.endswith(end_marker(block))


def test_block_render_rejects_an_unknown_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body variable nobody substitutes must never reach a consumer repo."""
    monkeypatch.setattr(
        agent_files, "_read_block_template", lambda block: "hello {NOPE}\n"
    )
    with pytest.raises(agent_files.AgentFileError) as excinfo:
        render_block("agents")
    assert "{NOPE}" in str(excinfo.value)


@pytest.mark.parametrize("mode", ["required", "auto", "off"])
def test_blocks_render_the_repo_codegraph_policy(mode: str) -> None:
    for block in BLOCK_SCHEMAS:
        assert codegraph_section(mode) in render_block(block, codegraph=mode)


@pytest.mark.parametrize("mode", ["required", "auto"])
def test_agents_block_codegraph_policy_searches_codegraph_first(mode: str) -> None:
    rendered = render_block("agents", codegraph=mode)
    assert rendered.count("### CodeGraph") == 1
    section = " ".join(codegraph_section(mode).split())
    assert "first, before grep, `rg`" in section
    for command in ("codegraph explore", "codegraph query", "codegraph node"):
        assert command in section
    assert "Fall back to grep or `rg` only when CodeGraph cannot answer" in section


def test_agents_block_codegraph_off_does_not_search_codegraph_first() -> None:
    rendered = render_block("agents", codegraph="off")
    assert rendered.count("### CodeGraph") == 1
    assert "first" not in codegraph_section("off")
    assert "Use grep and Read" in codegraph_section("off")
    assert "codegraph explore" not in rendered


@pytest.mark.parametrize("mode", ["required", "auto", "off"])
def test_agents_block_carries_a_no_pager_directive(mode: str) -> None:
    rendered = render_block("agents", codegraph=mode)
    assert "### No pagers" in rendered
    assert "git --no-pager" in rendered
    assert "GIT_PAGER=cat" in rendered
    assert "Never let git or any other command open a pager" in rendered


def test_bd_claim_command_matches_the_bundled_goal_prompt(tmp_path: Path) -> None:
    """One claim command, whether the agent reads AGENTS.md or runs /goal."""
    resolved = resolve_prompt("goal-prompt", repo=tmp_path, home=tmp_path)
    assert resolved.source == "bundled"
    assert BD_CLAIM_COMMAND in resolved.text


# Template-drift gate: the bundled body is hashed with its placeholders intact,
# so editing what a block teaches without bumping its schema fails here. Bump
# BLOCK_SCHEMAS[<block>] and re-pin the digest in the same commit.
PINNED_BLOCK_TEMPLATES: dict[str, tuple[int, str]] = {
    "agents": (6, "83366db5acb7ab1bb4d348ae0788584443589b90393fa8fad33c883088b9017e"),
    "pointer": (1, "e20aa4135de14e37eb79a5c589277750c37cfafbd16c8a4d7378a99ac606601a"),
}


@pytest.mark.parametrize("block", sorted(BLOCK_SCHEMAS))
def test_block_template_changes_require_a_schema_bump(block: str) -> None:
    digest = hashlib.sha256(
        block_template_source(block).encode("utf-8")
    ).hexdigest()
    assert (BLOCK_SCHEMAS[block], digest) == PINNED_BLOCK_TEMPLATES[block], (
        f"the {block} block template changed; bump BLOCK_SCHEMAS[{block!r}] and "
        f"re-pin PINNED_BLOCK_TEMPLATES[{block!r}] to {digest!r}"
    )


# --- managed-block parsing and writing --------------------------------------


def test_apply_block_creates_a_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    assert apply_block(path, "agents", render_block("agents")) is BlockOutcome.CREATED
    assert read_block(path, "agents") is not None


def test_apply_block_appends_and_preserves_host_bytes(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    host = "# House rules\n\nNever force-push main.\n"
    path.write_text(host, encoding="utf-8")
    assert apply_block(path, "agents", render_block("agents")) is BlockOutcome.APPENDED
    text = path.read_text(encoding="utf-8")
    assert text.startswith(host)
    assert render_block("agents") in text


def test_apply_block_is_a_no_op_when_the_block_is_current(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    path.write_text("# House rules\n", encoding="utf-8")
    apply_block(path, "agents", render_block("agents"))
    before = path.read_bytes()
    assert (
        apply_block(path, "agents", render_block("agents")) is BlockOutcome.UNCHANGED
    )
    assert path.read_bytes() == before


def test_apply_block_replaces_a_stale_body_only(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    stale = render_block("agents", ortus_version="0.0.1", codegraph="off")
    path.write_text(f"# House rules\n\n{stale}\n\ntrailing host prose\n", encoding="utf-8")
    assert apply_block(path, "agents", render_block("agents")) is BlockOutcome.UPDATED
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# House rules\n")
    assert text.endswith("trailing host prose\n")
    assert stale not in text
    assert render_block("agents") in text


def test_apply_block_leaves_a_newer_schema_untouched(tmp_path: Path) -> None:
    """Never write backwards: an older Ortus must not downgrade the contract."""
    path = tmp_path / "AGENTS.md"
    future = (
        "<!-- BEGIN ortus block=agents schema=99 generated-by=ortus@9.9.9 -->\n"
        "from the future\n"
        "<!-- END ortus block=agents -->\n"
    )
    path.write_text(future, encoding="utf-8")
    assert apply_block(path, "agents", render_block("agents")) is BlockOutcome.AHEAD
    assert path.read_text(encoding="utf-8") == future


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "<!-- BEGIN ortus block=agents schema=1 -->\nbody\n",
            "has no END marker",
        ),
        (
            "<!-- END ortus block=agents -->\n",
            "with no BEGIN marker",
        ),
        (
            "<!-- BEGIN ortus schema=1 -->\nbody\n<!-- END ortus block=agents -->\n",
            "no block= attribute",
        ),
        (
            "<!-- BEGIN ortus block=agents schema=one -->\nb\n<!-- END ortus block=agents -->\n",
            "expected an integer",
        ),
        (
            "<!-- BEGIN ortus block=agents schema=1 -->\n"
            "<!-- BEGIN ortus block=pointer schema=1 -->\n"
            "<!-- END ortus block=pointer -->\n",
            "inside block=agents",
        ),
    ],
)
def test_parse_blocks_aborts_on_malformed_markers(
    tmp_path: Path, text: str, expected: str
) -> None:
    path = tmp_path / "AGENTS.md"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(agent_files.AgentFileError) as excinfo:
        read_block(path, "agents")
    message = str(excinfo.value)
    assert expected in message
    # The operator's next move is to open the file, so the line number rides along.
    assert f"{path}:" in message


def test_apply_block_refuses_to_write_a_malformed_file(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    path.write_text("<!-- BEGIN ortus block=agents schema=1 -->\nbody\n", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(agent_files.AgentFileError):
        apply_block(path, "agents", render_block("agents"))
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("pattern", "ignored"),
    [
        ("AGENTS.md", True),
        ("/AGENTS.md", True),
        ("*.md", True),
        ("**/*.md", True),
        ("# AGENTS.md", False),
        ("AGENTS.override.md", False),
        ("docs/", False),
    ],
)
def test_gitignore_match_reads_the_repo_ignore_rules(
    tmp_path: Path, pattern: str, ignored: bool
) -> None:
    (tmp_path / ".gitignore").write_text(f"{pattern}\n", encoding="utf-8")
    assert (gitignore_match(tmp_path, "AGENTS.md") is not None) is ignored


def test_gitignore_match_honors_a_later_negation(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("*.md\n!AGENTS.md\n", encoding="utf-8")
    assert gitignore_match(tmp_path, "AGENTS.md") is None


# --- duplicate-heading detection ---------------------------------------------


def test_duplicated_headings_reports_a_stale_pre_marker_copy() -> None:
    """The field case: a legacy whole-file render left above the block."""
    text = (
        "### Issue tracking with bd\n\nOld claim flow.\n\n"
        "### Session-close protocol\n\n1. git commit\n\n"
        + render_block("agents")
        + "\n"
    )
    assert duplicated_headings(text) == (
        "Issue tracking with bd",
        "Session-close protocol",
    )


def test_duplicated_headings_normalizes_case_and_whitespace() -> None:
    """Variants still match, reported under the block's own spelling."""
    text = "##   session-CLOSE   Protocol\n\nstale\n\n" + render_block("agents") + "\n"
    assert duplicated_headings(text) == ("Session-close protocol",)


def test_duplicated_headings_ignores_host_only_headings() -> None:
    text = "## House rules\n\nNever force-push main.\n\n" + render_block("agents") + "\n"
    assert duplicated_headings(text) == ()


def test_duplicated_headings_is_empty_for_a_block_only_file() -> None:
    assert duplicated_headings(render_block("agents") + "\n") == ()


def test_duplicated_headings_is_empty_without_markers() -> None:
    """Pre-init state: nothing managed yet, so nothing to compare against."""
    assert duplicated_headings("### Session-close protocol\n\nprose\n") == ()


def test_duplicated_headings_skips_fenced_code() -> None:
    """A `#` shell comment inside a fence is not a heading on either side."""
    text = (
        "```bash\n# ... do the work ...\n```\n\n" + render_block("agents") + "\n"
    )
    assert duplicated_headings(text) == ()


def test_duplicated_headings_reports_a_repeated_heading_once() -> None:
    stale = "### Session-close protocol\n\nstale\n\n"
    text = stale + stale + render_block("agents") + "\n"
    assert duplicated_headings(text) == ("Session-close protocol",)


def test_duplicated_headings_unions_both_blocks() -> None:
    """agents + pointer in one file: host prose is compared against both."""
    text = (
        "## Ortus session rules\n\nstale pointer copy\n\n"
        + render_block("agents")
        + "\n\n"
        + render_block("pointer")
        + "\n"
    )
    assert duplicated_headings(text) == ("Ortus session rules",)


def test_duplicate_headings_message_names_file_headings_and_remedy() -> None:
    message = duplicate_headings_message(
        "AGENTS.md", ("Issue tracking with bd", "Session-close protocol")
    )
    assert message == (
        "AGENTS.md host prose duplicates managed-block headings: "
        "Issue tracking with bd, Session-close protocol — "
        "delete the stale copies outside the ortus markers"
    )


# Acceptance #1 (broader) — render_all produces every file on disk.
def test_render_all_writes_every_template(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="full", project_type="polyglot")
    written = render_all(tmp_path, ctx)
    assert len(written) == len(BUNDLED_TEMPLATES)
    for p in written:
        assert p.is_file()
        assert p.read_text(encoding="utf-8").strip(), f"{p} rendered empty"


def test_render_all_backends_writes_every_config_and_pins_ctx_backend(
    tmp_path: Path,
) -> None:
    """`backends=` widens the backend slot while `.ortusrc` pins ctx.backend."""
    ctx = RenderContext(prefix="acme", project_type="python", backend="claude")
    written = render_all(tmp_path, ctx, backends=("claude", "codex", "grok"))
    assert (tmp_path / ".claude" / "settings.json").is_file()
    assert (tmp_path / ".codex" / "config.toml").is_file()
    assert (tmp_path / ".grok" / "config.toml").is_file()
    ortusrc = (tmp_path / ".ortusrc").read_text()
    assert 'backend = "claude"' in ortusrc
    assert 'backend = "all"' not in ortusrc
    # three backend configs replace the single slot; shared files unchanged
    assert len(written) == len(BUNDLED_TEMPLATES) + 2


def test_render_all_does_not_duplicate_codex_config(tmp_path: Path) -> None:
    """`codex` and `local` share a template; widening to both writes it once."""
    ctx = RenderContext(prefix="acme", project_type="python", backend="claude")
    written = render_all(tmp_path, ctx, backends=("claude", "codex", "grok", "local"))
    assert written.count(tmp_path / ".codex" / "config.toml") == 1
    assert len(written) == len(set(written))
    # three distinct backend configs replace the single slot, as before
    assert len(written) == len(BUNDLED_TEMPLATES) + 2


def test_render_all_leaves_opencode_json_to_the_merge(tmp_path: Path) -> None:
    """Widening to opencode renders nothing extra: its file is a keyed merge."""
    ctx = RenderContext(prefix="acme", project_type="python", backend="opencode")
    written = render_all(tmp_path, ctx)
    assert written == [tmp_path / ".ortusrc"]
    assert not (tmp_path / "opencode.json").exists()
    assert not (tmp_path / ".claude").exists()
    everything = render_all(
        tmp_path, ctx, backends=("claude", "codex", "grok", "local", "opencode")
    )
    assert tmp_path / "opencode.json" not in everything
    assert not (tmp_path / "opencode.json").exists()
    assert len(everything) == len(BUNDLED_TEMPLATES) + 2


def test_render_substitutes_today_when_blank(tmp_path: Path) -> None:
    """today defaults to today's ISO date when not provided."""
    ctx = RenderContext(prefix="d", project_type="polyglot")
    text = render_template(".ortusrc", ctx)
    import datetime as _dt

    assert _dt.date.today().isoformat() in text


def test_render_uses_supplied_version() -> None:
    ctx = RenderContext(prefix="v", project_type="polyglot", ortus_version="9.9.9")
    text = render_template(".ortusrc", ctx)
    assert "9.9.9" in text


def test_render_missing_variable_raises() -> None:
    """StrictUndefined means a typo in the template surfaces immediately."""
    from jinja2 import Environment, StrictUndefined
    from jinja2.exceptions import UndefinedError

    env = Environment(undefined=StrictUndefined)
    with pytest.raises(UndefinedError):
        env.from_string("{{ nope }}").render()


# --- opencode.json keyed merge -----------------------------------------------
#
# The fourth host-owned file. JSON has no comment syntax for a marker fence,
# so Ortus owns two keys — `provider.ortuslocal` and `mcp.codegraph` — and
# touches nothing else.


def _served() -> LocalConfig:
    return LocalConfig("http://127.0.0.1:8080/v1", "m1")


def _ortus_entries() -> dict[str, object]:
    """The two tables a fresh merge writes, exactly as it writes them."""
    return {
        "provider": {OPENCODE_PROVIDER_ID: opencode_provider_block(_served())},
        "mcp": {OPENCODE_MCP_SERVER: opencode_mcp_entry()},
    }


def test_merge_opencode_config_creates_the_file(tmp_path: Path) -> None:
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.CREATED
    assert merge.mcp is agent_files.BlockOutcome.CREATED
    assert merge.changed
    data = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    assert data == {"$schema": OPENCODE_SCHEMA_URL, **_ortus_entries()}
    assert list(data) == ["$schema", "provider", "mcp"]


def test_merge_opencode_config_is_a_no_op_when_current(tmp_path: Path) -> None:
    merge_opencode_config(tmp_path, _served())
    path = tmp_path / "opencode.json"
    hand_formatted = path.read_text(encoding="utf-8").replace("  ", "\t")
    path.write_text(hand_formatted, encoding="utf-8")
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.UNCHANGED
    assert merge.mcp is agent_files.BlockOutcome.UNCHANGED
    assert not merge.changed
    # never re-indented for no change
    assert path.read_text(encoding="utf-8") == hand_formatted


def test_merge_opencode_config_preserves_host_keys_and_replaces_the_provider(
    tmp_path: Path,
) -> None:
    host = {
        "theme": "dark",
        "provider": {
            "mine": {"npm": "@ai-sdk/anthropic", "models": {"x": {}}},
            OPENCODE_PROVIDER_ID: {"stale": True},
        },
        "mcp": {
            "codegraph": {
                "type": "local",
                "command": ["codegraph", "serve", "--mcp"],
                "enabled": True,
            }
        },
    }
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(host, indent=4) + "\n", encoding="utf-8")
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.UPDATED
    assert merge.mcp is agent_files.BlockOutcome.UNCHANGED
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["mcp"] == host["mcp"]
    assert data["provider"]["mine"] == host["provider"]["mine"]
    assert data["provider"][OPENCODE_PROVIDER_ID] == opencode_provider_block(_served())
    # Host key order survives, and no schema is imposed on the operator's file.
    assert list(data) == ["theme", "provider", "mcp"]
    assert list(data["provider"]) == ["mine", OPENCODE_PROVIDER_ID]
    assert "$schema" not in data


def test_merge_opencode_config_adds_the_provider_table_when_absent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "opencode.json"
    path.write_text('{"theme": "dark"}\n', encoding="utf-8")
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.UPDATED
    assert merge.mcp is agent_files.BlockOutcome.UPDATED
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "theme": "dark",
        **_ortus_entries(),
    }


def test_merge_opencode_config_fills_an_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "opencode.json"
    path.write_text("\n", encoding="utf-8")
    assert read_opencode_config(tmp_path) is None
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.CREATED
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["$schema"] == OPENCODE_SCHEMA_URL


@pytest.mark.parametrize(
    "text, problem",
    [
        ("{ not json", "not valid JSON"),
        ("[]", "not a JSON object"),
        ('{"provider": []}', '"provider" is not a JSON object'),
        ('{"mcp": "codegraph"}', '"mcp" is not a JSON object'),
    ],
)
def test_merge_opencode_config_refuses_a_malformed_file(
    tmp_path: Path, text: str, problem: str
) -> None:
    """A file the merge cannot read is named and left exactly as it was."""
    path = tmp_path / "opencode.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=problem) as excinfo:
        merge_opencode_config(tmp_path, _served())
    assert "opencode.json" in str(excinfo.value)
    assert path.read_text(encoding="utf-8") == text


# The `mcp.codegraph` key. opencode runs the server itself and presents its
# tools to the model as flat functions, so this entry is the whole CodeGraph
# registration for an opencode worker; check reads the same key.


def test_opencode_mcp_merge_writes_the_verified_entry_beside_the_provider(
    tmp_path: Path,
) -> None:
    """A fresh file carries the shape the spike proved opencode runs client-side."""
    merge_opencode_config(tmp_path, _served())
    data = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    assert data["mcp"] == {
        "codegraph": {
            "type": "local",
            "command": ["codegraph", "serve", "--mcp"],
            "enabled": True,
        }
    }
    assert data["mcp"] == {OPENCODE_MCP_SERVER: opencode_mcp_entry()}
    assert list(data) == ["$schema", "provider", "mcp"]


def test_opencode_mcp_merge_keeps_foreign_servers_and_rewrites_a_drifted_entry(
    tmp_path: Path,
) -> None:
    """Ortus owns `mcp.codegraph` only: other servers and their order survive."""
    host = {
        "provider": {OPENCODE_PROVIDER_ID: opencode_provider_block(_served())},
        "mcp": {
            "github": {"type": "remote", "url": "https://example.invalid/mcp"},
            "codegraph": {
                "type": "local",
                "command": ["/usr/local/bin/codegraph", "serve", "--mcp"],
                "enabled": False,
            },
            "zeta": {"type": "local", "command": ["zeta"], "enabled": True},
        },
    }
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(host, indent=4) + "\n", encoding="utf-8")
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.UNCHANGED
    assert merge.mcp is agent_files.BlockOutcome.UPDATED
    assert merge.changed
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcp"]["github"] == host["mcp"]["github"]
    assert data["mcp"]["zeta"] == host["mcp"]["zeta"]
    assert data["mcp"]["codegraph"] == opencode_mcp_entry()
    # The rewritten key keeps its slot among the operator's servers.
    assert list(data["mcp"]) == ["github", "codegraph", "zeta"]
    assert list(data) == ["provider", "mcp"]
    assert "$schema" not in data


def test_opencode_mcp_merge_adds_the_mcp_table_when_absent(tmp_path: Path) -> None:
    """A file with the provider but no `mcp` table gains exactly the one entry."""
    host = {
        "theme": "dark",
        "provider": {OPENCODE_PROVIDER_ID: opencode_provider_block(_served())},
    }
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(host, indent=2) + "\n", encoding="utf-8")
    merge = merge_opencode_config(tmp_path, _served())
    assert merge.provider is agent_files.BlockOutcome.UNCHANGED
    assert merge.mcp is agent_files.BlockOutcome.UPDATED
    assert json.loads(path.read_text(encoding="utf-8")) == {
        **host,
        "mcp": {OPENCODE_MCP_SERVER: opencode_mcp_entry()},
    }


def test_opencode_mcp_merge_writes_nothing_under_codegraph_off(
    tmp_path: Path,
) -> None:
    """Policy `off`: no entry on a fresh file, and an operator's own is left alone."""
    merge = merge_opencode_config(tmp_path, _served(), register_codegraph=False)
    assert merge.provider is agent_files.BlockOutcome.CREATED
    assert merge.mcp is None
    path = tmp_path / "opencode.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "mcp" not in data
    assert data == {
        "$schema": OPENCODE_SCHEMA_URL,
        "provider": {OPENCODE_PROVIDER_ID: opencode_provider_block(_served())},
    }

    # A drifted entry the operator wrote is theirs under `off`: neither
    # rewritten nor reported, and the file is not touched.
    data["mcp"] = {
        "codegraph": {"type": "local", "command": ["their-codegraph"], "enabled": True}
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    merge = merge_opencode_config(tmp_path, _served(), register_codegraph=False)
    assert merge.provider is agent_files.BlockOutcome.UNCHANGED
    assert merge.mcp is None
    assert not merge.changed
    assert path.read_text(encoding="utf-8") == before


def test_rendered_ortusrc_names_the_verification_key() -> None:
    """The scaffold reports the `verification` key and the one-run flag, as a
    commented reference: absent still resolves to full, so the parsed file
    carries no such key."""
    text = render_template(".ortusrc", RenderContext(prefix="acme"))
    assert '# verification = "full"' in text
    assert "full | prototype" in text
    assert "ortus grind --prototype" in text
    assert "verification" not in tomllib.loads(text)


# ortus-5zs5 — a grind worker's forced push is refused by a PreToolUse hook,
# with deny rules for the common spellings as defense in depth.
def test_rendered_settings_guard_force_push() -> None:
    data = json.loads(
        render_template(".claude/settings.json", RenderContext(prefix="p", project_type="python"))
    )
    pre_tool = data["hooks"]["PreToolUse"]
    assert {
        "matcher": "Bash",
        "hooks": [{"command": "ortus guard worker-bash", "type": "command"}],
    } in pre_tool
    deny = data["permissions"]["deny"]
    for rule in (
        "Bash(git push --force:*)",
        "Bash(git push -f:*)",
        "Bash(git push --force-with-lease:*)",
        "Bash(git push origin +*)",
    ):
        assert rule in deny
    assert "Bash(git commit --amend:*)" not in deny


# ortus-vwdg — agy keeps its log and state under ~/.gemini/antigravity-cli, so
# the worker sandbox grants writes to exactly that directory and nothing wider.
AGY_STATE_GRANT = ["~/.gemini/antigravity-cli"]
REPO_SETTINGS = Path(__file__).resolve().parent.parent / ".claude" / "settings.json"
WIDER_GRANTS = {"~", "~/", "~/.gemini", "~/.gemini/", "/tmp", "/tmp/", "/", "$HOME"}


def _rendered_settings() -> dict:
    ctx = RenderContext(prefix="myproj", project_type="python")
    return json.loads(render_template(".claude/settings.json", ctx))


def test_agy_state_write_grant_in_rendered_settings() -> None:
    sandbox = _rendered_settings()["sandbox"]
    assert sandbox["filesystem"]["allowWrite"] == AGY_STATE_GRANT
    assert sandbox["excludedCommands"] == ["bd", "bd *", "ortus", "ortus *"]
    assert sandbox["enabled"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert "allowedDomains" in sandbox["network"]


def test_repo_settings_carry_agy_state_grant() -> None:
    repo = json.loads(REPO_SETTINGS.read_text(encoding="utf-8"))
    rendered = _rendered_settings()
    assert repo["sandbox"]["filesystem"]["allowWrite"] == AGY_STATE_GRANT
    assert (
        repo["sandbox"]["filesystem"] == rendered["sandbox"]["filesystem"]
    ), "template and tracked settings drifted"


def test_agy_grant_is_no_wider_than_its_directory() -> None:
    for data in (_rendered_settings(), json.loads(REPO_SETTINGS.read_text())):
        filesystem = data["sandbox"]["filesystem"]
        assert set(filesystem) == {"allowWrite"}
        grants = filesystem["allowWrite"]
        assert not WIDER_GRANTS & set(grants)
        assert all(g.rstrip("/") == "~/.gemini/antigravity-cli" for g in grants)


# ortus-v1gc — agy reads the codegraph server from `.agents/mcp_config.json`.


def test_merge_agy_mcp_config_creates_the_file(tmp_path: Path) -> None:
    from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE, agy_mcp_entry
    from ortus.core.init_render import merge_agy_mcp_config

    assert merge_agy_mcp_config(tmp_path) is BlockOutcome.CREATED
    data = json.loads((tmp_path / AGY_MCP_CONFIG_FILE).read_text())
    assert data == {"mcpServers": {"codegraph": agy_mcp_entry()}}
    assert agy_mcp_entry() == {"command": "codegraph", "args": ["serve", "--mcp"]}


def test_merge_agy_mcp_config_writes_nothing_when_current(tmp_path: Path) -> None:
    from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE
    from ortus.core.init_render import merge_agy_mcp_config

    path = tmp_path / AGY_MCP_CONFIG_FILE
    path.parent.mkdir()
    hand = '{"mcpServers": {"codegraph": {"command": "codegraph",\n  "args": ["serve", "--mcp"]}}}'
    path.write_text(hand)
    assert merge_agy_mcp_config(tmp_path) is BlockOutcome.UNCHANGED
    assert path.read_text() == hand


def test_merge_agy_mcp_config_rewrites_drift_and_keeps_operator_servers(
    tmp_path: Path,
) -> None:
    from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE, agy_mcp_entry
    from ortus.core.init_render import merge_agy_mcp_config

    path = tmp_path / AGY_MCP_CONFIG_FILE
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "mcpServers": {
                    "mine": {"command": "my-server"},
                    "codegraph": {"command": "codegraph", "disabled": True},
                },
            }
        )
    )
    assert merge_agy_mcp_config(tmp_path) is BlockOutcome.UPDATED
    data = json.loads(path.read_text())
    assert data["theme"] == "dark"
    assert list(data["mcpServers"]) == ["mine", "codegraph"]
    assert data["mcpServers"]["mine"] == {"command": "my-server"}
    assert data["mcpServers"]["codegraph"] == agy_mcp_entry()


def test_merge_agy_mcp_config_off_writes_nothing(tmp_path: Path) -> None:
    from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE
    from ortus.core.init_render import merge_agy_mcp_config

    assert merge_agy_mcp_config(tmp_path, register_codegraph=False) is None
    assert not (tmp_path / AGY_MCP_CONFIG_FILE).exists()


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"mcpServers": []}'])
def test_merge_agy_mcp_config_refuses_a_malformed_file(tmp_path: Path, text: str) -> None:
    from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE
    from ortus.core.init_render import merge_agy_mcp_config

    path = tmp_path / AGY_MCP_CONFIG_FILE
    path.parent.mkdir()
    path.write_text(text)
    with pytest.raises(ValueError, match="mcp_config.json"):
        merge_agy_mcp_config(tmp_path)
    assert path.read_text() == text


# --- `.claude/settings.json` keyed merge (ortus-8n3p) -----------------------

FORCE_PUSH_DENY = (
    "Bash(git push --force:*)",
    "Bash(git push -f:*)",
    "Bash(git push --force-with-lease:*)",
    "Bash(git push origin +*)",
)


def _settings(tmp_path: Path) -> Path:
    return tmp_path / CLAUDE_SETTINGS_FILE


def _bundled_settings(ctx: RenderContext) -> dict:
    return json.loads(render_template(CLAUDE_SETTINGS_FILE, ctx))


def _write_settings(tmp_path: Path, data: object) -> Path:
    path = _settings(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def test_merge_claude_settings_preserves_custom_allow_and_deny(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    path = _write_settings(
        tmp_path,
        {
            "permissions": {
                "allow": ["Edit(./custom/thing.json)", "Bash(bd *)"],
                "deny": ["Bash(curl *)"],
            }
        },
    )
    assert merge_claude_settings(tmp_path, ctx) is BlockOutcome.UPDATED
    data = json.loads(path.read_text(encoding="utf-8"))
    bundled = _bundled_settings(ctx)["permissions"]
    allow, deny = data["permissions"]["allow"], data["permissions"]["deny"]
    # host rules first, in host order, bundled ones appended once
    assert allow[:2] == ["Edit(./custom/thing.json)", "Bash(bd *)"]
    assert allow.count("Bash(bd *)") == 1
    assert set(bundled["allow"]) <= set(allow)
    assert deny[0] == "Bash(curl *)"
    assert set(bundled["deny"]) <= set(deny)


def test_merge_claude_settings_keeps_unknown_key_and_applies_excludedCommands(
    tmp_path: Path,
) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    path = _write_settings(
        tmp_path,
        {
            "model": "opus",
            "permissions": {"deny": ["Bash(sudo *)"], "additionalDirectories": ["../x"]},
            "sandbox": {
                "enabled": False,
                "excludedCommands": ["docker"],
                "filesystem": {"allowWrite": ["~/cache"]},
                "network": {"allowedDomains": ["example.com"], "custom": 1},
            },
            "hooks": {
                "Stop": [{"hooks": [{"command": "say done", "type": "command"}]}],
                "PreToolUse": [
                    {
                        "hooks": [
                            {"command": "ortus guard worker-bash", "type": "command"},
                            {"command": "mine", "type": "command"},
                        ],
                        "matcher": "Bash",
                    }
                ],
            },
        },
    )
    merge_claude_settings(tmp_path, ctx)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "opus"
    assert data["permissions"]["additionalDirectories"] == ["../x"]
    assert data["sandbox"]["network"]["custom"] == 1
    assert data["hooks"]["Stop"][0]["hooks"][0]["command"] == "say done"
    sandbox = data["sandbox"]
    assert sandbox["enabled"] is True  # managed switch reset to the template
    assert sandbox["excludedCommands"][0] == "docker"
    for command in ("bd", "bd *", "ortus", "ortus *"):
        assert command in sandbox["excludedCommands"]
    assert sandbox["filesystem"]["allowWrite"] == ["~/cache", "~/.gemini/antigravity-cli"]
    assert sandbox["network"]["allowedDomains"][0] == "example.com"
    assert "pypi.org" in sandbox["network"]["allowedDomains"]
    for rule in FORCE_PUSH_DENY:
        assert rule in data["permissions"]["deny"]
    # a host hook entry that already carries the guard is not duplicated
    assert len(data["hooks"]["PreToolUse"]) == 1
    assert data["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "bd prime"


def test_merge_claude_settings_restores_removed_managed_entries(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    path = _write_settings(tmp_path, {"hooks": {"Stop": []}})
    merge_claude_settings(tmp_path, ctx)
    data = json.loads(path.read_text(encoding="utf-8"))
    bundled = _bundled_settings(ctx)
    assert data["hooks"]["Stop"] == []
    del data["hooks"]["Stop"]
    assert data == bundled


def test_merge_claude_settings_unchanged_leaves_file_bytes(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    path = _settings(tmp_path)
    assert merge_claude_settings(tmp_path, ctx) is BlockOutcome.CREATED
    data = json.loads(path.read_text(encoding="utf-8"))
    data["permissions"]["allow"].append("Bash(make *)")
    hand_formatted = json.dumps(data, indent=4)
    path.write_text(hand_formatted, encoding="utf-8")
    assert merge_claude_settings(tmp_path, ctx) is BlockOutcome.UNCHANGED
    assert path.read_text(encoding="utf-8") == hand_formatted


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_merge_claude_settings_missing_or_empty_is_created(
    tmp_path: Path, content: str | None
) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    path = _settings(tmp_path)
    if content is not None:
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
    assert merge_claude_settings(tmp_path, ctx) is BlockOutcome.CREATED
    assert path.read_text(encoding="utf-8") == render_template(CLAUDE_SETTINGS_FILE, ctx)


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[1, 2]",
        '{"permissions": ["Bash(x)"]}',
        '{"permissions": {"allow": "Bash(x)"}}',
        '{"permissions": {"deny": [1]}}',
        '{"sandbox": {"excludedCommands": "bd"}}',
    ],
)
def test_merge_claude_settings_invalid_is_refused_unchanged(
    tmp_path: Path, content: str
) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    path = _settings(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="settings.json"):
        merge_claude_settings(tmp_path, ctx)
    assert path.read_text(encoding="utf-8") == content


def test_render_all_does_not_overwrite_existing_claude_settings(tmp_path: Path) -> None:
    ctx = RenderContext(prefix="acme", project_type="python")
    custom = '{"permissions": {"allow": ["Edit(./mine)"]}}\n'
    path = _settings(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(custom, encoding="utf-8")
    written = render_all(tmp_path, ctx)
    assert path not in written
    assert path.read_text(encoding="utf-8") == custom
    # an empty file is no host content: rendered as on a fresh init
    path.write_text("", encoding="utf-8")
    assert path in render_all(tmp_path, ctx)
    assert json.loads(path.read_text(encoding="utf-8")) == _bundled_settings(ctx)
