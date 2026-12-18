import json
import re
from dataclasses import asdict
from datetime import date, datetime

import discord

from .collection import Summary
from .discord_ui import ERROR_COLOR, SUCCESS_COLOR, WARNING_COLOR, safe
from .display import CATEGORY_LABELS, SOURCE_LABELS, STATE_LABELS
from .models import Category

PAYLOAD_KIND = "gujigi.daily-summary.v2"
WEEKDAYS = ("월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일")


def summary_payload(
    summary: Summary,
    local_date: str,
    reminders: list[str],
    *,
    existing: int = 0,
    next_run: str = "",
) -> str:
    return json.dumps(
        {
            "kind": PAYLOAD_KIND,
            "date": local_date,
            "summary": asdict(summary),
            "reminders": reminders,
            "existing": existing,
            "next_run": next_run,
        },
        ensure_ascii=False,
    )


def parsed_summary_payload(content: str) -> Summary | None:
    """The Summary object behind a saved daily report, without re-rendering an embed --
    used for V2.2 Phase 9's weekly aggregate view. Returns None only for legacy
    plain-text rows (no structured data to aggregate); malformed structured records
    fail closed, same as summary_embed_from_payload."""
    if not content.lstrip().startswith("{"):
        return None
    data = json.loads(content)
    if not isinstance(data, dict) or "kind" not in data:
        return None
    if data["kind"] != PAYLOAD_KIND:
        if str(data["kind"]).startswith("gujigi.daily-summary."):
            raise ValueError("unsupported summary payload version")
        return None
    return Summary(**data["summary"])


def summary_embed_from_payload(content: str) -> discord.Embed | None:
    """Return None only for legacy text; malformed structured records fail closed."""
    if not content.lstrip().startswith("{"):
        return None
    data = json.loads(content)
    if not isinstance(data, dict) or "kind" not in data:
        return None
    if data["kind"] != PAYLOAD_KIND:
        if str(data["kind"]).startswith("gujigi.daily-summary."):
            raise ValueError("unsupported summary payload version")
        return None
    return summary_embed(
        Summary(**data["summary"]),
        data["date"],
        data["reminders"],
        existing=data["existing"],
        next_run=data["next_run"],
    )


def summary_embed(
    summary: Summary,
    local_date: str,
    reminders: list[str],
    *,
    existing: int = 0,
    next_run: str = "",
) -> discord.Embed:
    day = date.fromisoformat(local_date)
    active = [
        state for state in summary.collector_status.values() if state not in {"DISABLED", "SKIPPED"}
    ]
    total_failure = bool(
        summary.failures
        and not summary.discovered
        and active
        and all(
            state in {"FAILED", "UNAVAILABLE", "UNCONFIGURED", "TIMEOUT", "INVALID"}
            for state in active
        )
    )
    if total_failure:
        intro, color = "수집을 완료하지 못했어요. 수집원 상태를 확인해 주세요.", ERROR_COLOR
    elif summary.failures:
        intro, color = (
            "일부 수집 과정에서 오류가 발생했어요. 아래 상태를 확인해 주세요.",
            WARNING_COLOR,
        )
    elif summary.pending:
        intro, color = "새 공고를 확인했지만 전송 대기 건이 남아 있어요.", WARNING_COLOR
    elif summary.created:
        intro, color = f"오늘 새로운 채용공고 {summary.created}건을 발견했어요!", SUCCESS_COLOR
    else:
        intro, color = "오늘 새로 발송할 채용공고는 없어요.", SUCCESS_COLOR
    embed = discord.Embed(
        title="일일 채용공고 수집 결과",
        description=f"{day.year}년 {day.month}월 {day.day}일 {WEEKDAYS[day.weekday()]}\n{intro}",
        color=color,
    )
    for name, count in (
        ("발견", summary.discovered),
        ("적격", summary.eligible),
        ("신규 발송", summary.notified),
    ):
        embed.add_field(name=name, value=f"{count}건", inline=True)
    if summary.notified:
        backlog = summary.notified - summary.notified_new_discovery
        value = (
            # Phase 9 (V2.1): a large "신규 발송" count can be almost entirely an older
            # backlog finally reaching the front of the per-channel delivery budget --
            # say so explicitly instead of letting it read as "N new postings today".
            f"오늘 실제 신규 발견 {summary.notified_new_discovery}건 · 기존 백로그 발송 {backlog}건"
        )
        embed.add_field(name="발송 구성", value=value, inline=False)
    if summary.delivery_uncertain:
        # Phase 2 (V2.2): a send whose confirmation was lost (Discord timeout/error
        # after the message may have actually gone through) was previously tracked by
        # deliver_pending but silently discarded by the caller -- now surfaced so the
        # owner can see it is still being reconciled, not missing.
        embed.add_field(
            name="발송 확인 중",
            value=f"{summary.delivery_uncertain}건 (다음 실행에서 자동 재확인)",
            inline=False,
        )
    categories = "\n".join(
        f"{CATEGORY_LABELS[category]}: {summary.categories.get(category.value, 0)}건"
        for category in Category
    )
    embed.add_field(name="직무별 신규 공고", value=categories, inline=False)
    if summary.grade_counts:
        grades = " · ".join(
            f"{grade} {summary.grade_counts.get(grade, 0)}건" for grade in ("S", "A", "B", "C")
        )
        embed.add_field(name="추천 등급 분포", value=grades, inline=False)
    if summary.collector_status:
        states = []
        for name, state in summary.collector_status.items():
            icon = "✅" if state == "SUCCESS" else "➖" if state in {"DISABLED", "SKIPPED"} else "⚠️"
            states.append(
                f"{icon} {SOURCE_LABELS.get(name, '기타 수집원')}: {STATE_LABELS.get(state, '상태 확인 필요')}"
            )
        embed.add_field(name="수집원 상태", value="\n".join(states)[:1024], inline=False)
    processing = (
        f"원문 확인 {summary.verified} · 조건 제외 {summary.rejected} · 중복 {summary.duplicate}\n"
        f"무효 {summary.invalid} · 오류 {summary.failures} · 전송 대기 {summary.pending}\n"
        f"기존 {existing} · 갱신 {len(summary.updated_ids)} · 마감 {summary.closed}"
    )
    embed.add_field(name="처리 내역", value=processing, inline=False)
    if summary.candidate_pending:
        region_counts = summary.candidate_regions
        known = sum(count for region, count in region_counts.items() if region != "UNKNOWN")
        label = f"{summary.candidate_pending}건"
        if region_counts:
            label += f" · 지역 확인 {known}건"
        embed.add_field(
            name="원문 검증 대기 후보",
            value=label,
            inline=False,
        )
    if any(
        state not in {"DISABLED", "SKIPPED"}
        for key, state in summary.collector_status.items()
        if key.startswith("codex_")
    ):
        ai_line = (
            f"후보 {summary.ai_discovered_candidates} · 고유 URL {summary.ai_unique_candidates} · "
            f"원문 확인 {summary.ai_verified_postings} · 검색 결과 발송 {summary.search_evidence_only} · "
            f"신규 적격 {summary.ai_new_eligible}\n"
            f"새 게시판 {summary.ai_new_boards} · 검증 대기 {summary.candidate_pending} · "
            f"웹 검색(근사치) {summary.ai_search_events}회 · "
            f"실행 {summary.ai_duration_seconds:.1f}초"
        )
        if summary.ai_failure_reasons:
            ai_line += "\n" + ", ".join(
                f"{SOURCE_LABELS.get(key, key)}: {STATE_LABELS.get(reason, reason)}"
                for key, reason in summary.ai_failure_reasons.items()
            )
        embed.add_field(name="Codex 웹 검색", value=safe(ai_line, 1024), inline=False)
    if summary.rejection_reasons:
        reasons = ", ".join(
            f"{safe(reason, 50)} {count}"
            for reason, count in sorted(
                summary.rejection_reasons.items(), key=lambda item: -item[1]
            )[:8]
        )
        embed.add_field(name="제외 사유", value=reasons[:1024], inline=False)
    if summary.source_metrics:
        sources = "\n".join(
            f"{safe(source, 55)}: 발견 {counts.get('discovered', 0)} · "
            f"확인 {counts.get('verified', 0)} · 적격 {counts.get('eligible', 0)}"
            for source, counts in sorted(summary.source_metrics.items())[:12]
        )
        embed.add_field(name="수집원별 결과", value=sources[:1024], inline=False)
    if summary.region_verified:
        labels = {
            "SEOUL": "서울",
            "GYEONGGI_INCHEON": "경기·인천",
            "GWANGJU_JEONNAM": "광주광역시·전남",
            "OTHER_KOREA": "기타 국내",
            "DOMESTIC_REMOTE": "국내 원격",
            "MULTI_REGION": "복수 지역",
            "UNKNOWN": "지역 미상",
        }
        regions = " · ".join(
            f"{labels[key]} {count}/{summary.region_eligible.get(key, 0)}"
            for key, count in summary.region_verified.items()
        )
        languages = " · ".join(
            f"{name} {count}" for name, count in summary.posting_languages.items()
        )
        embed.add_field(
            name="지역별 원문 확인/적격",
            value=safe(regions + "\n공고 언어: " + languages, 1024),
            inline=False,
        )
    if summary.employer_origins:
        embed.add_field(
            name="기업 소재 근거",
            value=" · ".join(
                f"{label} {summary.employer_origins.get(key, 0)}"
                for key, label in (
                    ("DOMESTIC", "국내"),
                    ("INTERNATIONAL", "해외"),
                    ("UNKNOWN", "미확인"),
                )
            ),
            inline=False,
        )
    embed.add_field(
        name="즐겨찾기 마감 알림",
        value=safe("\n".join(reminders), 800) if reminders else "오늘 예정된 알림이 없어요.",
        inline=False,
    )
    schedule = f"소요 시간 {summary.duration_seconds:.2f}초"
    if next_run:
        try:
            upcoming = datetime.strptime(next_run, "%Y-%m-%d %H:%M KST")
            schedule = f"다음 수집 {upcoming:%Y.%m.%d %H:%M} KST · {schedule}"
        except ValueError:
            schedule = f"다음 수집 확인 불가 · {schedule}"
    embed.add_field(name="일정", value=schedule, inline=False)
    embed.set_footer(text=f"Gujigi summary:{local_date}")
    return embed


def daily_text(
    summary: Summary,
    local_date: str,
    reminders: list[str],
    *,
    existing: int = 0,
    next_run: str = "",
) -> str:
    sources = (
        ", ".join(f"{name}={status}" for name, status in summary.collector_status.items())
        or "\uc124\uc815\ub41c \uc218\uc9d1\uc6d0 \uc5c6\uc74c"
    )
    categories = ", ".join(f"{name} {count}" for name, count in summary.categories.items()) or "0"
    lines = [
        f"\uad6c\uc9c1\uc774 \uc77c\uc77c \uc218\uc9d1 {local_date}",
        (
            f"\ubc1c\uacac {summary.discovered} | \uc6d0\ubb38 \ud655\uc778 {summary.verified} | "
            f"\uc801\uaca9 {summary.eligible} | \uc2e0\uaddc {summary.created}"
        ),
        (
            f"\uc804\uc1a1 {summary.notified} | \ub300\uae30 {summary.pending} | "
            f"\uc911\ubcf5 {summary.duplicate} | \uc81c\uc678 {summary.rejected} | "
            f"\ubb34\ud6a8 {summary.invalid} | \uc624\ub958 {summary.failures}"
        ),
        (
            f"\uae30\uc874 {existing} | \uac31\uc2e0 {len(summary.updated_ids)} | "
            f"\ub9c8\uac10 {summary.closed}"
        ),
        f"\ubd84\ub958: {categories}",
        f"\uc218\uc9d1\uc6d0: {sources}",
        f"\uc2e4\ud589 \uc2dc\uac04: {summary.duration_seconds:.2f}\ucd08",
        f"\ub9c8\uac10 \uc54c\ub9bc: {', '.join(reminders) if reminders else '0'}",
        f"\ub2e4\uc74c \uc218\uc9d1: {next_run}" if next_run else "",
    ]
    return "\n".join(line for line in lines if line)[:1800]


def reconstruct_legacy_summary(
    content: str, details: str, local_date: str, owner_id: int
) -> discord.Embed | None:
    """Upgrade only a legacy summary that exactly matches its saved run details."""
    try:
        if not content.startswith(f"<@{owner_id}>\n") or len(content) >= 1800:
            return None
        summary = Summary(**json.loads(details))
        existing_match = re.search(r"(?m)^\uae30\uc874 (\d+) \|", content)
        reminders_match = re.search(r"(?m)^\ub9c8\uac10 \uc54c\ub9bc: (.*)$", content)
        next_match = re.search(r"(?m)^\ub2e4\uc74c \uc218\uc9d1: (.*)$", content)
        if not (existing_match and reminders_match and next_match):
            return None
        reminder_text = reminders_match.group(1)
        reminders = [] if reminder_text == "0" else reminder_text.split(", ")
        existing = int(existing_match.group(1))
        upcoming = next_match.group(1)
        expected = f"<@{owner_id}>\n" + daily_text(
            summary, local_date, reminders, existing=existing, next_run=upcoming
        )
        if expected != content:
            return None
        return summary_embed(summary, local_date, reminders, existing=existing, next_run=upcoming)
    except (ValueError, TypeError, KeyError, OverflowError):
        return None
