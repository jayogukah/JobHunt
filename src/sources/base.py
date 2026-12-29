"""Shared HTTP helpers and per-target fan-out for sources."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Iterable

import httpx

from src.models import Job

log = logging.getLogger("jobhunt.sources")

DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
DEFAULT_HEADERS = {
    "User-Agent": "JobHunt/0.1 (personal job discovery)",
    "Accept": "application/json, text/xml, */*",
}

# Status codes worth retrying. A 404 means a wrong slug and will not fix
# itself, so retrying it only burns time (and, for metered APIs, quota).
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

# Query parameters that carry credentials. Error strings from httpx include
# the full URL, and those strings end up in the public brief / meta.json.
_SECRET_PARAM_RE = re.compile(r"(?i)\b(app_key|app_id|api_key|apikey|key|token|access_token)=[^&\s'\"]+")


def redact(text: str) -> str:
    return _SECRET_PARAM_RE.sub(lambda m: f"{m.group(1)}=REDACTED", text or "")


class FetchError(RuntimeError):
    """HTTP failure with a short, redacted, single-line message."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class JobList(list):
    """A list of jobs that also carries non-fatal warnings (e.g. one bad slug
    out of ten). Behaves like a plain list everywhere else.
    """

    def __init__(self, jobs: Iterable[Job] = (), warnings: list[str] | None = None):
        super().__init__(jobs)
        self.warnings: list[str] = list(warnings or [])


def _describe(exc: Exception) -> tuple[str, int | None]:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return f"HTTP {code} {exc.response.reason_phrase}", code
    return f"{type(exc).__name__}: {exc}".splitlines()[0], None


def _get(url: str, params: dict[str, Any] | None, retries: int, parse: Callable[[httpx.Response], Any]) -> Any:
    last_msg, last_code = "no attempt made", None
    for attempt in range(retries):
        try:
            with httpx.Client(timeout=DEFAULT_TIMEOUT, headers=DEFAULT_HEADERS, follow_redirects=True) as c:
                r = c.get(url, params=params)
                r.raise_for_status()
                return parse(r)
        except (httpx.HTTPError, ValueError) as e:
            last_msg, last_code = _describe(e)
            if last_code is not None and last_code not in RETRYABLE_STATUS:
                break
            if attempt < retries - 1:
                time.sleep(0.5 * (2 ** attempt))
    raise FetchError(redact(f"GET {url}: {last_msg}"), status=last_code)


def http_get_json(url: str, params: dict[str, Any] | None = None, retries: int = 3) -> Any:
    return _get(url, params, retries, lambda r: r.json())


def http_get_text(url: str, params: dict[str, Any] | None = None, retries: int = 3) -> str:
    return _get(url, params, retries, lambda r: r.text)


def fetch_many(targets: Iterable[str], fetch_one: Callable[[str], list[Job]], label: str) -> JobList:
    """Run fetch_one for every target, isolating failures.

    One bad slug (renamed company, moved ATS) must not throw away every other
    company in the same source. Failures become warnings. If every target
    fails, raise so the source is reported as failed.
    """
    targets = list(targets)
    out = JobList()
    for t in targets:
        try:
            out.extend(fetch_one(t))
        except Exception as e:  # noqa: BLE001
            msg = redact(str(e)).splitlines()[0] if str(e) else type(e).__name__
            out.warnings.append(f"{label} {t!r}: {msg}")
            log.warning("source target failed: %s %s: %s", label, t, msg)
    if targets and len(out.warnings) == len(targets):
        raise FetchError(f"all {len(targets)} targets failed; first: {out.warnings[0]}")
    return out
