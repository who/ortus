"""Tests for core/config.py — layered .ortusrc resolution (q075.3 acceptance #3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ortus.core.config import (
    DEFAULT_CODEGRAPH_MODE,
    DEFAULT_MERGE_GATE_TIMEOUT,
    DEFAULT_VERIFICATION_MODE,
    DEFAULTS,
    DREAM_DEFAULTS,
    dream_settings,
    load_config,
    read_recorded_local,
)
from ortus.core.local_backend import (
    DEFAULT_LOCAL_BASE_URL,
    LocalConfig,
    load_local_config,
)
from ortus.core.profiles import Phase, ProfileError, resolve_dream_profile


def _write_toml(p: Path, content: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)


def test_only_defaults_when_no_files(tmp_path: Path) -> None:
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.values == DEFAULTS
    assert [layer.source for layer in cfg.layers] == ["defaults"]


def test_user_layer_overrides_defaults(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_toml(home / ".ortusrc", 'owner = "user-owner"\n')
    cfg = load_config(repo=tmp_path / "repo-with-no-rc", home=home)
    assert cfg.values["owner"] == "user-owner"
    assert [layer.source for layer in cfg.layers] == ["defaults", "user"]


def test_project_layer_overrides_user(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_toml(home / ".ortusrc", 'owner = "user-owner"\nprefix = "user-prefix"\n')
    _write_toml(repo / ".ortusrc", 'owner = "repo-owner"\n')
    cfg = load_config(repo=repo, home=home)
    # project wins for owner; user remains for prefix
    assert cfg.values["owner"] == "repo-owner"
    assert cfg.values["prefix"] == "user-prefix"
    assert [layer.source for layer in cfg.layers] == ["defaults", "user", "project"]


def test_repo_none_skips_project_layer(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_toml(home / ".ortusrc", 'owner = "user-owner"\n')
    cfg = load_config(repo=None, home=home)
    assert cfg.values["owner"] == "user-owner"
    assert [layer.source for layer in cfg.layers] == ["defaults", "user"]


def test_config_get_returns_default_for_missing_key(tmp_path: Path) -> None:
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.get("nope", "fallback") == "fallback"
    assert cfg.get("owner") is None


@pytest.mark.codegraph_default
def test_codegraph_default_is_required(tmp_path: Path) -> None:
    """AC-1: no `codegraph` key in any layer resolves to `required`."""
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert DEFAULT_CODEGRAPH_MODE == "required"
    assert cfg.get("codegraph") == "required"


def test_merge_gate_defaults_off(tmp_path: Path) -> None:
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.get("merge_gate") is False
    assert cfg.get("merge_gate_timeout") == DEFAULT_MERGE_GATE_TIMEOUT


def test_merge_gate_project_pin_wins(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_toml(repo / ".ortusrc", "merge_gate = true\nmerge_gate_timeout = 90\n")
    cfg = load_config(repo=repo, home=tmp_path / "home")
    assert cfg.get("merge_gate") is True
    assert cfg.get("merge_gate_timeout") == 90


def test_integration_branch_defaults_to_main(tmp_path: Path) -> None:
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.get("integration_branch") == "main"


def test_integration_branch_project_pin_wins(tmp_path: Path) -> None:
    """A repo whose default branch isn't 'main' pins it once in .ortusrc."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_toml(repo / ".ortusrc", 'integration_branch = "master"\n')
    cfg = load_config(repo=repo, home=tmp_path / "home")
    assert cfg.get("integration_branch") == "master"


def test_codegraph_explicit_pin_still_wins(tmp_path: Path) -> None:
    """A project that pins a value is unaffected by the default flip."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_toml(repo / ".ortusrc", 'codegraph = "auto"\n')
    cfg = load_config(repo=repo, home=tmp_path / "home")
    assert cfg.get("codegraph") == "auto"


def test_round_trip_sample_rc(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_toml(
        home / ".ortusrc",
        'owner = "alice"\nprefix = "feat"\ncondition = "queue empty"\n',
    )
    cfg = load_config(repo=tmp_path / "no-repo-rc", home=home)
    assert cfg.values["owner"] == "alice"
    assert cfg.values["prefix"] == "feat"
    assert cfg.values["condition"] == "queue empty"


def test_home_defaults_to_path_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When home=None, defaults to Path.home() — exercise the default branch."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    cfg = load_config(repo=None)
    assert [layer.source for layer in cfg.layers] == ["defaults"]


def test_profiles_merge_partial_nested_layers_and_phases(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_toml(
        home / ".ortusrc",
        '[profiles.claude.plan]\nmodel = "sonnet"\nreasoning_effort = "medium"\n'
        '[profiles.claude.verify]\nmodel = "opus"\n',
    )
    _write_toml(
        repo / ".ortusrc",
        '[profiles.claude.plan]\nreasoning_effort = "high"\n'
        '[profiles.claude.implement]\nmodel = "haiku"\n',
    )
    cfg = load_config(repo=repo, home=home)
    assert cfg.resolve_profile("claude", Phase.PLAN).model == "sonnet"
    assert cfg.resolve_profile("claude", Phase.PLAN).reasoning_effort == "high"
    assert cfg.resolve_profile("claude", Phase.IMPLEMENT).model == "haiku"
    assert cfg.resolve_profile("claude", Phase.VERIFY).model == "opus"


def test_profile_cli_fields_override_config_independently(tmp_path: Path) -> None:
    _write_toml(
        tmp_path / ".ortusrc",
        '[profiles.codex.plan]\nmodel = "configured"\nreasoning_effort = "medium"\n',
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    profile = cfg.resolve_profile("codex", Phase.PLAN, model="cli-model")
    assert profile.model == "cli-model"
    assert profile.reasoning_effort == "medium"


def test_finalize_phase_profile_is_settable_for_both_backends(tmp_path: Path) -> None:
    """The commit-message pass is an operator-tunable phase like any other."""

    _write_toml(
        tmp_path / ".ortusrc",
        '[profiles.claude.finalize]\nmodel = "haiku"\nreasoning_effort = "low"\n'
        '[profiles.codex.finalize]\nmodel = "cheap-codex"\n',
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")

    claude = cfg.resolve_profile("claude", Phase.FINALIZE)
    assert (claude.model, claude.reasoning_effort) == ("haiku", "low")
    assert cfg.resolve_profile("codex", Phase.FINALIZE).model == "cheap-codex"


def test_finalize_phase_profile_is_named_in_the_error_for_an_unknown_phase(
    tmp_path: Path,
) -> None:
    _write_toml(tmp_path / ".ortusrc", '[profiles.claude.ship]\nmodel = "x"\n')
    with pytest.raises(
        ProfileError,
        match="expected plan, implement, verify, finalize, dream_reader, "
        "dream_orchestrator",
    ):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_dream_profiles_validate_and_override(tmp_path: Path) -> None:
    """Both Dream tables load, resolve, and yield to a CLI field like any phase."""

    _write_toml(
        tmp_path / ".ortusrc",
        '[profiles.claude.dream_reader]\nmodel = "sonnet"\nreasoning_effort = "low"\n'
        '[profiles.codex.dream_orchestrator]\nmodel = "gpt-5.2-codex"\n',
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")

    reader = cfg.resolve_profile("claude", Phase.DREAM_READER)
    assert (reader.model, reader.reasoning_effort) == ("sonnet", "low")
    assert (
        cfg.resolve_profile("codex", Phase.DREAM_ORCHESTRATOR).model
        == "gpt-5.2-codex"
    )
    overridden = resolve_dream_profile(
        cfg, "claude", Phase.DREAM_READER, model="opus"
    )
    assert (overridden.model, overridden.reasoning_effort) == ("opus", "low")

    _write_toml(
        tmp_path / ".ortusrc",
        '[profiles.codex.dream_reader]\nreasoning_effort = "max"\n',
    )
    with pytest.raises(ProfileError, match="profiles.codex.dream_reader"):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_dream_default_model_is_haiku_on_claude_only(tmp_path: Path) -> None:
    _write_toml(
        tmp_path / ".ortusrc",
        '[profiles.claude.dream_orchestrator]\nreasoning_effort = "high"\n',
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")

    for phase in (Phase.DREAM_READER, Phase.DREAM_ORCHESTRATOR):
        assert resolve_dream_profile(cfg, "claude", phase).model == "claude-haiku-5-5"
        for backend in ("codex", "grok", "local", "opencode"):
            assert resolve_dream_profile(cfg, backend, phase).model is None
    orchestrator = resolve_dream_profile(cfg, "claude", Phase.DREAM_ORCHESTRATOR)
    assert orchestrator.reasoning_effort == "high"
    # The default is Dream's alone: no other phase picks up a model.
    assert cfg.resolve_profile("claude", Phase.IMPLEMENT).model is None
    with pytest.raises(ProfileError, match="not a Dream phase"):
        resolve_dream_profile(cfg, "claude", Phase.IMPLEMENT)


@pytest.mark.parametrize(
    "toml, message",
    [
        ('[profiles.other.plan]\nmodel = "x"\n', "profile backend"),
        ('[profiles.claude.plan]\nmodel = ""\n', "invalid model"),
        ('[profiles.codex.verify]\nreasoning_effort = "max"\n', "reasoning_effort"),
        ('[profiles.local.plan]\nreasoning_effort = "hgih"\n', "reasoning_effort"),
    ],
)
def test_invalid_profile_configuration_is_actionable(
    tmp_path: Path, toml: str, message: str
) -> None:
    _write_toml(tmp_path / ".ortusrc", toml)
    with pytest.raises(ProfileError, match=message):
        load_config(repo=tmp_path, home=tmp_path / "home")


# --- [local] table -----------------------------------------------------------


def test_local_table_loads_into_local_config(tmp_path: Path) -> None:
    _write_toml(tmp_path / ".ortusrc", '[local]\nmodel = "qwen3:4b"\n')
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert load_local_config(cfg) == LocalConfig(
        base_url=DEFAULT_LOCAL_BASE_URL, model="qwen3:4b", api_key_env=None
    )


def test_local_table_missing_model_names_local_model(tmp_path: Path) -> None:
    _write_toml(
        tmp_path / ".ortusrc", '[local]\nbase_url = "http://127.0.0.1:11434/v1"\n'
    )
    with pytest.raises(ProfileError, match="local.model"):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_local_backend_without_table_names_local_model(tmp_path: Path) -> None:
    _write_toml(tmp_path / ".ortusrc", 'backend = "local"\n')
    with pytest.raises(ProfileError, match="local.model"):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_opencode_backend_without_table_names_local_model(tmp_path: Path) -> None:
    """opencode pins its model in the same table, so the same gap is the same error."""
    _write_toml(tmp_path / ".ortusrc", 'backend = "opencode"\n')
    with pytest.raises(ProfileError, match="local.model"):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_opencode_backend_with_valid_table_loads(tmp_path: Path) -> None:
    _write_toml(
        tmp_path / ".ortusrc", 'backend = "opencode"\n\n[local]\nmodel = "m"\n'
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.get("backend") == "opencode"
    assert load_local_config(cfg).model == "m"


def test_local_backend_with_valid_table_loads(tmp_path: Path) -> None:
    _write_toml(tmp_path / ".ortusrc", 'backend = "local"\n\n[local]\nmodel = "m"\n')
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.get("backend") == "local"
    assert load_local_config(cfg).model == "m"


def test_local_unknown_key_rejected_names_expected_keys(tmp_path: Path) -> None:
    _write_toml(tmp_path / ".ortusrc", '[local]\nmodel = "m"\nwire_api = "chat"\n')
    with pytest.raises(
        ProfileError, match="wire_api.*expected base_url, model, or api_key_env"
    ):
        load_config(repo=tmp_path, home=tmp_path / "home")


@pytest.mark.parametrize(
    "toml, key",
    [
        ('[local]\nmodel = ""\n', "local.model"),
        ('[local]\nmodel = "a b"\n', "local.model"),
        ('[local]\nmodel = "m"\nbase_url = "127.0.0.1:8080/v1"\n', "local.base_url"),
        ('[local]\nmodel = "m"\napi_key_env = "not a name"\n', "local.api_key_env"),
        ('local = "http://127.0.0.1:8080/v1"\n', "expected a TOML table"),
    ],
)
def test_invalid_local_table_is_actionable(tmp_path: Path, toml: str, key: str) -> None:
    _write_toml(tmp_path / ".ortusrc", toml)
    with pytest.raises(ProfileError, match=key):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_local_table_merges_across_layers(tmp_path: Path) -> None:
    """User pins the server; the project pins the model it needs."""
    home = tmp_path / "home"
    _write_toml(
        home / ".ortusrc",
        '[local]\nbase_url = "http://gpu-box:8080/v1/"\nmodel = "user-model"\n',
    )
    repo = tmp_path / "repo"
    _write_toml(repo / ".ortusrc", '[local]\nmodel = "project-model"\n')
    local = load_local_config(load_config(repo=repo, home=home))
    assert local.model == "project-model"
    assert local.base_url == "http://gpu-box:8080/v1"


def test_local_api_key_env_is_stored_as_a_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-never-read-here")
    _write_toml(
        tmp_path / ".ortusrc", '[local]\nmodel = "m"\napi_key_env = "OPENAI_API_KEY"\n'
    )
    local = load_local_config(load_config(repo=tmp_path, home=tmp_path / "home"))
    assert local.api_key_env == "OPENAI_API_KEY"
    assert "sk-never-read-here" not in repr(local)


def test_profiles_local_accepts_opencode_variants(tmp_path: Path) -> None:
    """`local` is opencode under its older name, so its profiles take variant names."""
    for effort in ("xhigh", "none", "max"):
        _write_toml(
            tmp_path / ".ortusrc",
            f'[profiles.local.implement]\nreasoning_effort = "{effort}"\n',
        )
        cfg = load_config(repo=tmp_path, home=tmp_path / "home")
        assert cfg.resolve_profile("local", Phase.IMPLEMENT).reasoning_effort == effort
    _write_toml(
        tmp_path / ".ortusrc", '[profiles.local.implement]\nreasoning_effort = "hgih"\n'
    )
    with pytest.raises(
        ProfileError, match="reasoning_effort for profiles.local.implement"
    ):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_backend_all_message_names_local(tmp_path: Path) -> None:
    _write_toml(tmp_path / ".ortusrc", 'backend = "all"\n')
    with pytest.raises(ProfileError, match="claude, codex, grok, local, opencode, or agy"):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_unknown_profile_backend_message_names_local(tmp_path: Path) -> None:
    _write_toml(tmp_path / ".ortusrc", '[profiles.other.plan]\nmodel = "x"\n')
    with pytest.raises(ProfileError, match="claude, codex, grok, local, opencode, or agy"):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_read_recorded_local_reads_the_project_file_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert read_recorded_local(repo) == {}
    _write_toml(repo / ".ortusrc", 'backend = "local"\n')
    assert read_recorded_local(repo) == {}
    _write_toml(
        repo / ".ortusrc",
        '[local]\nmodel = "project-model"\nbase_url = "http://h:1/v1"\n',
    )
    assert read_recorded_local(repo) == {
        "model": "project-model",
        "base_url": "http://h:1/v1",
    }
    _write_toml(repo / ".ortusrc", 'local = "not a table"\n')
    assert read_recorded_local(repo) == {}


# --- verification mode -------------------------------------------------------


def test_verification_mode_defaults_to_full(tmp_path: Path) -> None:
    """AC-2 / AC-1: no `verification` key in any layer resolves to full, so
    every existing project keeps the bar it has today."""
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert DEFAULT_VERIFICATION_MODE == "full"
    assert DEFAULTS["verification"] == "full"
    assert cfg.get("verification") == "full"


def test_verification_mode_accepts_full_and_prototype(tmp_path: Path) -> None:
    """AC-2: both named bars load; the project pin beats the user pin."""
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    for mode in ("prototype", "full"):
        _write_toml(repo / ".ortusrc", f'verification = "{mode}"\n')
        assert load_config(repo=repo, home=home).get("verification") == mode
    _write_toml(home / ".ortusrc", 'verification = "prototype"\n')
    _write_toml(repo / ".ortusrc", 'verification = "full"\n')
    assert load_config(repo=repo, home=home).get("verification") == "full"
    _write_toml(repo / ".ortusrc", 'owner = "alice"\n')
    assert load_config(repo=repo, home=home).get("verification") == "prototype"


@pytest.mark.parametrize("value", ['"lint"', '"Prototype"', "true", '""'])
def test_verification_mode_rejects_other_values(tmp_path: Path, value: str) -> None:
    """AC-2: anything but the two bars fails with the key and the accepted
    values named — a typo must never resolve to either bar by accident."""
    _write_toml(tmp_path / ".ortusrc", f"verification = {value}\n")
    with pytest.raises(
        ProfileError, match=r"invalid verification mode .*expected full or prototype"
    ):
        load_config(repo=tmp_path, home=tmp_path / "home")


# --- A/B flag defaults -------------------------------------------------------
#
# Each flag's measurement issue checks its default with
# `pytest tests/test_core_config.py -k <key> -q`, so the key has to appear in a
# test name for that selector to match anything. Pinning the shipped value,
# rather than asserting the type, is what makes the check notice a flip: the
# arm that wins its comparison has to be turned on here as well as in DEFAULTS.


def test_prompt_audit_default_is_on(tmp_path: Path) -> None:
    """The comparison adopted the audited text, so a fresh load resolves it on."""
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert DEFAULTS["prompt_audit"] is True
    assert cfg.get("prompt_audit") is True


def test_stable_prompt_prefix_default_is_on(tmp_path: Path) -> None:
    """The comparison adopted the reordering, so a fresh load resolves it on."""
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert DEFAULTS["stable_prompt_prefix"] is True
    assert cfg.get("stable_prompt_prefix") is True



@pytest.mark.parametrize(
    "toml, message",
    [
        ("[dream]\nmax_bead = 3\n", "max_bead"),
        ("[dream]\nmin_beads = 1\n", "dream.min_beads"),
        ("[dream]\ncut_bytes = 512\n", "dream.cut_bytes"),
        ("[dream]\nbudget_tokens = true\n", "dream.budget_tokens"),
        ('[dream]\nreader_chunk_tokens = "big"\n', "dream.reader_chunk_tokens"),
        ('[dream]\nsince = "2w"\n', "dream.since"),
        ('dream = "on"\n', "dream configuration"),
    ],
)
def test_dream_table_rejects_bad_values(tmp_path: Path, toml: str, message: str) -> None:
    _write_toml(tmp_path / ".ortusrc", toml)
    with pytest.raises(ProfileError, match=message):
        load_config(repo=tmp_path, home=tmp_path / "home")


def test_dream_table_overrides_defaults(tmp_path: Path) -> None:
    _write_toml(
        tmp_path / ".ortusrc",
        '[dream]\nmax_beads = 5\nsince = "7d"\norchestrator_max_tokens = 1000\n',
    )
    settings = dream_settings(load_config(repo=tmp_path, home=tmp_path / "home"))

    assert settings["max_beads"] == 5
    assert settings["since"] == "7d"
    assert settings["orchestrator_max_tokens"] == 1000
    assert settings["budget_tokens"] == DREAM_DEFAULTS["budget_tokens"]
    assert dream_settings(load_config(repo=tmp_path / "none", home=tmp_path / "home")) == DREAM_DEFAULTS


def test_default_backend_is_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no config file and no ORTUS_BACKEND, the run backend is claude."""
    from ortus.core.agent import resolve_backend

    monkeypatch.delenv("ORTUS_BACKEND", raising=False)
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.get("backend", "claude") == "claude"
    assert resolve_backend(repo=tmp_path, home=tmp_path / "home") == "claude"


def test_agy_profiles_default_to_pinned_neon_high(tmp_path: Path) -> None:
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    for phase in Phase:
        profile = cfg.resolve_profile("agy", phase)
        assert profile.model == "gemini-4-neon"
        assert profile.reasoning_effort == "high"
        assert "provider-default" not in profile.display_name


def test_agy_pinned_defaults_yield_to_table_and_cli_per_field(tmp_path: Path) -> None:
    _write_toml(
        tmp_path / ".ortusrc",
        '[profiles.agy.implement]\nmodel = "gemini-other"\n',
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    table = cfg.resolve_profile("agy", Phase.IMPLEMENT)
    assert (table.model, table.reasoning_effort) == ("gemini-other", "high")
    cli = cfg.resolve_profile("agy", Phase.IMPLEMENT, reasoning_effort="low")
    assert (cli.model, cli.reasoning_effort) == ("gemini-other", "low")


def test_agy_pin_leaves_other_backends_on_provider_defaults(tmp_path: Path) -> None:
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    profile = cfg.resolve_profile("codex", Phase.IMPLEMENT)
    assert profile.model is None
    assert profile.reasoning_effort is None


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_agy_accepts_supported_efforts(tmp_path: Path, effort: str) -> None:
    _write_toml(
        tmp_path / ".ortusrc",
        f'[profiles.agy.implement]\nreasoning_effort = "{effort}"\n',
    )
    cfg = load_config(repo=tmp_path, home=tmp_path / "home")
    assert cfg.resolve_profile("agy", Phase.IMPLEMENT).reasoning_effort == effort


@pytest.mark.parametrize("effort", ["max", "none", "minimal"])
def test_agy_rejects_efforts_outside_its_set(tmp_path: Path, effort: str) -> None:
    _write_toml(
        tmp_path / ".ortusrc",
        f'[profiles.agy.implement]\nreasoning_effort = "{effort}"\n',
    )
    with pytest.raises(ProfileError, match="high, low, medium, xhigh"):
        load_config(repo=tmp_path, home=tmp_path / "home")
