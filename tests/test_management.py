import asyncio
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
