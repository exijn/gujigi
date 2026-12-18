"""V2.3 Phase 3: evidence-aware single-job enrichment.

Priority order (never skipped): 1) data the application already collected (job.evidence/
job.responsibilities, already stored from an approved collector or Codex discovery) via a
pure, deterministic regex extraction with no network call at all; 2) only if fields are
still missing after that, one bounded single-posting Codex research call, strictly
identity-validated before any of its fields are trusted. Deterministic extraction always
runs first and is never skipped in favor of AI where the structured data is already sitting
in text the application has stored.
"""

import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .codex_worker import Enrichment
from .database import Store
from .models import (
    CompensationPeriod,
    CompensationType,
    EnrichmentStatus,
    FieldEvidence,
    FieldEvidenceStatus,
    Job,
    has_all_enrichment_target_fields,
    needs_enrichment,
)
from .worker_spool import submit_enrichment

_BENEFIT_SECTION = re.compile(
    r"(?:복리\s*후생|복지\s*제도)\s*[:：]?\s*\n?(.{2,800}?)(?:\n\s*\n|\Z)",
    re.DOTALL,
)
_PROCESS_SECTION = re.compile(
    r"(?:채용\s*절차|전형\s*절차|진행\s*절차)\s*[:：]?\s*\n?(.{2,500}?)(?:\n\s*\n|\Z)",
    re.DOTALL,
)
_BULLET = re.compile(r"[•·\-*]\s*([^\n•·\-*]{2,120})")
_ARROW_SPLIT = re.compile(r"\s*(?:>|→|->)\s*")
_SALARY_RANGE_MAN = re.compile(
    r"연\s*봉?\s*([0-9,]{3,8})\s*만\s*원?\s*(?:~|-|부터)\s*([0-9,]{3,8})\s*만\s*원?"
)
_SALARY_FIXED_MAN = re.compile(r"연\s*봉?\s*([0-9,]{3,8})\s*만\s*원")


def _bullet_items(text: str) -> list[str]:
    return [match.strip() for match in _BULLET.findall(text)][:20]


def _line_items(text: str, limit: int = 20) -> list[str]:
    return [line.strip(" -•·\t") for line in text.splitlines() if line.strip()][:limit]


def _benefit_items(text: str) -> list[str]:
    return _bullet_items(text) or _line_items(text)


def _process_stages(text: str) -> list[str]:
    bulleted = _bullet_items(text)
    if bulleted:
        return bulleted[:15]
    if _ARROW_SPLIT.search(text):
        return [stage.strip() for stage in _ARROW_SPLIT.split(text) if stage.strip()][:15]
    return _line_items(text, limit=15)


def extract_structured_fields_from_evidence(job: Job) -> dict:
    """Pure function: regex-only, no network/AI call. Looks only at text the application
    already stored (job.evidence, job.responsibilities) -- never fetches anything new.
    Returns only the keys it actually found supporting text for."""
    text = "\n".join([*job.evidence, job.responsibilities or ""])
    found: dict = {}
    benefit_match = _BENEFIT_SECTION.search(text)
    if benefit_match:
        benefits = _benefit_items(benefit_match.group(1))
        if benefits:
            found["benefits"] = benefits
    process_match = _PROCESS_SECTION.search(text)
    if process_match:
        stages = _process_stages(process_match.group(1))
        if stages:
            found["recruitment_process"] = stages
    if not job.salary:
        range_match = _SALARY_RANGE_MAN.search(text)
        if range_match:
            found["compensation_type"] = CompensationType.RANGE
            found["compensation_min"] = int(range_match.group(1).replace(",", "")) * 10_000
            found["compensation_max"] = int(range_match.group(2).replace(",", "")) * 10_000
            found["compensation_currency"] = "KRW"
            found["compensation_period"] = CompensationPeriod.ANNUAL
            found["salary"] = range_match.group(0).strip()
        else:
            fixed_match = _SALARY_FIXED_MAN.search(text)
            if fixed_match:
                amount = int(fixed_match.group(1).replace(",", "")) * 10_000
                found["compensation_type"] = CompensationType.FIXED
                found["compensation_min"] = amount
                found["compensation_max"] = amount
                found["compensation_currency"] = "KRW"
                found["compensation_period"] = CompensationPeriod.ANNUAL
                found["salary"] = fixed_match.group(0).strip()
    return found


def apply_deterministic_extraction(job: Job) -> Job:
    """Never overwrites a field that already has a value -- original/prior-enrichment data
    always outranks a fresh regex match over the same stored text."""
    found = extract_structured_fields_from_evidence(job)
    updates = {
        key: value for key, value in found.items() if getattr(job, key, None) in (None, [], "")
    }
    if not updates:
        return job
    now = datetime.now(UTC)
    field_evidence = dict(job.field_evidence)
    for key in updates:
        field_evidence[key] = FieldEvidence(
            source_type="DETERMINISTIC_EXTRACTION",
            observed_at=now,
            status=FieldEvidenceStatus.CONFIRMED,
        )
    return job.model_copy(update={**updates, "field_evidence": field_evidence})


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def validate_enrichment_identity(job: Job, enrichment: Enrichment) -> bool:
    """Strict target-identity check -- never merge a different company's/job's info in.
    Codex is required to echo back the company/title it actually found; both must match
    (whitespace/case-insensitive) before any other field in the result is trusted."""
    if not enrichment.matched or not enrichment.company or not enrichment.title:
        return False
    return _normalize(enrichment.company) == _normalize(job.company) and _normalize(
        enrichment.title
    ) == _normalize(job.title)


def merge_enrichment_into_job(job: Job, enrichment: Enrichment, *, source_url: str) -> Job:
    """Only fills fields the job does not already have a value for -- a fresh, lower-
    confidence Codex research result must never overwrite stronger existing data
    (deterministic extraction from original evidence, or a prior enrichment pass)."""
    updates: dict = {}
    if not job.detailed_location and enrichment.detailed_location:
        updates["detailed_location"] = enrichment.detailed_location
    if not job.work_arrangement and enrichment.work_arrangement:
        updates["work_arrangement"] = enrichment.work_arrangement
    if not job.work_hours and enrichment.work_hours:
        updates["work_hours"] = enrichment.work_hours
    if not job.salary and enrichment.salary_text:
        updates["salary"] = enrichment.salary_text
    if not job.benefits and enrichment.benefits:
        updates["benefits"] = enrichment.benefits[:20]
        updates["benefits_posting_specific"] = True
    if not job.mandatory_qualifications and enrichment.mandatory_qualifications:
        updates["mandatory_qualifications"] = enrichment.mandatory_qualifications[:20]
    if not job.preferred_qualifications and enrichment.preferred_qualifications:
        updates["preferred_qualifications"] = enrichment.preferred_qualifications[:20]
    if not job.recruitment_process and enrichment.recruitment_process:
        updates["recruitment_process"] = enrichment.recruitment_process[:15]
    if not updates:
        return job
    now = datetime.now(UTC)
    field_evidence = dict(job.field_evidence)
    for key in updates:
        if key == "benefits_posting_specific":
            continue
        # Codex single-posting research is secondary, unverified evidence -- unlike
        # DETERMINISTIC_EXTRACTION above, it is never stamped CONFIRMED.
        field_evidence[key] = FieldEvidence(
            source_url=source_url,
            source_type="CODEX_ENRICHMENT",
            observed_at=now,
            status=FieldEvidenceStatus.NOT_VERIFIED,
        )
    return job.model_copy(update={**updates, "field_evidence": field_evidence})


_ENRICHMENT_FAILURE_STATUS = {
    "AUTH_REQUIRED": EnrichmentStatus.AUTH_REQUIRED,
    "USAGE_LIMITED": EnrichmentStatus.USAGE_LIMITED,
    "WORKER_UNAVAILABLE": EnrichmentStatus.SOURCE_UNAVAILABLE,
    "SOURCE_UNAVAILABLE": EnrichmentStatus.SOURCE_UNAVAILABLE,
    "TIMEOUT": EnrichmentStatus.PARTIAL_SUCCESS,
    "INVALID": EnrichmentStatus.FAILED,
    "FAILED": EnrichmentStatus.FAILED,
}


async def enrich_job(job: Job, *, spool_root: Path, timeout: float = 150) -> Job:
    """One full Phase 3 pipeline pass for a single job. Safe to call repeatedly or after
    an interruption: it only ever derives updated field values for this one Job object --
    it never creates a job row, never sends a Discord notification, and never touches any
    other job. The caller is responsible for persisting the returned Job (see Phase 4's
    evidence-aware Store.save merge)."""
    job = apply_deterministic_extraction(job)
    if not needs_enrichment(job):
        if job.enrichment_status != EnrichmentStatus.COMPLETE:
            return job.model_copy(update={"enrichment_status": EnrichmentStatus.COMPLETE})
        return job
    job = job.model_copy(update={"enrichment_status": EnrichmentStatus.RUNNING})
    attempted_at = datetime.now(UTC)
    try:
        result = await submit_enrichment(
            spool_root,
            target_url=str(job.url),
            target_company=job.company,
            target_title=job.title,
            timeout=timeout,
        )
    except (OSError, ValueError):
        return job.model_copy(
            update={
                "enrichment_status": EnrichmentStatus.FAILED,
                "enrichment_attempted_at": attempted_at,
            }
        )
    if result.status != "SUCCESS" or result.enrichment is None:
        return job.model_copy(
            update={
                "enrichment_status": _ENRICHMENT_FAILURE_STATUS.get(
                    result.status, EnrichmentStatus.FAILED
                ),
                "enrichment_attempted_at": attempted_at,
            }
        )
    if not validate_enrichment_identity(job, result.enrichment):
        return job.model_copy(
            update={
                "enrichment_status": EnrichmentStatus.SOURCE_UNAVAILABLE,
                "enrichment_attempted_at": attempted_at,
            }
        )
    job = merge_enrichment_into_job(job, result.enrichment, source_url=str(job.url))
    job = job.model_copy(
        update={
            "enrichment_status": (
                EnrichmentStatus.COMPLETE
                if has_all_enrichment_target_fields(job)
                else EnrichmentStatus.PARTIAL_SUCCESS
            ),
            "enrichment_attempted_at": attempted_at,
            "enrichment_updated_at": attempted_at,
        }
    )
    return job


# V2.3 Phase 5: a conservative experimental starting budget, not a measured-optimal value
# -- deliberately small relative to discovery's RESEARCH_MODES so a single enrichment
# cycle can never dominate the shared Codex call budget.
DEFAULT_MAX_JOBS_PER_CYCLE = 15
DEFAULT_MAX_TOTAL_SECONDS = 600
DEFAULT_PER_JOB_TIMEOUT = 120
DEFAULT_REFRESH_INTERVAL_DAYS = 30


@dataclass
class EnrichmentCycleSummary:
    attempted: int = 0
    completed: int = 0
    partial: int = 0
    failed: int = 0
    source_unavailable: int = 0
    auth_required: bool = False
    usage_limited: bool = False
    updated_job_ids: list[int] = field(default_factory=list)
    stopped_early_reason: str | None = None


async def run_enrichment_cycle(
    store: Store,
    *,
    spool_root: Path,
    max_jobs: int = DEFAULT_MAX_JOBS_PER_CYCLE,
    max_total_seconds: float = DEFAULT_MAX_TOTAL_SECONDS,
    per_job_timeout: float = DEFAULT_PER_JOB_TIMEOUT,
    refresh_interval_days: int = DEFAULT_REFRESH_INTERVAL_DAYS,
) -> EnrichmentCycleSummary:
    """Bounded, budget-controlled enrichment pass over the store's highest-priority jobs
    still missing target fields (see Store.jobs_needing_enrichment's 7-tier ordering).
    This is a separate budget from discovery's RESEARCH_MODES -- the two never compete
    for the same Codex call within a single run. Stops early (graceful degradation)
    on AUTH_REQUIRED/USAGE_LIMITED, since every remaining job would fail the same way;
    also stops once max_total_seconds elapses, even mid-list."""
    summary = EnrichmentCycleSummary()
    job_ids = await store.jobs_needing_enrichment(
        limit=max_jobs, refresh_interval_days=refresh_interval_days
    )
    started = time.monotonic()
    for job_id in job_ids:
        if time.monotonic() - started > max_total_seconds:
            summary.stopped_early_reason = "max_total_seconds budget reached"
            break
        job = await store.job(job_id)
        if job is None:
            continue
        summary.attempted += 1
        updated = await enrich_job(job, spool_root=spool_root, timeout=per_job_timeout)
        await store.save(updated)
        summary.updated_job_ids.append(job_id)
        if updated.enrichment_status == EnrichmentStatus.COMPLETE:
            summary.completed += 1
        elif updated.enrichment_status == EnrichmentStatus.PARTIAL_SUCCESS:
            summary.partial += 1
        elif updated.enrichment_status == EnrichmentStatus.SOURCE_UNAVAILABLE:
            summary.source_unavailable += 1
        elif updated.enrichment_status == EnrichmentStatus.AUTH_REQUIRED:
            summary.auth_required = True
            summary.stopped_early_reason = "AUTH_REQUIRED"
            break
        elif updated.enrichment_status == EnrichmentStatus.USAGE_LIMITED:
            summary.usage_limited = True
            summary.stopped_early_reason = "USAGE_LIMITED"
            break
        else:
            summary.failed += 1
    return summary


async def enrich_single_job(job_id: int, *, store: Store, spool_root: Path, timeout: float = 150):
    """Owner-triggered single-job enrichment: bypasses the 7-tier queue ordering and the
    refresh_interval_days cooldown so an explicit owner request isn't silently deferred.
    Still goes through enrich_job()'s own evidence-state gate and identity validation --
    an owner cannot force-enrich a job whose evidence doesn't even confirm it's real."""
    job = await store.job(job_id)
    if job is None:
        return None
    updated = await enrich_job(job, spool_root=spool_root, timeout=timeout)
    await store.save(updated)
    return updated
