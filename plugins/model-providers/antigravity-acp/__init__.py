"""Antigravity ACP provider backed by a user-configured bridge process."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from hermes_constants import get_hermes_home
from providers import register_provider
from providers.base import ProviderProfile

if TYPE_CHECKING:
    from agent.acp_client import ACPClient, ACPProviderError, ACPTransportError


_DYNAMIC_ALIASES = {
    "agy-gemini-flash-high-latest": "gemini-3.7-flash-high",
    "agy-gemini-flash-medium-latest": "gemini-3.7-flash-medium",
    "agy-gemini-flash-low-latest": "gemini-3.7-flash-low",
    "agy-gemini-flash-lite-latest": "gemini-3.5-flash-lite",
    "agy-gemini-pro-high-latest": "gemini-3.1-pro-high",
}

_CLIENT_CLS = None


def _get_antigravity_acp_client_cls():
    """Lazily define AntigravityACPClient so plugin registration never requires openai at import time."""
    global _CLIENT_CLS
    if _CLIENT_CLS is not None:
        return _CLIENT_CLS

    from agent.acp_client import ACPClient, ACPProviderError, ACPTransportError

    class AntigravityACPClient(ACPClient):
        """ACP stdio client tailored for ``agy_acp_bridge.py``.

        Preserves the bridge's prompt model-hint line, ``timeoutSeconds`` param,
        structured ``ACPProviderError`` / ``ACPTransportError`` metadata, and skips
        ``session/set_model`` (which ``agy_acp_bridge.py`` does not implement).
        """

        default_command = "agy_acp_bridge.py"
        default_args: tuple[str, ...] = ()
        command_env_vars = ("HERMES_ANTIGRAVITY_ACP_COMMAND", "ANTIGRAVITY_ACP_COMMAND")
        args_env_var = "HERMES_ANTIGRAVITY_ACP_ARGS"
        marker_base_url = "acp://antigravity"
        placeholder_model = "antigravity-acp"
        label = "Antigravity ACP"

        def _resolve_command(self) -> str:
            configured = next(
                (v for name in self.command_env_vars if (v := os.getenv(name, "").strip())),
                "",
            )
            candidate = configured or self.default_command
            try:
                from hermes_cli.auth_external_process import resolve_external_process_command
                resolved = resolve_external_process_command(candidate)
                if resolved:
                    return resolved
            except Exception:
                pass
            return candidate

        def _build_prompt_text(
            self,
            messages: list[dict[str, Any]],
            *,
            model: str | None = None,
            tools: list[dict[str, Any]] | None = None,
            tool_choice: Any = None,
        ) -> str:
            prompt_text = super()._build_prompt_text(
                messages, model=model, tools=tools, tool_choice=tool_choice
            )
            requested_model = str(model or "").strip()
            if requested_model and requested_model != self.placeholder_model:
                return f"Hermes requested model hint: {requested_model}\n\n{prompt_text}"
            return prompt_text

        def _build_prompt_params(
            self,
            session_id: str,
            prompt_text: str,
            *,
            timeout_seconds: float,
        ) -> dict[str, Any]:
            params: dict[str, Any] = {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": prompt_text}],
            }
            if timeout_seconds and timeout_seconds > 0:
                params["timeoutSeconds"] = round(float(timeout_seconds), 2)
            return params

        def _raise_jsonrpc_error(self, method: str, err: Any, request_id: Any) -> NoReturn:
            data = err.get("data") if isinstance(err, dict) and isinstance(err.get("data"), dict) else {}
            err_msg = (err.get("message") if isinstance(err, dict) else None) or err
            raise ACPProviderError(
                f"{self.label} {method} failed: {err_msg}",
                status_code=data.get("http_status"),
                error_type=str(data.get("error_type") or ""),
                provider=str(data.get("provider") or "antigravity-acp"),
                model=str(data.get("model") or ""),
                scope=str(data.get("scope") or ""),
                retry_at=data.get("retry_at"),
                request_id=data.get("request_id") or str(request_id),
                method=method,
                acp_code=err.get("code") if isinstance(err, dict) else None,
                data=data,
            )

        def _wrap_transport_error(self, message: str) -> Exception:
            return ACPTransportError(message, provider="antigravity-acp")

        def _run_prompt(
            self,
            prompt_text: str,
            *,
            timeout_seconds: float,
            model: str | None = None,
        ) -> tuple[str, str]:
            with self._session(timeout_seconds) as (session, _request):
                session_id = str(session.get("sessionId") or "").strip()
                text_parts: list[str] = []
                reasoning_parts: list[str] = []
                prompt = self._build_prompt_params(
                    session_id, prompt_text, timeout_seconds=timeout_seconds
                )
                _request(
                    "session/prompt",
                    prompt,
                    text_parts=text_parts,
                    reasoning_parts=reasoning_parts,
                )
                response_text = "".join(text_parts)
                reasoning_text = "".join(reasoning_parts)
                if not response_text.strip() and not reasoning_text.strip():
                    raise ACPProviderError(
                        "ACP session/prompt returned an empty response.",
                        status_code=502,
                        error_type="invalid_response",
                        provider="antigravity-acp",
                        model=str(model or ""),
                        scope="none",
                    )
                return response_text, reasoning_text

    _CLIENT_CLS = AntigravityACPClient
    return _CLIENT_CLS


def __getattr__(name: str) -> Any:
    if name == "AntigravityACPClient":
        return _get_antigravity_acp_client_cls()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _is_non_retryable_timeout_payload(body: Any, error_code: str, msg_lower: str) -> bool:
    err_obj = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
    body_code = str(err_obj.get("code") or err_obj.get("type") or "").strip().lower()
    if isinstance(body, dict) and body.get("retryable") is False:
        return True
    if (error_code or "").strip().lower() == "provider_timeout_non_retryable" or body_code == "provider_timeout_non_retryable":
        return True
    return (
        ('"retryable":false' in msg_lower or '"retryable": false' in msg_lower)
        and (
            "print_timeout" in msg_lower
            or "print timeout" in msg_lower
            or "deadline_exceeded" in msg_lower
        )
    )


class AntigravityACPProfile(ProviderProfile):
    """AGY bridge metadata; credentials and paths stay in HERMES_HOME/env."""

    expose_in_picker: bool = True

    def model_context_length(self, model: str) -> int | None:
        return self.get_model_context_length(model)

    def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
        """Read the nightly source catalog cache without contacting AGY."""
        path = Path(get_hermes_home()) / "state" / "agy_model_catalog.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            rows = payload.get("models") if isinstance(payload, dict) else None
            models = [
                str(row.get("id") or "").strip()
                for row in (rows or [])
                if isinstance(row, dict) and str(row.get("id") or "").strip()
            ]
            return list(dict.fromkeys(models)) or None
        except Exception:
            return None

    def resolve_runtime_model(
        self,
        requested_model: str,
        *,
        scope_id: str | None = None,
    ) -> str:
        requested = str(requested_model or "").strip()
        fallback = _DYNAMIC_ALIASES.get(requested)
        if not fallback:
            return requested
        path = Path(get_hermes_home()) / "state" / "agy_model_resolution.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            item = ((payload.get("aliases") or {}).get(requested) or {})
            resolved = str(item.get("current_verified") or "").strip()
            return resolved or fallback
        except Exception:
            return fallback

    def get_model_context_length(self, model: str) -> int | None:
        if str(model or "").strip().lower().startswith("claude-"):
            return 200_000
        return 1_000_000

    def create_client(self, **client_kwargs: Any) -> AntigravityACPClient:
        return _get_antigravity_acp_client_cls()(**client_kwargs)

    def classify_api_error(
        self,
        error: Exception,
        *,
        status_code: int | None = None,
        error_code: str = "",
        message: str = "",
        body: Any = None,
        model: str = "",
    ) -> dict[str, Any] | None:
        code_lower = str(error_code or "").strip().lower()
        msg_lower = str(message or "").lower()
        if status_code == 499 or code_lower == "request_cancelled":
            return {
                "reason": "format_error",
                "retryable": False,
                "should_fallback": False,
                "error_context": {"cancelled": True, "no_fallback": True},
            }
        if getattr(error, "acp_transport", False) or code_lower == "acp_transport_error":
            return {
                "reason": "timeout",
                "retryable": False,
                "should_fallback": True,
                "error_context": {"acp_transport_failure": True},
            }
        if status_code in {408, 504} and _is_non_retryable_timeout_payload(body, code_lower, msg_lower):
            return {
                "reason": "timeout",
                "retryable": False,
                "should_fallback": False,
                "error_context": {"no_fallback": True, "non_retryable_timeout": True},
            }
        if status_code == 400 and code_lower in {"model_not_found", "model_not_available", "invalid_model"}:
            return {
                "reason": "model_not_found",
                "retryable": False,
                "should_fallback": True,
            }
        return None


antigravity_acp = AntigravityACPProfile(
    name="antigravity-acp",
    aliases=("agy", "agy-acp", "antigravity"),
    overlay_aliases=("agy", "agy-acp", "antigravity"),
    catalog_aliases=True,
    display_name="AGY",
    description="Antigravity ACP bridge (external process)",
    api_mode="chat_completions",
    base_url="acp://antigravity",
    base_url_env_var="ANTIGRAVITY_ACP_BASE_URL",
    auth_type="external_process",
    supports_vision=False,
    process_command="agy_acp_bridge.py",
    process_args=(),
    process_command_env_vars=("HERMES_ANTIGRAVITY_ACP_COMMAND", "ANTIGRAVITY_ACP_COMMAND"),
    process_args_env_var="HERMES_ANTIGRAVITY_ACP_ARGS",
    provider_overlay={
        "transport": "openai_chat",
        "auth_type": "external_process",
        "base_url_override": "acp://antigravity",
        "base_url_env_var": "ANTIGRAVITY_ACP_BASE_URL",
    },
    static_models=(
        "agy-gemini-flash-high-latest",
        "agy-gemini-flash-medium-latest",
        "agy-gemini-flash-low-latest",
        "agy-gemini-flash-lite-latest",
        "agy-gemini-pro-high-latest",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-4-neon-high",
        "gemini-4-hydrogen-high",
        "gemini-4-argon-high",
        "gemini-3.7-flash-high",
        "gemini-3.7-flash-medium",
        "gemini-3.7-flash-low",
        "gemini-3.6-flash-high",
        "gemini-3.6-flash-medium",
        "gemini-3.6-flash-low",
        "gemini-3.5-flash-lite",
        "gemini-3.1-pro-high",
        "gemini-3.1-pro-low",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-high",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "gpt-oss-120b-medium",
    ),
    fallback_models=(
        "agy-gemini-flash-high-latest",
        "agy-gemini-flash-medium-latest",
        "agy-gemini-flash-low-latest",
        "agy-gemini-flash-lite-latest",
        "agy-gemini-pro-high-latest",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-4-neon-high",
        "gemini-4-hydrogen-high",
        "gemini-4-argon-high",
        "gemini-3.7-flash-high",
        "gemini-3.7-flash-medium",
        "gemini-3.7-flash-low",
        "gemini-3.6-flash-high",
        "gemini-3.6-flash-medium",
        "gemini-3.6-flash-low",
        "gemini-3.5-flash-lite",
        "gemini-3.1-pro-high",
        "gemini-3.1-pro-low",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-high",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "gpt-oss-120b-medium",
    ),
)

register_provider(antigravity_acp)
