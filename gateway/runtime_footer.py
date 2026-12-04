"""Gateway runtime-metadata footer (model · context % · cwd), off by default to keep replies
minimal. Config: ``display.runtime_footer: {enabled: bool, fields: [model, context_pct, cwd]}``
(order shown; drop any to hide), per-platform override ``display.platforms.<p>.runtime_footer``,
toggled by ``/footer on|off``. Fields: ``model`` (vendor prefix dropped), ``context_pct`` (last-call
occupancy), ``latency`` (turn wall-clock, opt-in — NOT in the default set so an unset ``fields``
renders exactly as before), ``served_model`` (opt-in, ``alias → served``: the deployment a routing
proxy reported via ``x-litellm-model-id`` / ``x-litellm-model-api-base``, or Hermes' own fallback
route; skipped when the served model is the requested one), ``cwd`` (home-relative). ``gateway/run.py`` appends the footer to the
final response only (never to tool-progress or streaming partials); when streaming already
delivered the text, it goes out as a trailing message via ``send_trailing_footer()``.

Photo replies (#74547): where the footer would be a message of its own (the trailing send after a
streamed reply, or a reply whose only text is the footer) it rides the last photo's caption instead,
on adapters that declare ``media_caption_limit`` (the caption length one ``send_multiple_images``
photo renders; Telegram: 1024) and only when it fits; otherwise it is sent as before.
``FooteredReply`` carries the footer next to the reply text to the adapter's send path."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote

_DEFAULT_FIELDS: tuple[str, ...] = ("model", "context_pct", "cwd")
_SEP = " · "

_PROVIDER_SHORT = (
    ("volcengine-coding-plan", "coding"),
    ("volcengine-agent-plan", "agent"),
    ("volcengine-coding", "coding"),
    ("volcengine-agent", "agent"),
    ("antigravity-acp", "agy"),
    ("agy", "agy"),
    ("openai-codex", "codex"),
    ("openai", "openai"),
    ("anthropic", "claude"),
    ("bedrock", "bedrock"),
    ("moa", "moa"),
    ("custom", "custom"),
)


def _provider_short(provider: Optional[str], base_url: Optional[str] = None) -> str:
    """Map provider/base_url to a short label for the footer."""
    p = (provider or "").strip().lower()
    b = (base_url or "").strip().lower()

    if not p and not b:
        return ""

    if p in {"", "custom"} and "ark.cn-beijing.volces.com" in b:
        if "/api/plan/" in b or "/api/plan" == b or b.rstrip("/").endswith("/api/plan"):
            return "agent"
        if "/api/coding/" in b or "/api/coding" == b or b.rstrip("/").endswith("/api/coding"):
            return "coding"
    if "acp://antigravity" in b:
        return "agy"
    if "chatgpt.com/backend-api/codex" in b or ("openai.com" in b and "codex" in b):
        return "codex"

    for key, label in _PROVIDER_SHORT:
        if p == key:
            return label
    for key, label in _PROVIDER_SHORT:
        if key in p:
            return label
    if p:
        return p.split(":")[-1][:12]
    return ""


def _resolve_runtime_route(
    *,
    actual_provider: Optional[str],
    actual_base_url: Optional[str],
    intended_provider: Optional[str],
    intended_base_url: Optional[str],
) -> tuple[str, str]:
    """Prefer authoritative actual identity and fill only opaque URL data."""
    provider = str(actual_provider or intended_provider or "")
    actual_url = str(actual_base_url or "")
    if actual_provider and str(actual_provider).strip().lower() != "custom":
        return provider, actual_url
    return provider, actual_url or str(intended_base_url or "")


_AGY_AUTH_EMAIL_RE = re.compile(
    r"(?:OAuth:\s*authenticated successfully as\s+|applyAuthResult:\s*email=)([^\s,]+@[^\s,]+)"
)
_AGY_MODEL_ALIASES: dict[str, str] = {
    "o4n": "gemini-pro-orchestrator-neon",
    "o4c": "gemini-pro-orchestrator",
    "o4a": "gemini-pro-orchestrator-argon",
    "4n": "gemini-4-neon-high",
    "4-neon": "gemini-4-neon-high",
    "gemini-4-neon": "gemini-4-neon-high",
    "4c": "gemini-4-carbon-high",
    "4h": "gemini-4-hydrogen-high",
    "4-hydrogen": "gemini-4-hydrogen-high",
    "gemini-4-hydrogen": "gemini-4-hydrogen-high",
    "4a": "gemini-4-argon-high",
    "4-argon": "gemini-4-argon-high",
    "gemini-4-argon": "gemini-4-argon-high",
    "claude-sonnet": "claude-sonnet-4-6",
    "claude-opus": "claude-opus-4-6-thinking",
    "gpt-oss": "gpt-oss-120b-medium",
}


def _normalize_agy_model(model: Optional[str]) -> str:
    """Normalize an AGY model ID or alias for slot matching."""
    norm = (model or "").strip().lower()
    if ":" in norm:
        norm = norm.split(":", 1)[1]
    norm = norm.removeprefix("models/")
    return _AGY_MODEL_ALIASES.get(norm, norm)


def _agy_account_from_home(home_path: str) -> str:
    """Resolve the Antigravity account prefix for a slot home directory."""
    if not home_path:
        return ""
    base = Path(home_path)
    candidates: list[Path] = []
    cli_log = base / ".gemini" / "antigravity-cli" / "cli.log"
    if cli_log.exists():
        candidates.append(cli_log)
    log_dir = base / ".gemini" / "antigravity-cli" / "log"
    if log_dir.is_dir():
        try:
            recent = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            for p in recent[:3]:
                if p not in candidates:
                    candidates.append(p)
        except OSError:
            pass
    for log_path in candidates:
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read(131072)
            matches = _AGY_AUTH_EMAIL_RE.findall(text)
            if matches:
                return matches[-1].strip().split("@")[0]
        except OSError:
            pass

    accounts_path = base / ".gemini" / "google_accounts.json"
    if accounts_path.exists():
        try:
            with open(accounts_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            active = d.get("active") if isinstance(d, dict) else None
            if active:
                return str(active).strip().split("@")[0]
        except Exception:
            pass
    return ""


def _agy_supported_slots_for_model(hermes_home: str, model: str) -> Optional[set[str]]:
    """Return slot names supporting *model* from the AGY account model audit, or None."""
    norm = _normalize_agy_model(model)
    if not norm:
        return None
    audit_path = Path(hermes_home) / "state" / "agy_account_model_audit.json"
    if not audit_path.exists():
        return None
    try:
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(audit, dict):
        return None
    supported: set[str] = set()
    for name, item in audit.items():
        if not isinstance(item, dict) or item.get("rc") != 0:
            continue
        for line in str(item.get("stdout") or "").splitlines():
            model_id, sep, label = line.partition("\t")
            if not sep:
                continue
            if norm in {model_id.strip().lower(), label.strip().lower()}:
                supported.add(name)
                break
    return supported or None


def _agy_slot_account(slot_name: str, slots: dict[str, Any], state: dict[str, Any]) -> str:
    """Resolve the account prefix for a named slot in agy_slots.json."""
    entry = slots.get(slot_name) if isinstance(slots, dict) else None
    if isinstance(entry, dict):
        for key in ("account", "email"):
            val = str(entry.get(key) or "").strip()
            if val:
                return val.split("@")[0]
        home = str(entry.get("home") or "").strip()
        if home:
            acct = _agy_account_from_home(home)
            if acct:
                return acct
    if slot_name == str(state.get("last_executed_slot") or "").strip():
        for key in ("last_executed_account", "last_executed_email"):
            val = str(state.get(key) or "").strip()
            if val:
                return val.split("@")[0]
        last_home = str(state.get("last_executed_home") or "").strip()
        if last_home:
            return _agy_account_from_home(last_home)
    return ""


def _agy_account(model: Optional[str] = None) -> str:
    """Return the active Antigravity account prefix (e.g. dirisephan or kevin.liu.xiaolei)."""
    try:
        hermes_home = os.environ.get("HERMES_HOME", "").strip()
        if not hermes_home:
            try:
                from hermes_constants import get_hermes_home
                hermes_home = str(get_hermes_home())
            except Exception:
                hermes_home = os.path.expanduser("~/.hermes")
        slots_path = Path(hermes_home) / "state" / "agy_slots.json"
        if slots_path.exists():
            data = json.loads(slots_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
                last_slot = str(data.get("last_executed_slot") or "").strip()
                last_model = str(data.get("last_model") or "").strip()

                if model:
                    norm_model = _normalize_agy_model(model)
                    if last_slot and last_model and norm_model == _normalize_agy_model(last_model):
                        acct = _agy_slot_account(last_slot, slots, data)
                        if acct:
                            return acct
                    supported = _agy_supported_slots_for_model(hermes_home, model)
                    if supported:
                        now = time.time()
                        ordered = list(dict.fromkeys(["primary", "secondary", *slots.keys()]))

                        def _ready(name: str) -> bool:
                            entry = slots.get(name) or {}
                            return bool(entry.get("authenticated")) and float(entry.get("cooldown_until") or 0) <= now

                        if last_slot in supported and _ready(last_slot):
                            acct = _agy_slot_account(last_slot, slots, data)
                            if acct:
                                return acct
                        for candidate in ordered:
                            if candidate in supported and _ready(candidate):
                                acct = _agy_slot_account(candidate, slots, data)
                                if acct:
                                    return acct
                        if last_slot in supported:
                            acct = _agy_slot_account(last_slot, slots, data)
                            if acct:
                                return acct
                        for candidate in ordered:
                            if candidate in supported and (slots.get(candidate) or {}).get("authenticated"):
                                acct = _agy_slot_account(candidate, slots, data)
                                if acct:
                                    return acct

                if last_slot:
                    acct = _agy_slot_account(last_slot, slots, data)
                    if acct:
                        return acct
                for key in ("last_executed_account", "last_executed_email"):
                    val = str(data.get(key) or "").strip()
                    if val:
                        return val.split("@")[0]
                last_home = str(data.get("last_executed_home") or "").strip()
                if last_home:
                    acct = _agy_account_from_home(last_home)
                    if acct:
                        return acct

        acct = _agy_account_from_home(os.path.expanduser("~"))
        if acct:
            return acct
        legacy_agy = os.path.expanduser("~/.config/agy/accounts.json")
        if os.path.exists(legacy_agy):
            with open(legacy_agy, "r", encoding="utf-8") as f:
                d = json.load(f)
            active = d.get("active") if isinstance(d, dict) else None
            if active:
                return str(active).strip().split("@")[0]
    except Exception:
        pass
    return ""


def _home_relative_cwd(cwd: str) -> str:
    """Return *cwd* with ``$HOME`` collapsed to ``~``.  Empty string if unset."""
    if not cwd:
        return ""
    try:
        home = os.path.expanduser("~")
        p = os.path.abspath(cwd)
        if home and (p == home or p.startswith(home + os.sep)):
            return "~" + p[len(home):]
        return p
    except Exception:
        return cwd


def _model_short(model: Optional[str]) -> str:
    """Drop ``vendor/`` prefix (``openai/gpt-5.4`` → ``gpt-5.4``)."""
    return model.rsplit("/", 1)[-1] if model else ""


def _env_cwd() -> str:
    try:
        from terminal_backends.terminal_scope import terminal_env
    except ImportError:
        return os.environ.get("TERMINAL_CWD", "")
    return terminal_env("TERMINAL_CWD", "")


def resolve_footer_config(user_config: dict[str, Any] | None, platform_key: str | None = None) -> dict[str, Any]:
    """Resolve effective footer config: defaults (enabled=False) <
    ``display.runtime_footer`` < ``display.platforms.<platform_key>.runtime_footer``."""
    resolved = {"enabled": False, "fields": list(_DEFAULT_FIELDS)}
    cfg = (user_config or {}).get("display") or {}
    plat_cfg = (cfg.get("platforms") or {}).get(platform_key) if platform_key else None
    sections = [cfg.get("runtime_footer"), plat_cfg.get("runtime_footer") if isinstance(plat_cfg, dict) else None]
    for section in sections:
        if not isinstance(section, dict):
            continue
        if "enabled" in section:
            resolved["enabled"] = bool(section.get("enabled"))
        if isinstance(section.get("fields"), list) and section["fields"]:
            resolved["fields"] = [str(f) for f in section["fields"]]
    return resolved


def _format_latency(seconds: float) -> str:
    """Humanize a turn duration: ``<1s``, ``22s``, ``1m05s``."""
    if seconds < 1:
        return "<1s"
    total = round(seconds)
    if total < 60:
        return f"{total}s"
    m, sec = divmod(total, 60)
    return f"{m}m{sec:02d}s"


def format_runtime_footer(*, model: Optional[str], context_tokens: int,
                          context_length: Optional[int], cwd: Optional[str] = None,
                          turn_seconds: Optional[float] = None,
                          provider: Optional[str] = None, base_url: Optional[str] = None,
                          requested_model: Optional[str] = None, served_model: Optional[str] = None,
                          fields: Iterable[str] = _DEFAULT_FIELDS) -> str:
    """Render the footer line, or "" if no fields have data. Fields whose data is missing (and
    unknown field names) are skipped silently — a partial footer beats ``?%`` or empty slots."""
    def provider_label() -> str:
        label = _provider_short(provider, base_url)
        if not label:
            return ""
        if label == "agy":
            acct = _agy_account(model=model)
            return f"agy({acct})" if acct else "agy"
        return label

    def context_pct() -> str:
        if context_length and context_length > 0 and context_tokens >= 0:
            return f"{max(0, min(100, round((context_tokens / context_length) * 100)))}%"
        return ""

    def served() -> str:
        requested = requested_model or model
        alias = _model_short(requested)
        if served_model and served_model not in (alias, requested):
            return f"{alias} → {served_model}"
        return ""

    renderers = {
        "model": lambda: _model_short(model),
        "provider": provider_label,
        "served_model": served,
        "context_pct": context_pct,
        # Skipped when the caller did not measure (None) or the value is negative.
        "latency": lambda: _format_latency(turn_seconds) if turn_seconds is not None and turn_seconds >= 0 else "",
        "cwd": lambda: _home_relative_cwd(cwd or _env_cwd()),
    }
    return _SEP.join(v for field in fields if (render := renderers.get(field)) and (v := render()))


def build_footer_line(*, user_config: dict[str, Any] | None, platform_key: str | None,
                      model: Optional[str], context_tokens: int, context_length: Optional[int],
                      cwd: Optional[str] = None, turn_seconds: Optional[float] = None,
                      provider: Optional[str] = None, base_url: Optional[str] = None,
                      requested_model: Optional[str] = None, served_model: Optional[str] = None) -> str:
    """Entry point for gateway/run.py: footer text, or "" when disabled / no data. Callers append it
    to the final response themselves, preserving a single blank line of separation.
    ``turn_seconds`` is the caller-measured (``time.monotonic()``) run duration; ``None`` skips the
    ``latency`` field."""
    cfg = resolve_footer_config(user_config, platform_key)
    if not cfg.get("enabled"):
        return ""
    return format_runtime_footer(model=model, context_tokens=context_tokens,
                                 context_length=context_length, cwd=cwd, turn_seconds=turn_seconds,
                                 provider=provider, base_url=base_url,
                                 requested_model=requested_model, served_model=served_model,
                                 fields=cfg.get("fields") or _DEFAULT_FIELDS)


class FooteredReply(str):
    """A final reply built as ``text + "\n\n" + runtime_footer``. Plain text everywhere; any
    rewrite yields a plain ``str`` again, so the footer then simply stays in the text."""
    runtime_footer: str
    _text_len: int

    def __new__(cls, text: str, footer: str):
        instance = super().__new__(cls, f"{text}\n\n{footer}")
        instance.runtime_footer = footer
        instance._text_len = len(text)
        return instance

    def __getnewargs_ex__(self) -> tuple[tuple[str, str], dict[str, Any]]:
        # copy/pickle rebuild via __new__ (``SessionEvents.publish`` deep-copies the reply). Split at
        # the stored length: ``runtime_footer`` is a plain attribute that may no longer match the text.
        return (self[:self._text_len], self[self._text_len + 2:]), {}


class _FooterCaption(str):
    """A photo caption that carries the runtime footer (``caption_with_footer``)."""
    runtime_footer: str


def caption_with_footer(adapter: Any, images: list, footer: str) -> tuple[list, bool]:
    """``(images, True)`` with ``footer`` on the last ``(url, alt)`` photo's caption when the
    adapter declares ``media_caption_limit`` and the caption fits it (UTF-16 units). Never on an
    animation: a GIF goes out on its own path, whose failure the batch result does not list."""
    limit = int(getattr(adapter, "media_caption_limit", 0) or 0)
    target = next((i for i in range(len(images) - 1, -1, -1)
                   if not adapter._is_animation_url(images[i][0])), None) if footer and limit > 0 else None
    if target is None:
        return images, False
    url, alt = images[target]
    caption = _FooterCaption(f"{alt}\n\n{footer}" if alt else footer)
    if len(caption.encode("utf-16-le")) // 2 > limit:
        return images, False
    caption.runtime_footer = footer
    return [*images[:target], (url, caption), *images[target + 1:]], True


def caption_landed(result: Any, images: list) -> bool:
    """The photo whose caption carries the footer was delivered, or is queued for a re-upload that
    carries it (``raw_response["deferred"]``: flood control; a separate footer would repeat it), or
    went out as its URL with the caption in text (``raw_response["linked"]``).
    ``success`` means at least one photo landed, so that photo listed in ``raw_response["failed"]``
    (``(path_or_url, error)``) took the footer with it. False when no caption carries it."""
    url = next((u for u, alt in images if getattr(alt, "runtime_footer", "")), None)
    raw = getattr(result, "raw_response", None)
    raw = raw if isinstance(raw, dict) else {}
    if url is None or url in (raw.get("deferred") or ()) or url in (raw.get("linked") or ()):
        return url is not None
    if not getattr(result, "success", False):
        return False
    from urllib.parse import unquote
    lost = {str(item[0]) for item in raw.get("failed") or () if item}
    return url not in lost and unquote(url.removeprefix("file://")) not in lost


async def send_footer_unless_captioned(adapter: Any, chat_id: str, images: list, result: Any,
                                       metadata: Any, record_delivery: Any) -> None:
    """Non-streamed send path: the footer a photo caption carried, sent as its own message (as
    before #74547) when that photo did not land."""
    footer = next((alt.runtime_footer for _u, alt in images if getattr(alt, "runtime_footer", "")), "")
    if footer and not caption_landed(result, images):
        record_delivery(await adapter._send_with_retry(chat_id=chat_id, content=footer, metadata=metadata))


def footer_onto_photo_caption(adapter: Any, extracted: Any, image_exts: Iterable[str]) -> Any:
    """The adapter send path's ``_ExtractedResponse``, with a footer-only text moved onto the last
    photo's caption (MEDIA photos join the photo batch): otherwise the footer is its own message."""
    footer = getattr(extracted.pre_extract, "runtime_footer", "")
    if not footer or extracted.force_document_attachments or extracted.text_content.strip() != footer.strip():
        return extracted
    photos = [p for p, voice in extracted.media_files if not voice and Path(p).suffix.lower() in image_exts]
    images, attached = caption_with_footer(
        adapter, [*extracted.images, *((f"file://{quote(p)}", "") for p in photos)], footer)
    if not attached:
        return extracted
    return dataclasses.replace(extracted, text_content="", images=images,
                               media_files=[m for m in extracted.media_files if m[0] not in photos])
