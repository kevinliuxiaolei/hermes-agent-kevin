"""Unit tests for gateway.runtime_footer — the opt-in runtime-metadata footer
appended to final gateway replies."""

from __future__ import annotations


import pytest

from gateway.runtime_footer import (
    _home_relative_cwd,
    _model_short,
    _resolve_runtime_route,
    build_footer_line,
    format_runtime_footer,
    resolve_footer_config,
)


# ---------------------------------------------------------------------------
# _model_short + _home_relative_cwd
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "model,expected",
    [
        ("openai/gpt-5.4", "gpt-5.4"),
        ("anthropic/claude-sonnet-4.6", "claude-sonnet-4.6"),
        ("gpt-5.4", "gpt-5.4"),
        ("", ""),
        (None, ""),
    ],
)
def test_model_short_drops_vendor_prefix(model, expected):
    assert _model_short(model) == expected


def test_home_relative_cwd_collapses_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    sub = tmp_path / "projects" / "hermes"
    sub.mkdir(parents=True)
    result = _home_relative_cwd(str(sub))
    assert result == "~/projects/hermes"


# ---------------------------------------------------------------------------
# format_runtime_footer
# ---------------------------------------------------------------------------

def test_format_footer_all_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path / "projects" / "hermes"))
    (tmp_path / "projects" / "hermes").mkdir(parents=True)
    out = format_runtime_footer(
        model="openrouter/openai/gpt-5.4",
        context_tokens=68000,
        context_length=100000,
        cwd=None,  # falls back to TERMINAL_CWD env var
        fields=("model", "context_pct", "cwd"),
    )
    assert out == "gpt-5.4 · 68% · ~/projects/hermes"


def test_format_footer_skips_missing_context_length():
    out = format_runtime_footer(
        model="openai/gpt-5.4",
        context_tokens=500,
        context_length=None,
        cwd="/tmp/wd",
        fields=("model", "context_pct", "cwd"),
    )
    # context_pct dropped silently; no "?%" artifact
    assert "%" not in out
    assert "gpt-5.4" in out
    assert "/tmp/wd" in out


# ---------------------------------------------------------------------------
# resolve_footer_config
# ---------------------------------------------------------------------------


def test_resolve_platform_override_wins():
    user = {
        "display": {
            "runtime_footer": {"enabled": True, "fields": ["model"]},
            "platforms": {
                "slack": {"runtime_footer": {"enabled": False}},
            },
        },
    }
    # Telegram picks up the global enable
    assert resolve_footer_config(user, "telegram")["enabled"] is True
    # Slack overrides to off
    assert resolve_footer_config(user, "slack")["enabled"] is False


def test_resolve_platform_can_add_fields_only():
    user = {
        "display": {
            "runtime_footer": {"enabled": True},
            "platforms": {
                "discord": {"runtime_footer": {"fields": ["context_pct"]}},
            },
        },
    }
    tg = resolve_footer_config(user, "telegram")
    assert tg["enabled"] is True
    assert tg["fields"] == ["model", "context_pct", "cwd"]
    dc = resolve_footer_config(user, "discord")
    assert dc["enabled"] is True
    assert dc["fields"] == ["context_pct"]


# ---------------------------------------------------------------------------
# build_footer_line — top-level entry point used by gateway/run.py
# ---------------------------------------------------------------------------


def test_build_footer_per_platform_off_suppresses():
    user = {
        "display": {
            "runtime_footer": {"enabled": True},
            "platforms": {"slack": {"runtime_footer": {"enabled": False}}},
        },
    }
    out = build_footer_line(
        user_config=user,
        platform_key="slack",
        model="openai/gpt-5.4",
        context_tokens=10, context_length=100,
        cwd="/tmp",
    )
    assert out == ""


# ---------------------------------------------------------------------------
# latency — opt-in wall-clock turn duration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0.0, "<1s"),
        (0.4, "<1s"),
        (0.999, "<1s"),
        (1.0, "1s"),
        (22.0, "22s"),
        (22.4, "22s"),
        (59.4, "59s"),
        (59.6, "1m00s"),
        (60.0, "1m00s"),
        (65.0, "1m05s"),
        (125.0, "2m05s"),
        (3600.0, "60m00s"),
    ],
)
def test_format_latency(seconds, expected):
    from gateway.runtime_footer import _format_latency

    assert _format_latency(seconds) == expected


def test_format_footer_latency_skipped_when_unmeasured():
    """A call site that doesn't measure timing leaves the field out entirely."""
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=None,
        fields=("latency",),
    )
    assert out == ""


def test_format_footer_latency_skipped_when_negative():
    """A nonsensical (negative) duration is dropped rather than rendered."""
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=-1.0,
        fields=("latency",),
    )
    assert out == ""


def test_format_footer_latency_zero_renders_sub_second():
    """Zero is a real measurement (a very fast turn), not missing data."""
    out = format_runtime_footer(
        model="m",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=0.0,
        fields=("latency",),
    )
    assert out == "<1s"


def test_format_footer_latency_in_field_order(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = format_runtime_footer(
        model="openai/gpt-5.4",
        context_tokens=68_000,
        context_length=100_000,
        cwd=str(tmp_path),
        turn_seconds=65.0,
        fields=("model", "context_pct", "latency", "cwd"),
    )
    assert out == "gpt-5.4 · 68% · 1m05s · ~"


def test_build_footer_line_threads_turn_seconds(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    out = build_footer_line(
        user_config={
            "display": {
                "runtime_footer": {
                    "enabled": True,
                    "fields": ["model", "latency"],
                }
            }
        },
        platform_key="discord",
        model="gpt-5.4",
        context_tokens=0,
        context_length=None,
        cwd="",
        turn_seconds=22.0,
    )
    assert out == "gpt-5.4 · 22s"


# ---------------------------------------------------------------------------
# Byte-stability: `latency` is opt-in, so the DEFAULT footer is unchanged.
#
# Upstream doctrine: a system prompt / rendered surface must be byte-stable for
# the life of a conversation.  Adding a field to _DEFAULT_FIELDS would silently
# change the footer text of every user who already enabled it.  The test below
# checks default-config output is unaffected by turn timing.
# ---------------------------------------------------------------------------


def test_default_build_footer_line_ignores_turn_seconds(monkeypatch):
    """build_footer_line with default fields is unaffected by turn_seconds."""
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    common = dict(
        user_config={"display": {"runtime_footer": {"enabled": True}}},
        platform_key="discord",
        model="openai/gpt-5.4",
        context_tokens=50_247,
        context_length=1_000_000,
        cwd="/var/data",
    )
    baseline = build_footer_line(**common)
    with_timing = build_footer_line(**common, turn_seconds=125.0)
    assert baseline == "gpt-5.4 · 5% · /var/data"
    assert with_timing == baseline


def test_format_footer_served_model_is_opt_in_and_skips_same_model():
    """#54864: `served_model` renders `alias → served` only when listed AND the served model
    differs from the requested one; the default field set never shows it."""
    # Default fields: served model is invisible.
    assert "→" not in format_runtime_footer(
        model="hermes-router", context_tokens=0, context_length=None, cwd="/x",
        served_model="gpt-4o-2024-11-20")
    line = format_runtime_footer(
        model="hermes-router", context_tokens=0, context_length=None, cwd="/x",
        served_model="gpt-4o-2024-11-20", fields=["served_model"])
    assert line == "hermes-router → gpt-4o-2024-11-20"
    # Hermes fallback route: requested primary → active model.
    line = format_runtime_footer(
        model="qwen/qwen3.8-max", context_tokens=0, context_length=None, cwd="/x",
        requested_model="gpt-5.6-sol", served_model="qwen/qwen3.8-max", fields=["served_model"])
    assert line == "gpt-5.6-sol → qwen/qwen3.8-max"
    # Served == requested (no header, no fallback): field skipped, nothing empty rendered.
    assert format_runtime_footer(
        model="gpt-5.4", context_tokens=0, context_length=None, cwd="/x",
        served_model=None, fields=["served_model"]) == ""


def test_runtime_route_trusts_actual_provider_without_base_url():
    provider, base_url = _resolve_runtime_route(
        actual_provider="volcengine-agent-plan",
        actual_base_url="",
        intended_provider="volcengine-coding-plan",
        intended_base_url="https://ark.cn-beijing.volces.com/api/coding/v3",
    )
    assert provider == "volcengine-agent-plan"
    assert base_url == ""


def test_runtime_route_uses_base_url_only_to_discriminate_opaque_actual_provider():
    provider, base_url = _resolve_runtime_route(
        actual_provider="custom",
        actual_base_url="",
        intended_provider="volcengine-coding-plan",
        intended_base_url="https://ark.cn-beijing.volces.com/api/coding/v3",
    )
    assert provider == "custom"
    assert base_url.endswith("/api/coding/v3")


def test_agy_account_uses_slot_state_and_model_audit(monkeypatch, tmp_path):
    """_agy_account, runtime footer, and get_label reflect the active AGY slot."""
    import json
    from gateway.runtime_footer import _agy_account
    from hermes_cli.providers import get_label

    hermes_home = tmp_path / ".hermes"
    state_dir = hermes_home / "state"
    state_dir.mkdir(parents=True)

    primary_home = tmp_path / "primary"
    (primary_home / ".gemini").mkdir(parents=True)
    (primary_home / ".gemini" / "google_accounts.json").write_text(
        json.dumps({"active": "dirisephan@gmail.com"}),
        encoding="utf-8",
    )

    secondary_home = tmp_path / "secondary"
    (secondary_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (secondary_home / ".gemini" / "antigravity-cli" / "cli.log").write_text(
        "I1117 10:54:26.209308 1 server_oauth.go:226] OAuth: authenticated successfully as kevin.liu.xiaolei@gmail.com\n",
        encoding="utf-8",
    )

    (state_dir / "agy_slots.json").write_text(
        json.dumps(
            {
                "last_executed_slot": "secondary",
                "last_executed_home": str(secondary_home),
                "last_model": "gemini-4-hydrogen-high",
                "slots": {
                    "primary": {"home": str(primary_home), "authenticated": True, "cooldown_until": 0.0},
                    "secondary": {"home": str(secondary_home), "authenticated": True, "cooldown_until": 0.0},
                },
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "agy_account_model_audit.json").write_text(
        json.dumps(
            {
                "primary": {
                    "home": str(primary_home),
                    "rc": 0,
                    "stdout": "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n",
                },
                "secondary": {
                    "home": str(secondary_home),
                    "rc": 0,
                    "stdout": (
                        "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
                        "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
                    ),
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(primary_home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    assert _agy_account() == "kevin.liu.xiaolei"
    assert _agy_account(model="gemini-4-hydrogen-high") == "kevin.liu.xiaolei"
    assert _agy_account(model="4h") == "kevin.liu.xiaolei"
    assert get_label("antigravity-acp", model="gemini-4-hydrogen-high") == "AGY（kevin.liu.xiaolei）"

    footer = format_runtime_footer(
        model="gemini-4-hydrogen-high",
        context_tokens=1000,
        context_length=1_000_000,
        provider="custom",
        base_url="acp://antigravity",
        fields=("model", "provider", "context_pct"),
    )
    assert footer == "gemini-4-hydrogen-high · agy(kevin.liu.xiaolei) · 0%"

    slots_payload = json.loads((state_dir / "agy_slots.json").read_text(encoding="utf-8"))
    slots_payload["last_executed_slot"] = "primary"
    slots_payload["last_executed_home"] = str(primary_home)
    slots_payload["last_model"] = "gemini-4-hydrogen-low"
    (state_dir / "agy_slots.json").write_text(json.dumps(slots_payload), encoding="utf-8")

    assert _agy_account(model="gemini-4-hydrogen-low") == "dirisephan"
    assert _agy_account(model="gemini-4-hydrogen-high") == "kevin.liu.xiaolei"
    assert get_label("antigravity-acp", model="gemini-4-hydrogen-high") == "AGY（kevin.liu.xiaolei）"


@pytest.mark.allow_real_home_io
def test_stored_prompt_matches_refined_agy_provider_label(monkeypatch, tmp_path):
    """Refined Provider: agy(...) trailer must not trigger per-turn prompt rebuilds."""
    import json
    from types import SimpleNamespace
    from agent.conversation_loop import _stored_prompt_matches_runtime

    hermes_home = tmp_path / ".hermes"
    state_dir = hermes_home / "state"
    state_dir.mkdir(parents=True)
    primary_home = tmp_path / "primary"
    (primary_home / ".gemini").mkdir(parents=True)
    (primary_home / ".gemini" / "google_accounts.json").write_text(
        json.dumps({"active": "kevin.liu.xiaolei@gmail.com"}),
        encoding="utf-8",
    )
    (state_dir / "agy_slots.json").write_text(
        json.dumps({"last_executed_slot": "primary", "slots": {"primary": {"home": str(primary_home), "authenticated": True}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(primary_home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    agent = SimpleNamespace(
        model="gemini-4-hydrogen-high",
        provider="antigravity-acp",
        base_url="acp://antigravity",
        session_id="sess-1",
        pass_session_id=False,
    )
    stored_prompt = "System header\nModel: gemini-4-hydrogen-high\nProvider: agy(kevin.liu.xiaolei)\nPlatform: telegram"
    assert _stored_prompt_matches_runtime(agent, stored_prompt) is True
