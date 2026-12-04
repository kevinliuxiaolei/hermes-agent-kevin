from unittest.mock import patch
from hermes_cli.model_switch_providers import list_picker_providers

MODELS = [
    "agy-gemini-flash-high-latest",
    "gemini-4-hydrogen-high",
    "gemini-4-argon-high",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-high",
    "claude-opus-4-6-thinking",
    "claude-sonnet-4-6",
    "gpt-oss-120b-medium",
    "agy-gemini-pro-high-latest",
]


def test_three_families_exclude_retired_models():
    rows = [
        {"slug": "openai-codex", "name": "Codex", "models": ["gpt-6.2-sol"], "total_models": 1, "is_current": True},
        {"slug": "antigravity-acp", "name": "AGY", "models": MODELS, "total_models": len(MODELS), "is_current": False},
        {"slug": "volcengine-coding-plan", "name": "Volc", "models": ["ark-code-latest"], "total_models": 1, "is_current": False},
    ]
    with patch("hermes_cli.model_switch.list_authenticated_providers", return_value=rows), \
         patch("hermes_cli.models.provider_model_ids", return_value=MODELS):
        result = list_picker_providers(current_provider="openai-codex", current_model="gpt-6.2-sol")
    assert [r["name"] for r in result] == ["Codex", "Gemini", "Claude"]
    assert result[1]["models"] == MODELS[:3]
    assert result[2]["models"] == MODELS[3:7]
    assert result[1]["provider_slug"] == result[2]["provider_slug"] == "antigravity-acp"


def test_opus_current_does_not_mark_gemini_current():
    rows = [{"slug": "antigravity-acp", "name": "AGY", "models": MODELS, "total_models": len(MODELS), "is_current": True}]
    with patch("hermes_cli.model_switch.list_authenticated_providers", return_value=rows), \
         patch("hermes_cli.models.provider_model_ids", return_value=MODELS):
        result = list_picker_providers(current_provider="antigravity-acp", current_model="claude-opus-5-5-high")
    assert [r["name"] for r in result] == ["Gemini", "Claude"]
    assert not result[0]["is_current"]
    assert result[1]["is_current"]


def test_neon_and_future_discovered_high_models_auto_surface():
    extended = [
        *MODELS,
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "gemini-4-xenon-high",
        "claude-opus-6-0-high",
    ]
    rows = [{"slug": "antigravity-acp", "name": "AGY", "models": extended, "total_models": len(extended), "is_current": False}]
    with patch("hermes_cli.model_switch.list_authenticated_providers", return_value=rows), \
         patch("hermes_cli.models.provider_model_ids", return_value=extended):
        result = list_picker_providers(current_provider="openai-codex", current_model="gpt-6.2-sol")
    assert result[0]["models"] == [
        "agy-gemini-flash-high-latest",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-4-neon-high",
        "gemini-4-hydrogen-high",
        "gemini-4-argon-high",
        "gemini-4-xenon-high",
    ]
    assert result[1]["models"] == [
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-high",
        "claude-opus-4-6-thinking",
        "claude-sonnet-4-6",
        "claude-opus-6-0-high",
    ]
