"""V2.3 Phase 3: the single-job enrichment engine."""

import asyncio

import pytest

from gujigi.codex_worker import Enrichment
from gujigi.enrichment import (
    apply_deterministic_extraction,
    enrich_job,
    extract_structured_fields_from_evidence,
    merge_enrichment_into_job,
    validate_enrichment_identity,
)
from gujigi.models import (
    CompensationType,
    EnrichmentStatus,
    EvidenceState,
    FieldEvidenceStatus,
    Job,
    needs_enrichment,
)
from gujigi.worker_spool import Request, Result, publish, spool_paths


def _job(**overrides) -> Job:
    defaults = {
        "company": "Example",
        "title": "Backend Engineer",
        "url": "https://careers.example.com/jobs/1",
        "source": "greenhouse:example",
        "evidence_state": EvidenceState.VERIFIED_ORIGINAL,
    }
    return Job(**{**defaults, **overrides})


def test_deterministic_extraction_finds_benefits_and_process_sections():
    job = _job(
        evidence=[
            "복리후생\n• 4대 보험\n• 중식 제공\n• 리프레시 휴가\n\n전형 절차\n서류 > 1차 면접 > 2차 면접 > 처우 협의"
        ]
    )
    found = extract_structured_fields_from_evidence(job)
    assert found["benefits"] == ["4대 보험", "중식 제공", "리프레시 휴가"]
    assert found["recruitment_process"] == ["서류", "1차 면접", "2차 면접", "처우 협의"]


def test_deterministic_extraction_parses_salary_range_in_man_won():
    job = _job(evidence=["연봉 5,000만원 ~ 6,500만원 (경력에 따라 협의)"])
    found = extract_structured_fields_from_evidence(job)
    assert found["compensation_type"] == CompensationType.RANGE
    assert found["compensation_min"] == 50_000_000
    assert found["compensation_max"] == 65_000_000
    assert found["compensation_currency"] == "KRW"


def test_deterministic_extraction_never_overwrites_existing_salary():
    """Priority order: already-collected/original data always outranks a fresh regex
    match over the same stored text."""
    job = _job(salary="면접 후 협의", evidence=["연봉 5,000만원 ~ 6,500만원"])
    updated = apply_deterministic_extraction(job)
    assert updated.salary == "면접 후 협의"
    assert updated.compensation_min is None


def test_deterministic_extraction_stamps_confirmed_field_evidence():
    job = _job(evidence=["복리후생\n• 4대 보험\n\n전형 절차\n서류 > 면접"])
    updated = apply_deterministic_extraction(job)
    assert updated.field_evidence["benefits"].status == FieldEvidenceStatus.CONFIRMED
    assert updated.field_evidence["benefits"].source_type == "DETERMINISTIC_EXTRACTION"
    # Job-level verification state is untouched by field-level provenance bookkeeping.
    assert updated.original_verified is False


def test_deterministic_extraction_is_a_noop_when_nothing_is_found():
    job = _job(evidence=["일반적인 회사 소개 문구입니다."])
    assert apply_deterministic_extraction(job) == job


def test_needs_enrichment_false_for_blocked_or_unverified_evidence_state():
    assert needs_enrichment(_job(evidence_state=EvidenceState.UNVERIFIED)) is False
    assert needs_enrichment(_job(evidence_state=EvidenceState.INVALID)) is False


def test_needs_enrichment_still_true_for_a_job_stuck_running_from_a_crash():
    """Safe interrupted-task recovery: a job left in RUNNING by a crashed previous
    attempt (set before a terminal status could be written) must still be picked back up,
    never silently treated as if it no longer needs enrichment."""
    job = _job(enrichment_status=EnrichmentStatus.RUNNING)
    assert needs_enrichment(job) is True


def test_needs_enrichment_false_once_all_target_fields_are_present():
    job = _job(
        salary="연 5,000만원",
        benefits=["4대 보험"],
        mandatory_qualifications=["Kotlin"],
        recruitment_process=["서류", "면접"],
    )
    assert needs_enrichment(job) is False


def test_validate_enrichment_identity_requires_exact_company_and_title_match():
    job = _job()
    matching = Enrichment(matched=True, company="Example", title="Backend Engineer")
    mismatched_company = Enrichment(matched=True, company="Other Co", title="Backend Engineer")
    unmatched = Enrichment(matched=False, company="Example", title="Backend Engineer")
    assert validate_enrichment_identity(job, matching) is True
    assert validate_enrichment_identity(job, mismatched_company) is False
    assert validate_enrichment_identity(job, unmatched) is False


def test_validate_enrichment_identity_is_whitespace_and_case_insensitive():
    job = _job(company="Example  Corp", title="Backend  Engineer")
    enrichment = Enrichment(matched=True, company="example corp", title="backend engineer")
    assert validate_enrichment_identity(job, enrichment) is True


def test_merge_enrichment_never_overwrites_existing_job_fields():
    job = _job(salary="면접 후 협의", benefits=["기존 복지"])
    enrichment = Enrichment(
        matched=True,
        company="Example",
        title="Backend Engineer",
        salary_text="연 5,000만원",
        benefits=["다른 복지"],
        work_arrangement="하이브리드",
    )
    merged = merge_enrichment_into_job(job, enrichment, source_url=str(job.url))
    assert merged.salary == "면접 후 협의"
    assert merged.benefits == ["기존 복지"]
    assert merged.work_arrangement == "하이브리드"
    assert merged.field_evidence["work_arrangement"].status == FieldEvidenceStatus.NOT_VERIFIED
    assert merged.field_evidence["work_arrangement"].source_type == "CODEX_ENRICHMENT"
    assert "salary" not in merged.field_evidence
    assert "benefits" not in merged.field_evidence


def test_merge_enrichment_marks_benefits_posting_specific_when_filled():
    job = _job()
    enrichment = Enrichment(
        matched=True, company="Example", title="Backend Engineer", benefits=["4대 보험"]
    )
    merged = merge_enrichment_into_job(job, enrichment, source_url=str(job.url))
    assert merged.benefits_posting_specific is True


@pytest.mark.asyncio
async def test_enrich_job_completes_via_deterministic_extraction_without_any_codex_call(
    tmp_path,
):
    """Deterministic extraction alone can satisfy needs_enrichment -- no spool request
    should ever be written in that case (AI is never used where it isn't needed)."""
    job = _job(
        evidence=["복리후생\n• 4대 보험\n\n전형 절차\n서류 > 면접"],
        salary="연 5,000만원",
        mandatory_qualifications=["Kotlin"],
    )
    spool_root = tmp_path / "spool"
    result = await enrich_job(job, spool_root=spool_root, timeout=1)
    assert result.enrichment_status == EnrichmentStatus.COMPLETE
    assert result.benefits == ["4대 보험"]
    requests, _results = spool_paths(spool_root)
    assert list(requests.iterdir()) == []


@pytest.mark.asyncio
async def test_enrich_job_merges_a_successful_matching_codex_result(tmp_path, monkeypatch):
    job = _job()
    spool_root = tmp_path / "spool"
    requests, results = spool_paths(spool_root)

    async def fake_worker():
        while True:
            pending = list(requests.glob("*.json"))
            if pending:
                request = Request.model_validate_json(pending[0].read_text(encoding="utf-8"))
                result = Result(
                    id=request.id,
                    status="SUCCESS",
                    enrichment=Enrichment(
                        matched=True,
                        company="Example",
                        title="Backend Engineer",
                        work_arrangement="하이브리드",
                        benefits=["4대 보험"],
                    ),
                )
                publish(results / pending[0].name, result.model_dump_json())
                pending[0].unlink()
                return
            await asyncio.sleep(0.01)

    worker_task = asyncio.create_task(fake_worker())
    try:
        updated = await enrich_job(job, spool_root=spool_root, timeout=5)
    finally:
        await worker_task
    assert updated.work_arrangement == "하이브리드"
    assert updated.benefits == ["4대 보험"]
    assert updated.enrichment_status == EnrichmentStatus.PARTIAL_SUCCESS
    assert updated.enrichment_attempted_at is not None


@pytest.mark.asyncio
async def test_enrich_job_never_merges_a_mismatched_identity_result(tmp_path):
    """Strict target-identity validation: a Codex result that doesn't echo back the same
    company/title must never contribute any field, even on a reported SUCCESS."""
    job = _job()
    spool_root = tmp_path / "spool"
    requests, results = spool_paths(spool_root)

    async def fake_worker():
        while True:
            pending = list(requests.glob("*.json"))
            if pending:
                request = Request.model_validate_json(pending[0].read_text(encoding="utf-8"))
                result = Result(
                    id=request.id,
                    status="SUCCESS",
                    enrichment=Enrichment(
                        matched=True,
                        company="A Totally Different Company",
                        title="Unrelated Role",
                        benefits=["엉뚱한 회사의 복지"],
                    ),
                )
                publish(results / pending[0].name, result.model_dump_json())
                pending[0].unlink()
                return
            await asyncio.sleep(0.01)

    worker_task = asyncio.create_task(fake_worker())
    try:
        updated = await enrich_job(job, spool_root=spool_root, timeout=5)
    finally:
        await worker_task
    assert updated.benefits == []
    assert updated.enrichment_status == EnrichmentStatus.SOURCE_UNAVAILABLE


@pytest.mark.asyncio
async def test_enrich_job_records_auth_required_without_raising(tmp_path):
    job = _job()
    spool_root = tmp_path / "spool"
    requests, results = spool_paths(spool_root)

    async def fake_worker():
        while True:
            pending = list(requests.glob("*.json"))
            if pending:
                request = Request.model_validate_json(pending[0].read_text(encoding="utf-8"))
                publish(
                    results / pending[0].name,
                    Result(id=request.id, status="AUTH_REQUIRED").model_dump_json(),
                )
                pending[0].unlink()
                return
            await asyncio.sleep(0.01)

    worker_task = asyncio.create_task(fake_worker())
    try:
        updated = await enrich_job(job, spool_root=spool_root, timeout=5)
    finally:
        await worker_task
    assert updated.enrichment_status == EnrichmentStatus.AUTH_REQUIRED
    assert updated.company == job.company  # untouched otherwise
