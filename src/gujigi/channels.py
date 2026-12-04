from dataclasses import dataclass

CHANNELS = {
    "OVERVIEW": ("\uc218\uc9d1-\uc694\uc57d", "\uc990\uaca8\ucc3e\uae30"),
    "JOB LISTINGS": (
        "\ubc31\uc5d4\ub4dc",
        "\uc8fc\ub2c8\uc5b4-\uac1c\ubc1c",
        "\ub370\ube0c\uc635\uc2a4",
        "pm-\uae30\ud68d",
        "\uae30\ud0c0-\uac1c\ubc1c",
    ),
    "SYSTEM": ("\ubd07-\uad00\ub9ac", "\uc218\uc9d1-\ub85c\uadf8"),
}


@dataclass(frozen=True)
class ChannelRef:
    id: int
    name: str
    category: str
    kind: str = "text"


def category_name(name: str) -> str:
    for expected in CHANNELS:
        if name == expected:
            return expected
        if name.endswith(expected):
            prefix = name[: -len(expected)].strip()
            if prefix and all(not character.isalnum() for character in prefix):
                return expected
    return ""


def resolve_channels(channels: list[ChannelRef]) -> dict[str, int]:
    result = {}
    for category, names in CHANNELS.items():
        for name in names:
            matches = [
                item
                for item in channels
                if item.name == name
                and category_name(item.category) == category
                and item.kind == "text"
            ]
            if len(matches) != 1:
                raise ValueError(f"ambiguous or missing Discord channel: {category}/{name}")
            result[name] = matches[0].id
    return result
