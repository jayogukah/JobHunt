"""Tests for the sqlite dedup store and in-run duplicate collapsing."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.dedupe import SeenStore, collapse_duplicates, fingerprint
from src.models import Job


def _job(
    apply_url: str = "https://x.test/abc",
    company: str = "Example",
    title: str = "AI Engineer",
    location: str | None = "Remote",
    description: str = "Do AI things.",
    source: str = "greenhouse",
    source_id: str = "1",
) -> Job:
    return Job(
        source=source,
        source_id=source_id,
        title=title,
        company=company,
        location=location,
        remote=None,
        description=description,
        apply_url=apply_url,
    )


def _backdate(db: Path, column: str, job: Job, days: int) -> None:
    old = (datetime.now(tz=timezone.utc) - timedelta(days=days)).isoformat()
    con = sqlite3.connect(str(db))
    con.execute(f"UPDATE seen SET {column} = ? WHERE fingerprint = ?", (old, fingerprint(job)))
    con.commit()
    con.close()


def test_fingerprint_ignores_tracking_urls_and_company_suffixes():
    a = _job(apply_url="https://adzuna.test/ad/1?se=abc&v=1", company="Opus Recruitment Ltd")
    b = _job(apply_url="https://adzuna.test/ad/1?se=xyz&v=2", company="opus recruitment")
    assert fingerprint(a) == fingerprint(b)
    assert fingerprint(a) != fingerprint(_job(title="LLM Engineer"))


def test_fingerprint_without_company_falls_back_to_source_id():
    a = _job(company="", source_id="1")
    b = _job(company="", source_id="2")
    assert fingerprint(a) != fingerprint(b)


def test_seen_but_unscored_job_stays_fresh(tmp_path: Path):
    """The old store hid every fetched job for 14 days, so jobs past the
    Gemini cap were never scored. Seen-but-unscored must stay in the queue."""
    db = tmp_path / "seen.sqlite"
    with SeenStore(db) as store:
        store.partition([_job()])
    with SeenStore(db) as store:
        fresh, skip = store.partition([_job()])
    assert len(fresh) == 1 and skip == []


def test_scored_job_is_skipped(tmp_path: Path):
    db = tmp_path / "seen.sqlite"
    with SeenStore(db) as store:
        store.partition([_job()])
        store.mark_scored(_job())
    with SeenStore(db) as store:
        fresh, skip = store.partition([_job(apply_url="https://x.test/new-tracking-param")])
    assert fresh == [] and len(skip) == 1


def test_scored_outside_window_is_fresh_again(tmp_path: Path):
    db = tmp_path / "seen.sqlite"
    j = _job()
    with SeenStore(db) as store:
        store.mark_scored(j)
    _backdate(db, "scored_at", j, days=20)
    with SeenStore(db) as store:
        fresh, skip = store.partition([j], within_days=14)
    assert len(fresh) == 1 and skip == []


def test_prune_removes_old_rows(tmp_path: Path):
    db = tmp_path / "seen.sqlite"
    old, new = _job(title="Old Role"), _job(title="New Role")
    with SeenStore(db) as store:
        store.partition([old, new])
    _backdate(db, "last_seen", old, days=90)
    with SeenStore(db) as store:
        assert store.prune(60) == 1
    con = sqlite3.connect(str(db))
    assert con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 1
    con.close()


def test_v1_database_is_migrated(tmp_path: Path):
    db = tmp_path / "seen.sqlite"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE seen (fingerprint TEXT PRIMARY KEY, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,"
        " source TEXT NOT NULL, apply_url TEXT NOT NULL, description_hash TEXT NOT NULL)"
    )
    con.execute("INSERT INTO seen VALUES ('x','2026-01-01','2026-01-01','adzuna','u','h')")
    con.commit()
    con.close()
    with SeenStore(db) as store:
        fresh, _ = store.partition([_job()])
    assert len(fresh) == 1
    con = sqlite3.connect(str(db))
    cols = [r[1] for r in con.execute("PRAGMA table_info(seen)")]
    assert "scored_at" in cols and "description_hash" not in cols
    assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    con.close()


def test_collapse_duplicates_merges_locations():
    jobs = [
        _job(location="Paris", description="short", apply_url="u1", source_id="1"),
        _job(location="London", description="a much longer description", apply_url="u2", source_id="2"),
        _job(location="Paris", description="short", apply_url="u3", source_id="3"),
        _job(title="Different Role", location="Berlin"),
    ]
    out = collapse_duplicates(jobs)
    assert len(out) == 2
    merged = out[0]
    assert merged.description == "a much longer description"
    assert "London" in merged.location and "Paris" in merged.location
    assert merged.raw["duplicate_count"] == 3
    assert out[1].title == "Different Role"


def test_collapse_duplicates_caps_location_list():
    jobs = [_job(location=f"City {i}", source_id=str(i)) for i in range(6)]
    out = collapse_duplicates(jobs)
    assert len(out) == 1
    assert out[0].location.endswith("(+3 more)")
