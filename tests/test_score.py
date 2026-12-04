"""Tests for the heuristic prefilter."""

from src.models import Job
from src.score import score


def _job(title: str, description: str = "", location: str | None = "Remote", remote: bool | None = True) -> Job:
    return Job(
        source="test",
        source_id="1",
        title=title,
        company="Example Co",
        location=location,
        remote=remote,
        description=description,
        apply_url="https://example.com/jobs/1",
    )


SEARCH = {
    "keywords": ["AI automation engineer", "RPA engineer", "LLM engineer"],
    "locations": ["United Kingdom", "Germany", "Remote"],
    "remote_ok": True,
    "visa_sponsorship_required": True,
    "exclude_keywords": ["intern", "entry level"],
}
CTX = {"current_country": "Nigeria", "needs_sponsorship": True, "seniority": "senior"}


def test_strong_match_scores_high():
    j = _job(
        "Senior AI Automation Engineer",
        description="We offer visa sponsorship and relocation support for the right candidate. Python, LLMs.",
        location="Remote - EU",
        remote=True,
    )
    s = score(j, SEARCH, CTX)
    assert s.score > 0.8
    assert s.location_match is True
    assert s.sponsorship_signal == "positive"
    assert s.seniority_match is True
    assert s.keyword_hits  # at least one hit


def test_excluded_keyword_zeroes_out():
    j = _job("Automation Engineer Internship", description="Great entry level role.")
    s = score(j, SEARCH, CTX)
    assert s.score == 0.0
    assert s.excluded_by in {"intern", "entry level"}


def test_negative_sponsorship_penalizes():
    j = _job(
        "Senior LLM Engineer",
        description="Must have the right to work in the United States. No sponsorship offered.",
        location="New York, NY",
        remote=False,
    )
    s = score(j, SEARCH, CTX)
    assert s.sponsorship_signal == "negative"
    # Not in Nigeria, so sponsorship score is 0 and total drops accordingly.
    assert s.score < 0.7


def test_seniority_mismatch_penalized():
    j = _job(
        "Junior Automation Engineer",
        description="We sponsor visas. Python.",
        location="London, UK",
        remote=False,
    )
    s = score(j, SEARCH, CTX)
    assert s.seniority_match is False
    # Seniority score floors at 0.1 for junior when candidate is senior.
    # Total stays below the strong-match threshold.
    assert s.score < 0.7


def test_unknown_sponsorship_neutral():
    j = _job(
        "Senior Automation Engineer",
        description="Come build with us. Python, Power Automate.",
        location="Berlin, Germany",
        remote=False,
    )
    s = score(j, SEARCH, CTX)
    assert s.sponsorship_signal == "unknown"
    # Still passes the default min_heuristic_score of 0.4.
    assert s.score >= 0.4


# ---- regressions for word-boundary and sponsorship matching ----------------


def test_intern_does_not_match_international():
    j = _job("Senior LLM Engineer", description="Join our international team building internal tools.")
    s = score(j, SEARCH, CTX)
    assert s.excluded_by is None
    assert s.score > 0.4


def test_sponsorship_refusals_are_negative_and_dropped():
    for desc in (
        "Visa sponsorship is not available for this role.",
        "We cannot sponsor visas at this time.",
        "Unfortunately we are unable to offer visa sponsorship.",
        "Applicants must already have the right to work in the UK.",
    ):
        j = _job("Senior LLM Engineer", description=desc, location="London, UK", remote=False)
        s = score(j, SEARCH, CTX)
        assert s.sponsorship_signal == "negative", desc
        assert s.score == 0.0 and s.excluded_by == "explicit no sponsorship", desc


def test_refusal_kept_when_drop_disabled():
    j = _job("Senior LLM Engineer", description="We do not sponsor visas.", location="London, UK", remote=False)
    s = score(j, {**SEARCH, "drop_explicit_no_sponsorship": False}, CTX)
    assert s.sponsorship_signal == "negative" and s.excluded_by is None and s.score > 0


def test_visa_the_company_is_not_a_sponsorship_signal():
    j = _job("Senior RPA Engineer", description="Integrate Visa and Mastercard payment rails.")
    assert score(j, SEARCH, CTX).sponsorship_signal == "unknown"


def test_leader_and_staffing_are_not_seniority_terms():
    j = _job("RPA Engineer", description="Staffing partner for a market leader.")
    s = score(j, SEARCH, CTX)
    assert s.seniority_match is False


def test_keyword_matches_plural_and_ing_forms():
    j = _job("Senior Engineer", description="We are hiring LLM engineers for our platform.")
    assert "LLM engineer" in score(j, SEARCH, CTX).keyword_hits
