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
    merge_job_for_persistence,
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


def test_merge_preserves_enrichment_fields_a_sparser_rediscovery_leaves_empty():
    """V2.3 Phase 4: a plain ATS re-crawl's freshly-built Job knows nothing about
    enrichment fields at all -- it must never silently erase what Phase 3 previously
    confirmed just because its own copy of those fields is empty/default."""
    previous = _minimal_job(
        benefits=["4대 보험"],
        mandatory_qualifications=["Kotlin 3년 이상"],
        recruitment_process=["서류", "면접"],
        compensation_type=CompensationType.FIXED,
        compensation_min=50_000_000,
        enrichment_status=EnrichmentStatus.COMPLETE,
        field_evidence={
            "benefits": FieldEvidence(status=FieldEvidenceStatus.CONFIRMED),
        },
    )
    incoming = _minimal_job(status="OPEN")  # freshly rediscovered, no enrichment fields at all
    merged = merge_job_for_persistence(previous, incoming)
    assert merged.benefits == ["4대 보험"]
    assert merged.mandatory_qualifications == ["Kotlin 3년 이상"]
    assert merged.recruitment_process == ["서류", "면접"]
    assert merged.compensation_type == CompensationType.FIXED
    assert merged.compensation_min == 50_000_000
    assert merged.enrichment_status == EnrichmentStatus.COMPLETE
    assert merged.field_evidence["benefits"].status == FieldEvidenceStatus.CONFIRMED


def test_merge_lets_incoming_values_win_when_actually_present():
    previous = _minimal_job(benefits=["이전 복지"])
    incoming = _minimal_job(benefits=["갱신된 복지"])
    merged = merge_job_for_persistence(previous, incoming)
    assert merged.benefits == ["갱신된 복지"]


def test_merge_records_conflict_instead_of_silently_picking_a_value():
    """Both sides have a different non-empty value and neither is CONFIRMED -- this must
    be recorded as a genuine conflict, not silently resolved either way."""
    previous = _minimal_job(
        compensation_min=50_000_000,
        field_evidence={"compensation_min": FieldEvidence(status=FieldEvidenceStatus.NOT_VERIFIED)},
    )
    incoming = _minimal_job(compensation_min=70_000_000)
    merged = merge_job_for_persistence(previous, incoming)
    assert merged.compensation_min == 70_000_000  # incoming wins the value...
    assert (
        merged.field_evidence["compensation_min"].status == FieldEvidenceStatus.CONFLICTING
    )  # ...but the conflict is recorded, not hidden


def test_merge_does_not_flag_a_conflict_when_old_value_was_confirmed_and_matches_logic():
    """A CONFIRMED field (deterministic extraction from original evidence) is never
    second-guessed into a conflict just because a later pass produced a different number
    with no stronger evidence of its own."""
    previous = _minimal_job(
        compensation_min=50_000_000,
        field_evidence={"compensation_min": FieldEvidence(status=FieldEvidenceStatus.CONFIRMED)},
    )
    incoming = _minimal_job(compensation_min=70_000_000)
    merged = merge_job_for_persistence(previous, incoming)
    assert merged.compensation_min == 70_000_000
    assert merged.field_evidence["compensation_min"].status == FieldEvidenceStatus.CONFIRMED


def test_merge_never_touches_fields_outside_the_preserved_enrichment_set():
    """recommendation_grade/mismatches/personalization_note are intentionally recomputed
    fresh on every collection pass and must always take the incoming value, never the
    stale previous one."""
    previous = _minimal_job(personalization_note="예전 메모")
    incoming = _minimal_job(personalization_note=None)
    merged = merge_job_for_persistence(previous, incoming)
    assert merged.personalization_note is None
