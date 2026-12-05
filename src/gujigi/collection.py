import asyncio
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic

from .database import Store
from .models import Category, FieldStatus, Job, RecruitmentStatus
from .policy import classify, eligible, is_excluded_role, is_it_role, matches_keyword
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
    notified: int = 0
    duration_seconds: float = 0.0
    categories: dict[str, int] = field(default_factory=dict)
    collector_status: dict[str, str] = field(default_factory=dict)
    updated_ids: list[int] = field(default_factory=list)


async def collect_once(store: Store, collectors) -> Summary:
    summary = Summary()
    started = monotonic()
    keywords = await store.keywords()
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
        for job in candidates:
            summary.discovered += 1
            if not isinstance(job, Job):
                summary.invalid += 1
                continue
            if not job.original_verified or job.verified_at is None:
                summary.invalid += 1
                continue
            summary.verified += 1
            if job.status == RecruitmentStatus.CLOSED:
                existing_id = await store.find_job_id(job)
                if existing_id is not None:
                    previous = await store.job(existing_id)
                    if previous:
                        changed = previous.status != RecruitmentStatus.CLOSED
                        previous.status = RecruitmentStatus.CLOSED
                        previous.verified_at = job.verified_at
                        await store.save(previous)
                    if previous and changed:
                        summary.closed += 1
                        summary.updated_ids.append(existing_id)
                    else:
                        summary.duplicate += 1
                else:
                    summary.rejected += 1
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
            if not job.location:
                summary.invalid += 1
                continue
            if job.education_status in {FieldStatus.UNPARSED, FieldStatus.CONFLICT}:
                summary.invalid += 1
                continue
            if job.career_status in {FieldStatus.UNPARSED, FieldStatus.CONFLICT}:
                summary.invalid += 1
                continue
            if job.employment_status in {FieldStatus.UNPARSED, FieldStatus.CONFLICT}:
                summary.invalid += 1
                continue
            if job.employment_type is None:
                summary.invalid += 1
                continue
            allowed, _ = eligible(job)
            if not allowed or job.status == RecruitmentStatus.CLOSED:
                summary.rejected += 1
                continue
            if is_excluded_role(job.title):
                summary.rejected += 1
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
            if job.category == Category.OTHER and not is_it_role(job.title):
                summary.rejected += 1
                continue
            summary.eligible += 1
            try:
                _, created = await store.save(job)
            except (OSError, ValueError, TypeError, sqlite3.Error):
                summary.invalid += 1
                continue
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
        if not errors and name in {"greenhouse", "lever"}:
            await store.mark_unseen_attempts(
                name,
                {str(job.url) for job in candidates if isinstance(job, Job)},
                datetime.now(KST).date(),
            )
    _, summary.pending = await store.counts()
    summary.duration_seconds = round(monotonic() - started, 2)
    return summary
