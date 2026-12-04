import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .ai_candidates import VerifiedCandidateCollector
from .channels import ChannelRef, resolve_channels
from .collection import collect_once
from .collectors import GreenhouseCollector, LeverCollector
from .config import Settings, board_map
from .database import Store
from .delivery import deliver_pending
from .discord_ui import posting_embed, posting_view, safe
from .schedule import KST as SCHEDULE_KST
from .schedule import due_today, next_run
from .summary import daily_text
from .worker_spool import submit

KST = ZoneInfo("Asia/Seoul")
logger = logging.getLogger(__name__)
DESTINATIONS = {
    "BACKEND": "\ubc31\uc5d4\ub4dc",
    "JUNIOR": "\uc8fc\ub2c8\uc5b4-\uac1c\ubc1c",
    "DEVOPS": "\ub370\ube0c\uc635\uc2a4",
    "PM": "pm-\uae30\ud68d",
    "OTHER": "\uae30\ud0c0-\uac1c\ubc1c",
}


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
    ):
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.store = store
        self.boards = boards
        self.lever_sites = lever_sites or {}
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
        await interaction.response.send_message(
            f"\uc800\uc7a5 \uacf5\uace0 {stats['jobs']}\uac74 · "
            f"\uc804\uc1a1 \uc644\ub8cc {stats['sent']}\uac74 · "
            f"\uc804\uc1a1 \ub300\uae30 {stats['pending']}\uac74 · "
            f"\uc990\uaca8\ucc3e\uae30 {stats['favorites']}\uac74 · "
            f"\uc2e4\ud589 \uae30\ub85d {stats['runs']}\uac74",
            ephemeral=True,
        )

    async def help_app_command(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        await interaction.response.send_message(
            "/collect, /status, /stats, /keywords, /sources, /settings, /help",
            ephemeral=True,
        )

    async def keywords_list(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        rows = await self.store.keywords()
        await interaction.response.send_message(
            "\n".join(f"{category}: {word}" for category, word in rows)[:1900]
            or "\ub4f1\ub85d\ub41c \uac80\uc0c9\uc5b4\uac00 \uc5c6\uc2b5\ub2c8\ub2e4.",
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
        rows = await self.store.source_rows()
        await interaction.response.send_message(
            "\n".join(
                f"{name}: {policy}, enabled={bool(enabled)}" for name, policy, enabled in rows
            )
            or "\uc218\uc9d1\uc6d0\uc774 \uc5c6\uc2b5\ub2c8\ub2e4.",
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

    async def settings_show(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        scheduled = await self.store.setting("collection_time", "07:00")
        await interaction.response.send_message(
            f"\uc77c\uc77c \uc218\uc9d1: {scheduled} KST", ephemeral=True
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
            "ashby",
            "https://developers.ashbyhq.com/docs/public-job-posting-api",
            policy_status="POLICY_UNCONFIRMED",
            enabled=False,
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
                name="enable", description="검증된 수집원 활성화", callback=self.sources_enable
            )
        )
        sources.add_command(
            app_commands.Command(
                name="disable", description="수집원 비활성화", callback=self.sources_disable
            )
        )
        self.tree.add_command(sources)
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
                    sent, uncertain = await deliver_pending(
                        self.store,
                        {"FAVORITE": self.channels_by_name["\uc990\uaca8\ucc3e\uae30"]},
                        self.favorite_callback,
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
                if message.author.id == self.user.id:
                    await message.edit(
                        view=posting_view(job, job_id, favorite, self.favorite_callback(job_id))
                    )
            except discord.NotFound:
                continue
            except (discord.HTTPException, OSError, TimeoutError):
                logger.warning("favorite view update failed for job %d", job_id)

    async def status_command(self, interaction: discord.Interaction):
        if not await self.management_allowed(interaction):
            return
        jobs, pending = await self.store.counts()
        enabled = [name for name, _, active in await self.store.source_rows() if active]
        scheduled = await self.store.setting("collection_time", "07:00")
        last_run = await self.store.latest_run()
        upcoming = next_run(datetime.now(KST), time.fromisoformat(scheduled))
        await interaction.response.send_message(
            f"공고 {jobs}건, 전송 대기 {pending}건\n"
            f"수집 시각 {scheduled} KST · 활성 수집원 {', '.join(enabled) or '없음'}\n"
            f"다음 수집 {upcoming:%Y-%m-%d %H:%M} KST · "
            f"최근 실행 {last_run[0] if last_run else '없음'}\n"
            f"AI 검색: {'작업자 설정됨·인증 미확인' if self.codex_spool else '비활성'}",
            ephemeral=True,
        )

    async def collect_command(self, interaction: discord.Interaction, source: str | None = None):
        if not await self.management_allowed(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        if self.run_lock.locked():
            await interaction.followup.send("수집이 이미 실행 중입니다.", ephemeral=True)
            return
        if source and source not in {"greenhouse", "lever"}:
            await interaction.followup.send("알 수 없는 수집원입니다.", ephemeral=True)
            return
        summary = await self.collect(source, manual=True)
        await interaction.followup.send(
            f"수집 완료: 발견 {summary.discovered}, 적격 {summary.eligible}, "
            f"신규 {summary.created}, 오류 {summary.failures}, 전송 대기 {summary.pending}",
            ephemeral=True,
        )

    async def collect(self, source: str | None = None, *, manual: bool = False):
        async with self.run_lock:
            run_id = await self.store.start_manual_run() if manual else None
            try:
                summary = await self._collect_locked(source)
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

    async def _collect_locked(self, source: str | None):
        logger.info("collection started: source=%s", source or "all")
        enabled = {name for name, _, active in await self.store.source_rows() if active}
        collectors = []
        if "greenhouse" in enabled and self.boards and source in (None, "greenhouse"):
            collectors.append(GreenhouseCollector(self.boards))
        if "lever" in enabled and self.lever_sites and source in (None, "lever"):
            collectors.append(LeverCollector(self.lever_sites))
        summary = await collect_once(self.store, collectors)
        await self._ai_passes(summary, collectors)
        destinations = {
            category: self.channels_by_name[name] for category, name in DESTINATIONS.items()
        }
        destinations["FAVORITE"] = self.channels_by_name["\uc990\uaca8\ucc3e\uae30"]
        async with self.favorite_lock:
            summary.notified, _ = await deliver_pending(
                self.store, destinations, self.favorite_callback
            )
        for job_id in summary.updated_ids:
            job = await self.store.job(job_id)
            if job:
                await self.update_posting_messages(job_id, job)
        _, summary.pending = await self.store.counts()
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

    async def operational_notice(self, content: str):
        channel = self.channels_by_name.get("\uc218\uc9d1-\ub85c\uadf8")
        if channel is None:
            return
        try:
            await channel.send(safe(content, 1800), allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError, TimeoutError):
            logger.warning("operational Discord notice failed")

    async def _ai_passes(self, summary, ordinary_collectors):
        if self.codex_spool is None:
            summary.collector_status["codex_baseline"] = "DISABLED"
            summary.collector_status["codex_expanded"] = "DISABLED"
            return
        ordinary_new = summary.created
        ordinary_failed = bool(summary.failures)
        for expanded in (False, True):
            name = "codex_expanded" if expanded else "codex_baseline"
            if expanded and not (ordinary_new < 10 or ordinary_failed):
                summary.collector_status[name] = "SKIPPED"
                break
            try:
                result = await submit(self.codex_spool, expanded=expanded)
            except (OSError, ValueError):
                summary.collector_status[name] = "FAILED"
                summary.failures += 1
                break
            summary.collector_status[name] = result.status
            if result.status != "SUCCESS":
                summary.failures += 1
                break
            approved = []
            if any(isinstance(item, GreenhouseCollector) for item in ordinary_collectors):
                approved.append(GreenhouseCollector(self.boards))
            if any(isinstance(item, LeverCollector) for item in ordinary_collectors):
                approved.append(LeverCollector(self.lever_sites))
            verified = await collect_once(
                self.store, [VerifiedCandidateCollector(result.candidates, approved)]
            )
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
            ):
                setattr(summary, field, getattr(summary, field) + getattr(verified, field))
            summary.updated_ids.extend(verified.updated_ids)
            summary.collector_status[name] = verified.collector_status.get("codex", result.status)
            summary.pending = verified.pending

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
                if message.author.id == self.user.id:
                    await message.edit(
                        embed=posting_embed(job, job_id),
                        view=posting_view(
                            job,
                            job_id,
                            await self.store.is_favorite(job_id),
                            self.favorite_callback(job_id),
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
            reminders = []
            for job_id, job, days in await self.store.due_favorites(local_date):
                reminders.append(f"{safe(job.company, 100)} {safe(job.title, 120)} D-{days}")
            total_jobs, _ = await self.store.counts()
            scheduled = await self.store.setting("collection_time", "07:00")
            next_run = f"{(date.fromisoformat(local_date) + timedelta(days=1)).isoformat()} {scheduled} KST"
            content = f"<@{self.owner_id}>\n" + daily_text(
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
            async for message in channel.history(limit=100):
                if message.author.id == self.user.id and marker in message.content:
                    await self.store.mark_summary_sent(local_date, message.id)
                    return True
            return False
        if not await self.store.mark_summary_sending(local_date):
            return False
        try:
            message = await channel.send(
                f"{content[:1900]}\n{marker}",
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(id=self.owner_id)],
                    everyone=False,
                    roles=False,
                    replied_user=False,
                ),
            )
        except (discord.HTTPException, OSError, TimeoutError):
            await self.store.mark_summary_uncertain(local_date)
            return False
        await self.store.mark_summary_sent(local_date, message.id)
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
    if not boards and not lever_sites:
        raise RuntimeError("At least one verified recruitment board is required")
    return GujigiBot(
        Store(settings.database_path),
        boards,
        owner,
        settings.discord_guild_id,
        lever_sites,
        settings.codex_spool if settings.codex_enabled else None,
        settings.collection_time,
    )
