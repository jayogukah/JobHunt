"""Tests for the Gemini wrapper. We never hit the network: a fake client
stands in for google-genai and we exercise parse / retry / quota logic.
"""

from __future__ import annotations

import pytest

from src import llm
from src.llm import GeminiClient, LLMError, QuotaExhausted, _is_retryable, _parse_json


class _FakeResponse:
    def __init__(self, text: str):
        self.text = text


class _APIError(Exception):
    """Mimics google.genai.errors.APIError, which carries an int .code."""

    def __init__(self, code: int, message: str):
        super().__init__(f"{code} {message}")
        self.code = code


class _FakeModels:
    def __init__(self, responses: list):
        self.responses = list(responses)
        self.calls = 0
        self.last_kwargs: dict = {}

    def generate_content(self, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        payload = self.responses.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return _FakeResponse(payload)


class _FakeClient:
    def __init__(self, responses: list):
        self.models = _FakeModels(responses)


def _client_with(responses: list, **kwargs) -> tuple[GeminiClient, _FakeModels]:
    c = GeminiClient(api_key="test", min_spacing_s=0.0, **kwargs)
    c._client = _FakeClient(responses)
    return c, c._client.models


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)


def test_parse_json_strips_fences():
    assert _parse_json("```json\n{\"a\": 1}\n```") == {"a": 1}
    assert _parse_json('{"a": 2}') == {"a": 2}


def test_parse_json_handles_surrounding_prose():
    text = "Here you go:\n```json\n{\"score\": 0.8}\n```\nHope that helps!"
    assert _parse_json(text) == {"score": 0.8}


def test_parse_json_raises_on_garbage():
    with pytest.raises(LLMError):
        _parse_json("not json at all, sorry")


def test_generate_json_happy_path_sends_system_and_json_mode():
    c, models = _client_with(['{"fit_score": 0.9}'])
    assert c.generate_json("hi", system="be brief") == {"fit_score": 0.9}
    cfg = models.last_kwargs["config"]
    assert models.last_kwargs["model"] == "gemini-2.5-flash"
    assert cfg.system_instruction == "be brief"
    assert cfg.response_mime_type == "application/json"
    assert cfg.thinking_config.thinking_budget == 0


def test_model_override_from_env(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-other")
    c, _ = _client_with([])
    assert c.model == "gemini-other"


def test_generate_json_retries_on_429_per_minute():
    c, models = _client_with([_APIError(429, "RESOURCE_EXHAUSTED per minute"), '{"fit_score": 0.5}'])
    assert c.generate_json("hi") == {"fit_score": 0.5}
    assert models.calls == 2


def test_daily_quota_stops_immediately_and_stays_stopped():
    err = _APIError(429, "RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    c, models = _client_with([err, '{"x": 1}'])
    with pytest.raises(QuotaExhausted):
        c.generate_json("hi")
    assert models.calls == 1
    assert c.quota_exhausted
    with pytest.raises(QuotaExhausted):
        c.generate_json("again")
    assert models.calls == 1  # no further API calls


def test_generate_json_gives_up_after_max_retries():
    c, models = _client_with([_APIError(503, "unavailable")] * 5, max_retries=3)
    with pytest.raises(LLMError):
        c.generate_json("hi")
    assert models.calls == 3


def test_generate_json_no_retry_on_non_retryable():
    c, models = _client_with([_APIError(400, "bad request: prompt violates policy")])
    with pytest.raises(LLMError):
        c.generate_json("hi")
    assert models.calls == 1


def test_retryable_ignores_incidental_numbers():
    # Old matcher retried anything whose message contained "500".
    assert not _is_retryable(ValueError("budget of 1500 tokens exceeded"))
    assert _is_retryable(RuntimeError("503 Service Unavailable"))
    assert _is_retryable(TimeoutError("read timed out"))


def test_missing_api_key_raises(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(LLMError):
        GeminiClient()
