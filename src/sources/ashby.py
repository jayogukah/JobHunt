"""Ashby job board API (unauthenticated).

Docs: https://developers.ashbyhq.com/reference/jobpostinglist
Endpoint: https://api.ashbyhq.com/posting-api/job-board/{org}?includeCompensation=true
"""

from __future__ import annotations

from typing import Any

from src.models import Job
from src.normalize import clean_html, detect_remote, parse_ts, short_location

from .base import fetch_many, http_get_json

NAME = "ashby"
BASE = "https://api.ashbyhq.com/posting-api/job-board/{org}"


def fetch_board(org: str) -> list[Job]:
    data = http_get_json(BASE.format(org=org), params={"includeCompensation": "true"})
    postings = data.get("jobs") or data.get("jobPostings") or []
    out: list[Job] = []
    for p in postings:
        try:
            job = _to_job(org, p)
        except Exception:
            continue
        if job.title and job.apply_url:
            out.append(job)
    return out


def fetch(targets: list[str], search: dict[str, Any]) -> list[Job]:  # noqa: ARG001
    return fetch_many(targets, fetch_board, NAME)


def _to_job(org: str, p: dict[str, Any]) -> Job:
    raw_loc = p.get("location")
    location_name = p.get("locationName") or (raw_loc.get("name") if isinstance(raw_loc, dict) else raw_loc)
    description = clean_html(p.get("descriptionHtml") or p.get("description") or "")
    secondary = p.get("secondaryLocations") or []
    sec_names = [s.get("locationName") or s.get("name") for s in secondary if isinstance(s, dict)]
    loc = short_location([location_name, *sec_names[:1]])
    remote_flag = p.get("isRemote")
    if remote_flag is None:
        remote_flag = detect_remote(loc, description)

    return Job(
        source=NAME,
        source_id=str(p.get("id") or p.get("jobId") or ""),
        title=(p.get("title") or "").strip(),
        # teamName is the department (e.g. "Applied AI"), not the employer.
        company=org,
        location=loc,
        remote=remote_flag,
        description=description,
        apply_url=p.get("jobUrl") or p.get("applyUrl") or "",
        posted_at=parse_ts(p.get("publishedAt") or p.get("updatedAt")),
        raw={"org": org, "employmentType": p.get("employmentType"), "department": p.get("departmentName"), "team": p.get("teamName")},
    )
