"""A validated backup waiting for the admin's confirmation."""
from __future__ import annotations

import json

from redis.asyncio import Redis
from redis.exceptions import WatchError

from repositories.redis import keys
from schemas.base import BaseDTO

STAGED_RESTORE_TTL_SECONDS = 30 * 60


class StagedRestore(BaseDTO):
    staging_path: str
    revision: str
    counts: dict[str, int]


class StagedRestoreStore:
    """Written by the worker that validated the file, read by the bot when the
    admin confirms; it expires after 30 minutes like the old in-memory draft."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def put(self, admin_id: int, staged: StagedRestore) -> None:
        await self._redis.set(keys.staged_restore(admin_id), staged.model_dump_json(),
                              ex=STAGED_RESTORE_TTL_SECONDS)

    async def get(self, admin_id: int) -> StagedRestore | None:
        raw = await self._redis.get(keys.staged_restore(admin_id))
        return StagedRestore.model_validate_json(raw) if raw else None

    def _confirmed_key(self, admin_id: int) -> str:
        return f"{keys.staged_restore(admin_id)}:confirmed"

    async def confirm(self, admin_id: int, staged: StagedRestore) -> bool:
        key = keys.staged_restore(admin_id)
        confirmed = self._confirmed_key(admin_id)
        async with self._redis.pipeline() as pipe:
            try:
                await pipe.watch(key, confirmed)
                raw = await pipe.get(key)
                if not raw or StagedRestore.model_validate_json(raw) != staged or await pipe.exists(confirmed):
                    return False
                pipe.multi()
                pipe.set(confirmed, raw)
                pipe.delete(key)
                result, _ = await pipe.execute()
                return bool(result)
            except WatchError:
                return False

    async def confirmed(self, admin_id: int) -> StagedRestore | None:
        raw = await self._redis.get(self._confirmed_key(admin_id))
        return StagedRestore.model_validate_json(raw) if raw else None

    async def clear_confirmed(self, admin_id: int) -> None:
        await self._redis.delete(self._confirmed_key(admin_id))

    async def transition(
        self, admin_id: int, upload: str, state: str, staged: StagedRestore | None = None,
    ) -> bool:
        key = keys.conversation(admin_id)
        async with self._redis.pipeline() as pipe:
            try:
                await pipe.watch(key)
                raw = await pipe.get(key)
                conversation = json.loads(raw) if raw else {}
                if conversation.get("state") != "RESTORE_WAITING" or conversation.get("data") != {"upload": upload}:
                    return False
                pipe.multi()
                pipe.set(key, json.dumps({"state": state}), ex=STAGED_RESTORE_TTL_SECONDS)
                if staged is not None:
                    pipe.set(keys.staged_restore(admin_id), staged.model_dump_json(), ex=STAGED_RESTORE_TTL_SECONDS)
                await pipe.execute()
                return True
            except WatchError:
                return False

    async def pop(self, admin_id: int) -> StagedRestore | None:
        raw = await self._redis.getdel(keys.staged_restore(admin_id))
        return StagedRestore.model_validate_json(raw) if raw else None
