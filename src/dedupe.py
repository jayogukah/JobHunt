"""SQLite-backed memory of jobs we have already deep-scored.

Fingerprint = sha256(normalised company + "||" + normalised title).

The apply URL is deliberately left out: Adzuna redirect URLs carry tracking
parameters that change daily, and the same role is often posted once per
city. Including the URL made every Adzuna job look new every day (one ad was
stored 223 times), which wasted the Gemini budget and bloated the database.

A job only counts as "seen" once Gemini has actually scored it. Jobs that
passed the heuristic but missed the per-run LLM cap stay in the queue and
get their turn on a later run.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.models import Job

DEFAULT_DB = Path(__file__).resolve().parent.parent / "db" / "seen.sqlite"
SCHEMA_VERSION = 2
DEFAULT_PRUNE_DAYS = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (
    fingerprint TEXT PRIMARY KEY,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    source      TEXT NOT NULL,
    apply_url   TEXT NOT NULL,
    scored_at   TEXT
);
"""

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_COMPANY_SUFFIXES = {
    "ltd", "limited", "inc", "incorporated", "llc", "llp", "plc", "gmbh", "ag",
    "bv", "nv", "sa", "sas", "srl", "corp", "corporation", "co", "company", "group",
}


def normalise_company(name: str) -> str:
    words = _NON_ALNUM_RE.sub(" ", (name or "").lower()).split()
    while words and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    return " ".join(words)


def normalise_title(title: str) -> str:
    return " ".join(_NON_ALNUM_RE.sub(" ", (title or "").lower()).split())


def fingerprint(job: Job) -> str:
    company = normalise_company(job.company)
    if company:
        payload = f"{company}||{normalise_title(job.title)}"
    else:
        # Without a company name, title alone would merge unrelated ads.
        payload = f"{job.source}||{job.source_id or job.apply_url}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def collapse_duplicates(jobs: list[Job], max_locations_shown: int = 3) -> list[Job]:
    """Merge jobs that share a fingerprint within one run.

    Keeps the copy with the longest description, records the other
    locations in raw["other_locations"], and marks it remote if any copy is.
    Order follows the first occurrence of each fingerprint.
    """
    groups: dict[str, list[Job]] = {}
    for j in jobs:
        groups.setdefault(fingerprint(j), []).append(j)
    out: list[Job] = []
    for group in groups.values():
        if len(group) == 1:
            out.append(group[0])
            continue
        rep = max(group, key=lambda j: len(j.description or ""))
        locations: list[str] = []
        for j in [rep, *group]:
            if j.location and j.location not in locations:
                locations.append(j.location)
        merged = rep.model_copy(deep=True)
        if len(locations) > 1:
            shown = "; ".join(locations[:max_locations_shown])
            extra = len(locations) - max_locations_shown
            merged.location = f"{shown} (+{extra} more)" if extra > 0 else shown
            merged.raw["other_locations"] = locations[1:]
        if any(j.remote for j in group):
            merged.remote = True
        merged.raw["duplicate_count"] = len(group)
        out.append(merged)
    return out


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


class SeenStore:
    """Use as `with SeenStore() as store: ...`."""

    def __init__(self, db_path: Path | str | None = None):
        # Look up DEFAULT_DB at call time so tests can monkeypatch it.
        self._db_path = Path(db_path) if db_path is not None else DEFAULT_DB
        self._conn: sqlite3.Connection | None = None
        self._vacuum = False

    def __enter__(self) -> "SeenStore":
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path))
        self._migrate()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        assert self._conn is not None
        if exc_type is None:
            self._conn.commit()
            if self._vacuum:
                # Reclaim space so the committed file stays small.
                self._conn.execute("VACUUM")
        self._conn.close()
        self._conn = None

    def _migrate(self) -> None:
        assert self._conn is not None
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            # v1 rows used a URL-based fingerprint and did not record whether
            # a job was ever scored, so they cannot be carried over.
            self._conn.execute("DROP TABLE IF EXISTS seen")
            self._vacuum = True
        self._conn.executescript(SCHEMA)
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # --- public API ---------------------------------------------------------

    def scored_recently(self, job: Job, within_days: int = 14) -> bool:
        assert self._conn is not None
        cutoff = (_utcnow() - timedelta(days=within_days)).isoformat()
        row = self._conn.execute(
            "SELECT scored_at FROM seen WHERE fingerprint = ?", (fingerprint(job),)
        ).fetchone()
        return bool(row and row[0] and row[0] >= cutoff)

    def touch(self, job: Job) -> None:
        """Record that we saw this job today. Does not mark it scored."""
        assert self._conn is not None
        now = _utcnow().isoformat()
        self._conn.execute(
            """
            INSERT INTO seen (fingerprint, first_seen, last_seen, source, apply_url, scored_at)
            VALUES (?, ?, ?, ?, ?, NULL)
            ON CONFLICT(fingerprint) DO UPDATE SET
                last_seen = excluded.last_seen,
                apply_url = excluded.apply_url
            """,
            (fingerprint(job), now, now, job.source, job.apply_url),
        )

    def mark_scored(self, job: Job) -> None:
        assert self._conn is not None
        self.touch(job)
        self._conn.execute(
            "UPDATE seen SET scored_at = ? WHERE fingerprint = ?",
            (_utcnow().isoformat(), fingerprint(job)),
        )

    def partition(self, jobs: list[Job], within_days: int = 14) -> tuple[list[Job], list[Job]]:
        """Split jobs into (fresh, skip). Skip = deep-scored within the window.

        Touches every job's last_seen but never marks anything scored; call
        mark_scored() after Gemini returns.
        """
        fresh: list[Job] = []
        skip: list[Job] = []
        for j in jobs:
            (skip if self.scored_recently(j, within_days) else fresh).append(j)
            self.touch(j)
        return fresh, skip

    def prune(self, older_than_days: int = DEFAULT_PRUNE_DAYS) -> int:
        """Delete rows not seen in `older_than_days`. Returns rows removed."""
        assert self._conn is not None
        cutoff = (_utcnow() - timedelta(days=older_than_days)).isoformat()
        cur = self._conn.execute("DELETE FROM seen WHERE last_seen < ?", (cutoff,))
        if cur.rowcount:
            self._vacuum = True
        return cur.rowcount
