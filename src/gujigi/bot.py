import asyncio
import json
import logging
import time as time_module
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .ai_candidates import (
    SearchEvidenceCollector,
    VerifiedCandidateCollector,
    board_identity,
    candidate_url,
    platform_label,
)
from .channels import ChannelRef, resolve_channels
from .collection import collect_once
from .collectors import GreenhouseCollector, LeverCollector, WorkableCollector
from .config import Settings, board_map
from .database import POLICY_DOCS, Store, official_career_evidence_url
from .delivery import deliver_pending
from .discord_ui import detail_embed, notice_embed, posting_embed, posting_view, safe
from .display import APPLICATION_LABELS, CATEGORY_LABELS, SOURCE_LABELS, STATE_LABELS
from .enrichment import enrich_single_job, run_enrichment_cycle
from .models import ApplicationStatus, Category, EnrichmentStatus
from .schedule import KST as SCHEDULE_KST
from .schedule import due_today, next_run
from .summary import reconstruct_legacy_summary, summary_embed_from_payload, summary_payload
from .worker_spool import submit, worker_health

KST = ZoneInfo("Asia/Seoul")
logger = logging.getLogger(__name__)
# Caps new Discord notifications per channel per collection run, so a large backlog (e.g. a
# one-time candidate_queue reevaluation) drains gradually over several runs instead of
# flooding a channel at once. Favorite re-delivery and single-job calls stay uncapped.
DELIVERY_BUDGET_PER_CHANNEL = 8
DESTINATIONS = {
    "BACKEND": "\ubc31\uc5d4\ub4dc",
    "JUNIOR": "\uc8fc\ub2c8\uc5b4-\uac1c\ubc1c",
    "DEVOPS": "\ub370\ube0c\uc635\uc2a4",
    "PM": "pm-\uae30\ud68d",
    "OTHER": "\uae30\ud0c0-\uac1c\ubc1c",
}


# How many Codex stages a single research run may use, per mode. ECONOMY never gets a
# follow-up stage (its budget is too small to justify the extra wall-clock cost); NORMAL
# gets one follow-up at most; DEEP gets up to two. A follow-up only actually happens when
# the previous stage's own candidates are heavily concentrated on one platform or company
# (see _platform_concentration/_company_concentration) -- an empty or well-diversified
# stage stops immediately.
RESEARCH_STAGE_LIMITS = {"ECONOMY": 1, "NORMAL": 2, "DEEP": 3}
# A stage counts as "concentrated" (worth a follow-up that avoids the dominant
# platform/company) when one platform or company accounts for at least this share of
# that stage's own candidates.
STAGE_CONCENTRATION_THRESHOLD = 0.8
# V2.2 Phase 3: a run-wide wall-clock ceiling, not just a per-stage timeout -- bounds
# how long the *whole* adaptive loop (all stages combined) may run, so a follow-up is
# only attempted while there is still meaningful budget left for it to matter. These are
# initial, undocumented-by-measurement starting values (roughly: single-stage timeout +
# one follow-up's worth of headroom per mode), not independently tuned.
RUN_WALL_CLOCK_BUDGET_SECONDS = {"ECONOMY": 210, "NORMAL": 750, "DEEP": 1350}


def _platform_concentration(candidates) -> tuple[str | None, float]:
    """The dominant platform label and its share of this one stage's candidates.

    Returns (None, 0.0) for an empty stage -- there is nothing to react to, so the caller
    should not spend further budget guessing at a follow-up.
    """
    if not candidates:
        return None, 0.0
    counts: dict[str, int] = {}
    for candidate in candidates:
        try:
            label = platform_label(str(candidate.url))
        except (ValueError, AttributeError):
            continue
        counts[label] = counts.get(label, 0) + 1
    if not counts:
        return None, 0.0
    label, count = max(counts.items(), key=lambda item: item[1])
    return label, count / len(candidates)


def _company_concentration(candidates) -> tuple[str | None, float]:
    """The dominant company (casefolded) and its share of this one stage's candidates
    -- a stage that is one platform spread across many employers is healthy even if a
    single company dominates it (e.g. a corporate careers page returning many roles at
    once), so this is checked independently of platform concentration, not as a
    replacement for it."""
    if not candidates:
        return None, 0.0
    counts: dict[str, int] = {}
    for candidate in candidates:
        name = (candidate.company or "").strip().casefold()
        if not name:
            continue
        counts[name] = counts.get(name, 0) + 1
    if not counts:
        return None, 0.0
    name, count = max(counts.items(), key=lambda item: item[1])
    return name, count / len(candidates)


def _classify_research_outcome(
    stage_statuses: list[str], stage_reasons: list[str], stages_completed: int
) -> tuple[str, str]:
    """Combines one research run's per-stage outcomes into a single (status, reason)
    pair. A later stage's outcome is never silently discarded (V2.2 Phase 2 fix): a
    successful first stage followed by a failed second stage is reported as
    PARTIAL_SUCCESS with the failure's own reason preserved, never a bare SUCCESS that
    hides what actually happened on the later stage."""
    if not stage_statuses:
        return "FAILED", "no research stage executed"
    usable = {"SUCCESS", "PARTIAL_SUCCESS"}
    last_status = stage_statuses[-1]
    last_reason = stage_reasons[-1]
    if not any(status in usable for status in stage_statuses):
        return last_status, last_reason
    if last_status not in usable:
        reason = f"{stages_completed}단계 성공 후 마지막 단계 실패: {last_reason or last_status}"
        return "PARTIAL_SUCCESS", reason[:300]
    if any(status == "PARTIAL_SUCCESS" for status in stage_statuses):
        return "PARTIAL_SUCCESS", last_reason or f"{stages_completed}단계 중 일부만 완전히 성공"
    if stages_completed > 1:
        reason = f"{stages_completed}단계 적응형 검색 수행 (마지막 단계 이전 플랫폼 편중 회피 적용)"
        return "SUCCESS", reason[:300]
    return "SUCCESS", last_reason


def collector_source_ids(collectors) -> set[str]:
    identifiers = set()
    for collector in collectors:
        if isinstance(collector, GreenhouseCollector):
            identifiers.update(f"greenhouse:{token}" for token in collector.boards.values())
        elif isinstance(collector, LeverCollector):
            identifiers.update(f"lever:{token}" for token in collector.sites.values())
        elif isinstance(collector, WorkableCollector):
            identifiers.update(f"workable:{token}" for token in collector.accounts.values())
    return identifiers


class GujigiBot(commands.Bot):
    def __init__(
        self,
        store: Store,
        boards: dict[str, str],
        owner_id: int,
        guild_id: int | None,
        lever_sites: dict[str, str] | None = None,
        codex_spool: Path | None = None,
        default_collection_time: str = "07:00",
        workable_accounts: dict[str, str] | None = None,
    ):
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.store = store
        self.boards = boards
        self.lever_sites = lever_sites or {}
        self.workable_accounts = workable_accounts or {}
        self.codex_spool = codex_spool
        self.default_collection_time = default_collection_time
        self.owner_id = owner_id
        self.guild_id = guild_id
        self.channels_by_name = {}
        self.run_lock = asyncio.Lock()
        self.favorite_lock = asyncio.Lock()

    def authorized(self, interaction: discord.Interaction) -> bool:
        return (
            interaction.user.id == self.owner_id
            and interaction.guild is not None
            and interaction.guild.id == self.guild_id
        )

    async def management_allowed(self, interaction: discord.Interaction) -> bool:
        admin_channel = self.channels_by_name.get("\ubd07-\uad00\ub9ac")
        allowed = self.authorized(interaction) and admin_channel is not None
        allowed = allowed and interaction.channel_id == admin_channel.id
        if not allowed:
            await interaction.response.send_message(
                "\uad8c\ud55c\uc774 \uc5c6\uc2b5\ub2c8\ub2e4.", ephemeral=True
            )
        return allowed

    async def stats_command(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        stats = await self.store.statistics()
        embed = notice_embed("누적 통계", "구직이의 현재 저장·발송 현황입니다.")
        for label, key in (
            ("저장 공고", "jobs"),
            ("전송 완료", "sent"),
            ("전송 대기", "pending"),
            ("즐겨찾기", "favorites"),
            ("실행 기록", "runs"),
            ("검증 대기 후보", "candidate_pending"),
        ):
            embed.add_field(name=label, value=f"{stats[key]}건", inline=True)
        pending_regions = await self.store.pending_candidate_regions()
        if pending_regions:
            names = {
                "SEOUL": "서울",
                "GYEONGGI_INCHEON": "경기·인천",
                "GWANGJU_JEONNAM": "광주·전남",
                "OTHER_KOREA": "기타 국내",
                "DOMESTIC_REMOTE": "국내 원격",
                "MULTI_REGION": "복수 지역",
                "UNKNOWN": "지역 미상",
            }
            embed.add_field(
                name="검증 대기 후보 지역",
                value=" · ".join(
                    f"{names.get(region, region)} {count}건"
                    for region, count in pending_regions.items()
                ),
                inline=False,
            )
        # V2.2 Phase 5: an owner-accessible way to inspect the live feedback signal that
        # delivery_priority actually uses -- there is no separate persisted preference
        # model to "reset" (the signal is always re-derived fresh from favorites/
        # application history each time), so the way to change it is simply to change
        # those favorites/statuses through the existing interactions.
        from .feedback import MIN_FEEDBACK_SAMPLES, technology_feedback_counts

        positive, negative = technology_feedback_counts(
            await self.store.feedback_technology_signals()
        )
        learned_positive = sorted(
            name for name, count in positive.items() if count >= MIN_FEEDBACK_SAMPLES
        )
        learned_negative = sorted(
            name for name, count in negative.items() if count >= MIN_FEEDBACK_SAMPLES
        )
        if learned_positive or learned_negative:
            lines = []
            if learned_positive:
                lines.append(f"선호: {', '.join(learned_positive)}")
            if learned_negative:
                lines.append(f"비선호: {', '.join(learned_negative)}")
            embed.add_field(
                name="학습된 기술 선호(발송 순서에만 반영, 등급에는 영향 없음)",
                value="\n".join(lines),
                inline=False,
            )
        # V2.3 Phase 9: a concise operational summary of the enrichment pipeline's actual
        # outcomes -- not a claim that the Phase 2 schema extension alone improved
        # information quality; see docs/v2.3-*.md for the measured field-availability
        # rates this is meant to be read alongside.
        enrichment_counts = await self.store.enrichment_statistics()
        if enrichment_counts:
            embed.add_field(
                name="보강 현황",
                value=" · ".join(
                    f"{STATE_LABELS.get(status, status)} {count}건"
                    for status, count in sorted(enrichment_counts.items())
                ),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def weekly_command(self, interaction: discord.Interaction):
        """V2.2 Phase 9: a weekly aggregate view built from the last 7 *sent* daily
        reports (daily_summaries), not a fabricated history -- a day whose report was
        never actually delivered (or is a pre-V2 legacy plain-text row) is simply
        excluded from the average/total and the gap is disclosed, not padded."""
        if not await self.management_allowed(interaction):
            return
        from .summary import parsed_summary_payload

        rows = await self.store.sent_daily_summaries(limit=14)
        week_ago = (datetime.now(KST).date() - timedelta(days=7)).isoformat()
        totals = {
            "created": 0,
            "notified": 0,
            "notified_new_discovery": 0,
            "duplicate": 0,
            "failures": 0,
            "delivery_uncertain": 0,
        }
        grade_totals: dict[str, int] = {}
        days_counted = 0
        skipped_legacy = 0
        for local_date, content, _message_id in rows:
            if local_date < week_ago:
                continue
            try:
                summary = parsed_summary_payload(content)
            except ValueError:
                skipped_legacy += 1
                continue
            if summary is None:
                skipped_legacy += 1
                continue
            days_counted += 1
            for key in totals:
                totals[key] += getattr(summary, key, 0)
            for grade, count in summary.grade_counts.items():
                grade_totals[grade] = grade_totals.get(grade, 0) + count
        embed = notice_embed(
            "주간 리포트",
            f"최근 7일 중 실제로 발송된 일일 리포트 {days_counted}건 기준"
            + (f" ({skipped_legacy}건은 레거시 형식이라 제외)" if skipped_legacy else ""),
        )
        if days_counted == 0:
            embed.add_field(
                name="집계 불가",
                value="최근 7일 내 집계 가능한 일일 리포트가 없습니다.",
                inline=False,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        embed.add_field(name="신규 저장", value=f"{totals['created']}건", inline=True)
        embed.add_field(name="총 발송", value=f"{totals['notified']}건", inline=True)
        embed.add_field(
            name="그중 당일 신규 발견", value=f"{totals['notified_new_discovery']}건", inline=True
        )
        embed.add_field(name="중복 제외", value=f"{totals['duplicate']}건", inline=True)
        embed.add_field(name="오류", value=f"{totals['failures']}건", inline=True)
        embed.add_field(
            name="발송 확인 중(미해결 누적)", value=f"{totals['delivery_uncertain']}건", inline=True
        )
        if grade_totals:
            embed.add_field(
                name="등급 분포(합계)",
                value=" · ".join(
                    f"{grade} {grade_totals.get(grade, 0)}건" for grade in ("S", "A", "B", "C")
                ),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def help_app_command(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        await interaction.response.send_message(
            embed=notice_embed(
                "구직이 명령어",
                "/collect 수집 실행 · /status 운영 상태 · /stats 누적 통계 · /weekly 주간 리포트\n"
                "/enrich 특정 공고 정보 보강 · /keywords 검색어 관리 · /sources 수집원 관리\n"
                "/settings 수집 시간 확인·변경 · /help 도움말",
            ),
            ephemeral=True,
        )

    async def keywords_list(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        rows = await self.store.keywords()
        lines = [
            f"{CATEGORY_LABELS[Category(category)]}: {safe(word, 80)}"
            for category, word in rows
            if category in Category.__members__
        ]
        await interaction.response.send_message(
            embed=notice_embed("검색어", "\n".join(lines)[:3000] or "등록된 검색어가 없습니다."),
            ephemeral=True,
        )

    async def keywords_add(self, interaction: discord.Interaction, category: str, word: str):
        if not await self.management_allowed(interaction):
            return
        if category not in DESTINATIONS or not 1 <= len(word.strip()) <= 80:
            await interaction.response.send_message(
                "\uc785\ub825\uc744 \ud655\uc778\ud574 \uc8fc\uc138\uc694.", ephemeral=True
            )
            return
        await self.store.add_keyword(category, word.strip())
        await interaction.response.send_message(
            "\uac80\uc0c9\uc5b4\ub97c \ucd94\uac00\ud588\uc2b5\ub2c8\ub2e4.", ephemeral=True
        )

    async def keywords_remove(self, interaction: discord.Interaction, category: str, word: str):
        if not await self.management_allowed(interaction):
            return
        await self.store.remove_keyword(category, word.strip())
        await interaction.response.send_message(
            "\uac80\uc0c9\uc5b4\ub97c \uc0ad\uc81c\ud588\uc2b5\ub2c8\ub2e4.", ephemeral=True
        )

    async def sources_list(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        rows = await self.store.source_details()
        board_labels = await self.store.board_labels()
        lines = [
            f"{SOURCE_LABELS.get(name, safe(board_labels.get(name, name), 80))}: "
            f"{'활성' if enabled else '비활성'} · "
            f"{'공개 API' if policy == 'DOCUMENTED_PUBLIC_API' else '정책 미확인'} · "
            f"{safe(verification, 24)} · 근거 {safe(evidence, 120)}"
            for name, policy, enabled, verification, evidence in rows
        ]
        await interaction.response.send_message(
            embed=notice_embed("수집원", "\n".join(lines)[:3500] or "설정된 수집원이 없습니다."),
            ephemeral=True,
        )

    async def sources_stats(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        rows = await self.store.source_statistics()
        lines = [
            f"{safe(name, 70)}: 발견 {discovered} · 확인 {verified} · 적격 {eligible} · "
            f"제외 {rejected} · 무효 {invalid}"
            for name, discovered, verified, eligible, rejected, invalid in rows
        ]
        await interaction.response.send_message(
            embed=notice_embed("수집원별 누적 통계", "\n".join(lines)[:3500] or "통계가 없습니다."),
            ephemeral=True,
        )

    async def sources_enable(self, interaction: discord.Interaction, name: str):
        if not await self.management_allowed(interaction):
            return
        enabled = await self.store.set_source_enabled(name, True)
        await interaction.response.send_message(
            "\ud65c\uc131\ud654\ud588\uc2b5\ub2c8\ub2e4."
            if enabled
            else "\ud5c8\uc6a9 \ud655\uc778\ub41c \uc218\uc9d1\uc6d0\uc774 \uc544\ub2d9\ub2c8\ub2e4.",
            ephemeral=True,
        )

    async def sources_disable(self, interaction: discord.Interaction, name: str):
        if not await self.management_allowed(interaction):
            return
        await self.store.set_source_enabled(name, False)
        await interaction.response.send_message(
            "\ube44\ud65c\uc131\ud654\ud588\uc2b5\ub2c8\ub2e4.", ephemeral=True
        )

    async def sources_label(self, interaction: discord.Interaction, name: str, company: str):
        if not await self.management_allowed(interaction):
            return
        try:
            changed = await self.store.set_board_display_name(name, company)
        except ValueError:
            changed = False
        await interaction.response.send_message(
            "회사 표시명을 저장했습니다." if changed else "검증된 게시판과 회사명을 확인하세요.",
            ephemeral=True,
        )

    async def sources_approve(self, interaction: discord.Interaction, name: str, evidence_url: str):
        if not await self.management_allowed(interaction):
            return
        kind = name.split(":", 1)[0]
        if kind not in POLICY_DOCS:
            await interaction.response.send_message("지원하지 않는 게시판입니다.", ephemeral=True)
            return
        try:
            evidence_url = official_career_evidence_url(evidence_url)
        except ValueError:
            await interaction.response.send_message(
                "회사 공식 채용 페이지 HTTPS 주소가 필요합니다.", ephemeral=True
            )
            return
        token = await self.store.pending_board(name)
        if token is None:
            await interaction.response.send_message(
                "승인 대기 중인 게시판이 없습니다.", ephemeral=True
            )
            return
        collector = (
            GreenhouseCollector({token: token})
            if kind == "greenhouse"
            else LeverCollector({token: token})
            if kind == "lever"
            else WorkableCollector({token: token})
        )
        try:
            postings = await asyncio.wait_for(collector.collect(), timeout=30)
        except (OSError, ValueError, TimeoutError):
            postings = []
        if collector.errors or not postings:
            await interaction.response.send_message(
                "원문 API의 국내 공고를 확인하지 못했습니다.", ephemeral=True
            )
            return
        approved = await self.store.approve_board(name, evidence_url)
        await interaction.response.send_message(
            "게시판을 승인했습니다. /sources enable로 활성화하세요."
            if approved
            else "승인 대기 중인 게시판을 찾지 못했습니다.",
            ephemeral=True,
        )

    async def candidates_list(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        rows = await self.store.pending_candidates(10)
        lines = [
            f"{id}: {safe(company, 60)} · {safe(title, 90)} · {safe(url, 150)}"
            for id, company, title, url, _, _ in rows
        ]
        await interaction.response.send_message(
            embed=notice_embed(
                "검증 대기 후보", "\n".join(lines)[:3500] or "대기 후보가 없습니다."
            ),
            ephemeral=True,
        )

    async def candidates_reject(
        self, interaction: discord.Interaction, candidate_id: int, reason: str
    ):
        if not await self.management_allowed(interaction):
            return
        if candidate_id <= 0 or not 1 <= len(reason.strip()) <= 300:
            await interaction.response.send_message(
                "후보 번호와 사유를 확인하세요.", ephemeral=True
            )
            return
        changed = await self.store.reject_candidate(candidate_id, reason.strip())
        await interaction.response.send_message(
            "후보를 제외했습니다." if changed else "대기 중인 후보를 찾지 못했습니다.",
            ephemeral=True,
        )

    async def settings_show(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        scheduled = await self.store.setting("collection_time", "07:00")
        await interaction.response.send_message(
            embed=notice_embed("수집 설정", f"일일 수집: {scheduled} KST"), ephemeral=True
        )

    async def settings_time(self, interaction: discord.Interaction, value: str):
        if not await self.management_allowed(interaction):
            return
        try:
            parsed = time.fromisoformat(value)
            if parsed.tzinfo is not None or len(value) != 5:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "HH:MM \ud615\uc2dd\uc744 \uc0ac\uc6a9\ud558\uc138\uc694.", ephemeral=True
            )
            return
        await self.store.set_setting("collection_time", value)
        self.daily.change_interval(time=parsed.replace(tzinfo=KST))
        await interaction.response.send_message(
            f"\uc218\uc9d1 \uc2dc\uac04\uc744 {value} KST\ub85c \ubcc0\uacbd\ud588\uc2b5\ub2c8\ub2e4.",
            ephemeral=True,
        )

    async def setup_hook(self):
        await self.store.initialize()
        logger.info("database initialized and migrations applied")
        await self.store.recover_runs()
        await self.store.recover_summaries()
        configured_time = await self.store.setting("collection_time", self.default_collection_time)
        await self.store.set_setting("collection_time", configured_time)
        parsed_time = time.fromisoformat(configured_time)
        self.daily.change_interval(time=parsed_time.replace(tzinfo=KST))
        await self.store.register_source(
            "greenhouse",
            "https://developers.greenhouse.io/job-board.html",
            enabled=bool(self.boards),
        )
        await self.store.register_source(
            "lever", "https://github.com/lever/postings-api", enabled=bool(self.lever_sites)
        )
        await self.store.register_source(
            "workable",
            "https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues",
            enabled=bool(self.workable_accounts),
        )
        for kind, configured, evidence in (
            ("greenhouse", self.boards, "https://docs.greenhouse.io/job-board"),
            ("lever", self.lever_sites, "https://github.com/lever/postings-api"),
            (
                "workable",
                self.workable_accounts,
                "https://help.workable.com/hc/en-us/articles/4903195036183-Troubleshooting-API-issues",
            ),
        ):
            for company, token in configured.items():
                await self.store.register_configured_board(kind, token, evidence, company)
        await self.store.register_source(
            "ashby",
            "https://developers.ashbyhq.com/docs/public-job-posting-api",
            policy_status="POLICY_UNCONFIRMED",
            enabled=False,
        )
        for name, evidence in (
            ("ninehire", "https://guide.ninehire.com/ko/articles/14664598-api-%EC%97%B0%EB%8F%99"),
            ("workday", "https://www.workday.com/"),
            ("greeting", "https://www.greetinghr.com/"),
        ):
            await self.store.register_source(
                name, evidence, policy_status="POLICY_UNCONFIRMED", enabled=False
            )
        for job_id, _, message_id in await self.store.sent_messages():
            job = await self.store.job(job_id)
            if job:
                self.add_view(
                    posting_view(
                        job,
                        job_id,
                        await self.store.is_favorite(job_id),
                        self.favorite_callback(job_id),
                        self.application_callback(job_id),
                        self.detail_callback(job_id),
                    ),
                    message_id=int(message_id),
                )
        self.tree.add_command(
            app_commands.Command(
                name="status", description="구직이 상태", callback=self.status_command
            )
        )
        self.tree.add_command(
            app_commands.Command(
                name="collect", description="채용공고 수집", callback=self.collect_command
            )
        )
        self.tree.add_command(
            app_commands.Command(name="stats", description="수집 통계", callback=self.stats_command)
        )
        self.tree.add_command(
            app_commands.Command(
                name="weekly", description="최근 7일 주간 리포트", callback=self.weekly_command
            )
        )
        self.tree.add_command(
            app_commands.Command(
                name="enrich", description="특정 공고 정보 보강", callback=self.enrich_command
            )
        )
        self.tree.add_command(
            app_commands.Command(
                name="help", description="명령 도움말", callback=self.help_app_command
            )
        )
        keywords = app_commands.Group(name="keywords", description="검색어 관리")
        keywords.add_command(
            app_commands.Command(
                name="list", description="검색어 목록", callback=self.keywords_list
            )
        )
        keywords.add_command(
            app_commands.Command(name="add", description="검색어 추가", callback=self.keywords_add)
        )
        keywords.add_command(
            app_commands.Command(
                name="remove", description="검색어 삭제", callback=self.keywords_remove
            )
        )
        self.tree.add_command(keywords)
        sources = app_commands.Group(name="sources", description="수집원 관리")
        sources.add_command(
            app_commands.Command(name="list", description="수집원 목록", callback=self.sources_list)
        )
        sources.add_command(
            app_commands.Command(
                name="stats", description="수집원별 누적 통계", callback=self.sources_stats
            )
        )
        sources.add_command(
            app_commands.Command(
                name="enable", description="검증된 수집원 활성화", callback=self.sources_enable
            )
        )
        sources.add_command(
            app_commands.Command(
                name="disable", description="수집원 비활성화", callback=self.sources_disable
            )
        )
        sources.add_command(
            app_commands.Command(
                name="approve", description="게시판 근거 승인", callback=self.sources_approve
            )
        )
        sources.add_command(
            app_commands.Command(
                name="label", description="게시판 회사 표시명", callback=self.sources_label
            )
        )
        self.tree.add_command(sources)
        candidates = app_commands.Group(name="candidates", description="검증 대기 후보")
        candidates.add_command(
            app_commands.Command(
                name="list", description="검증 대기 후보 목록", callback=self.candidates_list
            )
        )
        candidates.add_command(
            app_commands.Command(
                name="reject", description="검증 대기 후보 제외", callback=self.candidates_reject
            )
        )
        self.tree.add_command(candidates)
        settings = app_commands.Group(name="settings", description="설정 관리")
        settings.add_command(
            app_commands.Command(name="show", description="설정 확인", callback=self.settings_show)
        )
        settings.add_command(
            app_commands.Command(name="time", description="수집 시간", callback=self.settings_time)
        )
        self.tree.add_command(settings)

    async def on_ready(self):
        guilds = [g for g in self.guilds if self.guild_id in (None, g.id)]
        if len(guilds) != 1:
            raise RuntimeError("target guild is ambiguous")
        guild = guilds[0]
        self.guild_id = guild.id
        refs = [
            ChannelRef(c.id, c.name, c.category.name if c.category else "", "text")
            for c in guild.text_channels
        ]
        ids = resolve_channels(refs)
        logger.info("resolved %d Discord channels", len(ids))
        self.channels_by_name = {name: guild.get_channel(cid) for name, cid in ids.items()}
        required = discord.Permissions(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
        )
        for channel in self.channels_by_name.values():
            if not channel.permissions_for(guild.me).is_superset(required):
                raise RuntimeError(f"missing channel permissions: {channel.name}")
        if not self.tree.get_commands(guild=discord.Object(id=self.guild_id)):
            self.tree.copy_global_to(guild=discord.Object(id=self.guild_id))
            await self.tree.sync(guild=discord.Object(id=self.guild_id))
        try:
            if (
                await self.store.setting("presentation_version", "1") != "2"
                and await self.refresh_existing_presentation()
            ):
                await self.store.set_setting("presentation_version", "2")
        except Exception as exc:  # noqa: BLE001 - optional refresh cannot stop the scheduler
            logger.warning("presentation refresh failed: %s", type(exc).__name__)
        try:
            if (
                await self.store.setting("summary_presentation_version", "1") != "2"
                and await self.refresh_legacy_summaries()
            ):
                await self.store.set_setting("summary_presentation_version", "2")
        except Exception as exc:  # noqa: BLE001 - optional refresh cannot stop the scheduler
            logger.warning("legacy summary refresh failed: %s", type(exc).__name__)
        if not self.daily.is_running():
            self.daily.start()
        local = datetime.now(SCHEDULE_KST)
        await self.send_daily_summary(local.date().isoformat())
        configured = time.fromisoformat(await self.store.setting("collection_time", "07:00"))
        if due_today(
            local, configured, await self.store.automatic_run_done(local.date().isoformat())
        ):
            asyncio.create_task(self.automatic_collect())

    def favorite_callback(self, job_id: int):
        async def callback(interaction: discord.Interaction):
            if not self.authorized(interaction):
                await interaction.response.send_message("권한이 없습니다.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            async with self.favorite_lock:
                favorite = await self.store.is_favorite(job_id)
                job = await self.store.job(job_id)
                if job is None:
                    await interaction.followup.send("공고를 찾을 수 없습니다.", ephemeral=True)
                    return
                if favorite:
                    message_id = await self.store.message_id(job_id, "FAVORITE")
                    if message_id:
                        channel = self.channels_by_name["\uc990\uaca8\ucc3e\uae30"]
                        try:
                            message = await channel.fetch_message(int(message_id))
                            if message.author.id != self.user.id:
                                raise RuntimeError("favorite message ownership mismatch")
                            await message.delete()
                        except discord.NotFound:
                            pass
                        except (discord.HTTPException, OSError, TimeoutError):
                            await interaction.followup.send(
                                "즐겨찾기 메시지를 삭제하지 못했습니다. 잠시 후 다시 시도하세요.",
                                ephemeral=True,
                            )
                            return
                    await self.store.favorite(job_id, False)
                else:
                    await self.store.favorite(job_id, True)
                    sent, uncertain, _new_discovery = await deliver_pending(
                        self.store,
                        {"FAVORITE": self.channels_by_name["\uc990\uaca8\ucc3e\uae30"]},
                        self.favorite_callback,
                        self.application_callback,
                        self.detail_callback,
                    )
                await self.sync_favorite_views(job_id, job)
                await interaction.followup.send(
                    "즐겨찾기를 해제했습니다."
                    if favorite
                    else (
                        "즐겨찾기에 추가했습니다. 메시지 전송을 확인 중입니다."
                        if uncertain or not sent
                        else "즐겨찾기에 추가했습니다."
                    ),
                    ephemeral=True,
                )

        return callback

    def application_callback(self, job_id: int):
        async def callback(interaction: discord.Interaction):
            if not self.authorized(interaction):
                await interaction.response.send_message(
                    "\uad8c\ud55c\uc774 \uc5c6\uc2b5\ub2c8\ub2e4.", ephemeral=True
                )
                return
            await interaction.response.defer(ephemeral=True)
            job = await self.store.job(job_id)
            if job is None:
                await interaction.followup.send(
                    "\uacf5\uace0\ub97c \ucc3e\uc744 \uc218 \uc5c6\uc2b5\ub2c8\ub2e4.",
                    ephemeral=True,
                )
                return
            selected = (interaction.data or {}).get("values") or []
            if not selected or selected[0] not in {status.value for status in ApplicationStatus}:
                await interaction.followup.send(
                    "\uc9c0\uc6d0 \ud604\ud669 \uac12\uc744 \ud655\uc778\ud560 \uc218 \uc5c6\uc2b5\ub2c8\ub2e4.",
                    ephemeral=True,
                )
                return
            next_status = ApplicationStatus(selected[0])
            await self.store.set_application_status(job_id, next_status.value)
            job.application_status = next_status
            await self.sync_favorite_views(job_id, job)
            await interaction.followup.send(
                f"\uc9c0\uc6d0 \ud604\ud669\uc744 '{APPLICATION_LABELS.get(next_status, next_status.value)}'(\uc73c)\ub85c "
                "\ud45c\uc2dc\ud588\uc2b5\ub2c8\ub2e4.",
                ephemeral=True,
            )

        return callback

    def detail_callback(self, job_id: int):
        """V2.3 Phase 5/7: backs the "상세정보 보기" button -- loads the job fresh (never
        the stale object captured at send time) so the detail view always reflects the
        latest enrichment result, and always replies ephemerally."""

        async def callback(interaction: discord.Interaction):
            if not self.authorized(interaction):
                await interaction.response.send_message("권한이 없습니다.", ephemeral=True)
                return
            job = await self.store.job(job_id)
            if job is None:
                await interaction.response.send_message("공고를 찾을 수 없습니다.", ephemeral=True)
                return
            await interaction.response.send_message(embed=detail_embed(job, job_id), ephemeral=True)

        return callback

    async def sync_favorite_views(self, job_id: int, job):
        favorite = await self.store.is_favorite(job_id)
        for stored_job_id, destination, message_id in await self.store.sent_messages():
            if stored_job_id != job_id:
                continue
            name = (
                "\uc990\uaca8\ucc3e\uae30"
                if destination == "FAVORITE"
                else DESTINATIONS.get(destination)
            )
            channel = self.channels_by_name.get(name)
            if channel is None:
                continue
            try:
                message = await channel.fetch_message(int(message_id))
                if message.author.id == self.user.id and any(
                    embed.footer.text == f"Gujigi job:{job_id}" for embed in message.embeds
                ):
                    await message.edit(
                        embed=posting_embed(job, job_id),
                        view=posting_view(
                            job,
                            job_id,
                            favorite,
                            self.favorite_callback(job_id),
                            self.application_callback(job_id),
                            self.detail_callback(job_id),
                        ),
                    )
            except discord.NotFound:
                continue
            except (discord.HTTPException, OSError, TimeoutError):
                logger.warning("favorite view update failed for job %d", job_id)

    async def status_command(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        jobs, pending = await self.store.counts()
        enabled = [
            SOURCE_LABELS.get(name, "기타 수집원")
            for name, _, active in await self.store.source_rows()
            if active
        ]
        scheduled = await self.store.setting("collection_time", "07:00")
        last_run = await self.store.latest_run()
        upcoming = next_run(datetime.now(KST), time.fromisoformat(scheduled))
        embed = notice_embed("구직이 운영 상태", "Discord 연결 및 수집 설정 현황입니다.")
        embed.add_field(name="저장 공고", value=f"{jobs}건", inline=True)
        embed.add_field(name="전송 대기", value=f"{pending}건", inline=True)
        embed.add_field(name="수집 시각", value=f"{scheduled} KST", inline=True)
        embed.add_field(name="활성 수집원", value=", ".join(enabled) or "없음", inline=False)
        embed.add_field(name="다음 수집", value=f"{upcoming:%Y.%m.%d %H:%M} KST", inline=False)
        embed.add_field(
            name="최근 실행",
            value=STATE_LABELS.get(last_run[0], "확인 불가") if last_run else "없음",
            inline=True,
        )
        embed.add_field(
            name="AI 검색",
            value=(
                STATE_LABELS.get(worker_health(self.codex_spool), "상태 확인 필요")
                if self.codex_spool
                else "비활성화"
            ),
            inline=True,
        )
        for local_date, phase, state, duration, reason in await self.store.latest_codex_runs():
            embed.add_field(
                name=f"Codex {('기본' if phase == 'baseline' else '추가')} 검색",
                value=f"{local_date} · {STATE_LABELS.get(state, state)} · {duration:.1f}초"
                + (f" · {reason[:70]}" if reason else ""),
                inline=False,
            )
        manual_runs = await self.store.latest_manual_research_runs(3)
        if manual_runs:
            embed.add_field(
                name="수동 신규 검색 기록",
                value="\n".join(
                    f"{run_id[:8]} · {mode} · {STATE_LABELS.get(state, state)} · "
                    f"{duration:.1f}초" + (f" · {reason[:50]}" if reason else "")
                    for run_id, mode, state, duration, reason, _started in manual_runs
                )[:1024],
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def collect_command(
        self,
        interaction: discord.Interaction,
        source: str | None = None,
        mode: Literal["ECONOMY", "NORMAL", "DEEP"] | None = None,
    ):
        if not await self.management_allowed(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        if self.run_lock.locked():
            await interaction.followup.send("수집이 이미 실행 중입니다.", ephemeral=True)
            return
        known_sources = {"greenhouse", "lever", "workable"} | {
            name for name, _, enabled in await self.store.board_rows() if enabled
        }
        if source and source not in known_sources:
            await interaction.followup.send("알 수 없는 수집원입니다.", ephemeral=True)
            return
        if mode is not None and source is not None:
            await interaction.followup.send(
                "mode와 source는 동시에 사용할 수 없습니다.", ephemeral=True
            )
            return
        summary = await self.collect(
            source, manual=True, fresh_mode=mode, requested_by=interaction.user.id
        )
        severity = "WARNING" if summary.failures or summary.pending else "SUCCESS"
        mode_note = f" (신규 검색: {mode})" if mode else ""
        embed = notice_embed(
            f"수동 수집 결과{mode_note}",
            f"발견 {summary.discovered}건 · 원문 확인 {summary.verified}건 · "
            f"적격 {summary.eligible}건\n신규 발송 {summary.notified}건 · "
            f"중복 {summary.duplicate}건 · 오류 {summary.failures}건 · "
            f"전송 대기 {summary.pending}건",
            severity=severity,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def enrich_command(self, interaction: discord.Interaction, job_id: int):
        """V2.3 Phase 5: owner-triggered single-job enrichment, independent of the
        bounded automatic scheduler's 7-tier queue/cooldown. If the job has an existing
        Discord message, it is updated in place via update_posting_messages -- never
        duplicate-sent."""
        if not await self.management_allowed(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        if self.codex_spool is None:
            await interaction.followup.send("AI 보강 기능이 비활성화되어 있습니다.", ephemeral=True)
            return
        updated = await enrich_single_job(job_id, store=self.store, spool_root=self.codex_spool)
        if updated is None:
            await interaction.followup.send("해당 공고를 찾을 수 없습니다.", ephemeral=True)
            return
        await self.update_posting_messages(job_id, updated)
        severity = (
            "SUCCESS"
            if updated.enrichment_status
            in (EnrichmentStatus.COMPLETE, EnrichmentStatus.PARTIAL_SUCCESS)
            else "WARNING"
        )
        embed = notice_embed(
            f"보강 결과 · job:{job_id}",
            f"상태: {STATE_LABELS.get(updated.enrichment_status.value, updated.enrichment_status.value)}\n"
            f"복리후생 {len(updated.benefits)}건 · 자격요건 {len(updated.mandatory_qualifications)}건 · "
            f"채용 절차 {len(updated.recruitment_process)}건",
            severity=severity,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def collect(
        self,
        source: str | None = None,
        *,
        manual: bool = False,
        fresh_mode: str | None = None,
        requested_by: int | None = None,
    ):
        async with self.run_lock:
            run_id = await self.store.start_manual_run() if manual else None
            try:
                summary = await self._collect_locked(
                    source,
                    trigger="manual" if manual else "daily",
                    fresh_mode=fresh_mode,
                    requested_by=requested_by,
                )
            except asyncio.CancelledError:
                if run_id is not None:
                    await self.store.finish_run(run_id, "INTERRUPTED", "{}")
                raise
            except Exception:
                if run_id is not None:
                    await self.store.finish_run(run_id, "FAILED", "{}")
                raise
            if run_id is not None:
                await self.store.finish_run(
                    run_id,
                    "PARTIAL_SUCCESS" if summary.failures else "SUCCESS",
                    json.dumps(summary.__dict__, ensure_ascii=False),
                )
            return summary

    async def _collect_locked(
        self,
        source: str | None,
        *,
        trigger: str = "manual",
        fresh_mode: str | None = None,
        requested_by: int | None = None,
    ):
        logger.info("collection started: source=%s", source or "all")
        enabled = {name for name, _, active in await self.store.source_rows() if active}
        board_rows = await self.store.board_rows()
        enabled_boards = {name for name, _, active in board_rows if active}
        collectors = []
        if "greenhouse" in enabled and (
            source in (None, "greenhouse") or (source or "").startswith("greenhouse:")
        ):
            boards = {
                company: token
                for company, token in self.boards.items()
                if f"greenhouse:{token}" in enabled_boards
                and source in (None, "greenhouse", f"greenhouse:{token}")
            }
            if boards:
                collectors.append(GreenhouseCollector(boards))
        if "lever" in enabled and (
            source in (None, "lever") or (source or "").startswith("lever:")
        ):
            sites = {
                company: token
                for company, token in self.lever_sites.items()
                if f"lever:{token}" in enabled_boards
                and source in (None, "lever", f"lever:{token}")
            }
            if sites:
                collectors.append(LeverCollector(sites))
        if "workable" in enabled and (
            source in (None, "workable") or (source or "").startswith("workable:")
        ):
            accounts = {
                company: token
                for company, token in self.workable_accounts.items()
                if f"workable:{token}" in enabled_boards
                and source in (None, "workable", f"workable:{token}")
            }
            if accounts:
                collectors.append(WorkableCollector(accounts))
        configured_ids = collector_source_ids(collectors)
        board_labels = await self.store.board_labels()
        dynamic = [
            row
            for row in board_rows
            if row[2] and row[0] not in configured_ids and row[0].split(":", 1)[0] in enabled
        ]
        if source is None and len(dynamic) > 12:
            start = datetime.now(KST).date().toordinal() % len(dynamic)
            dynamic = (dynamic + dynamic)[start : start + 12]
        for name, token, active in dynamic:
            if not active:
                continue
            kind = name.split(":", 1)[0]
            if source not in (None, kind, name):
                continue
            company = board_labels.get(name, token)
            if kind == "greenhouse":
                collectors.append(GreenhouseCollector({company: token}))
            elif kind == "lever":
                collectors.append(LeverCollector({company: token}))
            elif kind == "workable":
                collectors.append(WorkableCollector({company: token}))
        summary = await collect_once(self.store, collectors)
        if fresh_mode is not None:
            await self.fresh_research(
                summary, collectors, mode=fresh_mode, requested_by=requested_by
            )
        else:
            await self._ai_passes(summary, collectors, source=source, trigger=trigger)
        destinations = {
            category: self.channels_by_name[name] for category, name in DESTINATIONS.items()
        }
        destinations["FAVORITE"] = self.channels_by_name["\uc990\uaca8\ucc3e\uae30"]
        async with self.favorite_lock:
            (
                summary.notified,
                summary.delivery_uncertain,
                summary.notified_new_discovery,
            ) = await deliver_pending(
                self.store,
                destinations,
                self.favorite_callback,
                self.application_callback,
                self.detail_callback,
                max_per_channel=DELIVERY_BUDGET_PER_CHANNEL,
            )
        from .models import STALE_EVIDENCE_DAYS

        stale_ids = await self.store.stale_search_evidence_job_ids(STALE_EVIDENCE_DAYS)
        refresh_ids = set(summary.updated_ids) | set(stale_ids)
        for job_id in refresh_ids:
            job = await self.store.job(job_id)
            if job:
                await self.update_posting_messages(job_id, job)
        # Only the first staleness warning edits the message -- mark it sent so later
        # runs don't re-edit the same unchanged message every cycle (V2.2 Phase 7).
        await self.store.mark_stale_notice_sent(stale_ids)
        _, summary.pending = await self.store.counts()
        summary.candidate_pending = await self.store.candidate_pending_count()
        summary.candidate_regions = await self.store.pending_candidate_regions()
        self._last_summary = summary
        logger.info(
            "collection finished: discovered=%d eligible=%d created=%d pending=%d failures=%d",
            summary.discovered,
            summary.eligible,
            summary.created,
            summary.pending,
            summary.failures,
        )
        if summary.failures:
            await self.operational_notice(
                f"수집 일부 실패: 오류 {summary.failures}건, "
                f"발견 {summary.discovered}건, 전송 대기 {summary.pending}건"
            )
        return summary

    async def operational_notice(self, content: str, *, severity: str = "WARNING"):
        channel = self.channels_by_name.get("\uc218\uc9d1-\ub85c\uadf8")
        if channel is None:
            return
        try:
            await channel.send(
                embed=notice_embed(
                    "수집 일부 실패" if severity == "WARNING" else "수집 오류",
                    f"{content}\n확인 시각: {datetime.now(KST):%Y.%m.%d %H:%M} KST",
                    severity=severity,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, OSError, TimeoutError):
            logger.warning("operational Discord notice failed")

    async def _ai_passes(self, summary, ordinary_collectors, *, source=None, trigger="manual"):
        if source is not None:
            summary.collector_status["codex_baseline"] = "SKIPPED"
            summary.collector_status["codex_expanded"] = "SKIPPED"
            return
        configured_ids = collector_source_ids(ordinary_collectors)
        enabled = {name for name, _, active in await self.store.source_rows() if active}
        board_labels = await self.store.board_labels()
        if self.codex_spool is None:
            summary.collector_status["codex_baseline"] = "DISABLED"
            summary.collector_status["codex_expanded"] = "DISABLED"
            return
        ordinary_new = summary.created
        ordinary_failed = bool(summary.failures)
        keywords = [word for _, word in await self.store.keywords()]
        local_date = datetime.now(KST).date().isoformat()
        await self.store.recover_stale_codex_runs()
        for expanded in (False, True):
            name = "codex_expanded" if expanded else "codex_baseline"
            if expanded and not (ordinary_new < 10 or ordinary_failed):
                summary.collector_status[name] = "SKIPPED"
                break
            phase = "expanded" if expanded else "baseline"
            cached = await self.store.codex_run(local_date, phase)
            freshly_computed = False
            if cached is None and await self.store.claim_codex_run(
                local_date, phase, trigger, not expanded and datetime.now(KST).weekday() == 6
            ):
                freshly_computed = True
                readiness = worker_health(self.codex_spool)
                is_deep = not expanded and datetime.now(KST).weekday() == 6
                mode = "DEEP" if is_deep else ("ECONOMY" if expanded else "NORMAL")
                if readiness != "READY":
                    status, duration, reason, search_events = readiness, 0.0, readiness, 0
                else:
                    status, duration, reason, search_events = await self._run_research_stages(
                        summary,
                        ordinary_collectors,
                        configured_ids,
                        enabled,
                        board_labels,
                        mode=mode,
                        expanded=expanded,
                        deep=is_deep,
                        keywords=keywords,
                        name=name,
                    )
                summary.ai_search_events += search_events
                # Each stage already persisted its own candidates via collect_once above --
                # the cache row below is an audit/dedup record only (so a same-day repeat
                # trigger does not re-invoke Codex), not a replay payload to re-merge.
                await self.store.finish_codex_run(local_date, phase, status, "[]", duration, reason)
                cached = await self.store.codex_run(local_date, phase)
            if cached is None:
                cached = await self.store.codex_run(local_date, phase)
            status, candidate_payload, duration, reason, _deep = cached
            summary.collector_status[name] = status
            # V2.2 Phase 2: a same-day cache-hit read must not add the ORIGINAL run's
            # duration into THIS call's duration total -- that misrepresented a cheap
            # cache lookup as if it had spent real time on fresh Codex research, and
            # compounded further on every additional cache-hit trigger the same day.
            if freshly_computed:
                summary.ai_duration_seconds += duration
            if status != "SUCCESS":
                summary.ai_failure_reasons[name] = reason or status
                summary.failures += 1
                if expanded or status in {"AUTH_REQUIRED", "USAGE_LIMITED", "WORKER_UNAVAILABLE"}:
                    break
                continue
            if freshly_computed:
                continue
            from .codex_worker import Candidate

            candidates = [Candidate.model_validate(item) for item in json.loads(candidate_payload)]
            await self._merge_ai_candidates_into_summary(
                summary,
                candidates,
                ordinary_collectors,
                configured_ids,
                enabled,
                board_labels,
                name,
            )
            summary.collector_status[name] = summary.collector_status.get(name, status)

    async def _run_research_stages(
        self,
        summary,
        ordinary_collectors,
        configured_ids,
        enabled,
        board_labels,
        *,
        mode: str,
        expanded: bool = False,
        deep: bool = False,
        keywords: list[str],
        name: str,
    ) -> tuple[str, float, str, int]:
        """Runs up to RESEARCH_STAGE_LIMITS[mode] bounded Codex stages in one research
        call, persisting each stage's candidates immediately (via collect_once inside
        _merge_ai_candidates_into_summary) instead of waiting for every stage to finish.
        A follow-up stage only happens when the previous stage's own candidates were
        heavily concentrated on one platform (e.g. all-Wanted) or one company (even
        across different platforms) -- see _platform_concentration/
        _company_concentration -- and only while RUN_WALL_CLOCK_BUDGET_SECONDS[mode]
        still has room for another full stage (V2.2 Phase 3: a run-wide budget, not an
        independent full budget re-granted to every stage). An empty or already-
        diversified stage stops immediately, so ECONOMY/NORMAL/DEEP differ in actual
        work done, not just prompt wording, while never looping forever on a genuinely
        empty day. Returns (status, total_duration, reason, search_events) for the
        caller's existing cache/audit persistence.
        """
        from .ai_candidates import candidate_url
        from .codex_worker import RESEARCH_MODES
        from .discovery_plan import DEFAULT_WEIGHTS, adaptive_region_weights

        max_stages = RESEARCH_STAGE_LIMITS.get(mode, 1)
        region_weights = adaptive_region_weights(
            DEFAULT_WEIGHTS, await self.store.region_statistics()
        )
        exclude_companies = list(await self.store.recent_candidate_companies(40))
        # Wanted postings can never be promoted to a delivered SEARCH_EVIDENCE_ONLY job
        # (ai_candidates.BLOCKED_PLATFORM_HOSTS) -- asking Codex to spend search budget
        # there is pure waste regardless of measured concentration.
        avoid_platforms = ["wanted"]
        # Run-wide identity set (V2.2 Phase 2): a URL already counted in an earlier
        # stage of this same run must not inflate ai_discovered_candidates/
        # ai_unique_candidates a second time just because a later stage rediscovered
        # it. collect_once already dedupes at the DB/storage level; this fixes the
        # separate report-counter double-count.
        seen_in_run: set[str] = set()
        stage_statuses: list[str] = []
        stage_reasons: list[str] = []
        total_duration = 0.0
        total_search_events = 0
        stages_completed = 0
        for stage in range(max_stages):
            started = time_module.monotonic()
            try:
                result = await submit(
                    self.codex_spool,
                    expanded=expanded,
                    deep=deep,
                    keywords=keywords,
                    mode=mode,
                    exclude_companies=exclude_companies[:40],
                    avoid_platforms=avoid_platforms[:10],
                    timeout=RESEARCH_MODES[mode]["timeout"] + 30,
                    region_weights=region_weights,
                )
                stage_status, candidates = result.status, result.candidates
                stage_reason = getattr(result, "reason", "")
                search_events = getattr(result, "web_search_events", 0)
            except (OSError, ValueError, TimeoutError) as exc:
                stage_status, candidates, stage_reason, search_events = (
                    "FAILED",
                    [],
                    type(exc).__name__,
                    0,
                )
            total_duration += round(time_module.monotonic() - started, 2)
            total_search_events += search_events
            stage_statuses.append(stage_status)
            stage_reasons.append(stage_reason)
            if stage_status not in ("SUCCESS", "PARTIAL_SUCCESS"):
                break
            stages_completed += 1
            new_this_run = []
            for candidate in candidates:
                try:
                    identity = candidate_url(str(candidate.url))
                except ValueError:
                    new_this_run.append(candidate)
                    continue
                if identity in seen_in_run:
                    continue
                seen_in_run.add(identity)
                new_this_run.append(candidate)
            await self._merge_ai_candidates_into_summary(
                summary,
                new_this_run,
                ordinary_collectors,
                configured_ids,
                enabled,
                board_labels,
                name,
            )
            if stage_status == "PARTIAL_SUCCESS":
                # A timeout already consumed this stage's budget -- do not immediately
                # spend another full stage's timeout chasing a follow-up.
                break
            dominant_platform, platform_share = _platform_concentration(candidates)
            dominant_company, company_share = _company_concentration(candidates)
            concentrated_platform = (
                dominant_platform is not None and platform_share >= STAGE_CONCENTRATION_THRESHOLD
            )
            concentrated_company = (
                dominant_company is not None and company_share >= STAGE_CONCENTRATION_THRESHOLD
            )
            # V2.2 Phase 3: a follow-up is only worth its own full timeout if the
            # run-wide wall-clock budget actually has room left for one -- otherwise
            # the adaptive loop would keep spending budget past its own ceiling.
            budget_ceiling = RUN_WALL_CLOCK_BUDGET_SECONDS.get(
                mode, RESEARCH_MODES[mode]["timeout"]
            )
            remaining_budget = budget_ceiling - total_duration
            if (
                not (concentrated_platform or concentrated_company)
                or stage == max_stages - 1
                or remaining_budget < RESEARCH_MODES[mode]["timeout"]
            ):
                break
            exclude_companies = list(
                {*exclude_companies, *(c.company[:80] for c in candidates if c.company)}
            )
            if concentrated_platform:
                avoid_platforms = list({*avoid_platforms, dominant_platform})
        status, reason = _classify_research_outcome(stage_statuses, stage_reasons, stages_completed)
        return status, round(total_duration, 2), reason, total_search_events

    async def _merge_ai_candidates_into_summary(
        self, summary, candidates, ordinary_collectors, configured_ids, enabled, board_labels, name
    ):
        """Shared by both the daily-cached research loop and a fresh manual research run."""
        summary.ai_discovered_candidates += len(candidates)
        unique = set()
        for item in candidates:
            try:
                unique.add(candidate_url(str(item.url)))
            except ValueError:
                pass
        summary.ai_unique_candidates += len(unique)
        requested_boards = set()
        for item in candidates:
            try:
                candidate_url(str(item.url))
                identity = board_identity(str(item.url))
                if identity:
                    requested_boards.add(f"{identity[0]}:{identity[1]}")
            except ValueError:
                continue
        approved = [
            item for item in ordinary_collectors if collector_source_ids([item]) & requested_boards
        ]
        known_boards = {row[0] for row in await self.store.board_rows()}
        summary.ai_new_boards += len(requested_boards - known_boards)
        for board_name, token, active in await self.store.board_rows():
            if (
                board_name not in requested_boards
                or board_name in configured_ids
                or board_name.split(":", 1)[0] not in enabled
            ):
                continue
            if active and board_name.startswith("greenhouse:"):
                approved.append(GreenhouseCollector({board_labels.get(board_name, token): token}))
            elif active and board_name.startswith("lever:"):
                approved.append(LeverCollector({board_labels.get(board_name, token): token}))
            elif active and board_name.startswith("workable:"):
                approved.append(WorkableCollector({board_labels.get(board_name, token): token}))
        evidence_collector = VerifiedCandidateCollector(candidates, approved, self.store)
        verified = await collect_once(
            self.store,
            [evidence_collector, SearchEvidenceCollector(evidence_collector, self.store)],
        )
        summary.ai_verified_postings += verified.verified
        summary.ai_new_eligible += verified.created
        for field in (
            "region_verified",
            "region_eligible",
            "posting_languages",
            "employer_origins",
        ):
            target = getattr(summary, field)
            for key, count in getattr(verified, field).items():
                target[key] = target.get(key, 0) + count
        for field in (
            "discovered",
            "verified",
            "eligible",
            "created",
            "duplicate",
            "rejected",
            "invalid",
            "failures",
            "closed",
            "search_evidence_only",
        ):
            setattr(summary, field, getattr(summary, field) + getattr(verified, field))
        summary.updated_ids.extend(verified.updated_ids)
        for reason, count in verified.rejection_reasons.items():
            summary.rejection_reasons[reason] = summary.rejection_reasons.get(reason, 0) + count
        for source_name, counts in verified.source_metrics.items():
            target = summary.source_metrics.setdefault(source_name, {})
            for metric, count in counts.items():
                target[metric] = target.get(metric, 0) + count
        for grade, count in verified.grade_counts.items():
            summary.grade_counts[grade] = summary.grade_counts.get(grade, 0) + count
        summary.collector_status[name] = verified.collector_status.get(
            "codex", summary.collector_status.get(name)
        )
        summary.pending = verified.pending

    async def fresh_research(
        self, summary, ordinary_collectors, *, mode: str, requested_by: int | None
    ):
        """An explicit, owner-requested research run that never reuses today's automatic
        daily cache (V1 defect 5.2) -- each call gets its own run_id and genuinely invokes
        Codex again, independent of whatever codex_discovery_runs already holds for today."""
        import uuid

        configured_ids = collector_source_ids(ordinary_collectors)
        enabled = {name for name, _, active in await self.store.source_rows() if active}
        board_labels = await self.store.board_labels()
        if self.codex_spool is None:
            summary.collector_status["codex_manual"] = "DISABLED"
            return summary
        readiness = worker_health(self.codex_spool)
        run_id = uuid.uuid4().hex
        await self.store.start_manual_research_run(run_id, mode, requested_by)
        if readiness != "READY":
            status, duration, reason, search_events = readiness, 0.0, readiness, 0
        else:
            keywords = [word for _, word in await self.store.keywords()]
            status, duration, reason, search_events = await self._run_research_stages(
                summary,
                ordinary_collectors,
                configured_ids,
                enabled,
                board_labels,
                mode=mode,
                keywords=keywords,
                name="codex_manual",
            )
        summary.ai_search_events += search_events
        # Each stage already persisted its own candidates (see _run_research_stages) --
        # this row is an audit record of the run itself, not a replay payload.
        await self.store.finish_manual_research_run(run_id, status, "[]", duration, reason)
        summary.collector_status["codex_manual"] = status
        summary.ai_duration_seconds += duration
        if status != "SUCCESS":
            summary.ai_failure_reasons["codex_manual"] = reason or status
            summary.failures += 1
        return summary

    async def refresh_existing_presentation(self) -> bool:
        """One bounded, idempotent refresh of bot-owned messages in mapped channels."""
        rows = await self.store.sent_messages()
        if len(rows) > 100:
            logger.warning("presentation refresh deferred: more than 100 saved messages")
            return False
        jobs = {job_id: await self.store.job(job_id) for job_id, _, _ in rows}
        if self.lever_sites and any(
            job and job.source.startswith("lever:") and not job.responsibilities_are_role_specific
            for job in jobs.values()
        ):
            try:
                current = await LeverCollector(self.lever_sites).collect()
                by_identity = {(job.source, job.external_id): job for job in current}
                for job_id, job in jobs.items():
                    if job is None:
                        continue
                    candidate = by_identity.get((job.source, job.external_id))
                    if candidate and candidate.responsibilities_are_role_specific:
                        job.responsibilities = candidate.responsibilities
                        job.responsibilities_are_role_specific = True
                        await self.store.save(job)
            except (OSError, ValueError, TimeoutError):
                logger.warning("role section refresh unavailable; keeping source excerpt")
        for job_id, destination, message_id in rows:
            job = jobs.get(job_id)
            name = (
                "\uc990\uaca8\ucc3e\uae30"
                if destination == "FAVORITE"
                else DESTINATIONS.get(destination)
            )
            channel = self.channels_by_name.get(name)
            if job is None or channel is None:
                continue
            try:
                message = await channel.fetch_message(int(message_id))
                if message.author.id != self.user.id or not any(
                    embed.footer.text == f"Gujigi job:{job_id}" for embed in message.embeds
                ):
                    logger.warning(
                        "presentation refresh skipped unmatched message for job %d", job_id
                    )
                    continue
                await message.edit(
                    embed=posting_embed(job, job_id),
                    view=posting_view(
                        job,
                        job_id,
                        await self.store.is_favorite(job_id),
                        self.favorite_callback(job_id),
                        self.application_callback(job_id),
                        self.detail_callback(job_id),
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound:
                logger.warning("presentation refresh found missing message for job %d", job_id)
            except (discord.HTTPException, OSError, TimeoutError):
                logger.warning("presentation refresh failed for job %d", job_id)
                return False
        logger.info("presentation refreshed for %d saved messages", len(rows))
        return True

    async def update_posting_messages(self, job_id: int, job):
        for saved_id, destination, message_id in await self.store.sent_messages():
            if saved_id != job_id:
                continue
            channel = self.channels_by_name.get(
                "\uc990\uaca8\ucc3e\uae30"
                if destination == "FAVORITE"
                else DESTINATIONS.get(destination)
            )
            if channel is None:
                continue
            try:
                message = await channel.fetch_message(int(message_id))
                if message.author.id == self.user.id and any(
                    embed.footer.text == f"Gujigi job:{job_id}" for embed in message.embeds
                ):
                    await message.edit(
                        embed=posting_embed(job, job_id),
                        view=posting_view(
                            job,
                            job_id,
                            await self.store.is_favorite(job_id),
                            self.favorite_callback(job_id),
                            self.application_callback(job_id),
                            self.detail_callback(job_id),
                        ),
                    )
            except discord.NotFound:
                continue

    @tasks.loop(time=time(hour=7, tzinfo=KST))
    async def daily(self):
        await self.automatic_collect()

    async def automatic_collect(self):
        local_date = datetime.now(KST).date().isoformat()
        run_id = await self.store.start_run("automatic", local_date)
        if run_id is None:
            return
        try:
            summary = await self.collect()
            await self._run_enrichment_backfill()
            reminders = []
            for job_id, job, days in await self.store.due_favorites(local_date):
                reminders.append(f"{safe(job.company, 100)} {safe(job.title, 120)} D-{days}")
            total_jobs, _ = await self.store.counts()
            scheduled = await self.store.setting("collection_time", "07:00")
            next_run = f"{(date.fromisoformat(local_date) + timedelta(days=1)).isoformat()} {scheduled} KST"
            content = summary_payload(
                summary,
                local_date,
                reminders,
                existing=max(total_jobs - summary.created, 0),
                next_run=next_run,
            )
            await self.store.prepare_daily_summary(local_date, content)
            delivered = await self.send_daily_summary(local_date)
            if delivered:
                for job_id, job, days in await self.store.due_favorites(local_date):
                    await self.store.mark_reminder(job_id, job.deadline.isoformat(), days)
            else:
                summary.failures += 1
        except asyncio.CancelledError:
            await self.store.finish_run(run_id, "INTERRUPTED", "{}")
            raise
        except Exception:
            await self.store.finish_run(run_id, "FAILED", "{}")
            raise
        await self.store.finish_run(
            run_id,
            "PARTIAL_SUCCESS" if summary.failures else "SUCCESS",
            json.dumps(summary.__dict__, ensure_ascii=False),
        )

    async def _run_enrichment_backfill(self):
        """V2.3 Phase 8: gradual, resumable backfill of existing stored jobs -- reuses
        the Phase 5 scheduler as-is (its 7-tier priority query already covers every
        stored job needing enrichment, not just newly-discovered ones, and is naturally
        resumable since each call just re-queries current state). Runs once per automatic
        daily cycle, never on a manual /collect, so repeated manual testing can't multiply
        Codex usage beyond the one bounded cycle/day this budget was sized for. A failure
        here must never fail the daily report -- enrichment is a secondary enhancement,
        not a requirement for discovery/delivery to have succeeded."""
        if self.codex_spool is None:
            return
        try:
            cycle_summary = await run_enrichment_cycle(self.store, spool_root=self.codex_spool)
        except (OSError, ValueError) as exc:
            logger.warning("enrichment backfill cycle failed: %s", exc)
            return
        for job_id in cycle_summary.updated_job_ids:
            job = await self.store.job(job_id)
            if job:
                await self.update_posting_messages(job_id, job)

    async def send_daily_summary(self, local_date: str) -> bool:
        row = await self.store.daily_summary(local_date)
        if row is None:
            return False
        state, content, _ = row
        if state == "SENT":
            return True
        channel = self.channels_by_name["\uc218\uc9d1-\uc694\uc57d"]
        marker = f"Gujigi summary:{local_date}"
        if state == "UNCERTAIN":
            try:
                async for message in channel.history(limit=100):
                    if message.author.id == self.user.id and (
                        marker in message.content
                        or any(embed.footer.text == marker for embed in message.embeds)
                    ):
                        await self.store.mark_summary_sent(local_date, message.id)
                        return True
            except (discord.HTTPException, OSError, TimeoutError):
                logger.warning("daily summary reconciliation could not read history")
            return False
        if not await self.store.mark_summary_sending(local_date):
            return False
        try:
            embed = summary_embed_from_payload(content)
            message = await channel.send(
                f"<@{self.owner_id}>\n{marker}" if embed else f"{content[:1900]}\n{marker}",
                embed=embed,
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(id=self.owner_id)],
                    everyone=False,
                    roles=False,
                    replied_user=False,
                ),
            )
        except (discord.HTTPException, OSError, TimeoutError, ValueError, KeyError, TypeError):
            await self.store.mark_summary_uncertain(local_date)
            return False
        await self.store.mark_summary_sent(local_date, message.id)
        return True

    async def refresh_legacy_summaries(self) -> bool:
        """Edit at most ten verified legacy messages in place; never notify again."""
        channel = self.channels_by_name["\uc218\uc9d1-\uc694\uc57d"]
        for local_date, content, message_id in await self.store.sent_daily_summaries(10):
            if summary_embed_from_payload(content) is not None:
                continue
            details = await self.store.automatic_run_details(local_date)
            if details is None:
                continue
            embed = reconstruct_legacy_summary(content, details, local_date, self.owner_id)
            if embed is None:
                logger.info("legacy summary %s cannot be safely reconstructed", local_date)
                continue
            marker = f"Gujigi summary:{local_date}"
            try:
                message = await channel.fetch_message(int(message_id))
                if message.author.id != self.user.id or not (
                    marker in message.content
                    or any(item.footer.text == marker for item in message.embeds)
                ):
                    logger.warning("legacy summary %s did not match its saved message", local_date)
                    continue
                if any(item.footer.text == marker for item in message.embeds):
                    continue
                await message.edit(
                    content=f"<@{self.owner_id}>\n{marker}",
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                logger.info("refreshed legacy summary %s", local_date)
            except discord.NotFound:
                logger.warning("legacy summary %s message is missing", local_date)
            except (discord.HTTPException, OSError, TimeoutError):
                logger.warning("legacy summary %s edit failed", local_date)
                return False
        return True

    @daily.before_loop
    async def before_daily(self):
        await self.wait_until_ready()


def make_bot():
    settings = Settings()
    token = settings.discord_bot_token
    owner = settings.owner_user_id
    if token is None or not token.get_secret_value() or owner is None:
        raise RuntimeError("Gujigi Discord credentials are missing")
    boards = board_map(settings.greenhouse_boards)
    lever_sites = board_map(settings.lever_sites)
    workable_accounts = board_map(settings.workable_accounts)
    if not boards and not lever_sites and not workable_accounts:
        raise RuntimeError("At least one verified recruitment board is required")
    return GujigiBot(
        Store(settings.database_path),
        boards,
        owner,
        settings.discord_guild_id,
        lever_sites,
        settings.codex_spool if settings.codex_enabled else None,
        settings.collection_time,
        workable_accounts,
    )
