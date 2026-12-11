"""AI provider abstraction: client factory, verification, and core AI calls."""
import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai import UserAiKey
from app.models.user import UserSettings
from app.services.relevance_service import parse_terms
from app.utils.crypto import decrypt, encrypt
from app.utils.text import strip_html
from app.utils.url_validator import (
    ResponseTooLarge,
    async_validate_ai_endpoint_url,
    find_blocked_address,
    find_cause,
)

logger = logging.getLogger(__name__)


class Completion(NamedTuple):
    """One answer from a provider, with what it cost and whether it finished.

    ``truncated`` is True when the model stopped on the token cap rather than
    because it was done, so a caller storing the text can mark it as cut off
    instead of passing it off as complete. Most callers have nothing to do with
    it, which is the reason for the named field: ``result.text`` reads the same
    everywhere, while a bare tuple made every one of them spell out a throwaway
    for a flag they never look at.
    """
    text: str
    input_tokens: int
    output_tokens: int
    truncated: bool = False


class ProviderEmptyResponse(Exception):
    """Raised when an AI provider returns no usable text (blocked/empty/filtered),
    so callers handle it as a controlled error instead of crashing on .strip()."""


class ModelCannotSkipThinking(Exception):
    """Raised for a model that reasons whether or not it is asked to, on the one
    call that cannot afford it: scoring answers in ten tokens, which such a model
    spends thinking before it writes anything.

    ``status_code`` is the provider's own: the refusal arrives as a 400, and
    carrying it here means the job retry policy reads this as the permanent
    client error it is (see ``ai_jobs.apply_job_failure``) instead of trying the
    same impossible request twice more.
    """

    status_code = 400

    def __init__(self, model: str):
        self.model = model
        super().__init__(
            f"{model} always reasons before it answers and cannot be told to skip it, "
            f"so nothing is left of the ten tokens a score gets. Choose another model "
            f"for the scoring slot."
        )


class AiCallTimeout(TimeoutError):
    """A model call ran past its wall-clock budget (see ``_within_budget``).

    A TimeoutError, so everything that already knows what a timeout is reads it
    as one: the job retry policy backs off instead of failing for good, and
    ``describe_ai_error`` says to try again. It carries a message because the
    bare TimeoutError ``asyncio.wait_for`` raises has none, and this one ends up
    in a job's error field and the user's banner.
    """


# Wall-clock budgets for one model call, retries included.
#
# The SDKs' own timeouts are per read, not per request: a server that keeps the
# connection alive by sending a byte now and then never trips them, and each
# SDK retries a timeout twice on top. The custom provider may point anywhere
# public, so without a cap one account could hold a call open indefinitely, and
# with it the scoring or summary batch every other account waits behind (the
# batches run one at a time). The numbers leave room for a local model on CPU,
# which is the slowest thing that legitimately answers here: a score is ten
# tokens, a summary or a chat reply is minutes at worst, and a digest asks for
# up to 8000 tokens.
_SCORING_BUDGET_SECONDS = 120
_TEXT_BUDGET_SECONDS = 300
_DIGEST_BUDGET_SECONDS = 600


async def _within_budget(coro, seconds: float):
    """Await *coro*, cancelling it and raising AiCallTimeout after *seconds*."""
    try:
        return await asyncio.wait_for(coro, seconds)
    except TimeoutError as exc:
        if isinstance(exc, AiCallTimeout):
            raise
        raise AiCallTimeout(
            f"The model did not finish answering within {int(seconds)} seconds."
        ) from exc


def _extract_text(provider: str, resp) -> str:
    """Safely pull the text out of a provider response, raising
    ProviderEmptyResponse when content is missing/empty."""
    text: str | None = None
    if provider == "anthropic":
        # First text block, not blocks[0]: on models where thinking runs without
        # being asked for (Opus 5, Sonnet 5, Fable 5) the response opens with a
        # thinking block, which carries no .text. Requests ask for thinking to be
        # off (_anthropic_create), but Fable 5 refuses to turn it off at all, so a
        # leading thinking block still turns up and the answer sits behind it.
        text = next(
            (getattr(b, "text", None)
             for b in (getattr(resp, "content", None) or [])
             if getattr(b, "type", None) == "text"),
            None,
        )
    elif provider in _OPENAI_WIRE:
        choices = getattr(resp, "choices", None) or []
        if choices:
            text = getattr(choices[0].message, "content", None)
    elif provider == "gemini":
        text = getattr(resp, "text", None)
    else:
        raise ValueError(f"Unknown provider: {provider}")
    if not text or not text.strip():
        detail = _empty_response_detail(provider, resp)
        raise ProviderEmptyResponse(
            f"{provider} returned no usable content" + (f" ({detail})" if detail else "")
        )
    return text.strip()


def _empty_response_detail(provider: str, resp) -> str:
    """Why the response carried no text, for the error message and the banner.

    "no usable content" alone cannot tell a refusal from a hit token cap from a
    genuinely empty reply, which are three different things to do something about.
    Best-effort like _extract_truncated: a provider changing the shape of a field
    must not replace the real error with an AttributeError from the diagnostics.
    """
    try:
        if provider == "anthropic":
            blocks = getattr(resp, "content", None) or []
            block_types = [str(getattr(b, "type", "?")) for b in blocks]
            stop_reason = getattr(resp, "stop_reason", None)
            detail = f"stop_reason={stop_reason}, blocks=[{','.join(block_types)}]"
            # Reasoning we could not switch off ate the whole budget before the
            # answer began. Worth saying in words: this signature means the model
            # is wrong for the job rather than the key or the prompt being broken,
            # and it is what an always-thinking model does on the tightest budget
            # (scoring asks for a single decimal in 10 tokens). Keyed on the
            # response, not on a model name, so a future model needs no list entry.
            if stop_reason == "max_tokens" and "thinking" in block_types:
                detail += (
                    "; the model spent the whole token budget reasoning before "
                    "answering and cannot be told to skip it, so it is not suited "
                    "to this slot"
                )
            return detail
        if provider in _OPENAI_WIRE:
            choices = getattr(resp, "choices", None) or []
            reason = getattr(choices[0], "finish_reason", None) if choices else None
            return f"finish_reason={reason}"
        if provider == "gemini":
            candidates = getattr(resp, "candidates", None) or []
            reason = getattr(candidates[0], "finish_reason", None) if candidates else None
            # A prompt refused up front has no candidate at all; the reason for
            # that lives on prompt_feedback instead.
            blocked = getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
            detail = f"finish_reason={getattr(reason, 'name', reason)}"
            return f"{detail}, block_reason={getattr(blocked, 'name', blocked)}" if blocked else detail
    except Exception:  # noqa: BLE001 — diagnostics must never mask the real failure
        return ""
    return ""


def _openai_usage(resp) -> tuple[int, int]:
    """(prompt, completion) tokens of an OpenAI-wire reply. Some compatible servers
    leave ``usage`` out, which must not turn a good answer into an error."""
    usage = getattr(resp, "usage", None)
    if usage is None:
        return 0, 0
    return usage.prompt_tokens or 0, usage.completion_tokens or 0


def _extract_truncated(provider: str, resp) -> bool:
    """True when the provider stopped generating because it hit the token cap.

    Best-effort by design: a missing or unrecognised stop reason reads as "not
    truncated", so a provider changing the shape of this field can never turn an
    otherwise good completion into a failure.
    """
    try:
        if provider == "anthropic":
            return getattr(resp, "stop_reason", None) == "max_tokens"
        if provider in _OPENAI_WIRE:
            choices = getattr(resp, "choices", None) or []
            return bool(choices) and getattr(choices[0], "finish_reason", None) == "length"
        if provider == "gemini":
            candidates = getattr(resp, "candidates", None) or []
            if not candidates:
                return False
            reason = getattr(candidates[0], "finish_reason", None)
            # google-genai returns an enum; its .name is stable across the enum
            # and plain-string representations the SDK has used over versions.
            return getattr(reason, "name", None) == "MAX_TOKENS"
    except Exception:  # noqa: BLE001 — never let a stop-reason quirk fail a completion
        return False
    return False


# Docs URLs shown next to the model input field. "custom" points at our own help
# page instead: which models exist there is a question about the user's own
# server, so the link that is worth offering is the setup guide.
PROVIDER_DOCS_URLS: dict[str, str] = {
    "anthropic": "https://docs.anthropic.com/en/docs/about-claude/models",
    "openai": "https://platform.openai.com/docs/models",
    "gemini": "https://ai.google.dev/gemini-api/docs/models/gemini",
    "custom": "/help#custom-endpoint",
}

SUPPORTED_PROVIDERS = list(PROVIDER_DOCS_URLS.keys())

# How each provider writes its own name. The stored identifier is lowercase and
# cannot be capitalised into these ("Openai"), so the UI reads them from here.
PROVIDER_LABELS: dict[str, str] = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Gemini",
    "custom": "Custom (OpenAI-compatible)",
}

# Providers that speak the OpenAI protocol on the wire. "custom" is any
# OpenAI-compatible server (Ollama, llama.cpp, vLLM, LiteLLM, OpenRouter), so
# every branch that shapes a request or reads a response treats it like OpenAI.
# It is deliberately not the same thing as *being* OpenAI: the key, the price
# list and the docs link all belong to the provider identity, not to the wire
# format, which is why this is a separate tuple rather than a wider equality.
_OPENAI_WIRE = ("openai", "custom")


def provider_requires_key(provider: str | None) -> bool:
    """Whether a missing API key means this provider is unusable.

    A local model has no key to give, and treating "no key" as "not configured"
    would make Ollama look broken everywhere at once: no client, Verify refusing
    before it tries, and the interest profile reporting a missing key forever.
    One function so the next place that asks this question gets the same answer.
    """
    return provider != "custom"

# Input token cost in USD per 1M tokens.
# !! Update manually when providers change pricing !!
# Last updated: 2026-12-11
# Anthropic: https://www.anthropic.com/pricing
# OpenAI:    https://openai.com/api/pricing
# Gemini:    https://ai.google.dev/gemini-api/docs/pricing
_MODEL_INPUT_COST_PER_M: dict[str, float] = {
    # Anthropic
    # Haiku 5.5 doubles to $0.50 / $2.50 for prompts over 100K tokens; ours stay
    # well under that.
    "claude-haiku-5-5": 0.10,
    "claude-haiku-4-5": 1.00,
    "claude-haiku-3-5": 0.80,
    # The $2 launch price was announced as introductory through 2026-08-31; the
    # rise to $3 was called off and $2 is now the standard price.
    "claude-sonnet-5-5": 2.00,
    "claude-sonnet-5": 2.00,
    "claude-sonnet-4-6": 3.00,
    "claude-sonnet-3-5": 3.00,
    "claude-opus-5-5": 4.00,
    "claude-opus-5": 5.00,
    "claude-opus-4-8": 5.00,
    "claude-opus-4-7": 5.00,
    "claude-opus-4-6": 5.00,
    "claude-opus-4-5": 5.00,
    "claude-fable-5-2": 8.00,
    "claude-fable-5-1": 10.00,
    "claude-fable-5": 10.00,
    # Mythos: verified organizations only, priced as the Fable of the same version.
    "claude-mythos-5-2": 8.00,
    "claude-mythos-5-1": 10.00,
    # OpenAI
    "gpt-4o-mini": 0.15,
    "gpt-4o": 2.50,
    "gpt-6.3-astra": 8.00,
    "gpt-6.2-astra": 8.00,
    "gpt-6.2-sol": 2.00,
    "gpt-6-astra": 10.00,
    "gpt-6.1-sol": 2.00,
    "gpt-6.1-terra": 1.00,
    "gpt-6-sol": 2.00,
    "gpt-6-luna": 0.10,
    "gpt-5.6-sol": 5.00,
    "gpt-5.6-terra": 2.00,
    "gpt-5.6-luna": 0.20,
    "gpt-5.5": 5.00,
    "gpt-5.5-pro": 30.00,
    "gpt-5.4": 2.50,
    "gpt-5.4-pro": 30.00,
    "gpt-5.4-mini": 0.75,
    "gpt-5.4-nano": 0.20,
    "gpt-5.2": 1.75,
    "gpt-5.2-pro": 21.00,
    "gpt-5.1": 1.25,
    "gpt-5": 1.25,
    "gpt-5-pro": 15.00,
    "gpt-5-mini": 0.25,
    "gpt-5-nano": 0.05,
    "gpt-4.1": 2.00,
    "gpt-4.1-mini": 0.40,
    "gpt-4.1-nano": 0.10,
    "o3": 2.00,
    "o3-pro": 20.00,
    "o4-mini": 1.10,
    # Gemini
    # Argon leaves AI Studio on 2026-12-15 and its API requests go to Carbon, at
    # Carbon's (identical) price.
    "gemini-4-carbon": 4.00,
    "gemini-4-argon": 4.00,
    "gemini-4-neon": 3.00,
    "gemini-4-hydrogen": 1.50,
    "gemini-2.0-flash": 0.10,
    "gemini-2.0-flash-lite": 0.075,
    "gemini-1.5-flash": 0.075,
    "gemini-1.5-pro": 1.25,
    # 2.5 Pro and 2.5 Flash shut down on 2026-12-01 and Google answers them with
    # 3.8 Flash and 3.5 Flash-Lite, at those models' prices. Usage from before
    # then is priced the same way, which undercounts it.
    "gemini-2.5-pro": 0.75,
    "gemini-2.5-flash": 0.30,
    "gemini-2.5-flash-lite": 0.10,
    # The current Flash models run at half price through 2026-12-31 and go to
    # $1.50 / $7.50 on 2027-01-01.
    "gemini-3.8-flash": 0.75,
    "gemini-3.7-flash": 0.75,
    "gemini-3.6-flash": 0.75,
    "gemini-3.5-flash": 1.50,
    "gemini-3.5-flash-lite": 0.30,
    "gemini-3.1-flash-lite": 0.25,
    "gemini-3.1-pro-preview": 2.00,
    "gemini-3-flash-preview": 0.50,
}

# Map versioned IDs → alias so cost lookup works for both input formats
_MODEL_ALIAS_MAP: dict[str, str] = {
    "claude-haiku-4-5-20251001": "claude-haiku-4-5",
    "claude-haiku-3-5-20241022": "claude-haiku-3-5",
    "claude-sonnet-3-5-20241022": "claude-sonnet-3-5",
    "gpt-4o-mini-2024-07-18": "gpt-4o-mini",
    "gpt-4o-2024-11-20": "gpt-4o",
}

# Output token cost = input cost × multiplier (output is more expensive than input)
_OUTPUT_COST_MULTIPLIER: dict[str, float] = {
    "claude-haiku-5-5": 5.00,
    "claude-haiku-4-5": 5.00,
    "claude-haiku-3-5": 5.00,
    "claude-sonnet-5-5": 5.00,
    "claude-sonnet-5": 5.00,
    "claude-sonnet-4-6": 5.00,
    "claude-sonnet-3-5": 5.00,
    "claude-opus-5-5": 5.00,
    "claude-opus-5": 5.00,
    "claude-opus-4-8": 5.00,
    "claude-opus-4-7": 5.00,
    "claude-opus-4-6": 5.00,
    "claude-opus-4-5": 5.00,
    "claude-fable-5-2": 5.00,
    "claude-fable-5-1": 5.00,
    "claude-fable-5": 5.00,
    "claude-mythos-5-2": 5.00,
    "claude-mythos-5-1": 5.00,
    "gpt-4o-mini": 4.00,
    "gpt-4o": 4.00,
    "gpt-6.3-astra": 5.00,  # $8.00 in / $40.00 out
    "gpt-6.2-astra": 5.00,  # $8.00 in / $40.00 out
    "gpt-6.2-sol": 5.00,  # $2.00 in / $10.00 out
    "gpt-6-astra": 5.00,  # $10.00 in / $50.00 out
    "gpt-6.1-sol": 5.00,  # $2.00 in / $10.00 out
    "gpt-6.1-terra": 5.00,  # $1.00 in / $5.00 out
    "gpt-6-sol": 5.00,  # $2.00 in / $10.00 out
    "gpt-6-luna": 5.00,  # $0.10 in / $0.50 out
    "gpt-5.6-sol": 6.00,  # $5.00 in / $30.00 out
    "gpt-5.6-terra": 6.00,  # $2.00 in / $12.00 out
    "gpt-5.6-luna": 6.00,  # $0.20 in / $1.20 out
    "gpt-5.5": 6.00,  # $5.00 in / $30.00 out
    "gpt-5.5-pro": 6.00,  # $30.00 in / $180.00 out
    "gpt-5.4": 6.00,  # $2.50 in / $15.00 out
    "gpt-5.4-pro": 6.00,  # $30.00 in / $180.00 out
    "gpt-5.4-mini": 6.00,  # $0.75 in / $4.50 out
    "gpt-5.4-nano": 6.25,  # $0.20 in / $1.25 out
    "gpt-5.2": 8.00,  # $1.75 in / $14.00 out
    "gpt-5.2-pro": 8.00,  # $21.00 in / $168.00 out
    "gpt-5.1": 8.00,  # $1.25 in / $10.00 out
    "gpt-5": 8.00,  # $1.25 in / $10.00 out
    "gpt-5-pro": 8.00,  # $15.00 in / $120.00 out
    "gpt-5-mini": 8.00,  # $0.25 in / $2.00 out
    "gpt-5-nano": 8.00,  # $0.05 in / $0.40 out
    "gpt-4.1": 4.00,  # $2.00 in / $8.00 out
    "gpt-4.1-mini": 4.00,  # $0.40 in / $1.60 out
    "gpt-4.1-nano": 4.00,  # $0.10 in / $0.40 out
    "o3": 4.00,  # $2.00 in / $8.00 out
    "o3-pro": 4.00,  # $20.00 in / $80.00 out
    "o4-mini": 4.00,  # $1.10 in / $4.40 out
    "gemini-4-carbon": 5.00,  # $4.00 in / $20.00 out
    "gemini-4-argon": 5.00,  # $4.00 in / $20.00 out
    "gemini-4-neon": 5.00,  # $3.00 in / $15.00 out
    "gemini-4-hydrogen": 5.00,  # $1.50 in / $7.50 out
    "gemini-2.0-flash": 4.00,
    "gemini-2.0-flash-lite": 4.00,
    "gemini-1.5-flash": 4.00,
    "gemini-1.5-pro": 4.00,
    "gemini-2.5-pro": 5.00,  # routed to 3.8 Flash: $0.75 in / $3.75 out
    "gemini-2.5-flash": 2.50 / 0.30,  # routed to 3.5 Flash-Lite: $0.30 in / $2.50 out
    "gemini-2.5-flash-lite": 4.00,  # $0.10 in / $0.40 out
    "gemini-3.8-flash": 5.00,  # $0.75 in / $3.75 out
    "gemini-3.7-flash": 5.00,  # $0.75 in / $3.75 out
    "gemini-3.6-flash": 5.00,  # $0.75 in / $3.75 out
    "gemini-3.5-flash": 6.00,  # $1.50 in / $9.00 out
    "gemini-3.5-flash-lite": 2.50 / 0.30,  # $0.30 in / $2.50 out
    "gemini-3.1-flash-lite": 6.00,  # $0.25 in / $1.50 out
    "gemini-3.1-pro-preview": 6.00,  # $2.00 in / $12.00 out
    "gemini-3-flash-preview": 6.00,  # $0.50 in / $3.00 out
}

# When the configured model isn't in the catalog above (the model field is free
# text), estimate its cost using a representative mid-tier model for the provider.
# Cost rows priced this way are flagged is_estimated → rendered with a "~" prefix
# and a table note.
_PROVIDER_FALLBACK_MODEL: dict[str, str] = {
    "anthropic": "claude-sonnet-5-5",
    "openai": "gpt-6.2-sol",
    "gemini": "gemini-3.8-flash",
}

# ── key management ────────────────────────────────────────────────────────────

async def get_api_key(user_id: int, provider: str, db: AsyncSession) -> str | None:
    row = await db.scalar(
        select(UserAiKey).where(UserAiKey.user_id == user_id, UserAiKey.provider == provider)
    )
    if row is None:
        return None
    try:
        return decrypt(row.api_key_encrypted)
    except ValueError:
        logger.error("Failed to decrypt AI key for user=%s provider=%s", user_id, provider)
        return None


def _key_prefix(api_key: str) -> str:
    """The start of the key, shown next to the saved key so the user can tell which
    one it is. Stored in plaintext, so never more than a quarter of the key: a short
    custom-endpoint key would otherwise sit there whole. Never empty either, since
    an empty prefix reads as "no key saved"."""
    return api_key[:min(8, len(api_key) // 4)] or "*"


async def save_api_key(user_id: int, provider: str, api_key: str, db: AsyncSession) -> None:
    encrypted = encrypt(api_key)
    prefix = _key_prefix(api_key)
    row = await db.scalar(
        select(UserAiKey).where(UserAiKey.user_id == user_id, UserAiKey.provider == provider)
    )
    if row:
        row.api_key_encrypted = encrypted
        row.key_prefix = prefix
        row.updated_at = datetime.now(timezone.utc)
    else:
        db.add(UserAiKey(user_id=user_id, provider=provider, api_key_encrypted=encrypted, key_prefix=prefix))
    await db.commit()


async def delete_api_key(user_id: int, provider: str, db: AsyncSession) -> None:
    row = await db.scalar(
        select(UserAiKey).where(UserAiKey.user_id == user_id, UserAiKey.provider == provider)
    )
    if row:
        await db.delete(row)
        await db.commit()


async def list_api_keys(user_id: int, db: AsyncSession) -> dict[str, str | None]:
    """Return {provider: key_prefix_or_None} for all supported providers."""
    rows = await db.scalars(select(UserAiKey).where(UserAiKey.user_id == user_id))
    saved = {r.provider: r.key_prefix for r in rows}
    return {p: saved.get(p) for p in SUPPORTED_PROVIDERS}


# ── client factory ────────────────────────────────────────────────────────────

# One TLS context for every AI client, built once and kept.
#
# Building one costs 9ms of CPU on the event loop, all of it reading and parsing
# the CA bundle, and an httpx client builds its own unless it is handed one. That
# was most of the ~15ms each client cost to construct (Anthropic 15.0, OpenAI
# 14.4, a custom endpoint 8.9, measured 2026-08-30), and clients are built one
# per article. It is CPU rather than I/O, so it does not overlap with anything:
# while it runs, nothing else on the loop is served, including the web UI. Shared,
# the same construction costs about 0.1ms.
#
# **Do not share this with the feed fetcher.** httpcore calls set_alpn_protocols
# on whatever context it is given, at connect time, from that connection's own
# http2 flag (httpcore/_async/connection.py). Feeds run on HTTP/2 and AI clients
# on HTTP/1.1, so one context between them would have two writers with different
# answers. Every writer here agrees, which is what makes sharing safe, and that
# stops being true the day an AI client turns HTTP/2 on.
_ai_ssl_context = None


def _ssl_context():
    """The shared TLS context, built on first use rather than at import.

    ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` are read here because building the
    context ourselves takes that job over: httpx reads them when it builds its
    own (``httpx/_config.py``, ``trust_env``) and so does genai, so ignoring them
    would quietly stop an instance behind a TLS-inspecting proxy or a private CA
    from reaching its provider at all, while feeds carried on working.
    """
    global _ai_ssl_context
    if _ai_ssl_context is None:
        import os
        import ssl

        import certifi

        _ai_ssl_context = ssl.create_default_context(
            cafile=os.environ.get("SSL_CERT_FILE") or certifi.where(),
            capath=os.environ.get("SSL_CERT_DIR"),
        )
    return _ai_ssl_context


def _shared_tls_http_client():
    """An httpx client on the shared context, for an SDK that builds its own.

    Deliberately without a timeout. An SDK handed an http_client applies its own
    timeouts only while that client still carries httpx's default, so naming one
    here would silently replace the SDK's (see ``_CUSTOM_CLIENT_TIMEOUT``, where
    that is the whole point).
    """
    import httpx

    return httpx.AsyncClient(verify=_ssl_context())


def _make_anthropic_client(api_key: str):
    from anthropic import AsyncAnthropic
    return AsyncAnthropic(api_key=api_key, http_client=_shared_tls_http_client())


def _make_openai_client(api_key: str):
    from openai import AsyncOpenAI
    return AsyncOpenAI(api_key=api_key, http_client=_shared_tls_http_client())


# Sent as the key when the endpoint does not want one. The OpenAI SDK refuses to
# be constructed without a key at all, and a local server ignores whatever
# arrives in the header, so the request needs *something* that is obviously not a
# credential rather than an empty string that reads like a bug.
_NO_KEY_PLACEHOLDER = "not-needed"


# Spelled out because handing the SDK an http_client puts the timeout in our
# hands, and a generated answer is slow: a local model writing a summary on CPU
# runs for minutes, so the read budget has to be minutes too. The SDK's own
# default happens to be these numbers, and it applies them only while the client
# it is given still carries httpx's 5-second default — set that to anything else
# and the SDK steps aside, so a well-meant `timeout=30` here would cut every
# local summary short with nothing to point at why. Stating it leaves nothing to
# infer. Connect stays short: reaching the server is either immediate or wrong.
_CUSTOM_CLIENT_TIMEOUT = (5.0, 600.0)

# What Verify is allowed to wait for instead of the budget above. That one is
# sized for a summary being generated token by token; Verify asks for a greeting,
# so the only thing it can legitimately wait on is a cold server loading the model
# off disk — tens of seconds for a large one, ~4s for a 3B. Ten minutes of spinner
# for that is not patience, it is an unanswered question, and the message on a
# timeout says to try again, which after the load is what works.
#
# max_retries=0 goes with it. The SDK retries a timeout twice by default, so the
# budget below would really be three minutes of spinner, and the two extra
# attempts buy nothing here: a server still loading its model fails all three, and
# the user is being told to try again anyway.
_VERIFY_CLIENT_KWARGS = {"read_timeout": 60.0, "max_retries": 0}
_VERIFY_BUDGET_SECONDS = 90


def _make_custom_client(
    api_key: str | None,
    base_url: str,
    read_timeout: float | None = None,
    max_retries: int | None = None,
):
    """Client for an OpenAI-compatible endpoint that is not OpenAI.

    The transport re-validates and pins every request (see
    :class:`PinnedAsyncTransport`). Validating the URL when it was saved cannot
    cover a request made later — DNS can be repointed at a private address in
    between — and the SDK opens its own connections, so the check has to live
    where those connections are made.

    *read_timeout* and *max_retries* override the defaults for a caller that
    knows the answer is due right away (Verify). They belong together: the SDK
    retries a timeout twice on its own, so a budget set without also saying how
    many attempts may spend it is three times what it looks like.
    """
    from openai import AsyncOpenAI
    import httpx

    from app.utils.url_validator import PinnedAsyncTransport

    connect, rest = _CUSTOM_CLIENT_TIMEOUT
    if read_timeout is not None:
        rest = read_timeout
    extra = {} if max_retries is None else {"max_retries": max_retries}
    # The SDK owns this once it accepts it, and closes it along with itself (see
    # close_ai_client). Should the constructor below refuse instead, the client
    # here is dropped without being closed, which costs nothing: it has not
    # connected to anything yet, so its pool is empty and there is no socket to
    # get back.
    return AsyncOpenAI(
        api_key=api_key or _NO_KEY_PLACEHOLDER,
        base_url=base_url,
        http_client=httpx.AsyncClient(
            transport=PinnedAsyncTransport(verify=_ssl_context()),
            timeout=httpx.Timeout(connect=connect, read=rest, write=rest, pool=rest),
        ),
        **extra,
    )


def _make_gemini_client(api_key: str):
    """Gemini takes the shared context through its own client args.

    genai builds a sync *and* an async httpx client in its constructor, so left
    alone it pays for two contexts and is the most expensive client we make.
    Handing it finished httpx clients (``HttpOptions.httpx_client``) would fix
    that but also flip who closes them, since the SDK closes only the ones it
    built itself. ``client_args`` avoids the trade: the SDK still builds and owns
    both clients, and skips creating a context of its own when one is already in
    the args (``_api_client._ensure_httpx_ssl_ctx``).

    Safe to share for the same reason as the others: genai never asks for HTTP/2,
    so it agrees with them about ALPN (see the context's own comment).
    """
    from google import genai
    from google.genai.types import HttpOptions

    ctx = _ssl_context()
    return genai.Client(
        api_key=api_key,
        http_options=HttpOptions(
            client_args={"verify": ctx},
            async_client_args={"verify": ctx},
        ),
    )


def _make_client(
    provider: str,
    api_key: str | None,
    base_url: str | None = None,
    read_timeout: float | None = None,
    max_retries: int | None = None,
):
    """Build a provider client. *base_url* is required for (and only used by) custom.

    *read_timeout* and *max_retries* are custom-only for the same reason the
    default budget is: the other three SDKs carry timeouts of their own that we do
    not set, and only the custom client is handed an http_client whose budget is
    ours to name.
    """
    if provider == "anthropic":
        return _make_anthropic_client(api_key)
    if provider == "openai":
        return _make_openai_client(api_key)
    if provider == "gemini":
        return _make_gemini_client(api_key)
    if provider == "custom":
        if not base_url:
            return None
        return _make_custom_client(api_key, base_url, read_timeout, max_retries)
    return None


async def _resolve_slot(
    user_id: int, slot: str, db: AsyncSession
) -> tuple[str | None, str | None, str | None, str | None]:
    """(provider, model, base_url, api_key), or four Nones when the slot cannot run.

    The key comes back with the rest because the only caller that builds a client
    needs it, and fetching it separately would be a second query on the path that
    runs once per article.
    """
    s = await db.scalar(select(UserSettings).where(UserSettings.user_id == user_id))
    if s is None:
        return None, None, None, None

    if slot == "fast":
        provider, model = s.ai_fast_provider, s.ai_fast_model
    else:
        provider, model = s.ai_quality_provider, s.ai_quality_model

    if not provider or not model:
        return None, None, None, None

    api_key = await get_api_key(user_id, provider, db)
    if not api_key and provider_requires_key(provider):
        return None, None, None, None

    return provider, model, s.ai_custom_base_url, api_key


async def get_slot_config(
    user_id: int, slot: str, db: AsyncSession
) -> tuple[str | None, str | None, str | None]:
    """What the slot is set to, as (provider, model, base_url).

    Returns ``(None, None, None)`` when the slot cannot run at all: nothing
    configured, or a provider whose key is missing. That is the same question
    :func:`get_ai_client` answers, minus the client, which is the point. A caller
    that only needs to name the model (the cost estimate under the Catch me up
    form) was building a whole SDK client and throwing it away to read two strings
    off it, and building one is not free (see :func:`_make_client`).
    """
    provider, model, base_url, _key = await _resolve_slot(user_id, slot, db)
    return provider, model, base_url


async def get_ai_client(user_id: int, slot: str, db: AsyncSession):
    """
    Return (client, provider, model) for the given slot ("fast" | "quality"),
    or (None, None, None) if not configured.

    **Prefer :func:`ai_client`**, which closes what this hands out. A client holds
    a connection pool that nothing collects on its own, so a caller that takes one
    from here owes it a :func:`close_ai_client`. This stays public because it is
    the factory the context manager is built on (and what the tests replace);
    ``tests/test_ai_client_lifecycle.py`` checks that nothing outside this module
    calls it.
    """
    provider, model, base_url, api_key = await _resolve_slot(user_id, slot, db)
    if not provider:
        return None, None, None

    try:
        client = _make_client(provider, api_key, base_url)
        if client is None:
            # Either an unknown provider or custom without an endpoint to talk to.
            logger.warning("No AI client for provider=%s", provider)
            return None, None, None
    except Exception as exc:
        logger.error("Failed to create AI client provider=%s: %s", provider, exc)
        return None, None, None

    return client, provider, model


async def close_ai_client(client, provider: str | None) -> None:
    """Release the connection pool an SDK client holds.

    Every provider client owns an httpx pool that lives until something closes it,
    and we build one per call, so without this the sockets pile up for as long as
    the process runs. Gemini needs both halves: ``genai.Client`` builds a sync and
    an async httpx client in its constructor whether or not either is used, and
    each has its own closer.

    Deliberately swallows everything. A failure here is a socket we did not get
    back, which is a smaller problem than turning a finished answer into a 500 on
    the way out of the ``finally`` that called it. ``CancelledError`` is not an
    ``Exception``, so a cancelled task still unwinds.
    """
    if client is None:
        return
    try:
        if provider == "gemini":
            # Two closers, two attempts: the whole point here is that there are
            # two clients, so a failure on one must not leave the other holding
            # a pool.
            try:
                await client.aio.aclose()
            finally:
                client.close()
        else:
            await client.close()
    except Exception as exc:
        logger.warning("Closing the %s client failed: %s", provider, exc)


class AiClientPool:
    """One client per (user, slot) for as long as a batch runs.

    The scoring runner works through thirty jobs in a row, most of them the same
    user's, and a client per job means a connection set up and torn down per
    article. Held across the batch, the first job pays for the connection and the
    rest reuse it.

    Scoped to one batch rather than kept around, because a client outliving the
    work it was made for has to be invalidated when the user changes a key, a
    model or an endpoint, and a stale one would go on talking to the address it
    was built with. Nothing here lives long enough for that.

    Reuse does not weaken the custom endpoint's protection: PinnedAsyncTransport
    re-checks and re-pins per request, and it pins by rewriting the URL to the
    resolved address, so a hostname that starts answering with a different one
    lands on a different origin and opens a new connection rather than riding the
    old one.

    Used by the scoring and summary runners. The readable runner also reaches the
    pipeline once per article and deliberately does without one; the reasoning is
    on ``ai_pipeline_service.run_pipeline_for_article_all_users``.
    """

    def __init__(self):
        self._clients: dict[tuple[int, str], tuple] = {}

    async def get(self, user_id: int, slot: str, db: AsyncSession) -> tuple:
        key = (user_id, slot)
        if key not in self._clients:
            # An unconfigured slot is cached as well: without that, a user with no
            # AI set up is looked up once per job for nothing.
            self._clients[key] = await get_ai_client(user_id, slot, db)
        return self._clients[key]

    async def aclose(self) -> None:
        clients, self._clients = self._clients, {}
        for client, provider, _model in clients.values():
            await close_ai_client(client, provider)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        await self.aclose()


@asynccontextmanager
async def ai_client(
    user_id: int, slot: str, db: AsyncSession, pool: AiClientPool | None = None
):
    """The slot's client for the length of a block, closed on the way out.

    Yields the same ``(client, provider, model)`` triple as :func:`get_ai_client`,
    including ``(None, None, None)`` when the slot is not configured, so the check
    every caller already makes stays where it was.

    With a *pool*, the client is the batch's and is left open for the next job in
    it; the pool closes it when the batch ends. Callers that run both ways (a job
    executed inside a batch, or on its own for one article) pass whatever they
    were given and read the same either way.
    """
    if pool is not None:
        yield await pool.get(user_id, slot, db)
        return

    triple = await get_ai_client(user_id, slot, db)
    try:
        yield triple
    finally:
        await close_ai_client(triple[0], triple[1])


# ── verification ──────────────────────────────────────────────────────────────

# Room for a greeting, not for an essay. Deliberately more than a greeting needs:
# a model that cannot be told to skip reasoning (Fable 5) spends some of this
# before it writes anything, and failing the check there would report the whole
# slot as broken when only the tightest budget, scoring, actually is. Unused
# tokens are not billed, so the headroom is free.
_VERIFY_MAX_TOKENS = 200


def _is_timeout(exc: Exception) -> bool:
    """True when nothing came back in time, whoever raised it.

    Three spellings reach here: the SDK's own ``APITimeoutError``, httpx's
    ``TimeoutException`` (when a call goes around the SDK), and the builtin
    ``TimeoutError``, which is what ``asyncio.wait_for`` raises and which carries
    no message at all.
    """
    import httpx
    from openai import APITimeoutError

    return isinstance(exc, (TimeoutError, httpx.TimeoutException, APITimeoutError))


def _is_connection_error(exc: Exception) -> bool:
    """True when the endpoint could not be reached in the first place.

    Must be asked *after* :func:`_is_timeout`: the SDK models a timeout as a kind
    of connection error (``APITimeoutError`` subclasses ``APIConnectionError``),
    so asking this first would call every timeout an unreachable server.
    """
    import httpx
    from openai import APIConnectionError

    return isinstance(exc, (ConnectionError, httpx.TransportError, APIConnectionError))


def describe_ai_error(exc: Exception) -> str:
    """Turn a provider exception into a sentence the user can act on.

    The one place AI failures are worded: Verify in Settings, chat, article context,
    Catch me up, briefings, the preference profile and the AI selector all show what
    this returns, so a bad API key reads as a bad API key everywhere instead of as
    "try again" in one place and the SDK's raw JSON in another.

    Timeouts and connection failures are named because they are the two a
    self-hoster actually hits, and the SDK's own wording ("Request timed out.")
    does not say which of the two happened or what to do about it. A local server
    loading a model off disk answers the second attempt, so the message says so;
    an endpoint nothing is listening on never will, so that one points at the
    server instead of inviting a retry that cannot work.
    """
    blocked = find_blocked_address(exc)
    if blocked is not None:
        # Asked before anything else, because this arrives dressed as a connection
        # failure and the answer for one is the opposite of the answer for the
        # other: the server may be running perfectly well and we refused to call
        # it. "Check that the server is running" would send the reader to the one
        # place where nothing is wrong.
        return (
            f"{blocked}. A model on a private address has to be listed in "
            "AI_ALLOWED_PRIVATE_HOSTS in the instance's environment."
        )
    too_large = find_cause(exc, ResponseTooLarge)
    if too_large is not None:
        # Same disguise as above. Whatever answered is not answering like an API.
        return f"{too_large}. Check that the URL points at an OpenAI-compatible API."

    # The SDKs' status errors carry the code; Gemini's and wrapped ones only say it
    # in the text, hence the string checks next to each.
    status = getattr(exc, "status_code", None)
    raw = str(exc)
    low = raw.lower()
    if status == 404 or "not_found" in low or '"404"' in raw or " 404 " in raw:
        return "Model not found. Check the model name."
    if (status == 401 or "401" in raw or "authentication" in low
            or "invalid api key" in low or "unauthorized" in low):
        return "Invalid API key."
    if status == 529 or "overloaded" in low:
        return "The AI provider is overloaded. Try again in a moment."
    if status == 429 or "429" in raw or "rate_limit" in low or "too many requests" in low:
        return "Rate limit reached. Try again later."
    if status == 403 or "403" in raw or "forbidden" in low:
        return "Access denied. Check your API key permissions."
    if isinstance(status, int) and status >= 500:
        return f"The AI provider returned a server error ({status}). Try again later."
    if _is_timeout(exc):
        return (
            "Timed out waiting for a reply. A local model can take a while to load "
            "the first time it is used. Try again."
        )
    if _is_connection_error(exc):
        return (
            "Could not reach the endpoint. Check the URL and that the server is running."
        )
    # Some exceptions carry no message at all (a bare TimeoutError is the one this
    # path used to crash on, via splitlines()[0] on an empty string). The class
    # name is a poor message but it is a message, and a 500 here shows the user
    # nothing whatsoever: htmx does not swap a failed response, so the Verify line
    # is left holding "Verifying…" with no way to find out what happened.
    first_line = raw.strip().splitlines()
    return first_line[0][:150] if first_line else type(exc).__name__


# How long the scoring probe below may hold up a settings save. The call itself is
# two tokens of prompt and ten of answer, so anything past this is the provider
# being slow rather than the model deliberating, and a slow provider is not a
# reason to refuse someone their settings.
_PROBE_TIMEOUT_SECONDS = 15


async def scoring_model_rejection(
    user_id: int,
    provider: str | None,
    model: str | None,
    db: AsyncSession,
    base_url: str | None = None,
) -> str | None:
    """Why *model* cannot be used for scoring, or None if it can (or we cannot tell).

    Scoring is the one call with no room for reasoning, so a model that insists on
    it produces an empty answer on every article it touches. That is worth catching
    when the model is chosen rather than one article at a time, which is what this
    is for: the settings form calls it before storing a new fast model.

    Deliberately one-sided. Only the model answering for itself counts against it —
    a refusal to skip thinking, or an empty reply at a scoring-sized budget. A
    missing key, a rate limit, a timeout or an unreachable provider says nothing
    about the model, so it returns None and the save goes through. Wrongly blocking
    someone's settings over a provider hiccup is a worse failure than letting a bad
    model through, which the job path still catches and reports.

    *base_url* is the custom endpoint to probe. It is passed in rather than read
    from the database because the settings form calls this *before* it stores
    anything: on the save that first sets up a custom endpoint the stored value
    is still empty, and probing that would fail every first attempt. The caller
    is responsible for having validated it (see ``validate_ai_endpoint_url``) —
    this sends a real request to it.
    """
    if not provider or not model:
        return None
    api_key = await get_api_key(user_id, provider, db)
    if not api_key and provider_requires_key(provider):
        return None
    client = None
    try:
        client = _make_client(provider, api_key, base_url)
        if client is None:
            return None
        await asyncio.wait_for(
            _complete(
                "Reply with the digit 1 and nothing else.",
                client, provider, model,
                max_tokens=10, require_thinking_off=True,
            ),
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
    except ModelCannotSkipThinking as exc:
        return str(exc)
    except ProviderEmptyResponse:
        # The other shape of the same fault: the parameter was accepted (or never
        # refused) and the model still wrote nothing at a scoring-sized budget.
        return (
            f"{model} answered a scoring-sized request with nothing at all, so it "
            f"cannot score articles. Choose another model for the scoring slot."
        )
    except Exception as exc:
        logger.info("Scoring probe for %s/%s was inconclusive: %s", provider, model, exc)
    finally:
        # Also on the timeout above, where the request is cancelled mid-flight.
        await close_ai_client(client, provider)
    return None


async def verify_ai_slot(
    user_id: int, slot: str, db: AsyncSession,
    provider_override: str | None = None,
    model_override: str | None = None,
    base_url_override: str | None = None,
) -> dict:
    """
    Send a minimal test call to verify the key and model are valid.
    Returns {"ok": bool, "model": str | None, "error": str | None}.
    provider/model/base_url overrides allow verifying unsaved form values.

    The client is built here rather than taken from :func:`get_ai_client`, and
    built exactly once. Verify runs on a budget of its own (``_VERIFY_CLIENT_KWARGS``,
    seconds rather than the ten minutes a generated summary may need), so a client
    made for the slot is the wrong one, and asking for one only to replace it left
    the first one open with nobody to close it.
    """
    stored_provider, stored_model, stored_base_url = await get_slot_config(user_id, slot, db)
    provider = provider_override or stored_provider
    model = model_override or stored_model
    base_url = base_url_override or stored_base_url

    if provider_override or model_override or base_url_override:
        api_key = await get_api_key(user_id, provider, db)
        if not api_key and provider_requires_key(provider):
            return {"ok": False, "model": None, "error": "No API key saved for this provider."}
        if provider == "custom" and not base_url:
            # The slot may not resolve at all yet (a model typed into the form but
            # not saved), and the stored endpoint is still the one to verify
            # against, so this asks for it directly rather than through the slot.
            s = await db.scalar(select(UserSettings).where(UserSettings.user_id == user_id))
            base_url = s.ai_custom_base_url if s else None
        if provider == "custom" and not base_url:
            return {"ok": False, "model": None, "error": "Enter the endpoint URL first."}
        if provider == "custom":
            try:
                await async_validate_ai_endpoint_url(base_url)
            except ValueError as exc:
                return {"ok": False, "model": None, "error": str(exc)}
    elif provider:
        api_key = await get_api_key(user_id, provider, db)
    else:
        api_key = None

    # The timeout and retry overrides are custom-only inside _make_client, so
    # passing them for every provider costs nothing and keeps one call here.
    client = None
    if provider and model:
        try:
            client = _make_client(provider, api_key, base_url, **_VERIFY_CLIENT_KWARGS)
        except Exception as exc:
            # A client that cannot even be built is a configuration answer, not a
            # traceback: this runs behind a button on the settings page.
            logger.error("Failed to create AI client provider=%s: %s", provider, exc)
    if client is None:
        return {"ok": False, "model": None, "error": "No provider/model/key configured for this slot."}

    async def _greet():
        if provider == "anthropic":
            return await _anthropic_create(
                client,
                model=model,
                max_tokens=_VERIFY_MAX_TOKENS,
                messages=[{"role": "user", "content": "Hi"}],
            )
        if provider in _OPENAI_WIRE:
            # Thinking off for the check itself: it asks for a greeting, and a
            # local model that reasons first would spend the 200 tokens on that
            # and report the whole slot as broken when nothing is wrong with it.
            return await _openai_wire_create(
                client, provider, True,
                model=model,
                messages=[{"role": "user", "content": "Hi"}],
                **_openai_token_kwargs(provider, model, _VERIFY_MAX_TOKENS),
            )
        return await client.aio.models.generate_content(
            model=model,
            contents="Hi",
        )

    try:
        # The read timeout above is per read, so it is held to a total as well:
        # the same reasoning as the job budgets, at Verify's own patience.
        resp = await _within_budget(_greet(), _VERIFY_BUDGET_SECONDS)
        # Read the answer, don't just touch the envelope: a model that accepts the
        # request and then writes nothing (all of its budget spent reasoning) used
        # to pass this check, so the slot reported OK while every real call failed.
        _extract_text(provider, resp)
        return {"ok": True, "model": model, "error": None}
    except Exception as exc:
        return {"ok": False, "model": model, "error": describe_ai_error(exc)}
    finally:
        await close_ai_client(client, provider)


# ── AI calls ──────────────────────────────────────────────────────────────────

async def score_article(
    content: str, preference_text: str, client, provider: str, model: str
) -> tuple[float, int, int]:
    """Score article relevance 0.0–1.0. Returns (score, input_tokens, output_tokens)."""
    prompt = (
        f"Rate how relevant this article is to the reader based on their interest profile.\n"
        f"Score from 0.0 (no interest / actively avoid) to 1.0 (exactly what they want to read).\n\n"
        f"Reader profile:\n{preference_text}\n\n"
        f"---\n"
        f"Article:\n{content}\n\n"
        f"Reply with only a decimal number between 0.0 and 1.0."
    )
    answer = await _complete(
        prompt, client, provider, model, max_tokens=10, require_thinking_off=True,
        budget=_SCORING_BUDGET_SECONDS,
    )
    raw = answer.text
    # Extract the first decimal number — tolerates models that wrap the score in
    # prose ("0.8 - relevant", "Score: 0.7"). A truly unparseable response raises,
    # so the caller's retry/failure path handles it instead of silently scoring 0.5.
    match = re.search(r"\d*\.?\d+", raw or "")
    if match is None:
        raise ValueError(f"score_article: no number in AI response {raw!r}")
    score = float(match.group())
    return max(0.0, min(1.0, score)), answer.input_tokens, answer.output_tokens


_DEFAULT_SUMMARY_PROMPT = "Summarize the article, scaling the length with it: a sentence or two for a brief item, about 150 words for an ordinary article, and up to 300 for a long feature. Treat those as ceilings rather than targets, and stay well under them when the article is thin. Lead with prose covering the main point, and where the article is complex follow it with one short list of the key facts rather than splitting the summary across several labelled sections. A summary is always a small fraction of the original, so never let it approach the length of the article itself. Capture the conclusions and the context that changes how the article reads, and leave out detail that does not. Preserve meaningful nuance and uncertainty when relevant.\n\nAvoid filler, repetition, marketing language, and openings like \"This article explains…\". Focus on what matters most. Do not invent information. Write in the language the article is written in, even though these instructions are in English. You may use markdown (bold, a short list) where it genuinely aids clarity."
_DEFAULT_CONTEXT_PROMPT = "Explain the broader context and significance of this article. Adjust the length to what is genuinely needed — a sentence or two for straightforward topics, a short paragraph for complex ones. Cover what the reader should know to understand why this matters: relevant background, ongoing developments, or wider implications.\n\nAvoid filler, repetition, and openings like \"This article is about…\". Stick to what is relevant and well-founded — do not speculate or present uncertain claims as facts. Write in the language the article is written in, even though these instructions are in English. You may use markdown (bold, lists) where it genuinely aids clarity."
# The summary prompt tells the model to scale length with the article, so the
# output cap scales with it too — a cap sized for a news brief cuts a long feature
# off mid-sentence. Roughly one output token per 16 input characters, bounded at
# both ends: the floor keeps short articles from getting a uselessly tight cap,
# the ceiling stops a custom prompt asking for an essay from running up the bill.
#
# The floor is what most news articles actually get: the ratio only overtakes it
# past ~11k characters, and a typical story is half that. Length is held down by
# the prompt's 150-word ceiling, roughly 200 tokens, so the floor is deliberately
# loose on top of it. That slack is the point: these models read a length rule
# generously, and one that overshoots should still land a whole summary rather
# than a truncated one. Unused tokens are not billed, so the slack itself is free.
_SUMMARY_MIN_TOKENS = 700
_SUMMARY_MAX_TOKENS = 1500
_SUMMARY_CHARS_PER_TOKEN = 16


# Context is mostly the model's own background knowledge, not a compression of
# the article, so its cap does not grow with the article. 500 used to be the cap
# and cut off a structured answer in Czech (more tokens per word than English)
# after about 300 words. Unused tokens are not billed, so the slack is free.
_CONTEXT_MAX_TOKENS = 1500


def _summary_token_budget(content: str) -> int:
    """Output-token cap for summarizing *content*."""
    return max(
        _SUMMARY_MIN_TOKENS,
        min(_SUMMARY_MAX_TOKENS, len(content) // _SUMMARY_CHARS_PER_TOKEN),
    )


def _language_rule(language: str | None) -> str:
    """The closing instruction for a reader who translates the article's feed:
    answer in their language, whatever the prompt said about language (the default
    prompts say the article's language).

    *language* is the English name from translation_service.LANGUAGES, never free
    text: it goes into the prompt as is.
    """
    if not language:
        return ""
    return (f"\n\nWrite the response in {language}, regardless of any language "
            f"instruction above.")


def _article_prompt(content: str, instruction: str, language: str | None) -> str:
    """The article first, then what to do with it, so the instructions (the
    default prompt's or the reader's own) are the last thing the model reads.
    Anthropic recommends long documents above the query, and small models need
    it: with the instructions first, Haiku 5.5 forgot "the article's language"
    by the end of a long Czech article and answered 5 of 6 summaries in English;
    article first, with the default prompt's sentence about language worded as
    it is now, all 6 came back in Czech (2026-11-19)."""
    return f"Article:\n{content}\n\n{instruction}{_language_rule(language)}"


async def summarize_article(
    content: str,
    client,
    provider: str,
    model: str,
    custom_prompt: str | None = None,
    language: str | None = None,
) -> Completion:
    """Generate a concise article summary, in *language* when given (see
    ``_language_rule``).

    The only caller that acts on ``truncated``: a summary cut off by the token cap
    is still stored, but labelled as such rather than passed off as the model's own
    choice of ending.
    """
    prompt = _article_prompt(content, custom_prompt or _DEFAULT_SUMMARY_PROMPT, language)
    return await _complete(
        prompt, client, provider, model,
        max_tokens=_summary_token_budget(content),
        reasoning_headroom=_ANTHROPIC_REASONING_BUDGET,
    )


async def get_article_context(
    content: str,
    client,
    provider: str,
    model: str,
    base_prompt: str | None = None,
    focus: str | None = None,
    language: str | None = None,
) -> Completion:
    """Generate background context and significance, in *language* when given (see
    ``_language_rule``). Like a summary, a context cut off by the token cap is
    stored but flagged through ``truncated``."""
    instruction = base_prompt or _DEFAULT_CONTEXT_PROMPT
    if focus:
        instruction += f"\n\nFocus on: {focus}"
    prompt = _article_prompt(content, instruction, language)
    return await _complete(
        prompt, client, provider, model,
        max_tokens=_CONTEXT_MAX_TOKENS,
        reasoning_headroom=_ANTHROPIC_REASONING_BUDGET,
    )


async def chat_with_article(
    messages: list[dict],
    article_content: str | None,
    client,
    provider: str,
    model: str,
) -> tuple[str, int, int]:
    """Multi-turn chat. Returns (text, input_tokens, output_tokens)."""
    return await _within_budget(
        _chat_unbounded(messages, article_content, client, provider, model),
        _TEXT_BUDGET_SECONDS,
    )


async def _chat_unbounded(
    messages: list[dict],
    article_content: str | None,
    client,
    provider: str,
    model: str,
) -> tuple[str, int, int]:
    if article_content:
        system_prompt = (
            "You are a helpful assistant discussing the following article. "
            "Answer questions based on the article content.\n\n"
            f"Article:\n{article_content}"
        )
    else:
        system_prompt = None

    if provider == "anthropic":
        kwargs: dict = dict(
            model=model,
            max_tokens=600,
            messages=[{"role": m["role"], "content": m["content"]} for m in messages],
        )
        if system_prompt:
            kwargs["system"] = system_prompt
        resp = await _anthropic_create(client, **kwargs)
        return (
            _extract_text("anthropic", resp),
            resp.usage.input_tokens,
            resp.usage.output_tokens,
        )

    elif provider in _OPENAI_WIRE:
        openai_msgs = []
        if system_prompt:
            openai_msgs.append({"role": "system", "content": system_prompt})
        openai_msgs += [{"role": m["role"], "content": m["content"]} for m in messages]
        resp = await client.chat.completions.create(
            model=model, messages=openai_msgs,
            **_openai_token_kwargs(provider, model, 600))
        return (_extract_text(provider, resp), *_openai_usage(resp))

    elif provider == "gemini":
        from google.genai import types
        contents = [
            {"role": "model" if m["role"] == "assistant" else "user",
             "parts": [{"text": m["content"]}]}
            for m in messages
        ]
        cfg = types.GenerateContentConfig(
            max_output_tokens=600,
            system_instruction=system_prompt,
        )
        resp = await client.aio.models.generate_content(
            model=model, config=cfg, contents=contents)
        meta = resp.usage_metadata
        return (
            _extract_text("gemini", resp),
            getattr(meta, "prompt_token_count", 0) or 0,
            getattr(meta, "candidates_token_count", 0) or 0,
        )

    raise ValueError(f"Unknown provider: {provider}")


_DEFAULT_CATCHUP_PROMPT = (
    "Group the following articles by topic and write a concise digest. For each topic, "
    "use a short heading and write 2–4 sentences summarizing the key developments. Adjust the "
    "number of topics and sentences to what the content genuinely warrants.\n\n"
    "Avoid filler, repetition, and invented information. Do not speculate beyond what the "
    "articles suggest. Respond in the same language as the majority of the article titles. "
    "You may use markdown (bold, lists) where it genuinely aids clarity."
)


async def catch_me_up(
    articles_meta: list[dict],
    period: str,
    client,
    provider: str,
    model: str,
    custom_prompt: str | None = None,
) -> tuple[str, int, int]:
    """Generate a catch-up digest grouped by topic.

    Returns (text, input_tokens, output_tokens).
    articles_meta items: {"feed": str, "title": str, "date": str,
                          "sources": int (optional), "snippet": str (optional)}

    The coverage marker carries no English word in it. The prompt above asks for the
    language of the titles, the marker sits on many lines, and a custom prompt (which
    most of these runs have) knows nothing about the field, so it has to read as a
    symbol rather than as a sentence in the wrong language. ⧉ is what the reader's own
    list marks a story with.
    """
    system_prompt = custom_prompt or _DEFAULT_CATCHUP_PROMPT

    lines = []
    for a in articles_meta:
        line = f"- [{a['feed']}] {a['title']} ({a['date']})"
        sources = a.get("sources", 0)
        if sources:
            line += f" [⧉ +{sources}]"
        snippet = a.get("snippet", "")
        if snippet:
            line += f" — {snippet}"
        lines.append(line)

    article_list = "\n".join(lines)
    user_prompt = f"Articles from the past {period}:\n\n{article_list}"
    # What the marker means goes with the data, not into the instructions: most runs
    # carry a custom prompt, which replaces the default one entirely, and a symbol the
    # model was never introduced to is one it may well copy into the digest.
    if any(a.get("sources") for a in articles_meta):
        user_prompt += (
            "\n\n[⧉ +N] after a headline means N further sources the reader follows "
            "covered the same story. It says how widely the story was picked up; it is "
            "not part of the headline and should not appear in your answer."
        )

    full_prompt = f"{system_prompt}\n\n{user_prompt}"
    answer = await _complete(
        full_prompt, client, provider, model, max_tokens=8000,
        budget=_DIGEST_BUDGET_SECONDS,
    )
    return answer.text, answer.input_tokens, answer.output_tokens


async def generate_css_selector_from_sample(
    url: str,
    sample: str,
    history: list[dict],
    client,
    provider: str,
    model: str,
) -> tuple[str, int, int]:
    """Generate CSS selector from pre-extracted HTML sample with optional refinement history."""
    from app.utils.scrape_ai import build_selector_prompt
    prompt = build_selector_prompt(url, sample, history)
    answer = await _complete(prompt, client, provider, model, max_tokens=200)
    selector = answer.text.strip().strip('`"\'').split('\n')[0].strip()
    return selector, answer.input_tokens, answer.output_tokens


# Output cap per headline. Measured on 120 Russian news headlines with Haiku 5.5:
# about 45 tokens each into English and 50 into Czech, JSON wrapping included.
# The rest is headroom for long headlines; unused tokens are not billed.
_TRANSLATION_TOKENS_PER_TITLE = 100
_TRANSLATION_BASE_TOKENS = 100


async def translate_titles(
    items: list[dict], language: str, client, provider: str, model: str,
) -> Completion:
    """Translate headlines in one call. *items* are ``{"id": int, "title": str}``.

    Ids rather than position carry each answer back to its article, so a model that
    drops or reorders one cannot shift the rest onto the wrong headlines. Parsing
    and checking the reply is the caller's job (``translation_service``), which
    knows what to do with a partial answer.

    *language* is the English name from the fixed list, never free text: it goes
    into the prompt as is.
    """
    import json

    prompt = (
        f"Translate these news headlines into {language}. Keep names, places and "
        f"abbreviations accurate (use the established {language} spelling where one "
        f"exists), keep the headline style, and do not add or drop information. Use "
        f"sentence case (capitalize only the first word and proper nouns).\n\n"
        f"Input is a JSON array of objects with \"id\" and \"title\". Reply with only a "
        f"JSON array of objects with the same \"id\" and the translated \"title\", in "
        f"the same order, no other text.\n\n"
        f"{json.dumps(items, ensure_ascii=False)}"
    )
    return await _complete(
        prompt, client, provider, model,
        max_tokens=_TRANSLATION_BASE_TOKENS + _TRANSLATION_TOKENS_PER_TITLE * len(items),
        reasoning_headroom=_ANTHROPIC_REASONING_BUDGET,
        budget=_SCORING_BUDGET_SECONDS,
    )


# Longest behavioural lookback window used by the interest profile (G1). The retention
# trim/delete (purge_service T2) keeps engaged article stubs at least this long so the
# profile still sees their signal. Keep > the admin retention horizon max (120).
PROFILE_MAX_WINDOW_DAYS = 180


# ── interest profile generation ─────────────────────────────────────────────

def _pref_snippet(ai_summary: str | None, readable: str | None,
                  content: str | None, limit: int = 300) -> str:
    """Up to `limit` chars of normalized text: ai_summary → readable_content → content."""
    for src in (ai_summary, readable, content):
        if src:
            return strip_html(src)[:limit]
    return ""


# Section headers in prompt order; keys map to behaviour groups G1–G3, P1, N1.
_PREF_SECTIONS = {
    "g1": "Read and starred (strongest signal)",
    "g2": "Read thoroughly without starring",
    "g3": "Starred but barely read (weak signal)",
    "p1": "Engaged despite low predicted relevance (boost these)",
    "n1": "Predicted highly relevant but consistently skipped (narrow these, not avoid)",
}

_PREF_INSTRUCTION = (
    "Based on the reader's recent reading behaviour below, generate a concise "
    "interest profile for article relevance scoring.\n\n"
    "The data is grouped by signal. Use each group as follows:\n"
    "- \"Read and starred\" / \"Read thoroughly\": the core of the reader's interests.\n"
    "- \"Starred but barely read\": weaker signal — the title appealed; moderate at most.\n"
    "- \"Engaged despite low predicted relevance\": topics the reader clearly values "
    "even though they look niche — make sure these are represented.\n"
    "- \"Predicted highly relevant but consistently skipped\": the reader is pickier "
    "here than the topic alone suggests. Only titles are shown (the reader never "
    "opened these), so judge by topic, not specifics. NARROW the related "
    "high-relevance topics with qualifiers. Do NOT move them to Avoid.\n\n"
    "Rules:\n"
    "- High relevance is only for RECURRING themes seen across multiple articles. A "
    "topic from a single article belongs in Moderate, or is omitted. Never list a niche "
    "one-off as high relevance.\n"
    "- Avoid lists only broad subject areas the reader is clearly not oriented toward, "
    "inferred from the contrast with their demonstrated interests — general areas only, "
    "never specific people, organizations, or one-off events. May be empty.\n"
    "- Be specific where the data supports it, but prefer a slightly broader topic over "
    "an overfit one-off.\n\n"
    "Output exactly three lines, nothing else:\n"
    "High relevance: [recurring core topics, with qualifiers where data shows pickiness]\n"
    "Moderate relevance: [topics of occasional or one-off interest]\n"
    "Avoid: [broad subject areas the reader is clearly not oriented toward, inferred "
    "from the contrast with their interests; general areas only; may be empty]"
)


# Below this many strong signals (G1 + G2) the reading history is too thin to
# stand on its own, so the generator adds what the reader told us directly:
# their feeds and their basic relevance terms. Same number as
# ai_profile_service.MIN_STRONG_SIGNALS.
COLD_START_STRONG_SIGNALS = 20
# A term list is written for keyword matching and can run long; the model needs
# the gist, not all of it.
_COLD_START_MAX_TERMS = 50


def _cold_start_context(strong_count: int, feed_titles: list[str], terms: list[str]) -> str:
    """Extra prompt context for a reader with little reading history.

    Empty once there are enough strong signals. With a rich history the terms
    would mostly repeat what the reading already shows, and the model tends to
    overweight a short keyword the reader typed, so they are left out.
    """
    if strong_count >= COLD_START_STRONG_SIGNALS:
        return ""
    out = ""
    if feed_titles:
        out += "Subscribed feeds (general context):\n" + "\n".join(f"- {t}" for t in feed_titles) + "\n\n"
    if terms:
        out += (
            "Topics the reader listed themselves (keywords for a simpler scorer). "
            "Treat them as a starting point; where the reading behaviour below "
            "points elsewhere, the behaviour wins:\n"
            + "\n".join(f"- {t}" for t in terms[:_COLD_START_MAX_TERMS]) + "\n\n"
        )
    return out


def _build_preference_prompt(groups: dict[str, list[tuple[str, str]]], feeds_str: str) -> str:
    """Assemble the preference-generation prompt from grouped (title, snippet) rows.

    Pure function (no DB/AI) so it is unit-testable. Empty groups are omitted.
    """
    sections: list[str] = []
    for key, header in _PREF_SECTIONS.items():
        rows = groups.get(key) or []
        if not rows:
            continue
        lines = "\n".join(
            f"- {title}" + (f" — {snippet}" if snippet else "")
            for title, snippet in rows
        )
        sections.append(f"{header}:\n{lines}")
    data = (feeds_str + "\n\n".join(sections)).strip() or "(no reading history yet)"
    return f"{_PREF_INSTRUCTION}\n\n---\n{data}"


async def generate_preference_text(
    user_id: int, db: AsyncSession, client, provider: str, model: str
) -> tuple[str, int, int]:
    """Generate preference text from user's reading behaviour signals.
    Returns (text, input tokens, output tokens)."""
    from sqlalchemy import text
    now = datetime.now(timezone.utc)
    cutoff_180 = now - timedelta(days=PROFILE_MAX_WINDOW_DAYS)
    cutoff_120 = now - timedelta(days=120)
    cutoff_90 = now - timedelta(days=90)

    def _pairs(rows) -> list[tuple[str, str]]:
        return [(r[0], _pref_snippet(r[1], r[2], r[3])) for r in rows]

    # G1: starred + read thoroughly or opened link (strongest signal)
    g1 = await db.execute(text("""
        SELECT a.title, uas.ai_summary, a.readable_content, a.content FROM articles a
        JOIN user_article_states uas ON uas.article_id = a.id
        WHERE uas.user_id = :uid
          AND uas.user_starred = true
          AND (uas.dwell_seconds >= 60 OR uas.link_opened = true)
          AND uas.created_at >= :cutoff
        ORDER BY uas.created_at DESC LIMIT 50
    """), {"uid": user_id, "cutoff": cutoff_180})
    g1_rows = _pairs(g1)

    # G2: read thoroughly or opened link, not starred
    g2 = await db.execute(text("""
        SELECT a.title, uas.ai_summary, a.readable_content, a.content FROM articles a
        JOIN user_article_states uas ON uas.article_id = a.id
        WHERE uas.user_id = :uid
          AND uas.user_starred = false
          AND (uas.dwell_seconds >= 60 OR uas.link_opened = true)
          AND uas.created_at >= :cutoff
        ORDER BY uas.created_at DESC LIMIT 30
    """), {"uid": user_id, "cutoff": cutoff_120})
    g2_rows = _pairs(g2)

    # G3: starred only, barely read (impulsive, weaker signal)
    g3 = await db.execute(text("""
        SELECT a.title, uas.ai_summary, a.readable_content, a.content FROM articles a
        JOIN user_article_states uas ON uas.article_id = a.id
        WHERE uas.user_id = :uid
          AND uas.user_starred = true AND uas.dwell_seconds < 60
          AND uas.created_at >= :cutoff
        ORDER BY uas.created_at DESC LIMIT 20
    """), {"uid": user_id, "cutoff": cutoff_90})
    g3_rows = _pairs(g3)

    # P1: scoring under-rated these — low score but reader engaged (boost). Most
    # under-scored first.
    p1 = await db.execute(text("""
        SELECT a.title, uas.ai_summary, a.readable_content, a.content FROM articles a
        JOIN user_article_states uas ON uas.article_id = a.id
        WHERE uas.user_id = :uid
          AND uas.ai_score IS NOT NULL AND uas.ai_score <= 0.4
          AND (uas.dwell_seconds >= 60 OR uas.user_starred = true)
          AND uas.created_at >= :cutoff
        ORDER BY uas.ai_score ASC LIMIT 15
    """), {"uid": user_id, "cutoff": cutoff_90})
    p1_rows = _pairs(p1)

    # N1: scoring over-rated these — high score but consistently ignored (refine).
    # Most over-scored first. Titles only (no snippet): the reader never opened
    # these, so the content they didn't see must not seed overfit Avoid items.
    n1 = await db.execute(text("""
        SELECT a.title FROM articles a
        JOIN user_article_states uas ON uas.article_id = a.id
        WHERE uas.user_id = :uid
          AND uas.ai_score IS NOT NULL AND uas.ai_score >= 0.85
          AND uas.dwell_seconds = 0 AND uas.link_opened = false
          AND uas.created_at >= :cutoff
        ORDER BY uas.ai_score DESC LIMIT 15
    """), {"uid": user_id, "cutoff": cutoff_90})
    n1_rows = [(r[0], "") for r in n1]

    strong_count = len(g1_rows) + len(g2_rows)

    # Cold start fallback: feed titles and the reader's own relevance terms when
    # behavioural data is sparse
    feed_titles: list[str] = []
    terms: list[str] = []
    if strong_count < COLD_START_STRONG_SIGNALS:
        feeds = await db.execute(text("""
            SELECT f.title FROM feeds f
            JOIN user_feeds uf ON uf.feed_id = f.id
            WHERE uf.user_id = :uid LIMIT 25
        """), {"uid": user_id})
        feed_titles = [r[0] for r in feeds]
        terms = parse_terms(await db.scalar(
            select(UserSettings.relevance_terms).where(UserSettings.user_id == user_id)
        ))

    prompt = _build_preference_prompt(
        {"g1": g1_rows, "g2": g2_rows, "g3": g3_rows, "p1": p1_rows, "n1": n1_rows},
        _cold_start_context(strong_count, feed_titles, terms),
    )
    answer = await _complete(prompt, client, provider, model, max_tokens=500)
    return answer.text, answer.input_tokens, answer.output_tokens


# ── internal ──────────────────────────────────────────────────────────────────

# OpenAI's o-series and the gpt-5 and gpt-6 families are reasoning models: tokens
# count against max_completion_tokens and are spent before any visible output,
# so a tight cap (e.g. 10 for scoring) can yield an empty response. Give them
# extra headroom on top of the desired output length. max_completion_tokens is
# only a ceiling — unused tokens are not billed — so this is free for short
# outputs on non-reasoning models, which keep their original cap unchanged.
_OPENAI_REASONING_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6")
_OPENAI_REASONING_BUDGET = 8000


def _openai_max_tokens(model: str, max_tokens: int) -> int:
    """Add reasoning headroom for OpenAI reasoning models; others unchanged."""
    if (model or "").lower().startswith(_OPENAI_REASONING_PREFIXES):
        return max_tokens + _OPENAI_REASONING_BUDGET
    return max_tokens


# What an OpenAI-compatible server understands as "do not reason on this one".
# The three that matter all take it on /v1/chat/completions: Ollama (where it is
# the only way — the native think:false is not read on that endpoint, and Ollama
# turns thinking on by itself for models that can), llama.cpp's server, and vLLM,
# which forwards it to the chat template as enable_thinking=false.
#
# Only sent where reasoning actually breaks the call. Scoring answers with one
# number in ten tokens, so a model that reasons first spends all ten on that and
# comes back empty; summaries and chat have room for it and are left alone.
_OPENAI_REASONING_OFF = "none"


# A rejected request parameter arrives as 400 from most servers, but the
# OpenAI-compatible ones built on FastAPI (vLLM, a LiteLLM proxy) answer an
# unrecognised field with 422 instead, which is FastAPI's own validation status.
# Accepting only 400 would mean the retry never fires exactly where it is needed.
_PARAM_REJECTED_STATUSES = (400, 422)


def _rejects_reasoning_effort(exc: Exception) -> bool:
    """True when the error is about reasoning_effort rather than the request itself.

    Narrow on purpose, like _rejects_thinking_param: a server old enough not to
    know the parameter should get one retry without it, while a bad key, an
    unknown model or a rate limit stays the error it is. The status alone is not
    enough for that — the message has to name the parameter.
    """
    if getattr(exc, "status_code", None) not in _PARAM_REJECTED_STATUSES:
        return False
    text = str(exc).lower()
    return "reasoning_effort" in text or "reasoning effort" in text


async def _openai_wire_create(client, provider: str, require_thinking_off: bool, **kwargs):
    """chat.completions.create, asking a custom endpoint to skip reasoning.

    Not sent to OpenAI itself: there reasoning is paid for in headroom instead
    (see _openai_max_tokens), and its reasoning models refuse "none" outright.

    A server that does not know the parameter is retried without it rather than
    turned down. Unlike Anthropic, where refusing to disable thinking identifies a
    model that always thinks, here the refusal usually means the *server* is older
    than the parameter and says nothing about the model — which may well answer in
    ten tokens quite happily. If it does not, the empty answer is caught where
    every other empty answer is, and the scoring probe reports it when the model
    is chosen.
    """
    if provider != "custom" or not require_thinking_off:
        return await client.chat.completions.create(**kwargs)
    try:
        return await client.chat.completions.create(
            reasoning_effort=_OPENAI_REASONING_OFF, **kwargs
        )
    except Exception as exc:
        if not _rejects_reasoning_effort(exc):
            raise
        logger.info(
            "Endpoint rejected reasoning_effort=none for %s; retrying without it",
            kwargs.get("model"),
        )
        return await client.chat.completions.create(**kwargs)


def _openai_token_kwargs(provider: str, model: str, max_tokens: int) -> dict[str, int]:
    """How to spell the output cap for an OpenAI-protocol request.

    ``max_completion_tokens`` is OpenAI's current name for it, and OpenAI itself
    rejects the old ``max_tokens``. Compatible servers went the other way: the
    llama.cpp server and older Ollama builds only know ``max_tokens``, so a
    custom endpoint gets that spelling and would otherwise fail on its very first
    request.

    The reasoning headroom is OpenAI's too, and it is keyed on model-name
    prefixes that say nothing about a model served from someone's own machine, so
    custom asks for the budget it was given.
    """
    if provider == "custom":
        return {"max_tokens": max_tokens}
    return {"max_completion_tokens": _openai_max_tokens(model, max_tokens)}


# Anthropic's newer models (Opus 5, Sonnet 5, Fable 5) think even when the request
# says nothing about thinking, and those tokens come out of the same max_tokens as
# the answer. Every budget here is sized for the answer alone — scoring asks for a
# single decimal in 10 tokens — so the model would spend the budget thinking and
# return a response with no text block at all. The same problem on OpenAI is solved
# with headroom above, because there is no way to turn reasoning off; Anthropic can
# be asked directly, which keeps the budgets meaning what they say.
_ANTHROPIC_THINKING_OFF = {"type": "disabled"}

# Sonnet 5.5 answers "disabled" with a 400 but has its own off switch: thinking
# only between tool calls, and with no tools in the request that is no thinking at
# all. Tried second, so a model that takes "disabled" never sees it.
_ANTHROPIC_THINKING_BETWEEN_TOOLS = {"type": "between_tools"}
_ANTHROPIC_THINKING_OFF_FORMS = (_ANTHROPIC_THINKING_OFF, _ANTHROPIC_THINKING_BETWEEN_TOOLS)

# Which off switch each model took, or None for one that refused both (Fable 5,
# Opus 5.5). Learned from the 400s rather than kept as a list of model names, and
# remembered for the life of the process so the refusals are paid once per model,
# not on every call. A model's answer to the parameter does not change under it, so
# an entry is never revisited.
_anthropic_thinking_off_form: dict[str, dict | None] = {}


def _rejects_thinking_param(exc: Exception) -> bool:
    """True when a 400 is about the thinking parameter rather than the request.

    Deliberately narrow: only a 400 that names the parameter counts, so a bad key,
    a wrong model name or a rate limit still surfaces as itself instead of being
    silently retried.
    """
    return getattr(exc, "status_code", None) == 400 and "thinking" in str(exc).lower()


# Room added to the retry below for the answer to survive alongside reasoning we
# could not turn off. Same trade as _OPENAI_REASONING_BUDGET: max_tokens is only a
# ceiling, so unused tokens cost nothing, and a model that ignored the retry (an
# older one that simply does not know the parameter) keeps behaving exactly as it
# did. Only callers expecting a long answer ask for it — see reasoning_headroom.
_ANTHROPIC_REASONING_BUDGET = 8000


async def _anthropic_create(
    client, reasoning_headroom: int = 0, require_thinking_off: bool = False, **kwargs
):
    """messages.create with thinking off, retried by models that refuse that.

    Thinking is turned off with "disabled", or with "between_tools" on a model that
    refuses the first (Sonnet 5.5). Fable 5 and Opus 5.5 refuse both, and so do
    models older than the parameter. Those two look identical here and need
    opposite things: the old model does not think, so its budget was never at risk,
    while Fable 5 spends the answer's budget reasoning and returns a summary cut off
    mid-sentence. The final request without the parameter therefore carries
    *reasoning_headroom* on top of max_tokens, which rescues the second without
    changing the first. What worked is remembered per model, see
    _anthropic_thinking_off_form.

    *require_thinking_off* is for the one caller that last request cannot help:
    scoring asks for a single decimal in 10 tokens, and an always-thinking model
    cannot answer that at any ceiling worth paying for. Rather than send a request
    that is known to come back empty, it raises ModelCannotSkipThinking and says so
    in words. Note that this fires for an old model that merely does not know the
    parameter too: that model would answer fine, but it is not one anybody is
    scoring with, and guessing which of the two we are talking to would take the
    wasted call the flag exists to avoid.
    """
    model = kwargs.get("model")
    forms = _ANTHROPIC_THINKING_OFF_FORMS
    if model in _anthropic_thinking_off_form:
        known = _anthropic_thinking_off_form[model]
        forms = () if known is None else forms[forms.index(known):]
    last_exc: Exception | None = None
    for form in forms:
        try:
            resp = await client.messages.create(thinking=form, **kwargs)
        except Exception as exc:
            if not _rejects_thinking_param(exc):
                raise
            last_exc = exc
            continue
        if model:
            _anthropic_thinking_off_form[model] = form
        return resp
    if model and _anthropic_thinking_off_form.get(model, {}) is not None:
        logger.info("Model %s cannot turn thinking off; sending requests without it",
                    model)
        _anthropic_thinking_off_form[model] = None
    if require_thinking_off:
        raise ModelCannotSkipThinking(model or "This model") from last_exc
    if reasoning_headroom and kwargs.get("max_tokens"):
        kwargs = {**kwargs, "max_tokens": kwargs["max_tokens"] + reasoning_headroom}
    return await client.messages.create(**kwargs)


async def _complete(
    prompt: str, client, provider: str, model: str, max_tokens: int = 500,
    reasoning_headroom: int = 0, require_thinking_off: bool = False,
    budget: float = _TEXT_BUDGET_SECONDS,
) -> Completion:
    """:func:`_complete_unbounded`, held to *budget* seconds of wall clock."""
    return await _within_budget(
        _complete_unbounded(
            prompt, client, provider, model, max_tokens,
            reasoning_headroom, require_thinking_off,
        ),
        budget,
    )


async def _complete_unbounded(
    prompt: str, client, provider: str, model: str, max_tokens: int = 500,
    reasoning_headroom: int = 0, require_thinking_off: bool = False,
) -> Completion:
    """Send a prompt to whichever provider the slot uses and return its answer.

    reasoning_headroom is Anthropic-only. require_thinking_off means "this budget
    has no room to think in", and each provider honours it in the way it can:
    Anthropic is told to disable thinking and declares defeat when it cannot (see
    _anthropic_create), a custom endpoint is sent reasoning_effort=none (see
    _openai_wire_create), and OpenAI is given headroom instead, since its
    reasoning models have no off switch (see _openai_max_tokens).
    """
    if provider == "anthropic":
        resp = await _anthropic_create(
            client,
            reasoning_headroom=reasoning_headroom,
            require_thinking_off=require_thinking_off,
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        return Completion(
            _extract_text("anthropic", resp),
            resp.usage.input_tokens,
            resp.usage.output_tokens,
            _extract_truncated("anthropic", resp),
        )
    elif provider in _OPENAI_WIRE:
        resp = await _openai_wire_create(
            client, provider, require_thinking_off,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            **_openai_token_kwargs(provider, model, max_tokens),
        )
        return Completion(
            _extract_text(provider, resp),
            *_openai_usage(resp),
            _extract_truncated(provider, resp),
        )
    elif provider == "gemini":
        from google.genai import types
        resp = await client.aio.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(max_output_tokens=max_tokens),
        )
        meta = resp.usage_metadata
        return Completion(
            _extract_text("gemini", resp),
            getattr(meta, "prompt_token_count", 0) or 0,
            getattr(meta, "candidates_token_count", 0) or 0,
            _extract_truncated("gemini", resp),
        )
    raise ValueError(f"Unknown provider: {provider}")
