"""Adzuna search API. Free developer tier, so calls are capped per run.

Docs: https://developer.adzuna.com/docs/search
Endpoint: https://api.adzuna.com/v1/api/jobs/{country}/search/{page}
Env vars: ADZUNA_APP_ID, ADZUNA_APP_KEY
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Any

from src.models import Job
from src.normalize import clean_html, detect_remote, parse_ts

from .base import FetchError, JobList, http_get_json

log = logging.getLogger("jobhunt.adzuna")

NAME = "adzuna"
BASE = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"


def fetch_country_keyword(country: str, keyword: str, page: int = 1, limit: int = 50) -> list[Job]:
    app_id = os.environ.get("ADZUNA_APP_ID")
    app_key = os.environ.get("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        raise RuntimeError("Adzuna: ADZUNA_APP_ID / ADZUNA_APP_KEY are not set")
    params = {
        "app_id": app_id,
        "app_key": app_key,
        "results_per_page": str(limit),
        "what": keyword,
        "content-type": "application/json",
    }
    data = http_get_json(BASE.format(country=country, page=page), params=params)
    results = data.get("results") or []
    out: list[Job] = []
    for r in results:
        try:
            job = _to_job(r, country)
        except Exception:
            continue
        if job.title and job.apply_url:
            out.append(job)
    return out


# Adzuna does not publish free-tier numbers in its docs; third-party write-ups
# put it around 1,000 calls a month. 20 calls a day is ~620 a month, which
# leaves headroom for manual runs. Override with search.yaml adzuna.max_calls_per_run.
DEFAULT_MAX_CALLS_PER_RUN = 20

# Status codes that mean "stop calling Adzuna for this run": bad credentials
# or quota exhausted. Retrying either just burns more quota.
_STOP_STATUS = {401, 403, 429}

CURRENCY_BY_COUNTRY = {
    "gb": "GBP", "us": "USD", "ca": "CAD", "au": "AUD", "nz": "NZD", "in": "INR",
    "sg": "SGD", "za": "ZAR", "br": "BRL", "mx": "MXN", "pl": "PLN", "ch": "CHF",
    "de": "EUR", "nl": "EUR", "ie": "EUR", "fr": "EUR", "es": "EUR", "it": "EUR",
    "at": "EUR", "be": "EUR",
}


def plan_calls(countries: list[str], keywords: list[str], budget: int, day_index: int) -> list[tuple[str, str]]:
    """Pick which (country, keyword) pairs to query today.

    With more pairs than budget, rotate a window through the full list by
    day so every pair is covered every few days without exceeding the cap.
    """
    pairs = [(c, k) for k in keywords for c in countries]
    if not pairs or budget <= 0:
        return []
    if budget >= len(pairs):
        return pairs
    start = (day_index * budget) % len(pairs)
    return [pairs[(start + i) % len(pairs)] for i in range(budget)]


def fetch(targets: list[str], search: dict[str, Any]) -> list[Job]:  # noqa: ARG001
    """Targets ignored; we use the country and keyword lists from search.yaml."""
    countries = search.get("adzuna_countries") or []
    keywords = search.get("keywords") or []
    cfg = search.get("adzuna") or {}
    budget = int(cfg.get("max_calls_per_run", DEFAULT_MAX_CALLS_PER_RUN))
    plan = plan_calls(countries, keywords, budget, date.today().toordinal())
    out = JobList()
    if not plan:
        return out
    failures = 0
    for country, kw in plan:
        try:
            out.extend(fetch_country_keyword(country, kw, page=1, limit=50))
        except FetchError as e:
            failures += 1
            out.warnings.append(f"adzuna {country}/{kw!r}: {e}")
            if e.status in _STOP_STATUS:
                out.warnings.append(f"adzuna: stopped early after HTTP {e.status} (quota or credentials)")
                break
    if failures and not out:
        raise FetchError(f"adzuna: all calls failed; first: {out.warnings[0]}")
    log.info("adzuna planned_calls=%d budget=%d failures=%d", len(plan), budget, failures)
    return out


def _to_job(r: dict[str, Any], country: str) -> Job:
    loc_area = ", ".join((r.get("location") or {}).get("area") or [])
    description = clean_html(r.get("description") or "")
    company = ((r.get("company") or {}).get("display_name") or "").strip()
    return Job(
        source=NAME,
        source_id=str(r.get("id") or r.get("redirect_url") or ""),
        title=(r.get("title") or "").strip(),
        company=company,
        location=loc_area or None,
        remote=detect_remote(loc_area, description),
        description=description,
        apply_url=r.get("redirect_url") or "",
        posted_at=parse_ts(r.get("created")),
        salary_min=_as_float(r.get("salary_min")),
        salary_max=_as_float(r.get("salary_max")),
        currency=CURRENCY_BY_COUNTRY.get(country.lower()) if (r.get("salary_min") or r.get("salary_max")) else None,
        raw={"country": country, "category": (r.get("category") or {}).get("label"), "contract_type": r.get("contract_type")},
    )


def _as_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None
