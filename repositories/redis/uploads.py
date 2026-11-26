"""A user's in-progress upload: the media collected before a link is created."""
from __future__ import annotations

import json

from redis.asyncio import Redis
from redis.exceptions import WatchError

from core.security import new_share_code
from repositories.redis import keys
from schemas.link import MediaItem


class UploadSessionStore:
    """A Redis LIST per user.

    Several files sent quickly are handled concurrently; ``RPUSH`` appends
    atomically, so none of them is lost (a read-modify-write of a JSON blob
    would drop all but one). The list survives restarts and is visible to every
    process; the TTL removes abandoned sessions.
    """

    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def start(self, user_id: int) -> str:
        generation = new_share_code()
        async with self._redis.pipeline() as pipe:
            pipe.delete(keys.upload_session(user_id))
            pipe.set(keys.upload_generation(user_id), generation, ex=self._ttl)
            await pipe.execute()
        return generation

    async def add(
        self, user_id: int, items: list[MediaItem], *, limit: int, generation: str | None = None,
    ) -> int | None:
        """Append items; return the new size, or ``None`` if that would exceed ``limit``.

        WATCH fences the capacity check and append as one optimistic operation.
        """
        key = keys.upload_session(user_id)
        generation_key = keys.upload_generation(user_id)
        payloads = [item.model_dump_json() for item in items]
        while True:
            async with self._redis.pipeline() as pipe:
                try:
                    await pipe.watch(key, generation_key)
                    if generation is not None and await pipe.get(generation_key) != generation:
                        return None
                    total = await pipe.llen(key) + len(payloads)
                    if not payloads or total > limit:
                        return None
                    pipe.multi()
                    pipe.rpush(key, *payloads)
                    pipe.expire(key, self._ttl)
                    pipe.expire(generation_key, self._ttl)
                    await pipe.execute()
                    return total
                except WatchError:
                    continue

    async def items(self, user_id: int, generation: str | None = None) -> list[MediaItem]:
        async with self._redis.pipeline() as pipe:
            pipe.get(keys.upload_generation(user_id))
            pipe.lrange(keys.upload_session(user_id), 0, -1)
            active, raw = await pipe.execute()
        if generation is not None and active != generation:
            return []
        return [MediaItem.model_validate_json(item) for item in raw]

    async def clear(self, user_id: int) -> None:
        await self._redis.delete(keys.upload_session(user_id), keys.upload_generation(user_id))

    async def complete(self, user_id: int, generation: str) -> bool:
        conversation_key = keys.conversation(user_id)
        generation_key = keys.upload_generation(user_id)
        async with self._redis.pipeline() as pipe:
            try:
                await pipe.watch(conversation_key, generation_key)
                raw, active = await pipe.mget(conversation_key, generation_key)
                conversation = json.loads(raw) if raw else {}
                if active != generation or conversation.get("data", {}).get("generation") != generation:
                    return False
                pipe.multi()
                pipe.delete(conversation_key, generation_key, keys.upload_session(user_id))
                await pipe.execute()
                return True
            except WatchError:
                return False
