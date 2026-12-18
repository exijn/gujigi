import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from gujigi.bot import GujigiBot
from gujigi.collection import Summary
from gujigi.database import Store


def interaction(user_id: int, channel_id: int, guild_id: int = 5):
    replies = []

    async def send_message(content=None, **options):
        replies.append((content, options))

    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        guild=SimpleNamespace(id=guild_id),
        channel_id=channel_id,
        response=SimpleNamespace(send_message=send_message),
        replies=replies,
    )


@pytest.mark.asyncio
async def test_management_requires_owner_guild_and_admin_channel(tmp_path):
    store = Store(tmp_path / "management.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    try:
        for subject in (
            interaction(41, 9),
            interaction(42, 8),
            interaction(42, 9, 6),
        ):
            await bot.stats_command(subject)
            assert subject.replies == [("권한이 없습니다.", {"ephemeral": True})]
        owner = interaction(42, 9)
        await bot.stats_command(owner)
        assert owner.replies[0][1]["embed"].title == "누적 통계"
        assert owner.replies[0][1]["ephemeral"] is True
        await bot.settings_time(owner, "06:30")
        assert await store.setting("collection_time", "07:00") == "06:30"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_stats_command_shows_learned_technology_preferences(tmp_path):
    """V2.2 Phase 5: an owner-accessible way to inspect the live feedback signal that
    delivery_priority actually uses."""
    from datetime import UTC, datetime

    from gujigi.models import Job

    store = Store(tmp_path / "stats-feedback.db")
    await store.initialize()
    for index in range(3):
        job = Job(
            company=f"Liked{index}",
            title="Backend Engineer",
            url=f"https://job-boards.greenhouse.io/liked{index}/jobs/1",
            source=f"greenhouse:liked{index}",
            original_verified=True,
            verified_at=datetime.now(UTC),
            technologies=["Java"],
        )
        await store.save(job)
        await store.favorite(index + 1, True)
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    try:
        owner = interaction(42, 9)
        await bot.stats_command(owner)
        embed = owner.replies[0][1]["embed"]
        field = next(f for f in embed.fields if f.name.startswith("학습된 기술 선호"))
        # technology_feedback_counts keys are casefolded for matching purposes; display
        # here is lowercase as a result (a cosmetic detail, not a correctness concern).
        assert "java" in field.value
        assert "선호:" in field.value
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_stats_command_shows_enrichment_status_breakdown(tmp_path):
    """V2.3 Phase 9: a concise enrichment-outcome summary on the existing /stats command,
    not a new reporting surface."""
    from datetime import UTC, datetime

    from gujigi.models import EnrichmentStatus, EvidenceState, Job

    store = Store(tmp_path / "stats-enrichment.db")
    await store.initialize()
    await store.save(
        Job(
            company="Complete",
            title="Backend Engineer",
            url="https://job-boards.greenhouse.io/complete/jobs/1",
            source="greenhouse:complete",
            original_verified=True,
            evidence_state=EvidenceState.VERIFIED_ORIGINAL,
            verified_at=datetime.now(UTC),
            enrichment_status=EnrichmentStatus.COMPLETE,
        )
    )
    await store.save(
        Job(
            company="Pending",
            title="Backend Engineer",
            url="https://job-boards.greenhouse.io/pending/jobs/1",
            source="greenhouse:pending",
            original_verified=True,
            evidence_state=EvidenceState.VERIFIED_ORIGINAL,
            verified_at=datetime.now(UTC),
        )
    )
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    try:
        owner = interaction(42, 9)
        await bot.stats_command(owner)
        embed = owner.replies[0][1]["embed"]
        field = next(f for f in embed.fields if f.name == "보강 현황")
        assert "완료 1건" in field.value
        assert "대기 중 1건" in field.value
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_weekly_command_aggregates_sent_daily_reports(tmp_path):
    """V2.2 Phase 9: a weekly view built from real sent daily reports, not a fabricated
    history -- days with nothing sent simply are not counted."""
    from gujigi.collection import Summary
    from gujigi.schedule import KST
    from gujigi.summary import summary_payload

    store = Store(tmp_path / "weekly.db")
    await store.initialize()
    today = datetime.now(KST).date()
    for offset, created, notified in ((0, 5, 3), (1, 2, 1)):
        local_date = (today - timedelta(days=offset)).isoformat()
        summary = Summary(
            created=created,
            notified=notified,
            notified_new_discovery=notified,
            grade_counts={"A": created},
        )
        content = summary_payload(summary, local_date, [])
        await store.prepare_daily_summary(local_date, content)
        assert await store.mark_summary_sending(local_date)
        await store.mark_summary_sent(local_date, 100 + offset)
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    try:
        owner = interaction(42, 9)
        await bot.weekly_command(owner)
        embed = owner.replies[0][1]["embed"]
        fields = {f.name: f.value for f in embed.fields}
        assert fields["신규 저장"] == "7건"
        assert fields["총 발송"] == "4건"
        assert "2건" in embed.description or "2건" in embed.title
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_weekly_command_reports_no_data_without_fabricating_it(tmp_path):
    store = Store(tmp_path / "weekly-empty.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    try:
        owner = interaction(42, 9)
        await bot.weekly_command(owner)
        embed = owner.replies[0][1]["embed"]
        assert any(f.name == "집계 불가" for f in embed.fields)
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_source_approval_requires_owner_career_evidence_and_collector_confirmation(
    tmp_path, monkeypatch
):
    store = Store(tmp_path / "approve.db")
    await store.initialize()
    await store.propose_board("greenhouse", "example")
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    calls = []

    async def collect(collector):
        calls.append(collector.boards)
        if len(calls) == 1:
            return []
        return [object()]

    monkeypatch.setattr("gujigi.bot.GreenhouseCollector.collect", collect)
    try:
        await bot.sources_approve(interaction(41, 9), "greenhouse:example", "x")
        subject = interaction(42, 9)
        await bot.sources_approve(
            subject, "greenhouse:example", "https://docs.greenhouse.io/job-board"
        )
        assert calls == []
        assert await store.pending_board("greenhouse:example") == "example"
        await bot.sources_approve(subject, "greenhouse:example", "https://example.com/careers")
        assert await store.pending_board("greenhouse:example") == "example"
        await bot.sources_approve(subject, "greenhouse:example", "https://example.com/careers")
        assert calls == [{"example": "example"}, {"example": "example"}]
        assert await store.pending_board("greenhouse:example") is None
        assert not await store.source_deliverable("greenhouse:example")
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_collection_records_interruption(tmp_path, monkeypatch):
    store = Store(tmp_path / "interrupted.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)

    async def cancelled(_source, *, trigger, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(bot, "_collect_locked", cancelled)
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.collect(manual=True)
        assert (await store.latest_run())[0] == "INTERRUPTED"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_operational_notice_is_unmentioned_and_failure_is_isolated(tmp_path):
    store = Store(tmp_path / "notice.db")
    bot = GujigiBot(store, {}, 42, 5)
    sent = []

    class Channel:
        async def send(self, *, embed, allowed_mentions):
            sent.append((embed, allowed_mentions))
            raise OSError("temporary Discord failure")

    bot.channels_by_name["\uc218\uc9d1-\ub85c\uadf8"] = Channel()
    try:
        await bot.operational_notice("@everyone collector failed")
        assert len(sent) == 1
        assert "@everyone" not in sent[0][0].description
        assert not sent[0][1].everyone
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_informational_commands_use_korean_ephemeral_embeds(tmp_path):
    store = Store(tmp_path / "information.db")
    await store.initialize()
    await store.add_keyword("BACKEND", "Java")
    await store.register_source("lever", "https://github.com/lever/postings-api")
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    subject = interaction(42, 9)
    try:
        for command in (
            bot.status_command,
            bot.stats_command,
            bot.help_app_command,
            bot.keywords_list,
            bot.sources_list,
            bot.settings_show,
        ):
            await command(subject)
        assert len(subject.replies) == 6
        assert all(content is None and options["ephemeral"] for content, options in subject.replies)
        embeds = [options["embed"] for _, options in subject.replies]
        assert [embed.title for embed in embeds] == [
            "구직이 운영 상태",
            "누적 통계",
            "구직이 명령어",
            "검색어",
            "수집원",
            "수집 설정",
        ]
        assert "백엔드: Java" in embeds[3].description
        assert "Lever" in embeds[4].description
        assert "enabled=" not in embeds[4].description
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_collection_result_is_an_ephemeral_embed(tmp_path, monkeypatch):
    store = Store(tmp_path / "manual-ui.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    sent = []

    async def acknowledge(*args, **kwargs):
        sent.append((args, kwargs))

    async def collect(_source, *, manual, **_kwargs):
        assert manual
        return Summary(discovered=4, verified=4, eligible=1, notified=1)

    monkeypatch.setattr(bot, "collect", collect)
    subject = interaction(42, 9)
    subject.response.defer = acknowledge
    subject.followup = SimpleNamespace(send=acknowledge)
    try:
        await bot.collect_command(subject, "lever")
        assert len(sent) == 2
        assert sent[1][1]["ephemeral"] is True
        embed = sent[1][1]["embed"]
        assert embed.title == "수동 수집 결과"
        assert "신규 발송 1건" in embed.description
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_enrich_command_runs_a_single_job_and_updates_its_message(tmp_path, monkeypatch):
    """V2.3 Phase 5: /enrich bypasses the scheduler's queue/cooldown for one job and
    updates its existing Discord message via update_posting_messages, never resending."""
    from datetime import UTC, datetime

    from gujigi.models import EvidenceState, Job

    store = Store(tmp_path / "enrich-command.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="greenhouse:example",
        original_verified=True,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    bot = GujigiBot(store, {}, 42, 5, codex_spool=tmp_path / "spool")
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    updated_messages = []

    async def fake_update_posting_messages(target_id, target_job):
        updated_messages.append((target_id, target_job))

    async def fake_enrich_single_job(target_id, *, store, spool_root, timeout=150):
        assert target_id == job_id
        return job.model_copy(update={"benefits": ["4대 보험"]})

    monkeypatch.setattr(bot, "update_posting_messages", fake_update_posting_messages)
    monkeypatch.setattr("gujigi.bot.enrich_single_job", fake_enrich_single_job)
    subject = interaction(42, 9)

    async def acknowledge(*args, **kwargs):
        pass

    subject.response.defer = acknowledge
    sent = []

    async def capture(*args, **kwargs):
        sent.append((args, kwargs))

    subject.followup = SimpleNamespace(send=capture)
    try:
        await bot.enrich_command(subject, job_id)
        assert len(updated_messages) == 1
        assert updated_messages[0][0] == job_id
        assert updated_messages[0][1].benefits == ["4대 보험"]
        assert sent[0][1]["ephemeral"] is True
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_enrich_command_reports_unknown_job_without_crashing(tmp_path):
    store = Store(tmp_path / "enrich-missing.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5, codex_spool=tmp_path / "spool")
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    subject = interaction(42, 9)

    async def acknowledge(*args, **kwargs):
        pass

    subject.response.defer = acknowledge
    sent = []

    async def capture(*args, **kwargs):
        sent.append((args, kwargs))

    subject.followup = SimpleNamespace(send=capture)
    try:
        await bot.enrich_command(subject, 999)
        assert "찾을 수 없습니다" in sent[0][0][0]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_automatic_backfill_enriches_existing_jobs_and_updates_their_message(tmp_path):
    """V2.3 Phase 8: _run_enrichment_backfill (called from automatic_collect) must reach
    an existing stored job -- not just newly-discovered ones -- and, if it was already
    delivered, update that job's live Discord message with the newly-enriched content."""
    from datetime import UTC, datetime

    from gujigi.codex_worker import Enrichment
    from gujigi.models import Category, EvidenceState, Job
    from gujigi.worker_spool import Request, Result, publish, spool_paths

    store = Store(tmp_path / "backfill.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="greenhouse:example",
        category=Category.BACKEND,
        original_verified=True,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        verified_at=datetime.now(UTC),
    )
    job_id, _ = await store.save(job)
    await store.mark_sending(job_id, "BACKEND")
    await store.mark_sent(job_id, "BACKEND", 321)
    spool_root = tmp_path / "spool"
    requests, results = spool_paths(spool_root)
    bot = GujigiBot(store, {}, 42, 5, codex_spool=spool_root)
    bot._connection.user = SimpleNamespace(id=1)
    edits = []

    class Channel:
        async def fetch_message(self, message_id):
            assert message_id == 321

            async def edit(**kwargs):
                edits.append(kwargs)

            return SimpleNamespace(
                author=SimpleNamespace(id=1),
                embeds=[SimpleNamespace(footer=SimpleNamespace(text=f"Gujigi job:{job_id}"))],
                edit=edit,
            )

    bot.channels_by_name["백엔드"] = Channel()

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
        await bot._run_enrichment_backfill()
        await worker_task
        reloaded = await store.job(job_id)
        assert reloaded.benefits == ["4대 보험"]
        assert len(edits) == 1
        assert edits[0]["embed"].footer.text == f"Gujigi job:{job_id}"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_automatic_backfill_is_a_safe_noop_without_a_codex_spool(tmp_path):
    store = Store(tmp_path / "backfill-disabled.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)  # codex_spool defaults to None
    try:
        await bot._run_enrichment_backfill()  # must not raise
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_detail_button_callback_replies_ephemerally_with_the_latest_job(tmp_path):
    """V2.3 Phase 7: the detail button must always load the job fresh from the store
    (not whatever was captured when the message was first sent) and always reply
    ephemerally, never posting enrichment detail into the shared channel."""
    from datetime import UTC, datetime

    from gujigi.models import EvidenceState, Job

    store = Store(tmp_path / "detail-callback.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="greenhouse:example",
        original_verified=True,
        evidence_state=EvidenceState.VERIFIED_ORIGINAL,
        verified_at=datetime.now(UTC),
        benefits=["4대 보험"],
    )
    job_id, _ = await store.save(job)
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    sent = []

    async def capture(*args, **kwargs):
        sent.append((args, kwargs))

    subject = interaction(42, 9)
    subject.response.send_message = capture
    try:
        callback = bot.detail_callback(job_id)
        await callback(subject)
        assert sent[0][1]["ephemeral"] is True
        embed = sent[0][1]["embed"]
        assert embed.footer.text == f"Gujigi job:{job_id}"
        assert any(field.name == "복리후생" and field.value == "4대 보험" for field in embed.fields)
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_detail_button_callback_rejects_non_owner(tmp_path):
    store = Store(tmp_path / "detail-callback-auth.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    sent = []

    async def capture(*args, **kwargs):
        sent.append((args, kwargs))

    intruder = interaction(999, 9)
    intruder.response.send_message = capture
    try:
        callback = bot.detail_callback(1)
        await callback(intruder)
        assert "권한이 없습니다" in sent[0][0][0]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_application_callback_applies_selected_status_from_select_menu(tmp_path):
    """Phase 8: the callback must read the select menu's chosen value (not cycle through
    a fixed sequence) and must be able to reach every ApplicationStatus, including ones a
    single-button cycle could never reach (INTERESTED, INTERVIEW, OFFER, REJECTED)."""
    from gujigi.models import Category, Job

    store = Store(tmp_path / "application-select.db")
    await store.initialize()
    job = Job(
        company="Example",
        title="Backend Engineer",
        url="https://example.com/jobs/1",
        source="fixture",
        category=Category.BACKEND,
        original_verified=True,
    )
    from datetime import UTC, datetime

    job.verified_at = datetime.now(UTC)
    job_id, _ = await store.save(job)
    bot = GujigiBot(store, {}, 42, 5)

    class Interaction:
        def __init__(self, value):
            self.user = SimpleNamespace(id=42)
            self.guild = SimpleNamespace(id=5)
            self.data = {"values": [value]}
            self.response = SimpleNamespace(defer=self._defer)
            self.followup = SimpleNamespace(send=self._send)
            self.sent = []

        async def _defer(self, **_kwargs):
            return None

        async def _send(self, content=None, **_kwargs):
            self.sent.append(content)

    try:
        callback = bot.application_callback(job_id)
        for value in ("INTERESTED", "INTERVIEW", "OFFER", "REJECTED"):
            interaction = Interaction(value)
            await callback(interaction)
            assert await store.application_status(job_id) == value
            assert (
                interaction.sent and value not in interaction.sent[0]
            )  # Korean label, not raw enum
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_status_command_shows_manual_research_history(tmp_path):
    store = Store(tmp_path / "status-manual.db")
    await store.initialize()
    await store.start_manual_research_run("abcdef0123456789", "NORMAL", 42)
    await store.finish_manual_research_run("abcdef0123456789", "SUCCESS", "[]", 12.5, "")
    bot = GujigiBot(store, {}, 42, 5)
    bot.channels_by_name["봇-관리"] = SimpleNamespace(id=9)
    subject = interaction(42, 9)
    try:
        await bot.status_command(subject)
        _, options = subject.replies[0]
        fields = {field.name: field.value for field in options["embed"].fields}
        assert "abcdef01" in fields["수동 신규 검색 기록"]
        assert "NORMAL" in fields["수동 신규 검색 기록"]
    finally:
        await bot.close()
