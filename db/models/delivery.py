"""Operational delivery records, outside portable snapshots."""
from datetime import datetime

from sqlalchemy import BigInteger, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base, UTCDateTime


class Delivery(Base):
    __tablename__ = "deliveries"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    link_id: Mapped[int] = mapped_column(Integer, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    delete_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    message_ids: Mapped[str | None] = mapped_column(Text)


class AppliedRestore(Base):
    __tablename__ = "applied_restores"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
