"""Compact Discord presentation for verified recruitment postings."""

import discord

from .display import (
    CATEGORY_LABELS,
    STATUS_LABELS,
    field_label,
    korean_date,
    korean_time,
    source_label,
)
from .models import Category, Job, RecruitmentStatus

COLORS = {
    Category.BACKEND: 0x43A047,
    Category.JUNIOR: 0x1976D2,
    Category.DEVOPS: 0xFFB300,
    Category.PM: 0x8E24AA,
    Category.OTHER: 0x607D8B,
}
CLOSED_COLOR = 0x757575
SUCCESS_COLOR = 0x43B581
WARNING_COLOR = 0xFAA61A
ERROR_COLOR = 0xED4245
INFO_COLOR = 0x5865F2


def safe(value: str | None, limit: int = 1024) -> str:
    if not value:
        return "미명시"
    escaped = discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))
    if len(escaped) <= limit:
        return escaped
    excerpt = escaped[: limit - 1]
    boundary = max(excerpt.rfind(". "), excerpt.rfind("\n"), excerpt.rfind(" "))
    if boundary >= limit // 2:
        excerpt = excerpt[: boundary + (2 if excerpt[boundary : boundary + 2] == ". " else 0)]
    return excerpt.rstrip() + "…"


def posting_embed(job: Job, job_id: int) -> discord.Embed:
    category = CATEGORY_LABELS[job.category or Category.OTHER]
    status = STATUS_LABELS[job.status]
    embed = discord.Embed(
        title=safe(job.title, 256),
        url=str(job.url),
        description=f"**{safe(job.company, 180)}**",
        color=CLOSED_COLOR
        if job.status == RecruitmentStatus.CLOSED
        else COLORS[job.category or Category.OTHER],
    )
    embed.set_author(name=f"{category} · {status}")
    essentials = [
        ("근무 지역", job.location or "미확인"),
        ("고용 형태", field_label(job.employment_type, job.employment_status)),
        ("경력", field_label(job.career_text, job.career_status)),
        ("학력", field_label(job.education_text, job.education_status)),
        ("마감일", korean_date(job.deadline) if job.deadline else "미명시"),
        ("연봉", job.salary or "미명시"),
    ]
    for label, value in essentials:
        embed.add_field(name=label, value=safe(value, 220), inline=True)
    if job.technologies:
        embed.add_field(
            name="기술 스택", value=safe(", ".join(job.technologies), 350), inline=False
        )
    if job.responsibilities:
        label = "주요 업무" if job.responsibilities_are_role_specific else "원문 발췌"
        embed.add_field(name=label, value=safe(job.responsibilities, 450), inline=False)
    extras = []
    if job.business_type and job.business_type != "UNKNOWN":
        extras.append(f"업무 유형: {safe(job.business_type, 100)}")
    if job.posted_date:
        extras.append(f"등록일: {korean_date(job.posted_date)}")
    if extras:
        embed.add_field(name="추가 정보", value=" · ".join(extras), inline=False)
    verified = korean_time(job.verified_at) if job.verified_at else "확인 불가"
    embed.add_field(
        name="출처 · 원문 확인", value=f"{source_label(job.source)} · {verified}", inline=False
    )
    embed.set_footer(text=f"Gujigi job:{job_id}")
    return embed


def notice_embed(title: str, description: str, *, severity: str = "INFO") -> discord.Embed:
    color = {"SUCCESS": SUCCESS_COLOR, "WARNING": WARNING_COLOR, "ERROR": ERROR_COLOR}.get(
        severity, INFO_COLOR
    )
    return discord.Embed(title=title, description=safe(description, 3000), color=color)


def posting_view(job: Job, job_id: int, favorite: bool, callback=None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="공고 보기", url=str(job.url)))
    button = discord.ui.Button(
        label="★ 즐겨찾기 해제" if favorite else "☆ 즐겨찾기",
        custom_id=f"gujigi:favorite:{job_id}",
        style=discord.ButtonStyle.secondary,
    )
    if callback is not None:
        button.callback = callback
    view.add_item(button)
    return view
