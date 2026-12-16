from datetime import UTC, datetime

import pytest

from gujigi.jsonld import job_postings, normalize_job_posting
from gujigi.models import MatchState, RecruitmentStatus
from gujigi.policy import assess_qualification, disqualified


def test_jsonld_arrays_and_graphs():
    html = """<script type="application/ld+json">
    {"@graph":[{"@type":"Organization","name":"A"},
    {"@type":"JobPosting","title":"Backend Engineer","hiringOrganization":{"name":"A"}}]}
    </script><script type="application/ld+json">
    [{"@type":["Thing","JobPosting"],"title":"DevOps Engineer"}]
    </script>"""
    assert [item["title"] for item in job_postings(html)] == ["Backend Engineer", "DevOps Engineer"]


def test_jsonld_malformed_and_oversized_inputs():
    assert job_postings('<script type="application/ld+json">{bad}</script>') == []
    with pytest.raises(ValueError, match="limit"):
        job_postings("x" * 101, max_html=100)


def test_job_posting_normalization_keeps_unknown_status_and_degree_evidence():
    page = "https://example.com/jobs/12"
    data = {
        "@type": "JobPosting",
        "title": "Junior Backend Engineer",
        "url": page,
        "hiringOrganization": {"name": "Example"},
        "description": "<p>Build Python APIs.</p>",
        "jobLocation": {"address": {"addressLocality": "Seoul", "addressCountry": "KR"}},
        "employmentType": "FULL_TIME",
        "educationRequirements": {"credentialCategory": "Bachelor's degree"},
    }
    job = normalize_job_posting(
        data, page_url=page, source="official:example", verified_at=datetime.now(UTC)
    )
    assert job.status == RecruitmentStatus.UNKNOWN
    assert job.company == "Example"
    assert not disqualified(job)[0]
    assert assess_qualification(job).education == MatchState.MISMATCH
    data["url"] = "https://attacker.example/jobs/12"
    with pytest.raises(ValueError, match="differs"):
        normalize_job_posting(
            data, page_url=page, source="official:example", verified_at=datetime.now(UTC)
        )
