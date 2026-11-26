"""Resolve the bot's storage destination once, and reuse it for media access."""
from __future__ import annotations

import asyncio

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
from telethon.tl.types import InputPeerChannel, InputPeerChat

from core.config import STORAGE_CHANNEL_EXAMPLE_ID

STORAGE_PEER_ERRORS = (ChannelInvalidError, ChannelPrivateError, PeerIdInvalidError)
STORAGE_POST_ERRORS = (
    ChatAdminRequiredError, ChatSendGifsForbiddenError, ChatSendMediaForbiddenError, ChatWriteForbiddenError,
)
StoragePeer = InputPeerChannel | InputPeerChat


class StorageChannelError(RuntimeError):
    """The configured destination cannot be used by this bot."""


class StorageChannel:
    def __init__(self, client: TelegramClient, channel_id: int, username: str = "") -> None:
        self._client = client
        self._id = channel_id
        self._username = username.strip().lstrip("@")
        self._peer: StoragePeer | None = None
        self._resolve = asyncio.Lock()

    async def peer(self) -> StoragePeer:
        if self._peer is not None:
            return self._peer
        if self._id == STORAGE_CHANNEL_EXAMPLE_ID:
            raise StorageChannelError("STORAGE_CHANNEL_ID still has the sample value; set the real channel ID")
        if self._id > 0:
            raise StorageChannelError("STORAGE_CHANNEL_ID must be the marked negative channel ID, including -100")
        if not self._id and not self._username:
            raise StorageChannelError("set STORAGE_CHANNEL_ID or STORAGE_CHANNEL_USERNAME")

        async with self._resolve:
            if self._peer is not None:
                return self._peer
            reference = f"@{self._username}" if self._username else self._id
            try:
                peer = await self._client.get_input_entity(reference)
            except (ValueError, *STORAGE_PEER_ERRORS) as error:
                raise StorageChannelError(
                    "cannot resolve the storage channel; check its ID or username and add this bot as an admin"
                ) from error
            if not isinstance(peer, (InputPeerChannel, InputPeerChat)):
                raise StorageChannelError("the storage destination must be a channel or group")
            if self._id and utils.get_peer_id(peer) != self._id:
                raise StorageChannelError("STORAGE_CHANNEL_USERNAME resolves to a different channel than STORAGE_CHANNEL_ID")
            self._peer = peer
            return peer

    def invalidate(self, peer: StoragePeer) -> None:
        if self._peer is peer:
            self._peer = None
