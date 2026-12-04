"""Tests for AntigravityACPClient, ACP typed errors, route/budget guards, and error classification."""

from __future__ import annotations

import io
import json
import queue
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.acp_client import ACPProviderError, ACPTransportError
from agent.error_classifier import FailoverReason, classify_api_error
from providers import get_provider_profile


def _load_agy_client_cls():
    profile = get_provider_profile("antigravity-acp")
    assert profile is not None
    return type(profile.create_client(acp_command="agy_acp_bridge.py"))


class _FakeACPProcess:
    """Minimal interactive stdin/stdout JSON-RPC process stub for AntigravityACPClient._run_prompt."""

    def __init__(self, responses: list[dict], *, returncode: int | None = None, stderr_text: str = "") -> None:
        self._responses = list(responses)
        self._resp_idx = 0
        self.returncode = returncode
        self.sent_requests: list[dict] = []
        self._out_q: queue.Queue[str | None] = queue.Queue()
        self.stderr = io.StringIO(stderr_text)
        self.stdout = self._make_stdout()
        self.stdin = self._make_stdin()

    def _make_stdin(self):
        parent = self

        class _Stdin:
            def write(self, data: str) -> int:
                for line in data.splitlines():
                    if line.strip():
                        parent.sent_requests.append(json.loads(line))
                        if parent._resp_idx < len(parent._responses):
                            resp = parent._responses[parent._resp_idx]
                            parent._resp_idx += 1
                            parent._out_q.put(json.dumps(resp) + "\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        return _Stdin()

    def _make_stdout(self):
        parent = self

        class _Stdout:
            def __iter__(self):
                return self

            def __next__(self) -> str:
                item = parent._out_q.get()
                if item is None:
                    raise StopIteration
                return item

            def close(self) -> None:
                parent._out_q.put(None)

        return _Stdout()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        self._out_q.put(None)
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -15
        self._out_q.put(None)

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9
        self._out_q.put(None)


def test_antigravity_acp_preserves_jsonrpc_error_data_and_timeout_seconds(tmp_path):
    AntigravityACPClient = _load_agy_client_cls()
    fake_proc = _FakeACPProcess(
        [
            {"jsonrpc": "2.0", "id": 1, "result": {}},
            {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "sess-1"}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "error": {
                    "code": -32603,
                    "message": "No AGY slot available for Gemini 4 Neon (High); cooldown retry_at=1796298710",
                    "data": {
                        "http_status": 429,
                        "error_type": "quota_exceeded",
                        "provider": "antigravity-acp",
                        "model": "gemini-4-neon-high",
                        "scope": "model",
                        "retry_at": 1796298710.0,
                        "request_id": "req-42",
                    },
                },
            },
        ]
    )
    client = AntigravityACPClient(acp_cwd=str(tmp_path), acp_command="agy-acp", acp_args=[])

    with (
        patch("agent.acp_client._acp_supported", return_value=True),
        patch("agent.acp_client.subprocess.Popen", return_value=fake_proc),
    ):
        with pytest.raises(ACPProviderError) as exc_info:
            client._run_prompt("hello", timeout_seconds=120.0, model="gemini-4-neon-high")

    err = exc_info.value
    assert err.status_code == 429
    assert err.error_type == "quota_exceeded"
    assert err.provider == "antigravity-acp"
    assert err.model == "gemini-4-neon-high"
    assert err.scope == "model"
    assert err.retry_at == 1796298710.0
    assert err.request_id == "req-42"
    methods = [req["method"] for req in fake_proc.sent_requests]
    assert "session/set_model" not in methods
    assert "session/set_config_option" not in methods
    prompt_req = fake_proc.sent_requests[-1]
    assert prompt_req["method"] == "session/prompt"
    assert prompt_req["params"]["timeoutSeconds"] == 120.0


def test_antigravity_acp_injects_model_hint_and_empty_response_raises_502(tmp_path):
    AntigravityACPClient = _load_agy_client_cls()
    client = AntigravityACPClient(acp_cwd=str(tmp_path))
    prompt_text = client._build_prompt_text(
        [{"role": "user", "content": "hi"}],
        model="gemini-pro-orchestrator-neon",
    )
    assert prompt_text.startswith("Hermes requested model hint: gemini-pro-orchestrator-neon\n\n")

    fake_proc = _FakeACPProcess(
        [
            {"jsonrpc": "2.0", "id": 1, "result": {}},
            {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "sess-2"}},
            {"jsonrpc": "2.0", "id": 3, "result": {}},
        ]
    )
    with (
        patch("agent.acp_client._acp_supported", return_value=True),
        patch("agent.acp_client.subprocess.Popen", return_value=fake_proc),
    ):
        with pytest.raises(ACPProviderError) as exc_info:
            client._create_chat_completion(
                model="gemini-4-hydrogen-high",
                messages=[{"role": "user", "content": "hi"}],
                stream=False,
            )
    err = exc_info.value
    assert err.status_code == 502
    assert err.error_type == "invalid_response"
    assert err.scope == "none"


def test_error_classifier_handles_acp_typed_errors():
    quota_err = ACPProviderError(
        "No AGY slot available",
        status_code=429,
        error_type="quota_exceeded",
        retry_at=1796298710.0,
        scope="model",
    )
    c_quota = classify_api_error(quota_err, provider="antigravity-acp", model="gemini-4-neon-high")
    assert c_quota.reason == FailoverReason.rate_limit
    assert c_quota.should_fallback is True

    auth_err = ACPProviderError("Not eligible", status_code=403, error_type="auth_error", scope="account")
    c_auth = classify_api_error(auth_err, provider="antigravity-acp", model="gemini-4-hydrogen-high")
    assert c_auth.reason == FailoverReason.auth
    assert c_auth.retryable is False
    assert c_auth.should_fallback is True

    missing_err = ACPProviderError("Not in audit", status_code=400, error_type="model_not_available", scope="model")
    c_missing = classify_api_error(missing_err, provider="antigravity-acp", model="gemini-3.8-flash-high")
    assert c_missing.reason == FailoverReason.model_not_found
    assert c_missing.retryable is False
    assert c_missing.should_fallback is True

    empty_err = ACPProviderError("Empty response", status_code=502, error_type="invalid_response", scope="none")
    c_empty = classify_api_error(empty_err, provider="antigravity-acp", model="gemini-4-hydrogen-high")
    assert c_empty.reason == FailoverReason.server_error
    assert c_empty.retryable is True

    timeout_err = ACPProviderError("Timed out", status_code=504, error_type="provider_timeout", scope="none")
    c_timeout = classify_api_error(timeout_err, provider="antigravity-acp", model="gemini-4-hydrogen-high")
    assert c_timeout.reason == FailoverReason.server_error
    assert c_timeout.retryable is True

    cancel_err = ACPProviderError("Cancelled", status_code=499, error_type="request_cancelled", scope="none")
    c_cancel = classify_api_error(cancel_err, provider="antigravity-acp", model="gemini-4-hydrogen-high")
    assert c_cancel.error_context.get("cancelled") is True
    assert c_cancel.retryable is False
    assert c_cancel.should_fallback is False

    transport_err = ACPTransportError("ACP process exited early")
    c_transport = classify_api_error(transport_err, provider="antigravity-acp", model="gemini-4-hydrogen-high")
    assert c_transport.error_context.get("acp_transport_failure") is True
    assert c_transport.retryable is False
    assert c_transport.should_fallback is True


def test_non_retryable_acp_print_timeout_does_not_retry_or_fallback():
    non_retryable_err = ACPProviderError(
        "Antigravity ACP session/prompt failed: Antigravity CLI failed. Code: 3. Diagnostic: print timeout after 10m0s",
        status_code=504,
        error_type="provider_timeout_non_retryable",
        provider="antigravity-acp",
        model="gemini-pro-orchestrator-neon",
        data={"retryable": False},
    )
    classified = classify_api_error(
        non_retryable_err,
        provider="antigravity-acp",
        model="gemini-pro-orchestrator-neon",
    )
    assert classified.reason == FailoverReason.timeout
    assert classified.retryable is False
    assert classified.should_fallback is False
    assert classified.error_context.get("no_fallback") is True
    assert classified.error_context.get("hook_declines_fallback") is True

    # Also verify provider-agnostic fallback via _provider_special_cases when provider has no profile hook
    classified_generic = classify_api_error(
        non_retryable_err,
        provider="custom-test-provider",
        model="gemini-pro-orchestrator-neon",
    )
    assert classified_generic.reason == FailoverReason.timeout
    assert classified_generic.retryable is False
    assert classified_generic.should_fallback is False
    assert classified_generic.error_context.get("no_fallback") is True


def test_try_activate_fallback_enforces_budgets_and_skips_failed_acp_transport():
    from agent.chat_completion_helpers import try_activate_fallback

    agent = SimpleNamespace(
        provider="antigravity-acp",
        model="gemini-4-neon-high",
        base_url="acp://antigravity",
        _fallback_chain=[
            {"provider": "antigravity-acp", "model": "gemini-4-hydrogen-high"},
            {"provider": "openai-codex", "model": "gpt-6.2-sol"},
        ],
        _fallback_index=0,
        _unavailable_fallback_keys=set(),
        _turn_failed_acp_transports={"antigravity-acp"},
        _max_fallback_candidates=1,
        _turn_fallback_activations=0,
        _max_route_attempts=3,
        _turn_route_attempts=1,
        run_budget_seconds=60.0,
        _run_budget_started_at=time.time(),
        client=None,
        _client_kwargs={},
        api_mode="chat_completions",
        _fallback_activated=False,
        _model_context_length=None,
        context_compressor=None,
        _save_runtime_snapshot=lambda: None,
        _ensure_client_ready=lambda: None,
        _reconcile_tool_calling_for_model=lambda *a, **kw: None,
        _apply_context_length=lambda *a, **kw: None,
        _stale_timeout_consecutive=0,
    )
    agent._try_activate_fallback = lambda reason=None, reset_at=None: try_activate_fallback(agent, reason, reset_at=reset_at)
    agent._is_azure_openai_url = lambda url: False
    agent._is_direct_openai_url = lambda url: False
    agent._provider_model_requires_responses_api = lambda model, provider=None: provider == "openai-codex"
    agent._build_client_kwargs = lambda *a, **kw: {}
    agent._sync_prompt_caching_state = lambda *a, **kw: None
    agent._anthropic_prompt_cache_policy = lambda **kw: (False, False)
    agent._ensure_lmstudio_runtime_loaded = lambda: None
    agent._replace_primary_openai_client = lambda **kw: None
    agent._rate_limited_until = 0
    agent._rate_limit_state = None
    agent.requested_provider = "antigravity-acp"
    agent.requested_model = "gemini-4-neon-high"
    agent.verbosity = "quiet"
    agent.quiet_mode = True
    agent.log_prefix = ""
    agent._vprint = lambda *a, **kw: None
    agent._buffer_vprint = lambda *a, **kw: None
    agent._buffer_status = lambda *a, **kw: None

    fake_client = SimpleNamespace(
        base_url="https://chatgpt.com/backend-api/codex",
        api_key="test-key",
    )
    with (
        patch("agent.route_health.is_route_blocked", return_value=SimpleNamespace(blocked=False, reason="")),
        patch("agent.chat_completion_helpers._fallback_entry_unavailable_without_network", return_value=""),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fake_client, "gpt-6.2-sol")),
        patch("hermes_cli.fallback_config.resolve_entry_api_key", return_value=None),
        patch("agent.chat_completion_helpers._reset_stale_streak"),
        patch("hermes_cli.providers.get_provider", return_value=None),
    ):
        activated = try_activate_fallback(agent, reason=FailoverReason.timeout)

    # Skipped antigravity-acp/gemini-4-hydrogen-high because ACP transport failed, activated codex.
    assert activated is True
    assert agent.provider == "openai-codex"
    assert agent.model == "gpt-6.2-sol"
    assert agent._turn_fallback_activations == 1

    # Second fallback activation in same turn is blocked by max_fallback_candidates=1.
    agent._fallback_chain.append({"provider": "openrouter", "model": "anthropic/claude-sonnet-4.6"})
    assert try_activate_fallback(agent, reason=FailoverReason.timeout) is False
