"""Track pending slots separately from confirmed downloads and deletions."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta

from sqlalchemy import delete, func, or_, select, update

from core.clock import utcnow
from db.engine import Database
from db.models import Delivery, Link
from schemas.link import LinkDTO


class DeliveryService:
    def __init__(self, database: Database) -> None:
        self._sessions = database.sessionmaker

    async def reserve(self, link: LinkDTO, viewer_id: int) -> tuple[str, int] | None:
        now = utcnow()
        async with self._sessions() as session, session.begin():
            # UPDATE obtains a per-link write lock on both backends. Count slots
            # in a subsequent statement so PostgreSQL sees prior commits.
            current = (await session.execute(update(Link).where(
                Link.id == link.id, Link.code == link.code,
                or_(Link.owner_id == viewer_id, Link.password_hash.is_not_distinct_from(link.password_hash)),
                or_(Link.expires_at.is_(None), Link.expires_at > now),
            ).values(download_count=Link.download_count).returning(Link.download_count, Link.max_downloads))).first()
            if current is None:
                return None
            pending = await session.scalar(select(func.count()).select_from(Delivery).where(
                Delivery.link_id == link.id, Delivery.message_ids.is_(None), Delivery.expires_at > now,
            ))
            if current.max_downloads is not None and current.download_count + pending >= current.max_downloads:
                return None
            token = uuid.uuid4().hex
            session.add(Delivery(id=token, link_id=link.id, chat_id=viewer_id, expires_at=now + timedelta(hours=1)))
            return token, current.download_count + pending + 1

    async def release(self, token: str) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(delete(Delivery).where(Delivery.id == token, Delivery.message_ids.is_(None)))

    async def delivered(self, token: str, link: LinkDTO, message_ids: list[int], delay: int) -> None:
        # Persist deletion first so a concurrent link deletion or a failed view
        # insert cannot leave the media in the chat.
        async with self._sessions() as session, session.begin():
            job = await session.get(Delivery, token, with_for_update=True)
            existing = json.loads(job.message_ids) if job.message_ids else []
            job.message_ids = json.dumps(existing + message_ids)
            if not existing:
                job.delete_at = utcnow() + timedelta(seconds=delay)
                await session.execute(update(Link).where(Link.id == link.id, Link.code == link.code)
                                      .values(download_count=Link.download_count + 1))

    async def finish(self, token: str, *, preserve_pending: bool = False) -> None:
        async with self._sessions() as session, session.begin():
            statement = update(Delivery).where(Delivery.id == token)
            if preserve_pending:
                statement = statement.where(Delivery.message_ids.is_not(None))
            await session.execute(statement.values(expires_at=utcnow()))

    async def due(self, limit: int = 100) -> list[tuple[str, list[int]]]:
        now = utcnow()
        async with self._sessions() as session, session.begin():
            await session.execute(delete(Delivery).where(Delivery.message_ids.is_(None), Delivery.expires_at <= now))
            rows = await session.execute(select(Delivery.id, Delivery.message_ids).where(
                Delivery.delete_at <= now, Delivery.expires_at <= now,
            )
                                         .order_by(Delivery.delete_at).limit(limit))
            return [(token, json.loads(ids)) for token, ids in rows]

    async def deleted(self, chat_id: int, message_ids: list[int]) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(delete(Delivery).where(
                Delivery.chat_id == chat_id, Delivery.message_ids == json.dumps(message_ids),
            ))

    async def acknowledge(self, token: str, message_ids: list[int]) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(delete(Delivery).where(
                Delivery.id == token, Delivery.message_ids == json.dumps(message_ids),
            ))
