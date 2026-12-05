"""Resolve the bot's storage destination once, and reuse it for media access."""
from __future__ import annotations

import asyncio
import logging

from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatSendGifsForbiddenError,
    ChatSendMediaForbiddenError,
    ChatWriteForbiddenError,
    PeerIdInvalidError,
)
from telethon.tl.custom import Message
from telethon.tl.types import InputPeerChannel, InputPeerChat

from core.config import STORAGE_CHANNEL_EXAMPLE_ID

STORAGE_PEER_ERRORS = (ChannelInvalidError, ChannelPrivateError, PeerIdInvalidError)
STORAGE_POST_ERRORS = (
    ChatAdminRequiredError, ChatSendGifsForbiddenError, ChatSendMediaForbiddenError, ChatWriteForbiddenError,
)
StoragePeer = InputPeerChannel | InputPeerChat
log = logging.getLogger(__name__)


class StorageChannelError(RuntimeError):
    """The configured destination cannot be used by this bot."""


class StorageChannel:
    def __init__(self, client: TelegramClient, channel_id: int) -> None:
        self._client = client
        self._id = channel_id
        self._peer: StoragePeer | None = None
        self._resolve = asyncio.Lock()

    async def peer(self) -> StoragePeer | None:
        if not self._id:
            return None
        if self._peer is not None:
            return self._peer
        if self._id == STORAGE_CHANNEL_EXAMPLE_ID:
            raise StorageChannelError("STORAGE_CHANNEL_ID still has the sample value; set the real channel ID")
        if self._id > 0:
            raise StorageChannelError("STORAGE_CHANNEL_ID must be the marked negative channel ID, including -100")
        async with self._resolve:
            if self._peer is not None:
                return self._peer
            try:
                peer = await self._client.get_input_entity(self._id)
            except (ValueError, *STORAGE_PEER_ERRORS) as error:
                raise StorageChannelError(
                    "cannot resolve STORAGE_CHANNEL_ID; check the ID and add this bot as an admin"
                ) from error
            if not isinstance(peer, (InputPeerChannel, InputPeerChat)):
                raise StorageChannelError("the storage destination must be a channel or group")
            if utils.get_peer_id(peer) != self._id:
                raise StorageChannelError("Telethon resolved a different peer than STORAGE_CHANNEL_ID")
            self._peer = peer
            return peer

    async def copy_messages(self, messages: list[Message]) -> list[int]:
        """Return the channel copy IDs, using zero for media without a copy."""
        try:
            peer = await self.peer()
            if peer is not None:
                try:
                    copies = await self._client.forward_messages(peer, messages)
                except STORAGE_PEER_ERRORS:
                    self.invalidate(peer)
                    raise
                if len(copies) == len(messages):
                    if any(copy is None for copy in copies):
                        log.warning("some uploads have no copy in the storage channel")
                    return [copy.id if copy is not None else 0 for copy in copies]
                log.warning("Telegram returned an unexpected number of storage copies")
        except (StorageChannelError, *STORAGE_PEER_ERRORS, *STORAGE_POST_ERRORS) as error:
            log.warning("skipping storage channel copy: %s", error)
        except Exception:
            log.exception("storage channel copy failed, continuing upload")
        return [0] * len(messages)

    def invalidate(self, peer: StoragePeer) -> None:
        if self._peer is peer:
            self._peer = None
