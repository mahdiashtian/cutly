"""Sending one broadcast: paced, resumable, cancellable, with a CSV report."""
from __future__ import annotations

import asyncio
import csv
import logging
import re
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import (
    ChatWriteForbiddenError,
    FloodWaitError,
    InputUserDeactivatedError,
    PeerIdInvalidError,
    RpcCallFailError,
    ServerError,
    TimedOutError,
    UserDeactivatedBanError,
    UserDeactivatedError,
    UserIsBlockedError,
    UserNotParticipantError,
)
from telethon.tl.custom import Message

from bot import texts
from bot.membership import is_present
from bot.telegram import user_peer
from container import Container
from core.enums import BroadcastAudience, BroadcastMode, BroadcastStatus
from repositories.postgres.broadcasts import BroadcastLeaseLost
from schemas.broadcast import BroadcastDTO, Recipient
from schemas.channel import chat_peer

log = logging.getLogger(__name__)

# The recipient can never receive messages from us: do not retry.
PERMANENT_ERRORS = (
    UserIsBlockedError, PeerIdInvalidError, InputUserDeactivatedError, UserDeactivatedError,
    UserDeactivatedBanError, ChatWriteForbiddenError, ValueError,
)
# Network or Telegram hiccups: worth another attempt.
TRANSIENT_ERRORS = (asyncio.TimeoutError, OSError, TimedOutError, ServerError, RpcCallFailError)
MAX_ATTEMPTS = 3
SKIPPED = object()
_REPORT = re.compile(r"broadcast-(\d+)-(\d+)\.csv")


class Pacer:
    """Spaces out send *starts* to a fixed rate, shared by all concurrent sends.

    A FloodWait pauses everyone at once, which is what Telegram asks for. One
    broadcast runs at a time (enforced by the database), so a local pacer is
    enough — no distributed rate limiter is needed.
    """

    def __init__(self, rate_per_second: float) -> None:
        self._interval = 1 / max(rate_per_second, 0.1)
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        loop = asyncio.get_running_loop()
        async with self._lock:
            while (remaining := self._next - loop.time()) > 0:
                await asyncio.sleep(remaining)
            self._next = loop.time() + self._interval

    def pause(self, seconds: float) -> None:
        self._next = max(self._next, asyncio.get_running_loop().time() + seconds)


class BroadcastRunner:
    def __init__(self, container: Container, client: TelegramClient, broadcast: BroadcastDTO) -> None:
        self._container = container
        self._service = container.broadcasts
        self._client = client
        self._broadcast = broadcast
        self._settings = container.settings
        self._pacer = Pacer(self._settings.broadcast_rate_per_second)
        self._report = Path(self._settings.backup_dir) / f"broadcast-{broadcast.id}-{_run_id(broadcast)}.csv"
        self._finished = False
        self._journal_lock = asyncio.Lock()

    async def run(self) -> None:
        sending = asyncio.create_task(self._run())
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            await asyncio.wait((sending, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if sending.done():
                await sending
            else:
                await heartbeat
        finally:
            for task in (sending, heartbeat):
                task.cancel()
            await asyncio.gather(sending, heartbeat, return_exceptions=True)

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(30)
            if self._finished:
                await asyncio.Future()  # report delivery is outside the campaign lease
            async with self._journal_lock:
                await self._service.heartbeat(self._broadcast.id, self._broadcast.started_at)

    async def _run(self) -> None:
        broadcast = self._broadcast
        admin = await self._container.users.get(broadcast.admin_id)
        self._admin_peer = user_peer(broadcast.admin_id, admin.access_hash if admin else None)
        source = await self._load_source()
        if source is None:
            await self._service.finish(broadcast.id, BroadcastStatus.FAILED, broadcast.started_at)
            await self._client.send_message(self._admin_peer, texts.BROADCAST_FAILED)
            return
        status_message_id = broadcast.status_message_id or await self._post_status()
        ok, failed, cursor = broadcast.succeeded, broadcast.failed, broadcast.cursor
        cancelled = False
        while not cancelled:
            page = await self._service.recipients(
                broadcast, after_id=cursor, limit=self._settings.broadcast_page_size
            )
            if not page:
                break
            known = await self._service.outcomes(broadcast.id, ids=[recipient.id for recipient in page])
            async with asyncio.TaskGroup() as group:
                for recipient in page:
                    if recipient.id not in known:
                        group.create_task(self._deliver_and_record(source, recipient))
            known = await self._service.outcomes(broadcast.id, ids=[recipient.id for recipient in page])
            rows = [(uid, error) for uid, (error, skipped) in known.items() if not skipped]
            ok += sum(1 for _, error in rows if error is None)
            failed += sum(1 for _, error in rows if error is not None)
            cursor = page[-1].id
            cancelled = await self._service.checkpoint(
                broadcast.id, cursor=cursor, succeeded=ok, failed=failed, lease=broadcast.started_at,
            )
            await self._edit_status(status_message_id, texts.BROADCAST_PROGRESS.format(
                done=ok + failed, total=broadcast.total, ok=ok, failed=failed))

        status = BroadcastStatus.CANCELLED if cancelled else BroadcastStatus.COMPLETED
        self._finished = True
        if not await self._service.finish(broadcast.id, status, broadcast.started_at):
            raise BroadcastLeaseLost
        label = texts.BROADCAST_CANCELLED_LABEL if cancelled else texts.BROADCAST_DONE_LABEL
        await self._edit_status(status_message_id, texts.BROADCAST_FINISHED.format(
            label=label, ok=ok, failed=failed, done=ok + failed, total=broadcast.total))
        try:
            await self._build_report()
            await self._send_report()
        except Exception:
            log.exception("broadcast %s finished but its report could not be delivered", broadcast.id)

    async def _deliver_and_record(self, source: Message, recipient: Recipient) -> None:
        result = await self._deliver(source, recipient)
        async with self._journal_lock:
            await self._service.outcome(
                self._broadcast, recipient.id, None if result is SKIPPED else result, skipped=result is SKIPPED,
            )

    async def _build_report(self) -> None:
        temporary = self._report.with_suffix(".tmp")
        temporary.unlink(missing_ok=True)
        cursor = 0
        while outcomes := await self._service.outcomes(self._broadcast.id, after_id=cursor):
            self._append_report(temporary, [(uid, error) for uid, (error, skipped) in outcomes.items() if not skipped])
            cursor = max(outcomes)
        if temporary.exists():
            temporary.replace(self._report)

    async def _load_source(self) -> Message | None:
        """``None`` when the admin deleted the message before it was sent."""
        return await self._client.get_messages(self._admin_peer, ids=self._broadcast.source_message_id)

    async def _post_status(self) -> int:
        message = await self._client.send_message(
            self._admin_peer, texts.BROADCAST_STARTED.format(total=self._broadcast.total)
        )
        await self._service.set_status_message(self._broadcast.id, message.id, self._broadcast.started_at)
        return message.id

    async def _deliver(self, source: Message, recipient: Recipient):
        """``None`` on success, an error string on failure, SKIPPED for non-members."""
        peer = user_peer(recipient.id, recipient.access_hash)
        broadcast = self._broadcast
        if broadcast.audience is BroadcastAudience.CHANNEL:
            member = await self._is_member(peer)
            if member is None:
                return "membership could not be checked"
            if not member:
                return SKIPPED
        for attempt in range(MAX_ATTEMPTS):
            await self._pacer.wait()
            try:
                if broadcast.mode is BroadcastMode.FORWARD:
                    await self._client.forward_messages(peer, source)
                else:
                    await self._client.send_message(peer, source)  # copies text, media and entities
                return None
            except FloodWaitError as error:
                log.warning("flood wait %ss during broadcast %s", error.seconds, broadcast.id)
                self._pacer.pause(error.seconds + 1)
            except PERMANENT_ERRORS as error:
                return type(error).__name__
            except TRANSIENT_ERRORS as error:
                if attempt == MAX_ATTEMPTS - 1:
                    return type(error).__name__
                await asyncio.sleep(2 * (attempt + 1))
            except Exception as error:  # noqa: BLE001 - one recipient never stops the broadcast
                return f"{type(error).__name__}: {error}"
        return "retries exhausted"

    async def _is_member(self, peer) -> bool | None:
        for attempt in range(MAX_ATTEMPTS):
            await self._pacer.wait()
            try:
                permissions = await self._client.get_permissions(chat_peer(self._broadcast.channel_ref or ""), peer)
                return is_present(permissions)
            except UserNotParticipantError:
                return False
            except FloodWaitError as error:
                self._pacer.pause(error.seconds + 1)
            except TRANSIENT_ERRORS:
                await asyncio.sleep(2 * (attempt + 1))
            except Exception:
                break
        return None

    def _append_report(self, path: Path, rows: list[tuple[int, str | None]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            if is_new:
                handle.write("﻿")  # BOM: Excel then reads the Persian text correctly
                writer.writerow(["user_id", "status", "error"])
            for user_id, error in rows:
                writer.writerow([user_id, texts.BROADCAST_OK if error is None else texts.BROADCAST_ERROR, error or ""])

    async def _edit_status(self, message_id: int, text: str) -> None:
        try:
            await self._client.edit_message(self._admin_peer, message_id, text)
        except Exception:  # noqa: BLE001 - progress is cosmetic
            log.debug("could not edit broadcast status", exc_info=True)

    async def _send_report(self) -> None:
        if not self._report.exists():
            return
        await self._client.send_file(self._admin_peer, self._report, caption=texts.BROADCAST_REPORT)
        self._report.unlink(missing_ok=True)


async def run_broadcast(
    container: Container, client: TelegramClient, broadcast_id: int, *, created_at: str | None = None,
) -> bool:
    """Claim and run one broadcast. Returns whether it ran."""
    broadcast = await container.broadcasts.get(broadcast_id)
    if (
        broadcast is None or broadcast.status is not BroadcastStatus.QUEUED
        or created_at is not None and broadcast.created_at.isoformat() != created_at
    ):
        return False
    if not await container.broadcasts.claim(broadcast):
        return False  # another one is running; Beat will queue this one later
    broadcast = await container.broadcasts.get(broadcast_id)
    try:
        await BroadcastRunner(container, client, broadcast).run()
    except BroadcastLeaseLost:
        log.warning("broadcast %s lease changed", broadcast_id)
    except Exception:
        log.exception("broadcast %s failed", broadcast_id)
        if not await container.broadcasts.finish(broadcast_id, BroadcastStatus.FAILED, broadcast.started_at):
            return True
        try:
            await client.send_message(broadcast.admin_id, texts.BROADCAST_FAILED)
        except Exception:  # noqa: BLE001
            log.warning("could not notify admin about broadcast %s", broadcast_id)
    return True


def _run_id(broadcast: BroadcastDTO) -> int:
    return int(broadcast.started_at.timestamp() * 1_000_000) if broadcast.started_at else 0


async def retry_reports(container: Container, client: TelegramClient) -> None:
    for path in sorted(container.settings.backup_dir.glob("broadcast-*.csv"))[:10]:
        match = _REPORT.fullmatch(path.name)
        if not match:
            continue
        broadcast = await container.broadcasts.get(int(match[1]))
        if not broadcast or _run_id(broadcast) != int(match[2]):
            continue
        if broadcast.status not in (BroadcastStatus.COMPLETED, BroadcastStatus.CANCELLED):
            continue
        # Beat retries only completed files. A short lease limits duplicate
        # uploads if several workers receive the same periodic task.
        key = f"cutly:ops:report:{path.stem}"
        if not await container.state_redis.set(key, "1", nx=True, ex=300):
            continue
        try:
            admin = await container.users.get(broadcast.admin_id)
            peer = user_peer(broadcast.admin_id, admin.access_hash if admin else None)
            await client.send_file(peer, path, caption=texts.BROADCAST_REPORT)
            path.unlink(missing_ok=True)
        except Exception:
            log.exception("retrying report for broadcast %s failed", broadcast.id)
