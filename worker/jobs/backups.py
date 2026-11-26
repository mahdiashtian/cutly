"""Backup and restore jobs (they read or rewrite the whole database)."""
from __future__ import annotations

import logging
from pathlib import Path

from telethon import TelegramClient

from bot import keyboards, texts
from bot.states import State
from bot.telegram import user_peer
from container import Container
from repositories.redis.restores import StagedRestore
from services.restore import RestoreError

log = logging.getLogger(__name__)


async def _admin_peer(container: Container, admin_id: int):
    admin = await container.users.get(admin_id)
    return user_peer(admin_id, admin.access_hash if admin else None)


async def data_backup(container: Container, client: TelegramClient, admin_id: int) -> None:
    if not container.users.is_owner(admin_id):
        return
    peer = await _admin_peer(container, admin_id)
    try:
        path = await container.backups.export_data()
    except Exception:
        log.exception("data backup failed")
        await client.send_message(peer, texts.DATA_BACKUP_FAILED, buttons=keyboards.ADMIN)
        return
    await client.send_file(peer, path, caption=texts.DATA_BACKUP_CAPTION, buttons=keyboards.ADMIN)
    path.unlink(missing_ok=True)


async def full_backup(container: Container, client: TelegramClient, admin_id: int) -> None:
    if not container.users.is_owner(admin_id):
        return
    peer = await _admin_peer(container, admin_id)
    try:
        path = await container.backups.full_dump()
    except (OSError, TimeoutError):
        log.exception("full backup failed")
        path = None
    if path is None:
        await client.send_message(peer, texts.FULL_BACKUP_FAILED, buttons=keyboards.ADMIN)
        return
    await client.send_file(peer, path, caption=texts.FULL_BACKUP_CAPTION, buttons=keyboards.ADMIN)
    path.unlink(missing_ok=True)


async def stage_restore(container: Container, client: TelegramClient, admin_id: int, upload: str) -> None:
    if not container.users.is_owner(admin_id):
        return
    peer = await _admin_peer(container, admin_id)
    try:
        # Synchronous on purpose: it is CPU and disk bound, and this worker
        # process is not serving anything else meanwhile.
        staged = container.restores.stage(Path(upload))
    except Exception as error:
        if not isinstance(error, RestoreError):
            log.exception("staging a restore failed")
        reason = error if isinstance(error, RestoreError) else texts.UNEXPECTED_ERROR
        async with container.operations.operation():
            if await container.staged_restores.transition(admin_id, upload, State.RESTORE_UPLOAD.name):
                await client.send_message(peer, texts.RESTORE_INVALID.format(reason=reason), buttons=keyboards.BACK)
        return
    finally:
        Path(upload).unlink(missing_ok=True)
    async with container.operations.operation():
        if not await container.staged_restores.transition(admin_id, upload, State.RESTORE_CONFIRM.name, staged):
            Path(staged.staging_path).unlink(missing_ok=True)
            return
    counts = "\n".join(f"{name}: {count:,}" for name, count in staged.counts.items())
    await client.send_message(
        peer, texts.RESTORE_PREVIEW.format(version=staged.revision, counts=counts),
        buttons=keyboards.RESTORE_CONFIRM,
    )


async def apply_restore(container: Container, client: TelegramClient, admin_id: int, staged: StagedRestore) -> None:
    if not container.users.is_owner(admin_id):
        return
    safety: Path | None = None
    async with container.operations.restoration():
        if await container.staged_restores.confirmed(admin_id) != staged:
            return
        peer = await _admin_peer(container, admin_id)
        committed = False
        remove_staging = False
        try:
            if await container.restores.applied(staged):
                await finish_restore_reset(container)
                remove_staging = True
                return
            if await container.broadcasts.has_running():
                await client.send_message(peer, texts.RESTORE_BROADCAST_RUNNING, buttons=keyboards.ADMIN)
                await container.staged_restores.clear_confirmed(admin_id)
                remove_staging = True
                return
            # Durable before commit: a restarted worker completes the reset.
            await container.maintenance.require_reset()
            async def save_safety(connection):
                nonlocal safety
                safety = await container.backups.export_data(prefix="before-restore", connection=connection)

            await container.restores.apply(staged, before_replace=save_safety)
            committed = remove_staging = True
            await finish_restore_reset(container)
            await container.conversations.set(admin_id, State.ADMIN_PANEL.name)
        except Exception:
            log.exception("restore or restore cleanup failed")
            if not committed:
                # If commit returned an ambiguous error, leave the marker and
                # request for the scheduler to reconcile from the SQL ledger.
                known_applied = await container.restores.applied(staged)
                if known_applied:
                    committed = remove_staging = True
                else:
                    await container.staged_restores.clear_confirmed(admin_id)
                    await container.maintenance.turn_off()
                    remove_staging = True
            message = texts.RESTORE_CLEANUP_PENDING if committed else texts.RESTORE_FAILED
            await client.send_message(peer, message, buttons=keyboards.ADMIN)
            return
        finally:
            if remove_staging:
                Path(staged.staging_path).unlink(missing_ok=True)
    # The safety copy stays on the server even if sending it fails.
    await client.send_file(peer, safety, caption=texts.RESTORE_DONE, buttons=keyboards.ADMIN)


async def finish_restore_reset(container: Container) -> None:
    await container.reset_after_restore()
    await container.maintenance.turn_off()
