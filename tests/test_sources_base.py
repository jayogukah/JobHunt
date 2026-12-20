"""Tests for per-target isolation, retries and secret redaction."""

from __future__ import annotations

import httpx
import pytest

from src.sources import adzuna, base, greenhouse
from src.sources.base import FetchError, JobList, fetch_many, redact


def test_one_bad_slug_does_not_sink_the_source(monkeypatch):
    def fake(url, params=None):
        if "/deel/" in url:
            raise FetchError("GET .../deel/jobs: HTTP 404 Not Found", status=404)
        return {"jobs": [{"id": 1, "title": "AI Engineer", "absolute_url": f"{url}/1", "content": "x"}]}

    monkeypatch.setattr(greenhouse, "http_get_json", fake)
    jobs = greenhouse.fetch(["stripe", "deel", "monzo"], {})
    assert len(jobs) == 2
    assert len(jobs.warnings) == 1 and "deel" in jobs.warnings[0]


def test_all_targets_failing_raises():
    def boom(t):
        raise FetchError("HTTP 404")

    with pytest.raises(FetchError):
        fetch_many(["a", "b"], boom, "x")


def test_joblist_behaves_like_list():
    jl = JobList([1, 2], warnings=["w"])
    assert jl == [1, 2] and jl.warnings == ["w"]


def test_redact_hides_credentials():
    text = "GET https://api.adzuna.com/x?app_id=abc123&app_key=SECRET&what=ai"
    out = redact(text)
    assert "SECRET" not in out and "abc123" not in out and "what=ai" in out


def test_404_is_not_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(base.httpx, "Client", lambda **kw: real_client(transport=transport, **kw))
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    with pytest.raises(FetchError) as ei:
        base.http_get_json("https://example.test/jobs?app_key=SECRET")
    assert calls["n"] == 1
    assert ei.value.status == 404
    assert "SECRET" not in str(ei.value)


def test_503_is_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(base.httpx, "Client", lambda **kw: real_client(transport=transport, **kw))
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    assert base.http_get_json("https://example.test/jobs") == {"ok": True}
    assert calls["n"] == 3


# ---- Adzuna budget ---------------------------------------------------------


def test_adzuna_plan_respects_budget_and_rotates():
    countries, keywords = ["gb", "de", "us"], ["a", "b", "c", "d"]  # 12 pairs
    day1 = adzuna.plan_calls(countries, keywords, budget=5, day_index=0)
    day2 = adzuna.plan_calls(countries, keywords, budget=5, day_index=1)
    day3 = adzuna.plan_calls(countries, keywords, budget=5, day_index=2)
    assert len(day1) == len(day2) == 5
    assert set(day1).isdisjoint(day2)
    assert set(day1) | set(day2) | set(day3) == {(c, k) for c in countries for k in keywords}


def test_adzuna_plan_small_list_uses_all():
    assert len(adzuna.plan_calls(["gb"], ["a", "b"], budget=20, day_index=7)) == 2


def test_adzuna_stops_on_quota_error(monkeypatch):
    monkeypatch.setenv("ADZUNA_APP_ID", "x")
    monkeypatch.setenv("ADZUNA_APP_KEY", "y")
    calls = {"n": 0}

    def fake(url, params=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"results": [{"id": 1, "title": "AI Engineer", "redirect_url": "u", "company": {"display_name": "Co"}}]}
        raise FetchError("HTTP 429 Too Many Requests", status=429)

    monkeypatch.setattr(adzuna, "http_get_json", fake)
    search = {"adzuna_countries": ["gb", "us"], "keywords": ["a", "b", "c"], "adzuna": {"max_calls_per_run": 6}}
    jobs = adzuna.fetch([], search)
    assert calls["n"] == 2  # stopped right after the 429
    assert len(jobs) == 1
    assert any("stopped early" in w for w in jobs.warnings)


def test_adzuna_currency_is_a_currency_code():
    job = adzuna._to_job({"id": 1, "title": "t", "redirect_url": "u", "salary_min": 50000}, "gb")
    assert job.currency == "GBP"
    no_salary = adzuna._to_job({"id": 2, "title": "t", "redirect_url": "u"}, "gb")
    assert no_salary.currency is None
