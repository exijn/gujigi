"""V2.3 Phase 2: the extended Job detail model (enrichment target fields)."""

import json
from datetime import UTC, datetime

from gujigi.models import (
    CompensationPeriod,
    CompensationType,
    EnrichmentStatus,
    FieldEvidence,
    FieldEvidenceStatus,
    Job,
)


def _minimal_job(**overrides):
    return Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="fixture",
        **overrides,
    )


def test_phase2_fields_default_safely_and_do_not_change_existing_job_shape():
    job = _minimal_job()
    assert job.benefits == []
    assert job.mandatory_qualifications == []
    assert job.preferred_qualifications == []
    assert job.recruitment_process == []
    assert job.field_evidence == {}
    assert job.enrichment_status == EnrichmentStatus.PENDING
    assert job.compensation_type is None
    assert job.internship_conversion is None


def test_legacy_stored_json_without_phase2_keys_loads_with_safe_defaults():
    """All 221 production jobs stored before this phase have JSON blobs with none of the
    new keys. model_validate_json must not raise and must fall back to the same defaults
    a freshly-constructed Job gets, never crash on an old row during a later reload."""
    legacy_payload = {
        "company": "Example",
        "title": "Backend Engineer",
        "url": "https://example.com/jobs/legacy",
        "source": "lever:example",
    }
    job = Job.model_validate_json(json.dumps(legacy_payload))
    assert job.enrichment_status == EnrichmentStatus.PENDING
    assert job.field_evidence == {}
    assert job.benefits == []


def test_field_evidence_is_independent_of_job_level_verification():
    """Job-level original_verified=True must never be read as implying every enriched
    field group is also CONFIRMED -- field_evidence is empty/AWAITING_ENRICHMENT until an
    enrichment pass actually records something for that specific field group."""
    job = _minimal_job(original_verified=True)
    assert job.field_evidence == {}
    assert FieldEvidence().status == FieldEvidenceStatus.AWAITING_ENRICHMENT


def test_compensation_benefits_and_qualifications_round_trip_through_json():
    job = _minimal_job(
        compensation_type=CompensationType.RANGE,
        compensation_min=50_000_000,
        compensation_max=65_000_000,
        compensation_currency="KRW",
        compensation_period=CompensationPeriod.ANNUAL,
        benefits=["4대 보험", "중식 제공"],
        benefits_posting_specific=True,
        mandatory_qualifications=["Kotlin 3년 이상"],
        preferred_qualifications=["Kubernetes 운영 경험"],
        recruitment_process=["서류", "1차 면접", "2차 면접", "처우 협의"],
        field_evidence={
            "compensation": FieldEvidence(
                source_url="https://example.com/jobs/1",
                source_type="VERIFIED_ORIGINAL",
                observed_at=datetime(2026, 12, 18, tzinfo=UTC),
                original_text="연 5,000만원 ~ 6,500만원",
                status=FieldEvidenceStatus.CONFIRMED,
            )
        },
        enrichment_status=EnrichmentStatus.COMPLETE,
    )
    reloaded = Job.model_validate_json(job.model_dump_json())
    assert reloaded.compensation_min == 50_000_000
    assert reloaded.compensation_max == 65_000_000
    assert reloaded.benefits == ["4대 보험", "중식 제공"]
    assert reloaded.mandatory_qualifications == ["Kotlin 3년 이상"]
    assert reloaded.preferred_qualifications == ["Kubernetes 운영 경험"]
    assert reloaded.recruitment_process[0] == "서류"
    assert reloaded.field_evidence["compensation"].status == FieldEvidenceStatus.CONFIRMED
    assert reloaded.field_evidence["compensation"].original_text == "연 5,000만원 ~ 6,500만원"
    assert reloaded.enrichment_status == EnrichmentStatus.COMPLETE


def test_mandatory_and_preferred_qualifications_stay_distinct():
    job = _minimal_job(
        mandatory_qualifications=["컴퓨터공학 전공", "Java 3년 이상"],
        preferred_qualifications=["대규모 트래픽 서비스 경험"],
    )
    assert "대규모 트래픽 서비스 경험" not in job.mandatory_qualifications
    assert "Java 3년 이상" not in job.preferred_qualifications
