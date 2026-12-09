"""Shared Gemini API helper with short backoff retries for 429/503/timeout errors."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from google.genai import types

from app.config import settings

logger = logging.getLogger(__name__)

_RETRYABLE_TOKENS = ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "TIMEOUT", "TIMED OUT")


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if status_code in {429, 503, 504}:
        return True
    msg = str(exc).upper()
    return any(tok in msg for tok in _RETRYABLE_TOKENS)


async def generate_gemini_text(
    prompt: str,
    *,
    response_mime_type: str | None = None,
    caller_name: str = "gemini_client",
    max_attempts: int = 3,
    timeout_seconds: float | None = None,
) -> tuple[str | None, str | None]:
    """Call Gemini with short exponential backoff on 429/503/timeout.

    Returns (text_or_none, failure_reason_or_none). Never logs or exposes API keys.
    """
    api_key = os.getenv("GOOGLE_API_KEY") or settings.google_api_key
    if not api_key:
        return None, "GOOGLE_API_KEY is not set"

    model_name = (
        os.getenv("GEMINI_MODEL")
        or os.getenv("ADK_MODEL")
        or settings.gemini_model
    )
    timeout = timeout_seconds if timeout_seconds is not None else settings.gemini_timeout_seconds

    try:
        from google import genai
    except Exception as exc:
        return None, f"google-genai import failed: {type(exc).__name__}"

    client = genai.Client(api_key=api_key)
    config: Any = (
        types.GenerateContentConfig(response_mime_type=response_mime_type)
        if response_mime_type
        else None
    )

    last_error: str | None = None
    backoffs = (0.5, 1.2)

    for attempt in range(1, max_attempts + 1):
        try:
            call_kwargs: dict[str, Any] = {"model": model_name, "contents": prompt}
            if config is not None:
                call_kwargs["config"] = config

            response = await asyncio.wait_for(
                asyncio.to_thread(client.models.generate_content, **call_kwargs),
                timeout=timeout,
            )
            text = getattr(response, "text", None)
            if text and str(text).strip():
                return str(text).strip(), None
            last_error = "Gemini returned empty response text"
            break
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < max_attempts and _is_retryable(exc):
                delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
                logger.warning(
                    "%s Gemini transient error on attempt %d/%d (%s); retrying in %.1fs",
                    caller_name,
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            break

    return None, last_error or "Unknown Gemini failure"
