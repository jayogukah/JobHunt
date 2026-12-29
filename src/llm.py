"""Gemini client wrapper (google-genai SDK, free tier).

Kept deliberately thin: one class, one method (generate_json), plus retries,
spacing between calls, a daily-quota stop, and a small JSON-parsing fallback
when the model wraps the payload in ```json fences.

The caller is responsible for prompt content. This module does not know
about jobs or scoring.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("jobhunt.llm")

DEFAULT_MODEL = "gemini-2.5-flash"
DEFAULT_TEMPERATURE = 0.2
# 12 s between calls = 5 requests a minute, under the free-tier per-minute cap.
MIN_SPACING_S = 12.0
MAX_RETRY_WAIT_S = 60.0
RETRYABLE_CODES = {408, 429, 500, 502, 503, 504}

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
# "Please retry in 48.05s.", '"retryDelay": "48s"', or "retry_delay { seconds: 48 }"
_RETRY_AFTER_RES = (
    re.compile(r"retry in (\d+(?:\.\d+)?)\s*s", re.IGNORECASE),
    re.compile(r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s", re.IGNORECASE),
    re.compile(r"retry_delay\s*\{\s*seconds:\s*(\d+)", re.IGNORECASE),
)
_CODE_IN_TEXT_RE = re.compile(r"\b(408|429|500|502|503|504)\b")
_RETRYABLE_PHRASES = ("resource exhausted", "resource_exhausted", "rate limit", "unavailable", "deadline exceeded", "timed out")
# Free-tier 429s name the quota that ran out, e.g.
# "GenerateRequestsPerDayPerProjectPerModel-FreeTier". Retrying a daily cap
# is pointless until midnight Pacific.
_DAILY_QUOTA_RE = re.compile(r"per\s*day", re.IGNORECASE)


class LLMError(RuntimeError):
    """Raised when Gemini fails after retries or returns unusable output."""


class QuotaExhausted(LLMError):
    """The free daily quota is used up. Stop calling Gemini for this run."""


@dataclass
class GeminiClient:
    api_key: str | None = None
    model: str = ""
    temperature: float = DEFAULT_TEMPERATURE
    min_spacing_s: float = MIN_SPACING_S
    max_retries: int = 3
    quota_exhausted: bool = field(default=False, init=False)
    _last_call: float = field(default=0.0, init=False, repr=False)
    _client: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.api_key = self.api_key or os.environ.get("GEMINI_API_KEY")
        if not self.api_key:
            raise LLMError("GEMINI_API_KEY is not set (pass api_key=... or set the env var)")
        self.model = self.model or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL

    def _ensure_client(self) -> None:
        if self._client is not None:
            return
        from google import genai  # lazy: dry runs never need the SDK

        self._client = genai.Client(api_key=self.api_key)

    def _config(self, system: str | None) -> Any:
        from google.genai import types

        kwargs: dict[str, Any] = {
            "temperature": self.temperature,
            "response_mime_type": "application/json",
        }
        if system:
            kwargs["system_instruction"] = system.strip()
        if self.model.startswith("gemini-2.5-flash"):
            # Scoring and tailoring don't need extended reasoning. Turning it
            # off makes calls faster and uses fewer free-tier tokens.
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        return types.GenerateContentConfig(**kwargs)

    # ---- public API --------------------------------------------------------

    def generate_json(self, prompt: str, *, system: str | None = None) -> dict[str, Any]:
        """Send prompt to Gemini, parse the JSON response, return a dict.

        Retries on 429/5xx with backoff. Raises QuotaExhausted when the daily
        free quota is gone, LLMError for anything else that can't be fixed.
        """
        if self.quota_exhausted:
            raise QuotaExhausted("Gemini daily quota already exhausted this run")
        self._ensure_client()
        config = self._config(system)

        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            self._throttle()
            try:
                response = self._client.models.generate_content(model=self.model, contents=prompt, config=config)
            except Exception as e:  # noqa: BLE001
                last_err = e
                if _is_daily_quota(e):
                    self.quota_exhausted = True
                    raise QuotaExhausted(f"Gemini daily quota exhausted: {_short(e)}") from e
                if not _is_retryable(e):
                    raise LLMError(f"Gemini call failed (non-retryable): {_short(e)}") from e
                if attempt < self.max_retries - 1:
                    wait = _retry_wait_secs(e, attempt=attempt)
                    log.warning("gemini retry %d/%d in %.0fs: %s", attempt + 1, self.max_retries, wait, _short(e))
                    time.sleep(wait)
                continue
            return _parse_json(_extract_text(response))
        raise LLMError(f"Gemini call failed after {self.max_retries} attempts: {_short(last_err)}")

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_spacing_s:
            time.sleep(self.min_spacing_s - elapsed)
        self._last_call = time.monotonic()


# ---- helpers ---------------------------------------------------------------


def _short(exc: Exception | None, limit: int = 300) -> str:
    text = " ".join(str(exc or "").split())
    return text[:limit]


def _extract_text(response: Any) -> str:
    """Pull the text payload out of a Gemini response object."""
    text = getattr(response, "text", None)
    if text:
        return str(text)
    try:
        return response.candidates[0].content.parts[0].text  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise LLMError(f"Could not extract text from Gemini response: {e}") from e


def _parse_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        raise LLMError("Gemini returned empty text")
    stripped = _FENCE_RE.sub("", raw).strip()
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as e:
        # Try to pluck out the first {...} block; the model sometimes adds prose.
        start, end = stripped.find("{"), stripped.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(stripped[start : end + 1])
            except json.JSONDecodeError:
                raise LLMError(f"Could not parse Gemini JSON: {e}; text={stripped[:200]!r}") from e
        else:
            raise LLMError(f"Could not parse Gemini JSON: {e}; text={stripped[:200]!r}") from e
    if not isinstance(data, dict):
        raise LLMError(f"Gemini returned non-object JSON: {type(data).__name__}")
    return data


def _status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _is_daily_quota(exc: Exception) -> bool:
    code = _status_code(exc)
    text = str(exc)
    is_429 = code == 429 or (code is None and ("429" in text or "RESOURCE_EXHAUSTED" in text.upper()))
    return is_429 and bool(_DAILY_QUOTA_RE.search(text))


def _retry_wait_secs(exc: Exception, *, attempt: int = 0) -> float:
    """Seconds to wait before the next retry.

    Prefers the delay the API embeds in 429 responses; falls back to
    exponential backoff (2, 4, 8 ...). Capped at MAX_RETRY_WAIT_S.
    """
    s = str(exc)
    for pattern in _RETRY_AFTER_RES:
        m = pattern.search(s)
        if m:
            return min(float(m.group(1)), MAX_RETRY_WAIT_S)
    return min(2 ** (attempt + 1), MAX_RETRY_WAIT_S)


def _is_retryable(exc: Exception) -> bool:
    code = _status_code(exc)
    if code is not None:
        return code in RETRYABLE_CODES
    if isinstance(exc, (ConnectionError, TimeoutError)) or "Timeout" in type(exc).__name__ or "Connect" in type(exc).__name__:
        return True
    s = str(exc).lower()
    return bool(_CODE_IN_TEXT_RE.search(s)) or any(p in s for p in _RETRYABLE_PHRASES)
