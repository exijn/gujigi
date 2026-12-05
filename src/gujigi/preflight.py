"""Read-only Discord connectivity and channel permission check."""

import asyncio

import discord

from .channels import ChannelRef, resolve_channels
from .config import Settings, board_map


def inspect_guilds(guilds, bot_user_id: int, target_guild_id: int | None) -> dict:
    matches = [guild for guild in guilds if target_guild_id in (None, guild.id)]
    if len(matches) != 1:
        raise RuntimeError("target guild is missing or ambiguous")
    guild = matches[0]
    refs = [
        ChannelRef(
            channel.id, channel.name, channel.category.name if channel.category else "", "text"
        )
        for channel in guild.text_channels
    ]
    channels = resolve_channels(refs)
    member = guild.get_member(bot_user_id)
    if member is None:
        raise RuntimeError("bot guild membership was not cached")
    required = discord.Permissions(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        read_message_history=True,
    )
    for channel_id in channels.values():
        channel = guild.get_channel(channel_id)
        if channel is None or not channel.permissions_for(member).is_superset(required):
            raise RuntimeError("missing required channel permissions")
    return {"guilds_matched": 1, "channels_verified": len(channels), "permissions_verified": True}


async def check_discord(settings: Settings, *, timeout: float = 45) -> dict:
    if settings.discord_bot_token is None or settings.owner_user_id is None:
        raise RuntimeError("Gujigi Discord credentials are not configured")
    if not board_map(settings.greenhouse_boards) and not board_map(settings.lever_sites):
        raise RuntimeError("no approved ordinary collector is configured")

    class Probe(discord.Client):
        def __init__(self):
            super().__init__(intents=discord.Intents(guilds=True))
            self.result: dict | None = None
            self.failure: Exception | None = None

        async def on_ready(self):
            try:
                self.result = inspect_guilds(self.guilds, self.user.id, settings.discord_guild_id)
            except Exception as exc:  # noqa: BLE001 - report the readiness failure after closing
                self.failure = exc
            finally:
                await self.close()

    probe = Probe()
    try:
        await asyncio.wait_for(
            probe.start(settings.discord_bot_token.get_secret_value(), reconnect=False),
            timeout=timeout,
        )
    finally:
        if not probe.is_closed():
            await probe.close()
    if probe.failure is not None:
        raise probe.failure
    if probe.result is None:
        raise RuntimeError("Discord readiness did not complete")
    return probe.result
