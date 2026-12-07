import discord

from .discord_ui import posting_embed, posting_view
from .policy import eligible


async def deliver_pending(store, channels, callback_factory=None, *, allow_fixture=False):
    await store.recover_sending()
    sent = 0
    uncertain = 0
    for job_id, destination, state, job in await store.pending_messages():
        if state == "PENDING" and job.evidence and not eligible(job)[0]:
            await store.clear_message(job_id, destination)
            continue
        if not allow_fixture and not await store.source_deliverable(job.source):
            continue
        if destination not in channels:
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
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, OSError, TimeoutError):
            await store.mark_uncertain(job_id, destination)
            uncertain += 1
        else:
            await store.mark_sent(job_id, destination, message.id)
            sent += 1
    return sent, uncertain
