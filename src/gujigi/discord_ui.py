import discord

from .models import Category, Job, RecruitmentStatus

COLORS = {
    Category.BACKEND: 0x43A047,
    Category.JUNIOR: 0x1976D2,
    Category.DEVOPS: 0xFFB300,
    Category.PM: 0x8E24AA,
    Category.OTHER: 0x607D8B,
}


def safe(value: str | None, limit: int = 1024) -> str:
    if not value:
        return "\ubbf8\uba85\uc2dc"
    escaped = discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))
    return escaped[: limit - 1] + "\u2026" if len(escaped) > limit else escaped


def posting_embed(job: Job, job_id: int) -> discord.Embed:
    embed = discord.Embed(
        title=safe(f"{job.company} \u2014 {job.title}", 256),
        url=str(job.url),
        color=COLORS[job.category or Category.OTHER],
    )
    fields = [
        ("\uacbd\ub825", job.career_text),
        ("\ud559\ub825", job.education_text),
        ("\uadfc\ubb34 \uc9c0\uc5ed", job.location),
        ("\uace0\uc6a9 \ud615\ud0dc", job.employment_type),
        ("\uc5c5\ubb34 \uc720\ud615", job.business_type),
        ("\uc5f0\ubd09", job.salary),
        ("\ub4f1\ub85d\uc77c", job.posted_date.isoformat() if job.posted_date else None),
        ("\ub9c8\uac10\uc77c", job.deadline.isoformat() if job.deadline else None),
        ("\uae30\uc220 \uc2a4\ud0dd", ", ".join(job.technologies) or None),
        ("\uc8fc\uc694 \uc5c5\ubb34", job.responsibilities),
        (
            "\ubaa8\uc9d1 \uc0c1\ud0dc",
            {
                RecruitmentStatus.OPEN: "\ubaa8\uc9d1 \uc911",
                RecruitmentStatus.CLOSED: "\ub9c8\uac10",
                RecruitmentStatus.UNKNOWN: "\ubbf8\ud655\uc778",
            }[job.status],
        ),
        ("\ucd9c\ucc98", job.source),
        (
            "\uc6d0\ubb38 \ud655\uc778 \uc2dc\uac01",
            job.verified_at.isoformat() if job.verified_at else None,
        ),
    ]
    for label, value in fields:
        embed.add_field(name=label, value=safe(value, 350), inline=False)
    embed.set_footer(text=f"Gujigi job:{job_id}")
    return embed


def posting_view(job: Job, job_id: int, favorite: bool, callback=None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="\uacf5\uace0 \ubcf4\uae30", url=str(job.url)))
    button = discord.ui.Button(
        label="\u2605 \uc990\uaca8\ucc3e\uae30 \ud574\uc81c"
        if favorite
        else "\u2606 \uc990\uaca8\ucc3e\uae30",
        custom_id=f"gujigi:favorite:{job_id}",
        style=discord.ButtonStyle.secondary,
    )
    if callback is not None:
        button.callback = callback
    view.add_item(button)
    return view
