"""V2.3 Phase 5: bounded, priority-ordered enrichment scheduling."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from gujigi.codex_worker import Enrichment
from gujigi.database import Store
from gujigi.enrichment import enrich_single_job, run_enrichment_cycle
from gujigi.models import EnrichmentStatus, EvidenceState, Grade, Job
from gujigi.worker_spool import Request, Result, publish, spool_paths


async def _store(tmp_path) -> Store:
    store = Store(tmp_path / "enrichment-scheduler.db")
    await store.initialize()
    return store


def _job(**overrides) -> Job:
    defaults = {
        "company": "Example",
        "title": "Backend Engineer",
        "source": "greenhouse:example",
        "evidence_state": EvidenceState.VERIFIED_ORIGINAL,
        "original_verified": True,
        "verified_at": datetime.now(UTC),
    }
    return Job(**{**defaults, **overrides})


@pytest.mark.asyncio
async def test_jobs_needing_enrichment_orders_stronger_evidence_and_higher_grade_first(
    tmp_path,
):
    store = await _store(tmp_path)
    low_tier_id, _ = await store.save(
        _job(
            url="https://example.com/jobs/1",
            evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
            original_verified=False,
            recommendation_grade=Grade.C,
        )
    )
    high_tier_id, _ = await store.save(
        _job(url="https://example.com/jobs/2", recommendation_grade=Grade.S)
    )
    mid_tier_id, _ = await store.save(
        _job(url="https://example.com/jobs/3", recommendation_grade=Grade.B)
    )
    ordered = await store.jobs_needing_enrichment(limit=10)
    assert ordered == [high_tier_id, mid_tier_id, low_tier_id]


@pytest.mark.asyncio
async def test_jobs_needing_enrichment_excludes_closed_and_already_complete_jobs(tmp_path):
    store = await _store(tmp_path)
    await store.save(_job(url="https://example.com/jobs/closed", status="CLOSED"))
    await store.save(
        _job(
            url="https://example.com/jobs/complete",
            benefits=["4대 보험"],
            mandatory_qualifications=["Kotlin"],
            recruitment_process=["서류", "면접"],
            salary="연 5,000만원",
            enrichment_status=EnrichmentStatus.COMPLETE,
        )
    )
    open_id, _ = await store.save(_job(url="https://example.com/jobs/open"))
    assert await store.jobs_needing_enrichment(limit=10) == [open_id]


@pytest.mark.asyncio
async def test_jobs_needing_enrichment_respects_refresh_interval_cooldown(tmp_path):
    store = await _store(tmp_path)
    await store.save(
        _job(
            url="https://example.com/jobs/recently-attempted",
            enrichment_attempted_at=datetime.now(UTC) - timedelta(days=1),
        )
    )
    stale_attempt_id, _ = await store.save(
        _job(
            url="https://example.com/jobs/long-ago-attempted",
            enrichment_attempted_at=datetime.now(UTC) - timedelta(days=40),
        )
    )
    assert await store.jobs_needing_enrichment(limit=10, refresh_interval_days=30) == [
        stale_attempt_id
    ]


@pytest.mark.asyncio
async def test_run_enrichment_cycle_respects_max_jobs_budget(tmp_path):
    store = await _store(tmp_path)
    for index in range(5):
        await store.save(_job(url=f"https://example.com/jobs/{index}"))
    spool_root = tmp_path / "spool"

    async def fake_worker():
        requests, results = spool_paths(spool_root)
        for _ in range(2):
            while True:
                pending = list(requests.glob("*.json"))
                if pending:
                    request = Request.model_validate_json(pending[0].read_text(encoding="utf-8"))
                    publish(
                        results / pending[0].name,
                        Result(id=request.id, status="SOURCE_UNAVAILABLE").model_dump_json(),
                    )
                    pending[0].unlink()
                    break
                await asyncio.sleep(0.01)

    worker_task = asyncio.create_task(fake_worker())
    try:
        summary = await run_enrichment_cycle(store, spool_root=spool_root, max_jobs=2)
    finally:
        await worker_task
    assert summary.attempted == 2


@pytest.mark.asyncio
async def test_run_enrichment_cycle_stops_early_on_auth_required(tmp_path):
    """Graceful degradation: once Codex reports AUTH_REQUIRED, every remaining job this
    cycle would fail identically -- stop instead of burning through the whole budget."""
    store = await _store(tmp_path)
    for index in range(3):
        await store.save(_job(url=f"https://example.com/jobs/{index}"))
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
        summary = await run_enrichment_cycle(store, spool_root=spool_root, max_jobs=3)
    finally:
        await worker_task
    assert summary.attempted == 1
    assert summary.auth_required is True
    assert summary.stopped_early_reason == "AUTH_REQUIRED"


@pytest.mark.asyncio
async def test_run_enrichment_cycle_persists_updated_jobs(tmp_path):
    store = await _store(tmp_path)
    job_id, _ = await store.save(_job(url="https://example.com/jobs/1"))
    spool_root = tmp_path / "spool"
    requests, results = spool_paths(spool_root)

    async def fake_worker():
        while True:
            pending = list(requests.glob("*.json"))
            if pending:
                request = Request.model_validate_json(pending[0].read_text(encoding="utf-8"))
                publish(
                    results / pending[0].name,
                    Result(
                        id=request.id,
                        status="SUCCESS",
                        enrichment=Enrichment(
                            matched=True,
                            company="Example",
                            title="Backend Engineer",
                            benefits=["4대 보험"],
                        ),
                    ).model_dump_json(),
                )
                pending[0].unlink()
                return
            await asyncio.sleep(0.01)

    worker_task = asyncio.create_task(fake_worker())
    try:
        await run_enrichment_cycle(store, spool_root=spool_root, max_jobs=1)
    finally:
        await worker_task
    reloaded = await store.job(job_id)
    assert reloaded.benefits == ["4대 보험"]


@pytest.mark.asyncio
async def test_enrich_single_job_bypasses_the_refresh_cooldown(tmp_path):
    store = await _store(tmp_path)
    job_id, _ = await store.save(
        _job(
            url="https://example.com/jobs/1",
            enrichment_attempted_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    spool_root = tmp_path / "spool"
    requests, results = spool_paths(spool_root)

    async def fake_worker():
        while True:
            pending = list(requests.glob("*.json"))
            if pending:
                request = Request.model_validate_json(pending[0].read_text(encoding="utf-8"))
                publish(
                    results / pending[0].name,
                    Result(
                        id=request.id,
                        status="SUCCESS",
                        enrichment=Enrichment(
                            matched=True,
                            company="Example",
                            title="Backend Engineer",
                            work_arrangement="하이브리드",
                        ),
                    ).model_dump_json(),
                )
                pending[0].unlink()
                return
            await asyncio.sleep(0.01)

    worker_task = asyncio.create_task(fake_worker())
    try:
        updated = await enrich_single_job(job_id, store=store, spool_root=spool_root)
    finally:
        await worker_task
    assert updated is not None
    assert updated.work_arrangement == "하이브리드"


@pytest.mark.asyncio
async def test_enrich_single_job_returns_none_for_unknown_job_id(tmp_path):
    store = await _store(tmp_path)
    assert await enrich_single_job(999, store=store, spool_root=tmp_path / "spool") is None
