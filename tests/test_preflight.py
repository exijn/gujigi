from types import SimpleNamespace

import discord
import pytest

from gujigi.channels import CHANNELS
from gujigi.preflight import inspect_guilds


class FakeChannel:
    def __init__(self, channel_id, name, category, permissions):
        self.id = channel_id
        self.name = name
        self.category = SimpleNamespace(name=category)
        self.permissions = permissions

    def permissions_for(self, member):
        assert member.id == 42
        return self.permissions


class FakeGuild:
    id = 10

    def __init__(self, channels):
        self.text_channels = channels

    def get_member(self, user_id):
        return SimpleNamespace(id=user_id)

    def get_channel(self, channel_id):
        return next((item for item in self.text_channels if item.id == channel_id), None)


def test_read_only_preflight_requires_all_channels_and_permissions():
    granted = discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True, read_message_history=True
    )
    channels = [
        FakeChannel(index, name, "⭐ " + category, granted)
        for index, (category, name) in enumerate(
            ((category, name) for category, names in CHANNELS.items() for name in names), 1
        )
    ]
    guild = FakeGuild(channels)
    assert inspect_guilds([guild], 42, None) == {
        "guilds_matched": 1,
        "channels_verified": 9,
        "permissions_verified": True,
    }
    channels[0].permissions = discord.Permissions(view_channel=True)
    with pytest.raises(RuntimeError, match="permissions"):
        inspect_guilds([guild], 42, None)
    with pytest.raises(ValueError, match="missing"):
        inspect_guilds([FakeGuild(channels[:-1])], 42, None)
    with pytest.raises(RuntimeError, match="ambiguous"):
        inspect_guilds([guild, guild], 42, None)
