from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import ChannelPrivateError, ChatWriteForbiddenError, FileReferenceExpiredError
from telethon.tl.types import Document, DocumentAttributeAnimated, InputPeerChannel, MessageMediaDocument

from bot import texts
from bot.keyboards import Btn
from bot.media import extract_media
from bot.storage import StorageChannel, StorageChannelError
from core.config import STORAGE_CHANNEL_EXAMPLE_ID
from core.enums import MediaType
from tests.conftest import ADMIN, OWNER, VIEWER, FakeEvent, media, message

CHANNEL_ID = -1005000000000


async def test_sample_id_is_reported_without_attempting_to_forward(bot):
    bot.app.storage = StorageChannel(bot.client, STORAGE_CHANNEL_EXAMPLE_ID)
    await bot.say(ADMIN, Btn.UPLOAD)
    assert await bot.say(ADMIN, media="photo") == texts.UPLOAD_STORAGE_ADMIN
    assert not bot.client.forwarded
    assert not await bot.container.uploads.items(ADMIN)


async def test_private_channel_is_retried_after_resolution_failure():
    peer = InputPeerChannel(5000000000, 99)
    resolver = AsyncMock(side_effect=[ValueError("unknown entity"), peer])
    storage = StorageChannel(SimpleNamespace(get_input_entity=resolver), CHANNEL_ID)
    with pytest.raises(StorageChannelError, match="cannot resolve"):
        await storage.peer()
    assert await storage.peer() is peer
    assert await storage.peer() is peer
    assert resolver.await_count == 2


async def test_public_username_must_match_configured_id():
    resolver = AsyncMock(return_value=InputPeerChannel(5000000001, 99))
    storage = StorageChannel(SimpleNamespace(get_input_entity=resolver), CHANNEL_ID, "@cutly_storage")
    with pytest.raises(StorageChannelError, match="different channel"):
        await storage.peer()
    resolver.assert_awaited_once_with("@cutly_storage")


async def test_uploading_gif_uses_resolved_entity_and_keeps_animation_type(bot, monkeypatch):
    monkeypatch.setattr("bot.handlers.upload.extract_media", extract_media)
    peer = InputPeerChannel(5000000000, 99)
    resolver = AsyncMock(return_value=peer)
    monkeypatch.setattr(bot.client, "get_input_entity", resolver)
    await bot.say(OWNER, Btn.UPLOAD)
    document = Document(
        id=20, access_hash=1, file_reference=b"gif-ref", date=None, mime_type="video/mp4",
        size=2048, dc_id=2, attributes=[DocumentAttributeAnimated()],
    )
    incoming = message(media=MessageMediaDocument(document=document))
    incoming.document = document
    await bot.dispatcher._handle_message(FakeEvent(OWNER, message=incoming))
    await bot.dispatcher._handle_message(FakeEvent(OWNER, message=incoming))

    resolver.assert_awaited_once_with(CHANNEL_ID)
    assert all(destination is peer for destination, _ in bot.client.forwarded)
    items = await bot.container.uploads.items(OWNER)
    assert len(items) == 2
    assert all(item.media_type is MediaType.ANIMATION and item.tg_file_reference == b"gif-ref" for item in items)


@pytest.mark.parametrize("error", [ChatWriteForbiddenError, ChannelPrivateError])
async def test_storage_permission_failure_keeps_upload_session(bot, monkeypatch, error):
    await bot.say(OWNER, Btn.UPLOAD)
    await bot.say(OWNER, media="photo")
    monkeypatch.setattr(bot.client, "forward_messages", AsyncMock(side_effect=error(request=None)))
    assert await bot.say(OWNER, media="photo") == texts.UPLOAD_STORAGE_UNAVAILABLE
    assert len(await bot.container.uploads.items(OWNER)) == 1


async def test_expired_reference_uses_same_resolved_storage_peer(bot, monkeypatch):
    await bot.container.users.ensure(OWNER)
    item = media(MediaType.ANIMATION)
    link = await bot.container.links.create(OWNER, [item], expires_at=None, max_downloads=None)
    peer = InputPeerChannel(5000000000, 99)
    resolver = AsyncMock(return_value=peer)
    monkeypatch.setattr(bot.client, "get_input_entity", resolver)
    assert await bot.app.storage.peer() is peer
    bot.client.fail_for[VIEWER] = FileReferenceExpiredError(request=None)
    source = SimpleNamespace(id=item.tg_file_id, access_hash=item.tg_access_hash, file_reference=b"fresh")
    fetch = AsyncMock(return_value=[SimpleNamespace(document=source)])
    monkeypatch.setattr(bot.client, "get_messages", fetch)

    sent = await bot.app.delivery.send(VIEWER, link, "caption")
    assert sent[0].file.file_reference == b"fresh"
    fetch.assert_awaited_once_with(peer, ids=[item.storage_message_id])
    resolver.assert_awaited_once_with(CHANNEL_ID)
