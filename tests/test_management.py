import asyncio
from types import SimpleNamespace

import pytest

from gujigi.bot import GujigiBot
from gujigi.database import Store


def interaction(user_id: int, channel_id: int, guild_id: int = 5):
    replies = []

    async def send_message(content, **options):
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
        assert "저장 공고 0건" in owner.replies[0][0]
        await bot.settings_time(owner, "06:30")
        assert await store.setting("collection_time", "07:00") == "06:30"
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_manual_collection_records_interruption(tmp_path, monkeypatch):
    store = Store(tmp_path / "interrupted.db")
    await store.initialize()
    bot = GujigiBot(store, {}, 42, 5)

    async def cancelled(_source):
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
        async def send(self, content, *, allowed_mentions):
            sent.append((content, allowed_mentions))
            raise OSError("temporary Discord failure")

    bot.channels_by_name["\uc218\uc9d1-\ub85c\uadf8"] = Channel()
    try:
        await bot.operational_notice("@everyone collector failed")
        assert len(sent) == 1
        assert "@everyone" not in sent[0][0]
        assert not sent[0][1].everyone
    finally:
        await bot.close()
