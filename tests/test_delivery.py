from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from gujigi.ai_candidates import SearchEvidenceCollector, VerifiedCandidateCollector
from gujigi.bot import GujigiBot
from gujigi.codex_worker import Candidate
from gujigi.collection import collect_once
from gujigi.database import Store
from gujigi.delivery import _discovered_today, deliver_pending
from gujigi.models import Category, EvidenceState, Grade, Job, RecruitmentStatus


class Channel:
    def __init__(self):
        self.guild = SimpleNamespace(me=SimpleNamespace(id=1))
        self.messages = []

    async def send(self, *, embed, view, allowed_mentions):
        message = SimpleNamespace(
            id=100 + len(self.messages),
            author=self.guild.me,
            embeds=[embed],
            view=view,
        )

        async def edit(**changes):
            for key, value in changes.items():
                setattr(message, key, value)

        async def delete():
            self.messages.remove(message)

        message.edit = edit
        message.delete = delete
        self.messages.append(message)
        return message

    async def history(self, *, limit):
        for message in self.messages[:limit]:
            yield message

    async def fetch_message(self, message_id):
        return next(message for message in self.messages if message.id == message_id)


@pytest.mark.asyncio
async def test_delivery_reconciles_after_recording_gap(tmp_path):
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/4",
        source="fixture",
        category=Category.BACKEND,
        employment_type="Full-time",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    channel = Channel()
    assert await deliver_pending(store, {"BACKEND": channel}, allow_fixture=True) == (1, 0, 1)
    assert len(channel.messages) == 1
    channel.messages[0].author = SimpleNamespace(id=1)
    assert await deliver_pending(store, {"BACKEND": channel}, allow_fixture=True) == (0, 0, 0)
    async with store.connect() as db:
        await db.execute(
            "UPDATE job_messages SET state='SENDING',message_id=NULL WHERE job_id=?",
            (job_id,),
        )
        await db.commit()
    assert await deliver_pending(store, {"BACKEND": channel}, allow_fixture=True) == (0, 0, 0)
    assert len(channel.messages) == 1
    assert await store.sent_messages() == [(job_id, "BACKEND", "100")]


@pytest.mark.asyncio
async def test_initial_send_includes_the_detail_button_when_a_factory_is_given(tmp_path):
    """V2.3 Phase 7/8: deliver_pending's initial-send path is a 5th posting_view() call
    site distinct from the refresh paths -- a brand-new delivery must get the "상세정보
    보기" button immediately, not only after the next refresh cycle picks it up."""
    store = Store(tmp_path / "jobs.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/detail-button",
        source="fixture",
        category=Category.BACKEND,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    channel = Channel()
    sent = await deliver_pending(
        store,
        {"BACKEND": channel},
        detail_callback_factory=lambda target_id: lambda interaction: None,
        allow_fixture=True,
    )
    assert sent == (1, 0, 1)
    custom_ids = [item.custom_id for item in channel.messages[0].view.children if item.custom_id]
    assert f"gujigi:detail:{job_id}" in custom_ids


@pytest.mark.asyncio
async def test_unapproved_source_never_reaches_discord(tmp_path):
    store = Store(tmp_path / "policy.db")
    await store.initialize()
    await store.register_source(
        "ashby",
        "https://developers.ashbyhq.com/docs/public-job-posting-api",
        policy_status="POLICY_UNCONFIRMED",
        enabled=False,
    )
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://jobs.ashbyhq.com/example/8673f35a-c56f-4250-92be-d2fd1eb6e48f",
        source="ashby:example",
        category=Category.BACKEND,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    await store.save(job)
    channel = Channel()
    assert await deliver_pending(store, {"BACKEND": channel}) == (0, 0, 0)
    assert channel.messages == []
    assert not await store.set_source_enabled("ashby", True)


@pytest.mark.asyncio
async def test_delivery_budget_caps_new_sends_per_channel_not_reconciliation(tmp_path):
    """A large backlog drains gradually instead of flooding a channel in one run."""
    store = Store(tmp_path / "budget.db")
    await store.initialize()
    for index in range(5):
        job = Job(
            company=f"Example{index}",
            title="Backend Engineer",
            url=f"https://careers.example.com/jobs/{index}",
            source=f"codex-search:corporate:example{index}.com",
            category=Category.BACKEND,
            evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
            original_verified=False,
            verified_at=datetime.now(UTC),
        )
        await store.save(job)
    channel = Channel()
    sent, uncertain, new_discovery = await deliver_pending(
        store, {"BACKEND": channel}, max_per_channel=2
    )
    assert (sent, uncertain, new_discovery) == (2, 0, 2)
    assert len(channel.messages) == 2
    remaining, _ = await store.counts()
    assert remaining == 5
    # The rest stay PENDING and drain on a later call rather than being lost or duplicated.
    sent_again, _, _ = await deliver_pending(store, {"BACKEND": channel}, max_per_channel=2)
    assert sent_again == 2
    assert len(channel.messages) == 4


@pytest.mark.asyncio
async def test_search_evidence_only_posting_reaches_discord_without_registered_source(tmp_path):
    """The discovery-to-delivery fix: an unregistered search-evidence source still delivers,
    unlike a fully-verified posting from the same kind of unapproved source."""
    store = Store(tmp_path / "search-evidence-delivery.db")
    await store.initialize()
    job = Job(
        company="Pilsang",
        title="Backend Developer",
        url="https://careers.pilsang.example/jobs/1",
        source="codex-search:corporate:careers.pilsang.example",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        original_verified=False,
        verified_at=datetime.now(UTC),
    )
    await store.save(job)
    channel = Channel()
    assert await deliver_pending(store, {"BACKEND": channel}) == (1, 0, 1)
    assert len(channel.messages) == 1


@pytest.mark.asyncio
async def test_pending_posting_with_mandatory_degree_is_still_sent_with_mismatch(tmp_path):
    """A degree/experience mismatch is a graded label, not a delivery-blocking exclusion."""
    store = Store(tmp_path / "mismatch-pending.db")
    await store.initialize()
    job = Job(
        company="LVIS",
        title="Backend Software Engineer",
        url="https://apply.workable.com/j/D4917A0004",
        source="fixture",
        category=Category.BACKEND,
        education_text="degree in Computer Science",
        employment_type="Full-time",
        evidence=["Requirements Basic Qualifications Bachelor's degree in Computer Science."],
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    channel = Channel()
    assert await deliver_pending(store, {"BACKEND": channel}, allow_fixture=True) == (1, 0, 1)
    assert len(channel.messages) == 1
    assert await store.job(job_id) == job


@pytest.mark.asyncio
async def test_pending_posting_that_became_senior_only_is_not_sent(tmp_path):
    """True exclusions (policy.disqualified) still suppress a stale pending message."""
    store = Store(tmp_path / "disqualified-pending.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Senior Backend Engineer",
        url="https://example.com/jobs/senior-pending",
        source="fixture",
        category=Category.BACKEND,
        employment_type="Full-time",
        entry_level=None,
        status=RecruitmentStatus.OPEN,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    channel = Channel()
    assert await deliver_pending(store, {"BACKEND": channel}, allow_fixture=True) == (0, 0, 0)
    assert channel.messages == []
    assert await store.job(job_id) == job
    assert await store.pending_messages() == []


@pytest.mark.asyncio
async def test_favorite_removal_clears_pending_delivery_atomically(tmp_path):
    store = Store(tmp_path / "favorites.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/5",
        source="fixture",
        category=Category.BACKEND,
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    await store.favorite(job_id, True)
    assert await store.is_favorite(job_id)
    assert any(
        row[:4] == (job_id, "FAVORITE", "PENDING", job) for row in await store.pending_messages()
    )
    await store.favorite(job_id, False)
    assert not await store.is_favorite(job_id)
    assert all(row[1] != "FAVORITE" for row in await store.pending_messages())


@pytest.mark.asyncio
async def test_owner_favorite_interaction_and_unauthorized_rejection(tmp_path):
    store = Store(tmp_path / "buttons.db")
    await store.initialize()
    await store.register_source("greenhouse", "https://developers.greenhouse.io/job-board.html")
    await store.register_configured_board(
        "greenhouse", "example", "https://docs.greenhouse.io/job-board"
    )
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/6",
        source="greenhouse:example",
        category=Category.BACKEND,
        employment_type="Full-time",
        original_verified=True,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    bot = GujigiBot(store, {}, 42, 5)
    bot._connection.user = SimpleNamespace(id=1)
    channel = Channel()
    bot.channels_by_name["\uc990\uaca8\ucc3e\uae30"] = channel
    replies = []

    async def reply(*args, **kwargs):
        replies.append((args, kwargs))

    unauthorized = SimpleNamespace(
        user=SimpleNamespace(id=9),
        guild=SimpleNamespace(id=5),
        response=SimpleNamespace(send_message=reply),
    )
    owner = SimpleNamespace(
        user=SimpleNamespace(id=42),
        guild=SimpleNamespace(id=5),
        response=SimpleNamespace(defer=reply),
        followup=SimpleNamespace(send=reply),
    )
    try:
        callback = bot.favorite_callback(job_id)
        await callback(unauthorized)
        assert not await store.is_favorite(job_id)
        await callback(owner)
        assert await store.is_favorite(job_id)
        assert len(channel.messages) == 1
        await callback(owner)
        assert not await store.is_favorite(job_id)
        assert await store.message_id(job_id, "FAVORITE") is None
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_daily_summary_reconciles_uncertain_send(tmp_path):
    class SummaryChannel:
        def __init__(self):
            self.messages = []

        async def send(self, content, *, embed=None, allowed_mentions):
            message = SimpleNamespace(
                id=501,
                content=content,
                author=SimpleNamespace(id=1),
                allowed_mentions=allowed_mentions,
                embeds=[embed] if embed else [],
            )
            self.messages.append(message)
            return message

        async def history(self, *, limit):
            for message in self.messages[:limit]:
                yield message

    store = Store(tmp_path / "summary.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)
    bot._connection.user = SimpleNamespace(id=1)
    channel = SummaryChannel()
    bot.channels_by_name["\uc218\uc9d1-\uc694\uc57d"] = channel
    try:
        await store.prepare_daily_summary("2026-12-04", "<@42> daily summary")
        assert await bot.send_daily_summary("2026-12-04")
        assert await bot.send_daily_summary("2026-12-04")
        assert len(channel.messages) == 1
        async with store.connect() as db:
            await db.execute(
                "UPDATE daily_summaries SET state='SENDING',message_id=NULL "
                "WHERE local_date='2026-12-04'"
            )
            await db.commit()
        await store.recover_summaries()
        assert await bot.send_daily_summary("2026-12-04")
        assert len(channel.messages) == 1
        assert (await store.daily_summary("2026-12-04"))[0] == "SENT"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_candidate_lifecycle_reaches_delivered_only_after_real_send(tmp_path):
    """PENDING -> STORED (collect_once persists the Job) -> DELIVERED (deliver_pending
    actually sends it) -- never DELIVERED merely because a Job object was constructed."""
    store = Store(tmp_path / "lifecycle.db")
    await store.initialize()
    candidates = [
        Candidate(
            company="Pilsang",
            title="Backend Developer",
            url="https://careers.pilsang.example/jobs/55",
            location="Seoul",
            employment_type="정규직",
        )
    ]
    evidence_collector = VerifiedCandidateCollector(candidates, [], store)
    search_collector = SearchEvidenceCollector(evidence_collector, store)
    await collect_once(store, [evidence_collector, search_collector])

    async def status():
        async with store.connect() as db:
            rows = await db.execute_fetchall("SELECT status FROM candidate_queue")
            return rows[0][0]

    assert await status() == "STORED"
    channel = Channel()
    sent, _, _ = await deliver_pending(store, {"BACKEND": channel})
    assert sent == 1
    assert await status() == "DELIVERED"


@pytest.mark.asyncio
async def test_delivery_prioritizes_high_grade_over_old_low_grade_backlog(tmp_path):
    """Phase 7: the per-channel budget must drain high-grade postings first, not just the
    oldest job_id first -- otherwise a large low-grade backlog starves new S/A postings."""
    store = Store(tmp_path / "priority.db")
    await store.initialize()
    for index in range(5):
        job = Job(
            company=f"OldLowGrade{index}",
            title="Backend Developer",
            url=f"https://careers.example.com/old/{index}",
            source=f"codex-search:corporate:old{index}.example.com",
            category=Category.BACKEND,
            evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
            recommendation_grade=Grade.C,
            original_verified=False,
            verified_at=datetime.now(UTC),
        )
        await store.save(job)
    newer_high_grade = Job(
        company="NewHighGrade",
        title="Backend Developer",
        url="https://careers.example.com/new/1",
        source="codex-search:corporate:new1.example.com",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        recommendation_grade=Grade.S,
        original_verified=False,
        verified_at=datetime.now(UTC),
    )
    await store.save(newer_high_grade)
    channel = Channel()
    sent, _, _ = await deliver_pending(store, {"BACKEND": channel}, max_per_channel=1)
    assert sent == 1
    sent_embed = channel.messages[0].embeds[0]
    assert sent_embed.description == "**NewHighGrade**"


@pytest.mark.asyncio
async def test_reconciled_search_evidence_candidate_is_marked_delivered(tmp_path):
    """Independent review finding #1: a candidate whose send actually succeeded despite a
    transient HTTPException (so it got stuck UNCERTAIN) must still reach DELIVERED in
    candidate_queue once reconciliation confirms the message exists, not stay stuck STORED."""
    store = Store(tmp_path / "reconcile-candidate.db")
    await store.initialize()
    url = "https://careers.pilsang.example/jobs/77"
    assert await store.queue_candidate(url, "Pilsang", "Backend Developer", "candidate:x") == (
        "PENDING"
    )
    await store.mark_candidate_stored(url)
    job = Job(
        company="Pilsang",
        title="Backend Developer",
        url=url,
        source="codex-search:corporate:careers.pilsang.example",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        original_verified=False,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    async with store.connect() as db:
        await db.execute("UPDATE job_messages SET state='UNCERTAIN' WHERE job_id=?", (job_id,))
        await db.commit()

    class ReconcileChannel(Channel):
        async def history(self, *, limit):
            message = SimpleNamespace(
                id=500,
                author=self.guild.me,
                embeds=[SimpleNamespace(footer=SimpleNamespace(text=f"Gujigi job:{job_id}"))],
            )
            yield message

    channel = ReconcileChannel()
    await deliver_pending(store, {"BACKEND": channel})
    async with store.connect() as db:
        rows = await db.execute_fetchall("SELECT status FROM candidate_queue WHERE url=?", (url,))
    assert rows[0][0] == "DELIVERED"


@pytest.mark.asyncio
async def test_sent_new_discovery_distinguishes_today_from_older_backlog(tmp_path):
    """Phase 9 (V2.1): a large notified count can be almost entirely an older backlog
    finally reaching the front of the per-channel budget -- deliver_pending must report
    how many of today's sends are a job genuinely discovered today (KST)."""
    store = Store(tmp_path / "new-vs-backlog.db")
    await store.initialize()
    backlog = Job(
        company="OldBacklog",
        title="Backend Engineer",
        url="https://careers.example.com/backlog/1",
        source="codex-search:corporate:backlog.example.com",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        original_verified=False,
        verified_at=datetime.now(UTC),
    )
    fresh = Job(
        company="FreshToday",
        title="Backend Engineer",
        url="https://careers.example.com/fresh/1",
        source="codex-search:corporate:fresh.example.com",
        category=Category.BACKEND,
        evidence_state=EvidenceState.SEARCH_EVIDENCE_ONLY,
        original_verified=False,
        verified_at=datetime.now(UTC),
    )
    backlog_id, _ = await store.save(backlog)
    await store.save(fresh)
    async with store.connect() as db:
        await db.execute(
            "UPDATE jobs SET discovered_at=? WHERE id=?",
            ("2026-01-01 00:00:00", backlog_id),
        )
        await db.commit()
    channel = Channel()
    sent, uncertain, new_discovery = await deliver_pending(store, {"BACKEND": channel})
    assert (sent, uncertain) == (2, 0)
    assert new_discovery == 1  # only "fresh" was actually discovered today


def test_discovered_today_converts_utc_to_kst_before_comparing_dates():
    """A job discovered at 23:30 KST on day N is stored as ~14:30 UTC the same day, but
    one discovered at 00:30 KST on day N (right after the 07:00 KST daily run's own
    window, or any late-night manual run) is stored as ~15:30 UTC on day N-1 -- comparing
    raw UTC dates against a KST "today" would misclassify it as yesterday's backlog."""
    from datetime import date

    today_kst = date(2026, 12, 17)
    # 2026-12-17 00:30 KST == 2026-12-16 15:30 UTC
    assert _discovered_today("2026-12-16 15:30:00", today_kst) is True
    # 2026-12-16 23:30 KST == 2026-12-16 14:30 UTC
    assert _discovered_today("2026-12-16 14:30:00", today_kst) is False
    assert _discovered_today("not-a-timestamp", today_kst) is False
