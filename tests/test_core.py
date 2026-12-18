import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from gujigi.bot import GujigiBot, make_bot
from gujigi.channels import CHANNELS, ChannelRef, category_name, resolve_channels
from gujigi.codex_worker import bounded_output, discover
from gujigi.collection import collect_once
from gujigi.collectors import AshbyCollector, GreenhouseCollector, LeverCollector
from gujigi.database import Store
from gujigi.discord_ui import posting_embed, safe
from gujigi.main import run
from gujigi.models import Category, CompensationType, EnrichmentStatus, FieldStatus, Job, MatchState
from gujigi.policy import assess_qualification, classify, disqualified, eligible
from gujigi.schedule import due_today, reminder_offsets


def test_classification():
    assert classify("Junior Backend Engineer") == Category.BACKEND
    assert classify("DevOps Engineer") == Category.DEVOPS
    assert classify("Technical PM") == Category.PM
    assert classify("Junior Business Development Manager") == Category.OTHER
    assert classify("주니어 소프트웨어 개발자") == Category.JUNIOR


def test_education():
    job = Job(
        company="A",
        title="Backend",
        url="https://example.com/job",
        source="fixture",
        entry_level=True,
        employment_type="Full-time",
        education_text="학사 우대",
    )
    assert eligible(job)[0]
    job.education_text = "학사 필수"
    assert assess_qualification(job).education == MatchState.MISMATCH
    assert not disqualified(job)[0]
    job.education_text = None
    job.title = "Senior Backend Engineer"
    job.entry_level = None
    assert not eligible(job)[0]


def test_original_requirement_overrides_short_education_excerpt():
    job = Job(
        company="LVIS",
        title="Backend Software Engineer",
        url="https://apply.workable.com/j/D4917A0004",
        source="workable:lvis-team",
        employment_type="Full-time",
        education_text="degree in Computer Science",
        evidence=[
            (
                "Requirements Basic Qualifications 0–5 years of experience. Fresh graduates "
                "are welcome. Bachelor's degree in Computer Science, Electrical Engineering, "
                "or a related technical field. Preferred Qualifications AWS experience."
            )
        ],
    )
    assert assess_qualification(job).education == MatchState.MISMATCH
    assert not disqualified(job)[0]


def test_mandatory_bachelors_or_masters_degree_is_excluded():
    job = Job(
        company="Commvault",
        title="Software Engineer - Automation",
        url="https://job-boards.greenhouse.io/commvault/jobs/5349236008",
        source="greenhouse:commvault",
        employment_type="Full Time",
        education_text="Bachelor’s or Master’s degree in Computer Science",
        evidence=[
            (
                "Qualifications: New college graduate, or 1+ year of industry experience. "
                "Bachelor’s or Master’s degree in Computer Science, Engineering, or a related field. "
                "Nice to Have: cloud experience."
            )
        ],
    )
    assert assess_qualification(job).education == MatchState.MISMATCH
    assert not disqualified(job)[0]


def test_degree_or_one_year_experience_remains_eligible():
    job = Job(
        company="Moloco",
        title="QA Engineer (1-Year Contract)",
        url="https://job-boards.greenhouse.io/moloco/jobs/8003052003",
        source="greenhouse:moloco",
        employment_type="Contract",
        education_text="degree in computer science",
        evidence=[
            (
                "Qualifications: Degree in Computer Science or at least one year of "
                "software-testing experience. Design and build an automated testing framework."
            )
        ],
    )
    assert eligible(job) == (True, "eligible")
    assert assess_qualification(job).education == MatchState.MATCH


@pytest.mark.asyncio
async def test_store(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    await store.initialize()
    async with store.connect() as db:
        versions = await db.execute_fetchall(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
        columns = await db.execute_fetchall("PRAGMA table_info(sources)")
        assert versions == [
            (1,),
            (2,),
            (3,),
            (4,),
            (5,),
            (6,),
            (7,),
            (8,),
            (9,),
            (10,),
            (11,),
            (12,),
            (13,),
            (14,),
            (15,),
            (16,),
            (17,),
            (18,),
        ]
        assert {column[1] for column in columns} >= {
            "verified_at",
            "rate_limit_seconds",
            "limitations",
        }
    job = Job(
        company="A",
        title="Backend",
        url="https://example.com/job",
        source="fixture",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    assert await store.add(job)
    assert not await store.add(job)


@pytest.mark.asyncio
async def test_save_preserves_enrichment_fields_across_a_sparser_rediscovery(tmp_path):
    """V2.3 Phase 4: Store.save() must not wholesale-replace the stored Job payload --
    an ordinary rediscovery (e.g. the same posting re-crawled the next day with a Job
    object that has never heard of enrichment fields) must not erase what a prior
    enrichment pass confirmed."""
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    enriched = Job(
        company="A",
        title="Backend",
        url="https://example.com/job",
        source="fixture",
        original_verified=True,
        verified_at=datetime.now(UTC),
        benefits=["4대 보험"],
        mandatory_qualifications=["Kotlin 3년 이상"],
        compensation_type=CompensationType.FIXED,
        compensation_min=50_000_000,
        enrichment_status=EnrichmentStatus.COMPLETE,
    )
    job_id, created = await store.save(enriched)
    assert created

    rediscovered = Job(
        company="A",
        title="Backend",
        url="https://example.com/job",
        source="fixture",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    saved_id, created_again = await store.save(rediscovered)
    assert saved_id == job_id
    assert not created_again

    reloaded = await store.job(job_id)
    assert reloaded.benefits == ["4대 보험"]
    assert reloaded.mandatory_qualifications == ["Kotlin 3년 이상"]
    assert reloaded.compensation_min == 50_000_000
    assert reloaded.enrichment_status == EnrichmentStatus.COMPLETE


@pytest.mark.asyncio
async def test_enrichment_statistics_counts_by_status_scoped_to_enrichable_evidence(tmp_path):
    """V2.3 Phase 9: only counts jobs enrichment actually runs against -- an UNVERIFIED
    job was never a candidate for enrichment in the first place and must not appear."""
    from gujigi.models import EvidenceState

    store = Store(tmp_path / "enrichment-stats.db")
    await store.initialize()
    await store.save(
        Job(
            company="A",
            title="Backend",
            url="https://job-boards.greenhouse.io/a/jobs/1",
            source="greenhouse:a",
            original_verified=True,
            evidence_state=EvidenceState.VERIFIED_ORIGINAL,
            verified_at=datetime.now(UTC),
            enrichment_status=EnrichmentStatus.COMPLETE,
        )
    )
    await store.save(
        Job(
            company="B",
            title="Backend",
            url="https://job-boards.greenhouse.io/b/jobs/1",
            source="greenhouse:b",
            original_verified=True,
            evidence_state=EvidenceState.VERIFIED_ORIGINAL,
            verified_at=datetime.now(UTC),
            enrichment_status=EnrichmentStatus.FAILED,
        )
    )
    # UNVERIFIED jobs are rejected by Store.save() itself (see STORABLE_EVIDENCE_STATES),
    # so simulate one directly to exercise enrichment_statistics()'s own SQL filter --
    # defense in depth against a hypothetical future non-enrichable storable state.
    unverified = Job(
        company="C",
        title="Backend",
        url="https://job-boards.greenhouse.io/c/jobs/1",
        source="greenhouse:c",
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        verified_at=datetime.now(UTC),
        enrichment_status=EnrichmentStatus.COMPLETE,
    )
    async with store.connect() as db:
        await db.execute(
            "INSERT INTO jobs(identity_key,url,data,status,verified_at,attempted_at,"
            "evidence_state,application_status) VALUES(?,?,?,?,?,?,?,?)",
            (
                None,
                str(unverified.url),
                unverified.model_dump_json(),
                "UNKNOWN",
                unverified.verified_at.isoformat(),
                unverified.verified_at.isoformat(),
                "UNVERIFIED",
                "NOT_APPLIED",
            ),
        )
        await db.commit()
    assert await store.enrichment_statistics() == {"COMPLETE": 1, "FAILED": 1}


@pytest.mark.asyncio
async def test_region_statistics_use_a_bounded_recent_window_not_all_time_cumulative(
    tmp_path,
):
    """V2.2 Phase 4: a region that was productive long ago but has gone quiet recently
    must not keep outranking one with better results in the actual recent window."""
    store = Store(tmp_path / "region-window.db")
    await store.initialize()
    old_day = (datetime.now(UTC) - timedelta(days=30)).date().isoformat()
    recent_day = datetime.now(UTC).date().isoformat()
    async with store.connect() as db:
        await db.execute(
            "INSERT INTO region_statistics_daily(region,day,verified,eligible,"
            "search_evidence_only) VALUES('SEOUL',?,50,50,0)",
            (old_day,),
        )
        await db.execute(
            "INSERT INTO region_statistics_daily(region,day,verified,eligible,"
            "search_evidence_only) VALUES('GWANGJU_JEONNAM',?,3,3,0)",
            (recent_day,),
        )
        await db.commit()
    windowed = await store.region_statistics(window_days=14)
    assert "SEOUL" not in windowed  # outside the 14-day window
    assert windowed["GWANGJU_JEONNAM"]["eligible"] == 3
    # window_days=None falls back to the true all-time total, for callers that
    # explicitly want it.
    unbounded = await store.region_statistics(window_days=None)
    assert unbounded == {}  # the old cumulative `region_statistics` table, not seeded here


@pytest.mark.asyncio
async def test_record_region_statistics_accumulates_within_the_same_day(tmp_path):
    store = Store(tmp_path / "region-same-day.db")
    await store.initialize()
    await store.record_region_statistics({"SEOUL": 2}, {"SEOUL": 2}, {})
    await store.record_region_statistics({"SEOUL": 3}, {"SEOUL": 3}, {})
    stats = await store.region_statistics(window_days=14)
    assert stats["SEOUL"]["verified"] == 5
    assert stats["SEOUL"]["eligible"] == 5


@pytest.mark.asyncio
async def test_source_identifier_survives_canonical_url_change(tmp_path):
    store = Store(tmp_path / "identity.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/10",
        source="greenhouse:example",
        external_id="10",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    original_id, created = await store.save(job)
    assert created
    job.url = "https://boards.greenhouse.io/example/jobs/10"
    assert await store.save(job) == (original_id, False)
    assert await store.find_job_id(job) == original_id
    assert str((await store.job(original_id)).url) == str(job.url)
    assert await store.counts() == (1, 1)


@pytest.mark.asyncio
async def test_collection_pipeline_and_backup(tmp_path):
    def response(request):
        assert request.url.host == "boards-api.greenhouse.io"
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 10,
                        "title": "Junior Backend Engineer",
                        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/10",
                        "location": {"name": "Seoul, South Korea"},
                        "content": "<p>Full-time entry-level backend engineering with Java.</p>",
                    }
                ]
            },
        )

    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    first = await collect_once(
        store, [GreenhouseCollector({"Example": "example"}, httpx.MockTransport(response))]
    )
    assert (first.discovered, first.verified, first.eligible, first.created) == (1, 1, 1, 1)
    assert await store.counts() == (1, 1)
    second = await collect_once(
        store, [GreenhouseCollector({"Example": "example"}, httpx.MockTransport(response))]
    )
    assert (second.duplicate, second.created) == (1, 0)
    assert await store.counts() == (1, 1)
    restored = Store(tmp_path / "restored.db")
    await store.backup(restored.path)
    assert await restored.counts() == (1, 1)


def test_unparsed_education_is_explicit():
    job = Job(company="A", title="Backend", url="https://example.com/job", source="fixture")
    assert job.education_status == FieldStatus.UNPARSED


def test_embed_limits_and_mentions():
    job = Job(
        company="@everyone",
        title="Backend",
        url="https://example.com/jobs/4",
        source="fixture",
        responsibilities="A" * 10000,
        category=Category.BACKEND,
    )
    embed = posting_embed(job, 4)
    assert "@everyone" not in embed.title
    assert all(len(field.value) <= 500 for field in embed.fields)
    assert embed.footer.text == "Gujigi job:4"
    assert "@here" not in safe("@here")


def test_channel_mapping_rejects_ambiguity():
    channels = [
        ChannelRef(index, name, "⭐ " + category)
        for index, (category, name) in enumerate(
            (
                pair
                for category, names in CHANNELS.items()
                for pair in ((category, item) for item in names)
            ),
            start=1,
        )
    ]
    assert len(resolve_channels(channels)) == 9
    with pytest.raises(ValueError):
        resolve_channels(channels + [channels[0]])
    with pytest.raises(ValueError):
        resolve_channels(channels[:-1])
    assert category_name("📌 OVERVIEW") == "OVERVIEW"
    assert category_name("Unrelated OVERVIEW") == ""


@pytest.mark.asyncio
async def test_fixture_cli_twice(tmp_path):
    fixture = tmp_path / "jobs.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "company": "Example",
                    "title": "Junior Backend Engineer",
                    "url": "https://example.com/jobs/1",
                    "source": "fixture",
                    "external_id": "1",
                    "status": "OPEN",
                    "location": "Seoul",
                    "career_text": "Entry level",
                    "entry_level": True,
                    "career_status": "PRESENT",
                    "education_status": "UNSPECIFIED",
                    "employment_status": "PRESENT",
                    "employment_type": "Full-time",
                    "original_verified": True,
                    "verified_at": datetime.now(UTC).isoformat(),
                }
            ]
        ),
        encoding="utf-8",
    )
    database = tmp_path / "jobs.db"
    first = await run(["collect", "--database", str(database), "--fixture", str(fixture)])
    second = await run(["collect", "--database", str(database), "--fixture", str(fixture)])
    assert (first.created, second.duplicate) == (1, 1)
    assert await Store(database).counts() == (1, 1)
    backup = tmp_path / "backup.db"
    assert await run(["backup", "--database", str(database), "--target", str(backup)]) == backup
    assert await Store(backup).counts() == (1, 1)


@pytest.mark.asyncio
async def test_fixture_cannot_impersonate_permitted_source(tmp_path):
    fixture = tmp_path / "spoof.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "company": "Synthetic",
                    "title": "Backend Engineer",
                    "url": "https://job-boards.greenhouse.io/example/jobs/1",
                    "source": "greenhouse:example",
                    "employment_type": "Full-time",
                    "employment_status": "PRESENT",
                    "career_status": "UNSPECIFIED",
                    "education_status": "UNSPECIFIED",
                    "location": "Seoul",
                    "original_verified": True,
                    "verified_at": datetime.now(UTC).isoformat(),
                }
            ]
        ),
        encoding="utf-8",
    )
    await run(["collect", "--database", str(tmp_path / "fixture.db"), "--fixture", str(fixture)])
    async with Store(tmp_path / "fixture.db").connect() as db:
        sources = await db.execute_fetchall("SELECT source FROM job_sources")
    assert sources == [("fixture",)]


@pytest.mark.asyncio
async def test_delivery_state_and_recovery(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/2",
        source="fixture",
        category=Category.BACKEND,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, created = await store.save(job)
    assert created
    assert await store.mark_sending(job_id, "BACKEND")
    await store.recover_sending()
    pending = await store.pending_messages()
    assert [(row[0], row[2]) for row in pending] == [(job_id, "UNCERTAIN")]
    await store.mark_reconciled(job_id, "BACKEND", 123)
    assert await store.pending_messages() == []
    assert await store.sent_messages() == [(job_id, "BACKEND", "123")]


@pytest.mark.asyncio
async def test_run_recovery(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    run_id = await store.start_run("automatic", "2026-12-04")
    assert run_id is not None
    assert await store.start_run("automatic", "2026-12-04") is None
    await store.recover_runs()
    assert await store.start_run("automatic", "2026-12-04") == run_id
    await store.finish_run(run_id, "SUCCESS", "{}")
    assert await store.automatic_run_done("2026-12-04")


@pytest.mark.asyncio
async def test_failed_daily_run_retries_once(tmp_path):
    store = Store(tmp_path / "retry.db")
    await store.initialize()
    run_id = await store.start_run("automatic", "2026-12-04")
    await store.finish_run(run_id, "FAILED", "{}")
    assert await store.start_run("automatic", "2026-12-04") == run_id
    await store.finish_run(run_id, "FAILED", "{}")
    assert await store.start_run("automatic", "2026-12-04") is None


def test_kst_schedule_and_reminders():
    from datetime import date, time

    current = datetime(2026, 12, 3, 22, tzinfo=UTC)
    assert due_today(current, time(7), False)
    assert not due_today(current, time(7), True)
    assert reminder_offsets(current, date(2026, 12, 7)) == (3,)


@pytest.mark.asyncio
async def test_favorite_reminder_is_idempotent(tmp_path):
    from datetime import date

    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/3",
        source="fixture",
        category=Category.BACKEND,
        status="OPEN",
        deadline=date(2026, 12, 7),
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    await store.favorite(job_id, True)
    assert len(await store.due_favorites("2026-12-04")) == 1
    await store.mark_reminder(job_id, "2026-12-07", 3)
    assert await store.due_favorites("2026-12-04") == []


@pytest.mark.asyncio
async def test_recheck_is_distributed_and_favorites_are_daily(tmp_path):
    from datetime import timedelta

    store = Store(tmp_path / "recheck.db")
    await store.initialize()
    today = datetime.now(UTC).date()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/recheck",
        source="fixture",
        original_verified=True,
        verified_at=datetime.now(UTC) - timedelta(days=15),
    )
    job_id, _ = await store.save(job)
    due_day = next(
        today + timedelta(days=offset)
        for offset in range(7)
        if job_id % 7 == (today + timedelta(days=offset)).toordinal() % 7
    )
    assert await store.should_recheck(job_id, due_day)
    assert not await store.should_recheck(job_id, due_day + timedelta(days=1))
    await store.favorite(job_id, True)
    assert await store.should_recheck(job_id, due_day + timedelta(days=1))


@pytest.mark.asyncio
async def test_missing_from_successful_feed_records_attempt_without_closing(tmp_path):
    from datetime import timedelta

    from gujigi.schedule import KST

    class EmptyGreenhouse:
        name = "greenhouse"
        errors = ()

        async def collect(self):
            return []

    store = Store(tmp_path / "missing.db")
    await store.initialize()
    old_time = datetime.now(UTC) - timedelta(days=10)
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://job-boards.greenhouse.io/example/jobs/42",
        source="greenhouse:example",
        external_id="42",
        status="OPEN",
        original_verified=True,
        verified_at=old_time,
    )
    job_id, _ = await store.save(job)
    await store.favorite(job_id, True)
    summary = await collect_once(store, [EmptyGreenhouse()])
    assert summary.collector_status == {"greenhouse": "SUCCESS"}
    assert (await store.job(job_id)).status == "OPEN"
    async with store.connect() as db:
        rows = await db.execute_fetchall(
            "SELECT verified_at,attempted_at FROM jobs WHERE id=?", (job_id,)
        )
    assert rows[0][0] == old_time.isoformat()
    assert rows[0][1] != old_time.isoformat()
    assert not await store.should_recheck(job_id, datetime.now(KST).date())


@pytest.mark.asyncio
async def test_lever_documented_feed_normalization(tmp_path):
    def response(request):
        assert request.url.host == "api.lever.co"
        return httpx.Response(
            200,
            json=[
                {
                    "id": "abc",
                    "text": "Junior Backend Engineer",
                    "hostedUrl": "https://jobs.lever.co/example/abc",
                    "categories": {"location": "Seoul, South Korea", "commitment": "Full-time"},
                    "descriptionPlain": "Entry-level backend development with Go.",
                }
            ],
        )

    store = Store(tmp_path / "lever.db")
    await store.initialize()
    summary = await collect_once(
        store, [LeverCollector({"Example": "example"}, httpx.MockTransport(response))]
    )
    assert (summary.discovered, summary.eligible, summary.created) == (1, 1, 1)
    assert await store.counts() == (1, 1)


@pytest.mark.asyncio
async def test_lever_uses_explicit_posting_location_when_ats_location_is_company_label(tmp_path):
    def response(request):
        assert request.url.host == "api.lever.co"
        base = {
            "categories": {"location": "EXAMPLE", "commitment": "Full-time"},
            "descriptionPlain": "Backend development.",
            "country": "KR",
        }
        rows = [
            {
                **base,
                "id": "local",
                "text": "Junior Backend Engineer",
                "hostedUrl": "https://jobs.lever.co/example/local",
                "additionalPlain": "[근무장소]\n회사 연구소 (판교)\n[급여수준]\n협의",
            },
            {
                **base,
                "id": "unknown",
                "text": "Junior Backend Engineer",
                "hostedUrl": "https://jobs.lever.co/example/unknown",
                "additionalPlain": "한국 본사 소개만 있습니다.",
            },
            {
                **base,
                "id": "overseas",
                "text": "Junior Backend Engineer",
                "hostedUrl": "https://jobs.lever.co/example/overseas",
                "country": "US",
                "additionalPlain": "[근무장소]\n서울",
            },
        ]
        return httpx.Response(200, json=rows)

    store = Store(tmp_path / "lever-location.db")
    await store.initialize()
    summary = await collect_once(
        store, [LeverCollector({"Example": "example"}, httpx.MockTransport(response))]
    )
    assert summary.discovered == summary.verified == 1
    assert summary.region_verified == {"GYEONGGI_INCHEON": 1}
    assert summary.created == 1


@pytest.mark.asyncio
async def test_lever_contract_commitment_is_preserved(tmp_path):
    def response(request):
        assert request.url.host == "api.lever.co"
        return httpx.Response(
            200,
            json=[
                {
                    "id": "contract-role",
                    "text": "Junior Backend Engineer",
                    "hostedUrl": "https://jobs.lever.co/example/contract-role",
                    "categories": {
                        "location": "Seoul, South Korea",
                        "commitment": "Contract (Fixed-term)",
                    },
                    "descriptionPlain": "Entry-level backend development with Go.",
                }
            ],
        )

    store = Store(tmp_path / "lever-contract.db")
    await store.initialize()
    collector = LeverCollector({"Example": "example"}, httpx.MockTransport(response))
    jobs = await collector.collect()
    assert len(jobs) == 1
    assert jobs[0].employment_type == "계약직"
    summary = await collect_once(store, [collector])
    assert (summary.discovered, summary.verified, summary.eligible, summary.invalid) == (
        1,
        1,
        1,
        0,
    )


@pytest.mark.asyncio
async def test_ashby_public_feed_normalization(tmp_path):
    def response(request):
        assert request.url.host == "api.ashbyhq.com"
        return httpx.Response(
            200,
            json={
                "apiVersion": "1",
                "jobs": [
                    {
                        "title": "Junior Backend Engineer",
                        "jobUrl": "https://jobs.ashbyhq.com/example/8673f35a-c56f-4250-92be-d2fd1eb6e48f",
                        "location": "Seoul, Korea",
                        "employmentType": "FullTime",
                        "isListed": True,
                        "descriptionPlain": "Required Qualifications: Python. Preferred Qualifications: 5 years experience.",
                        "publishedAt": "2026-12-01T10:00:00+00:00",
                    }
                ],
            },
        )

    store = Store(tmp_path / "ashby.db")
    await store.initialize()
    summary = await collect_once(
        store, [AshbyCollector({"Example": "example"}, httpx.MockTransport(response))]
    )
    assert (summary.verified, summary.eligible, summary.created) == (1, 1, 1)
    assert await store.counts() == (1, 1)


@pytest.mark.asyncio
async def test_known_posting_closure_preserves_delivery(tmp_path):
    class Collector:
        name = "fixture"

        def __init__(self, posting):
            self.posting = posting
            self.errors = []

        async def collect(self):
            return [self.posting]

    store = Store(tmp_path / "closed.db")
    await store.initialize()
    posting = Job(
        company="Example",
        title="Junior Backend Engineer",
        url="https://example.com/jobs/closed",
        source="fixture",
        external_id="closed",
        category=Category.BACKEND,
        status="OPEN",
        location="Seoul",
        employment_type="Full-time",
        employment_status="PRESENT",
        education_status="UNSPECIFIED",
        career_status="UNSPECIFIED",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    initial = await collect_once(store, [Collector(posting)])
    assert initial.created == 1
    posting.status = "CLOSED"
    closed = await collect_once(store, [Collector(posting)])
    assert (closed.closed, len(closed.updated_ids)) == (1, 1)
    assert (await store.job(closed.updated_ids[0])).status == "CLOSED"
    assert await store.counts() == (1, 1)
    repeated = await collect_once(store, [Collector(posting)])
    assert (repeated.closed, repeated.duplicate) == (0, 1)
    posting.status = "OPEN"
    reopened = await collect_once(store, [Collector(posting)])
    assert (reopened.created, reopened.duplicate, len(reopened.updated_ids)) == (0, 1, 1)
    assert (await store.job(reopened.updated_ids[0])).status == "OPEN"


@pytest.mark.asyncio
async def test_collector_failure_isolated_and_empty_is_unconfigured(tmp_path):
    class Failed:
        name = "failed"

        async def collect(self):
            raise TypeError("bad upstream record")

    class Empty:
        name = "empty"

        def __init__(self):
            self.errors = []

        async def collect(self):
            return []

    store = Store(tmp_path / "failure.db")
    await store.initialize()
    outcome = await collect_once(store, [Failed(), Empty()])
    assert outcome.failures == 1
    assert outcome.collector_status == {"failed": "FAILED", "empty": "SUCCESS"}
    no_sources = await collect_once(store, [])
    assert no_sources.failures == 1
    assert no_sources.collector_status == {"ordinary": "UNCONFIGURED"}


@pytest.mark.asyncio
async def test_partial_candidates_survive_collector_timeout(tmp_path):
    posting = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/partial",
        source="fixture",
        status="OPEN",
        location="Seoul",
        career_status="UNSPECIFIED",
        education_status="UNSPECIFIED",
        employment_status="PRESENT",
        employment_type="Full-time",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )

    class TimedOut:
        name = "timed-out"
        errors = ()

        def __init__(self):
            self.partial_jobs = []

        async def collect(self):
            self.partial_jobs.append(posting)
            raise TimeoutError("board deadline exceeded")

    store = Store(tmp_path / "partial.db")
    await store.initialize()
    first = await collect_once(store, [TimedOut()])
    assert (first.discovered, first.created, first.failures) == (1, 1, 1)
    assert first.collector_status == {"timed-out": "PARTIAL_SUCCESS"}
    assert await store.counts() == (1, 1)
    second = await collect_once(store, [TimedOut()])
    assert (second.created, second.duplicate) == (0, 1)
    assert await store.counts() == (1, 1)


@pytest.mark.asyncio
async def test_owner_keyword_extends_category_without_overriding_specific_role(tmp_path):
    class Collector:
        name = "fixture"
        errors = ()

        async def collect(self):
            return [
                Job(
                    company="Example",
                    title="API Specialist",
                    url="https://example.com/jobs/api-specialist",
                    source="fixture",
                    status="OPEN",
                    location="Seoul",
                    career_status="UNSPECIFIED",
                    education_status="UNSPECIFIED",
                    employment_status="PRESENT",
                    employment_type="Full-time",
                    original_verified=True,
                    verified_at=datetime.now(UTC),
                )
            ]

    store = Store(tmp_path / "keywords.db")
    await store.initialize()
    await store.add_keyword("BACKEND", "API Specialist")
    summary = await collect_once(store, [Collector()])
    assert (summary.created, summary.categories) == (1, {"BACKEND": 1})


@pytest.mark.asyncio
async def test_discord_command_registration_and_source_policy(tmp_path):
    store = Store(tmp_path / "bot.db")
    bot = GujigiBot(store, {}, 42, None)
    try:
        await bot.setup_hook()
        names = {command.name for command in bot.tree.get_commands()}
        assert names == {
            "collect",
            "status",
            "stats",
            "weekly",
            "enrich",
            "help",
            "keywords",
            "sources",
            "settings",
            "candidates",
        }
        assert not await store.set_source_enabled("unknown", True)
        assert await store.set_source_enabled("greenhouse", True)
        assert not await store.set_source_enabled("ashby", True)
    finally:
        await bot.close()


def test_production_startup_rejects_missing_recruitment_boards(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-value-only")
    monkeypatch.setenv("OWNER_USER_ID", "42")
    monkeypatch.delenv("GREENHOUSE_BOARDS", raising=False)
    monkeypatch.delenv("LEVER_SITES", raising=False)
    with pytest.raises(RuntimeError, match="board"):
        make_bot()


@pytest.mark.asyncio
async def test_codex_worker_is_unavailable_without_dedicated_auth(tmp_path):
    status, candidates, web_search_events, diagnostic = await discover(tmp_path)
    assert (status, candidates, web_search_events, diagnostic) == ("AUTH_REQUIRED", [], 0, "")


@pytest.mark.asyncio
async def test_codex_output_limit():
    import asyncio
    from types import SimpleNamespace

    stream = asyncio.StreamReader()
    stream.feed_data(b"a" * 11)
    stream.feed_eof()

    async def wait():
        return 0

    buffer = bytearray()
    with pytest.raises(ValueError, match="exceeded"):
        await bounded_output(SimpleNamespace(stdout=stream, wait=wait), buffer, limit=10)
