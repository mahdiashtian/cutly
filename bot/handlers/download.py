"""Opening a share link: password, limits, delivery, auto-delete."""
from __future__ import annotations

import asyncio
import logging

from bot import keyboards, texts
from bot.handlers.menus import valid_code
from bot.router import Context, Router
from bot.states import State
from schemas.link import LinkDTO

log = logging.getLogger(__name__)
router = Router()
# Telegram's caption limit, counted in UTF-16 code units (an emoji counts twice).
CAPTION_LIMIT = 1024


def fit_caption(body: str, footer: str) -> str:
    """Trim the admin/owner text, never the footer: an over-long caption would
    make Telegram reject the whole delivery."""
    def units(text: str) -> int:
        return len(text.encode("utf-16-le")) // 2

    room = CAPTION_LIMIT - units(footer)
    if units(body) <= room:
        return body + footer
    while body and units(body) > room - 1:
        body = body[:-1]
    return body + "…" + footer


async def open_link(ctx: Context, code: str) -> None:
    code = valid_code(code)
    link = await ctx.app.container.links.current(code) if code else None
    if link is None:
        await ctx.reply(texts.LINK_NOT_FOUND, buttons=keyboards.MAIN)
        return
    if link.is_expired:
        await ctx.reply(texts.LINK_EXPIRED, buttons=keyboards.MAIN)
        return
    if link.password_hash and link.owner_id != ctx.user_id:
        await ctx.go(State.LINK_PASSWORD, code=code)
        await ctx.reply(texts.ASK_LINK_PASSWORD, buttons=keyboards.BACK)
        return
    await deliver(ctx, link)


@router.state(State.LINK_PASSWORD)
async def link_password(ctx: Context) -> None:
    container = ctx.app.container
    link = await container.links.current(ctx.data.get("code", ""))
    if link is None:
        await ctx.go(State.IDLE)
        await ctx.reply(texts.LINK_NOT_FOUND, buttons=keyboards.MAIN)
        return
    # Counted before checking, so a locked-out guesser costs no scrypt work.
    attempts = container.password_limiter
    attempt_key = f"{ctx.user_id}:{link.id}"
    if await attempts.hit(attempt_key) > attempts.limit:
        await ctx.reply(texts.TOO_MANY_ATTEMPTS, buttons=keyboards.MAIN)
        return
    if not await container.links.check_password(link, ctx.text):
        await ctx.reply(texts.WRONG_PASSWORD, buttons=keyboards.BACK)
        return
    await attempts.reset(attempt_key)
    await ctx.go(State.IDLE)
    await deliver(ctx, link)


async def deliver(ctx: Context, link: LinkDTO) -> None:
    """Reserve a download slot, send, then either keep or give back the slot.

    Reserving first (one atomic UPDATE) is what makes the download cap exact
    under concurrency; giving the slot back on failure keeps failed sends from
    eating into it.
    """
    app, links = ctx.app, ctx.app.container.links
    settings = await app.container.settings_service.get()
    seconds = app.settings.delete_after_seconds
    body = settings.caption_for(link.caption)
    deliveries = app.container.deliveries
    reservation = await deliveries.reserve(link, ctx.user_id)
    if reservation is None:
        await ctx.reply(texts.LINK_EXHAUSTED, buttons=keyboards.MAIN)
        return
    token, count = reservation

    async def persist_batch(messages):
        ids = [message.id for message in messages]
        write = asyncio.create_task(deliveries.delivered(token, link, ids, seconds))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # Telegram already returned these IDs; let the SQL write settle.
            try:
                await write
            except Exception:
                await app.client.delete_messages(ctx.user_id, ids)
                raise
            raise
        except Exception:
            # SQL is unavailable after Telegram accepted the media. Attempt
            # immediate cleanup while the IDs are still in memory.
            await app.client.delete_messages(ctx.user_id, ids)
            raise

    uncertain = False
    try:
        caption = fit_caption(body, texts.DELIVERY_FOOTER.format(count=count, seconds=seconds, bot=app.username))
        async with asyncio.timeout(300):
            messages = await app.delivery.send(ctx.user_id, link, caption, on_sent=persist_batch)
    except asyncio.CancelledError:
        uncertain = True
        raise
    except TimeoutError:
        uncertain = True
        log.warning("delivery of %s timed out with an unknown outcome", link.code)
        await ctx.reply(texts.DELIVERY_FAILED, buttons=keyboards.MAIN)
        return
    except Exception:
        log.exception("delivery of %s failed", link.code)
        await ctx.reply(texts.DELIVERY_FAILED, buttons=keyboards.MAIN)
        return
    finally:
        if not uncertain:
            await deliveries.release(token)
        await deliveries.finish(token, preserve_pending=uncertain)
    try:
        await app.tasks.delete_messages_later(ctx.user_id, [message.id for message in messages], seconds)
    except Exception:
        log.exception("could not publish fast deletion; SQL sweeper will retry")
    try:
        await links.record_view(link, ctx.user_id)
    except Exception:
        log.exception("could not record view for %s", link.code)
