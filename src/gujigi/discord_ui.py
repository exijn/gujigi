"""Compact Discord presentation for verified recruitment postings."""

import re
from datetime import UTC, datetime

import discord

from .display import (
    APPLICATION_LABELS,
    CATEGORY_LABELS,
    EVIDENCE_LABELS,
    GRADE_LABELS,
    STATUS_LABELS,
    education_text_label,
    employment_type_label,
    field_label,
    korean_date,
    korean_time,
    remote_label,
    source_label,
)
from .models import (
    STALE_EVIDENCE_DAYS,
    ApplicationStatus,
    Category,
    EvidenceState,
    Job,
    RecruitmentStatus,
)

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


def education_display(job: Job) -> str:
    """Keep a verified degree-or-experience alternative together in the embed."""
    for evidence in job.evidence:
        match = re.search(
            r"\bdegree in [^.;\n]{3,65}?\s+or\s+(?:at least\s+)?"
            r"(?:one|two|1|2)\s+years?\s+of\s+[^.;\n]{3,65}?experience\b",
            evidence,
            re.IGNORECASE,
        )
        if match:
            return match.group().strip()
        degree = re.search(
            r"\b(?:bachelor(?:['’]s)?|master(?:['’]s)?)\s+or\s+"
            r"(?:bachelor(?:['’]s)?|master(?:['’]s)?)\s+degree\s+in\s+[^.;\n]{5,90}",
            evidence,
            re.IGNORECASE,
        )
        if degree:
            return degree.group().strip()
    return education_text_label(job.education_text, job.education_status)


def posting_embed(job: Job, job_id: int) -> discord.Embed:
    category = CATEGORY_LABELS[job.category or Category.OTHER]
    status = STATUS_LABELS[job.status]
    evidence_state = job.evidence_state or EvidenceState.UNVERIFIED
    embed = discord.Embed(
        title=safe(job.title, 256),
        url=str(job.url),
        description=f"**{safe(job.company, 180)}**",
        color=CLOSED_COLOR
        if job.status == RecruitmentStatus.CLOSED
        else COLORS[job.category or Category.OTHER],
    )
    grade_suffix = (
        f" · {GRADE_LABELS[job.recommendation_grade]}" if job.recommendation_grade else ""
    )
    embed.set_author(name=f"{category} · {status}{grade_suffix}")
    embed.add_field(
        name="증거 상태",
        value=EVIDENCE_LABELS.get(evidence_state, "미검증"),
        inline=True,
    )
    if job.application_status != ApplicationStatus.NOT_APPLIED:
        embed.add_field(
            name="지원 현황",
            value=APPLICATION_LABELS.get(job.application_status, "미지원"),
            inline=True,
        )
    essentials = [
        ("근무 지역", job.location or "미확인"),
        ("재택/원격", remote_label(job.remote)),
        ("고용 형태", employment_type_label(job.employment_type, job.employment_status)),
        ("경력", field_label(job.career_text, job.career_status)),
        ("학력", education_display(job)),
        ("마감일", korean_date(job.deadline) if job.deadline else "미명시"),
        ("연봉", job.salary or "미명시"),
    ]
    for label, value in essentials:
        embed.add_field(name=label, value=safe(value, 220), inline=True)
    if job.technologies:
        embed.add_field(
            name="기술 스택", value=safe(", ".join(job.technologies), 350), inline=False
        )
    if job.responsibilities and job.responsibilities_are_role_specific:
        embed.add_field(name="주요 업무", value=safe(job.responsibilities, 450), inline=False)
    extras = []
    if job.business_type and job.business_type != "UNKNOWN":
        extras.append(f"업무 유형: {safe(job.business_type, 100)}")
    if job.posted_date:
        extras.append(f"등록일: {korean_date(job.posted_date)}")
    if extras:
        embed.add_field(name="추가 정보", value=" · ".join(extras), inline=False)
    if job.relevant_experience or job.matched_technologies or job.personalization_note:
        reasons = []
        if job.matched_technologies:
            reasons.append(f"보유 기술: {', '.join(job.matched_technologies)}")
        if job.relevant_experience:
            reasons.append(f"관련 경험: {', '.join(job.relevant_experience)}")
        if job.personalization_note:
            reasons.append(f"개인화: {job.personalization_note}")
        embed.add_field(name="추천 이유", value=safe(" · ".join(reasons), 400), inline=False)
    if job.mismatches:
        embed.add_field(
            name="자격 불일치", value=safe(" / ".join(job.mismatches), 500), inline=False
        )
    if job.unresolved:
        embed.add_field(name="확인 필요", value=safe(" / ".join(job.unresolved), 500), inline=False)
    verified_label = (
        "검색 시각" if evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY else "원문 확인"
    )
    verified = korean_time(job.verified_at) if job.verified_at else "확인 불가"
    value = f"{source_label(job.source)} · {verified}"
    # SEARCH_EVIDENCE_ONLY postings are never re-crawled -- this timestamp only ever
    # reflects the original Codex discovery, not whether the posting is still open. Past
    # STALE_EVIDENCE_DAYS, say so explicitly instead of letting an old date look current.
    if (
        evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY
        and job.verified_at
        and (datetime.now(UTC) - job.verified_at).days >= STALE_EVIDENCE_DAYS
    ):
        age_days = (datetime.now(UTC) - job.verified_at).days
        value += f"\n⚠️ {age_days}일 전 확인됨 · 최신 상태 미확인 (재검토 필요)"
    embed.add_field(name=f"출처 · {verified_label}", value=value, inline=False)
    embed.set_footer(text=f"Gujigi job:{job_id}")
    return embed


def notice_embed(title: str, description: str, *, severity: str = "INFO") -> discord.Embed:
    color = {"SUCCESS": SUCCESS_COLOR, "WARNING": WARNING_COLOR, "ERROR": ERROR_COLOR}.get(
        severity, INFO_COLOR
    )
    return discord.Embed(title=title, description=safe(description, 3000), color=color)


def posting_view(
    job: Job, job_id: int, favorite: bool, callback=None, application_callback=None
) -> discord.ui.View:
    """Phase 8: the owner picks any of the 7 ApplicationStatus values directly from a
    select menu, instead of cycling through a fixed NOT_APPLIED->APPLIED->NOT_INTERESTED
    sequence one click at a time (V1's single-button cycle could not reach INTERESTED,
    INTERVIEW, REJECTED, or OFFER at all)."""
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
    if application_callback is not None:
        select = discord.ui.Select(
            custom_id=f"gujigi:application-select:{job_id}",
            placeholder="지원 현황 선택",
            options=[
                discord.SelectOption(
                    label=APPLICATION_LABELS[status],
                    value=status.value,
                    default=status == job.application_status,
                )
                for status in ApplicationStatus
            ],
        )
        select.callback = application_callback
        view.add_item(select)
    return view
