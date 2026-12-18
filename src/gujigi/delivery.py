from datetime import UTC, datetime

import discord

from .discord_ui import posting_embed, posting_view
from .models import EvidenceState
from .policy import disqualified
from .schedule import KST


def _discovered_today(discovered_at: str, today) -> bool:
    """discovered_at is stored as SQLite CURRENT_TIMESTAMP, i.e. naive UTC text -- must be
    converted to KST before comparing dates, or every send during the 00:00-09:00 KST
    window (exactly when the 07:00 KST daily run happens) would be misclassified as
    "yesterday" purely from the UTC/KST offset, not an actual backlog/new distinction."""
    try:
        return (
            datetime.fromisoformat(discovered_at).replace(tzinfo=UTC).astimezone(KST).date()
            == today
        )
    except ValueError:
        return False


async def deliver_pending(
    store,
    channels,
    callback_factory=None,
    application_callback_factory=None,
    detail_callback_factory=None,
    *,
    allow_fixture=False,
    max_per_channel: int | None = None,
):
    """max_per_channel bounds NEW sends per destination per call (reconciliation and
    disqualified-message cleanup are not notifications and are never budget-limited).
    Anything over the cap stays PENDING and is retried on the next call -- this prevents a
    large backlog (e.g. a one-time candidate_queue reevaluation) from flooding a channel.

    Returns (sent, uncertain, sent_new_discovery): sent_new_discovery is how many of the
    `sent` messages are for a job actually discovered today (KST) versus an older
    backlog posting that simply reached the front of the per-channel delivery budget
    today (Phase 9, V2.1) -- the daily Discord report distinguishes these explicitly so
    "41 sent today" is never read as "41 new postings found today"."""
    await store.recover_sending()
    today = datetime.now(KST).date()
    sent = 0
    sent_new_discovery = 0
    uncertain = 0
    sent_per_channel: dict[str, int] = {}
    for job_id, destination, state, job, discovered_at in await store.pending_messages():
        if state == "PENDING" and disqualified(job)[0]:
            await store.clear_message(job_id, destination)
            continue
        # SEARCH_EVIDENCE_ONLY is intentionally deliverable without a registered automated
        # source (it carries its own explicit unverified-evidence label); only fully-verified
        # postings still require a deliverable, approved original/platform source.
        if (
            not allow_fixture
            and job.evidence_state != EvidenceState.SEARCH_EVIDENCE_ONLY
            and not await store.source_deliverable(job.source)
        ):
            continue
        if destination not in channels:
            continue
        if (
            state == "PENDING"
            and max_per_channel is not None
            and sent_per_channel.get(destination, 0) >= max_per_channel
        ):
            continue
        channel = channels[destination]
        marker = f"Gujigi job:{job_id}"
        if state == "UNCERTAIN":
            found = None
            try:
                async for message in channel.history(limit=100):
                    if message.author.id == channel.guild.me.id and any(
                        embed.footer.text == marker for embed in message.embeds
                    ):
                        found = message
                        break
            except (discord.HTTPException, OSError, TimeoutError):
                uncertain += 1
                continue
            if found is None:
                uncertain += 1
                continue
            await store.mark_reconciled(job_id, destination, found.id)
            if job.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY:
                # The send actually succeeded (just the confirmation was lost) -- the
                # candidate reached Discord here, not only on a clean first-try send.
                await store.mark_candidate_delivered(str(job.url))
            continue
        if not await store.mark_sending(job_id, destination):
            continue
        try:
            message = await channel.send(
                embed=posting_embed(job, job_id),
                view=posting_view(
                    job,
                    job_id,
                    await store.is_favorite(job_id),
                    callback_factory(job_id) if callback_factory else None,
                    application_callback_factory(job_id) if application_callback_factory else None,
                    detail_callback_factory(job_id) if detail_callback_factory else None,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, OSError, TimeoutError):
            await store.mark_uncertain(job_id, destination)
            uncertain += 1
        else:
            await store.mark_sent(job_id, destination, message.id)
            if job.evidence_state == EvidenceState.SEARCH_EVIDENCE_ONLY:
                # Only now has the candidate actually reached Discord, not merely been stored.
                await store.mark_candidate_delivered(str(job.url))
            sent += 1
            if _discovered_today(discovered_at, today):
                sent_new_discovery += 1
            sent_per_channel[destination] = sent_per_channel.get(destination, 0) + 1
    return sent, uncertain, sent_new_discovery
