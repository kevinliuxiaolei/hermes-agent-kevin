"""Tests for antigravity-acp plugin catalog, -latest alias resolution, and command lookup."""

from __future__ import annotations

import json


def test_antigravity_acp_plugin_registration_and_context_length():
    from providers import get_provider_profile

    profile = get_provider_profile("antigravity-acp")
    assert profile is not None
    assert profile.auth_type == "external_process"
    assert profile.supports_vision is False
    assert profile.get_model_context_length("gemini-4-hydrogen-high") == 1_000_000
    assert profile.get_model_context_length("claude-opus-5-5-high") == 200_000
    assert profile.resolve_runtime_model("gemini-4-neon-high") == "gemini-4-neon-high"


def test_antigravity_acp_cache_only_catalog_and_latest_resolution(tmp_path, monkeypatch):
    import hermes_cli.models as models
    import hermes_cli.models_catalog_static as catalog_static
    from providers import get_provider_profile

    base_profile = get_provider_profile("antigravity-acp")
    assert base_profile is not None
    AntigravityACPProfile = type(base_profile)

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "agy_model_catalog.json").write_text(
        json.dumps({"models": [{"id": "gemini-3.7-flash-high"}, {"id": "claude-sonnet-4-6"}]}),
        encoding="utf-8",
    )
    (state_dir / "agy_model_resolution.json").write_text(
        json.dumps({"aliases": {"agy-gemini-flash-high-latest": {"current_verified": "gemini-3.8-flash-high"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    profile = AntigravityACPProfile(
        name="antigravity-acp",
        auth_type="external_process",
        fallback_models=("agy-gemini-flash-high-latest", "claude-sonnet-4-6"),
    )
    assert profile.fetch_models() == ["gemini-3.7-flash-high", "claude-sonnet-4-6"]
    assert profile.resolve_runtime_model("agy-gemini-flash-high-latest") == "gemini-3.8-flash-high"
    assert "antigravity-acp" in catalog_static._BORROWED_MODEL_PROVIDERS

    monkeypatch.setattr(
        "providers.get_provider_profile",
        lambda provider: profile if provider == "antigravity-acp" else None,
    )
    result = models.provider_model_ids("antigravity-acp")
    assert result[:2] == ["agy-gemini-flash-high-latest", "claude-sonnet-4-6"]
    assert "gemini-3.7-flash-high" in result


def test_resolve_external_process_command_finds_hermes_home_bin(tmp_path, monkeypatch):
    from hermes_cli.auth_external_process import resolve_external_process_command

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    bridge = bin_dir / "agy_acp_bridge.py"
    bridge.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    bridge.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # PATH takes precedence; don't let the live gateway's bridge shadow the fixture.
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))

    resolved = resolve_external_process_command("agy_acp_bridge.py")
    assert resolved == str(bridge)
