import asyncio
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic

from .company_origin import employer_origin
from .database import Store
from .feedback import personalization_note, technology_feedback_counts
from .geography import metric_region, posting_language
from .models import EVIDENCE_STRENGTH, Category, EvidenceState, Job, RecruitmentStatus
from .policy import (
    assess_qualification,
    classify,
    cross_platform_duplicate_note,
    disqualified,
    is_it_role,
    matches_keyword,
)
from .schedule import KST

logger = logging.getLogger(__name__)


@dataclass
class Summary:
    discovered: int = 0
    verified: int = 0
    eligible: int = 0
    created: int = 0
    duplicate: int = 0
    rejected: int = 0
    invalid: int = 0
    failures: int = 0
    closed: int = 0
    pending: int = 0
    candidate_pending: int = 0
    notified: int = 0
    # Phase 9 (V2.1): how many of `notified` are a job actually discovered today (KST),
    # versus an older backlog posting that simply reached the front of the per-channel
    # delivery budget today -- see delivery.deliver_pending. Never inferred after the
    # fact; computed once, directly from each send's real discovered_at.
    notified_new_discovery: int = 0
    duration_seconds: float = 0.0
    categories: dict[str, int] = field(default_factory=dict)
    rejection_reasons: dict[str, int] = field(default_factory=dict)
    source_metrics: dict[str, dict[str, int]] = field(default_factory=dict)
    collector_status: dict[str, str] = field(default_factory=dict)
    updated_ids: list[int] = field(default_factory=list)
    ai_discovered_candidates: int = 0
    ai_unique_candidates: int = 0
    ai_verified_postings: int = 0
    ai_new_eligible: int = 0
    ai_new_boards: int = 0
    ai_duration_seconds: float = 0.0
    ai_failure_reasons: dict[str, str] = field(default_factory=dict)
    region_verified: dict[str, int] = field(default_factory=dict)
    region_eligible: dict[str, int] = field(default_factory=dict)
    posting_languages: dict[str, int] = field(default_factory=dict)
    employer_origins: dict[str, int] = field(default_factory=dict)
    candidate_regions: dict[str, int] = field(default_factory=dict)
    search_evidence_only: int = 0
    grade_counts: dict[str, int] = field(default_factory=dict)
    ai_search_events: int = 0
    region_search_evidence_only: dict[str, int] = field(default_factory=dict)
    # Phase 2 (V2.2): deliver_pending's third return value (sent_new_discovery) was
    # already tracked; its second value (uncertain deliveries -- a real send whose
    # confirmation was lost, not yet resolved) was previously discarded by the caller.
    delivery_uncertain: int = 0


async def collect_once(store: Store, collectors) -> Summary:
    summary = Summary()
    started = monotonic()
    keywords = await store.keywords()
    # Fetched once per run and extended as new jobs are saved below, so a same-run
    # cross-platform rediscovery (the Tideflo Saramin/Zighang case) is caught too, not
    # just a rediscovery across separate days.
    known_identities = await store.open_job_identities()
    # Phase 7 (V2.1): computed once per run from the owner's own favorites/application
    # history -- see feedback.py for the conservative minimum-sample-size guard.
    positive_feedback, negative_feedback = technology_feedback_counts(
        await store.feedback_technology_signals()
    )
    if not collectors:
        summary.failures = 1
        summary.collector_status["ordinary"] = "UNCONFIGURED"
    for collector in collectors:
        name = getattr(collector, "name", type(collector).__name__)
        failed = False
        try:
            candidates = await asyncio.wait_for(collector.collect(), timeout=120)
        except Exception as exc:  # noqa: BLE001 - third-party collectors fail independently
            logger.warning("collector %s failed: %s", name, type(exc).__name__)
            failed = True
            candidates = list(getattr(collector, "partial_jobs", []))
        errors = len(getattr(collector, "errors", [])) + int(failed)
        summary.failures += errors
        summary.collector_status[name] = (
            "FAILED" if failed and not candidates else "PARTIAL_SUCCESS" if errors else "SUCCESS"
        )
        # pending_discoveries is informational only (e.g. for /candidates list) and must
        # NOT add to summary.discovered here: every candidate that becomes a Job is already
        # counted exactly once below, and a collector that intentionally does not convert a
        # candidate to a Job (e.g. a platform-policy block) must report it via invalid_rows
        # instead, or it is correctly not counted at all. Counting it here as well previously
        # double-counted every AI candidate that successfully became a SEARCH_EVIDENCE_ONLY job.
        invalid_rows = getattr(collector, "invalid_rows", {})
        for source, reasons in invalid_rows.items():
            metrics = summary.source_metrics.setdefault(source, {})
            for reason, count in reasons.items():
                summary.discovered += count
                summary.invalid += count
                metrics["discovered"] = metrics.get("discovered", 0) + count
                metrics["invalid"] = metrics.get("invalid", 0) + count
                summary.rejection_reasons[reason] = summary.rejection_reasons.get(reason, 0) + count
        for job in candidates:
            summary.discovered += 1
            source = job.source if isinstance(job, Job) else name
            metrics = summary.source_metrics.setdefault(source, {})
            metrics["discovered"] = metrics.get("discovered", 0) + 1

            async def reject(reason: str, *, invalid: bool = False, metrics=metrics, job=job):
                key = "invalid" if invalid else "rejected"
                metrics[key] = metrics.get(key, 0) + 1
                summary.rejection_reasons[reason] = summary.rejection_reasons.get(reason, 0) + 1
                # A SEARCH_EVIDENCE_ONLY candidate was already queued (candidate_queue row)
                # by VerifiedCandidateCollector before this point. If it gets disqualified
                # here, that row must be updated with the *real* reason and moved to
                # REJECTED -- otherwise it stays stuck PENDING forever with the stale
                # "source policy unconfirmed" placeholder and gets reprocessed every run.
                if (
                    isinstance(job, Job)
                    and job.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY
                ):
                    await store.set_candidate_status(str(job.url), "REJECTED", reason)

            if not isinstance(job, Job):
                summary.invalid += 1
                await reject("invalid_record", invalid=True)
                continue
            storable_evidence = job.evidence_state in {
                EvidenceState.VERIFIED_ORIGINAL,
                EvidenceState.VERIFIED_PLATFORM,
                EvidenceState.SEARCH_EVIDENCE_ONLY,
            }
            if not storable_evidence or job.verified_at is None:
                summary.invalid += 1
                await reject("insufficient_evidence", invalid=True)
                continue
            region = metric_region(job.location)
            if job.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY:
                summary.search_evidence_only += 1
                metrics["search_evidence_only"] = metrics.get("search_evidence_only", 0) + 1
                summary.region_search_evidence_only[region] = (
                    summary.region_search_evidence_only.get(region, 0) + 1
                )
            else:
                summary.verified += 1
                metrics["verified"] = metrics.get("verified", 0) + 1
                summary.region_verified[region] = summary.region_verified.get(region, 0) + 1
            language = posting_language(job.title, job.evidence)
            summary.posting_languages[language] = summary.posting_languages.get(language, 0) + 1
            origin = employer_origin(job.source)
            summary.employer_origins[origin] = summary.employer_origins.get(origin, 0) + 1
            if await store.candidate_rejected(str(job.url)):
                summary.rejected += 1
                await reject("owner_rejected_candidate")
                continue
            if job.evidence_state in (
                EvidenceState.VERIFIED_ORIGINAL,
                EvidenceState.VERIFIED_PLATFORM,
            ):
                # Authoritative board evidence, independent of whether storage below succeeds.
                await store.verify_queued_url(str(job.url))
            if job.status == RecruitmentStatus.CLOSED:
                existing_id = await store.find_job_id(job)
                if existing_id is not None:
                    previous = await store.job(existing_id)
                    # Weaker evidence must never close out a more strongly verified record.
                    if previous and EVIDENCE_STRENGTH.get(
                        job.evidence_state, 0
                    ) >= EVIDENCE_STRENGTH.get(previous.evidence_state, 0):
                        changed = previous.status != RecruitmentStatus.CLOSED
                        previous.status = RecruitmentStatus.CLOSED
                        previous.verified_at = job.verified_at
                        await store.save(previous)
                    else:
                        changed = False
                    if previous and changed:
                        summary.closed += 1
                        summary.updated_ids.append(existing_id)
                    else:
                        summary.duplicate += 1
                else:
                    summary.rejected += 1
                    await reject("closed")
                continue
            existing_id = await store.find_job_id(job)
            previous = await store.job(existing_id) if existing_id is not None else None
            if (
                previous is not None
                and previous.status == job.status
                and not await store.should_recheck(existing_id, datetime.now(KST).date())
            ):
                summary.duplicate += 1
                continue
            if previous is not None and EVIDENCE_STRENGTH.get(
                job.evidence_state, 0
            ) < EVIDENCE_STRENGTH.get(previous.evidence_state, 0):
                # A transient approved-board miss must not downgrade a stronger record.
                summary.duplicate += 1
                continue
            excluded, exclusion_reason = disqualified(job)
            if excluded:
                summary.rejected += 1
                await reject(exclusion_reason)
                continue
            if job.category is None:
                job.category = classify(job.title, job.responsibilities or "")
            if job.category == Category.OTHER:
                for category, word in keywords:
                    if (
                        category in Category.__members__
                        and (category != "PM" or is_it_role(job.title))
                        and matches_keyword(job.title, word)
                    ):
                        job.category = Category(category)
                        break
            if job.category == Category.OTHER and not is_it_role(job.title, " ".join(job.evidence)):
                summary.rejected += 1
                await reject("non_it_role")
                continue
            assessment = assess_qualification(job)
            job.recommendation_grade = assessment.grade
            job.mismatches = assessment.mismatches
            job.unresolved = assessment.unresolved
            job.relevant_experience = assessment.relevant_experience
            job.matched_technologies = assessment.matched_technologies
            duplicate_note = cross_platform_duplicate_note(job, known_identities)
            if duplicate_note:
                job.unresolved = [*job.unresolved, duplicate_note]
            job.personalization_note, job.personalization_signal = personalization_note(
                job.technologies, positive_feedback, negative_feedback
            )
            summary.eligible += 1
            metrics["eligible"] = metrics.get("eligible", 0) + 1
            summary.region_eligible[region] = summary.region_eligible.get(region, 0) + 1
            summary.grade_counts[assessment.grade.value] = (
                summary.grade_counts.get(assessment.grade.value, 0) + 1
            )
            try:
                saved_id, created = await store.save(job)
            except (OSError, ValueError, TypeError, sqlite3.Error):
                summary.invalid += 1
                await reject("save_failed", invalid=True)
                continue
            known_identities.append((saved_id, job.company, job.title, job.source, job.location))
            if job.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY:
                # Only now has a Job actually been persisted -- not merely constructed.
                await store.mark_candidate_stored(str(job.url))
            if created:
                summary.created += 1
                category = job.category.value
                summary.categories[category] = summary.categories.get(category, 0) + 1
            else:
                summary.duplicate += 1
                if previous and previous.model_dump(exclude={"verified_at"}) != job.model_dump(
                    exclude={"verified_at"}
                ):
                    summary.updated_ids.append(existing_id)
        if not errors and not invalid_rows and name in {"greenhouse", "lever", "workable"}:
            await store.mark_unseen_attempts(
                name,
                {str(job.url) for job in candidates if isinstance(job, Job)},
                datetime.now(KST).date(),
            )
    _, summary.pending = await store.counts()
    summary.candidate_pending = await store.candidate_pending_count()
    summary.candidate_regions = await store.pending_candidate_regions()
    await store.record_source_statistics(summary.source_metrics)
    await store.record_region_statistics(
        summary.region_verified, summary.region_eligible, summary.region_search_evidence_only
    )
    summary.duration_seconds = round(monotonic() - started, 2)
    return summary
