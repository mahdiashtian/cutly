from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import ChannelPrivateError, ChatWriteForbiddenError, FileReferenceExpiredError
from telethon.tl.types import Document, DocumentAttributeAnimated, InputPeerChannel, MessageMediaDocument

from bot.app import BotApp
from bot.delivery import DeliveryError
from bot.keyboards import Btn
from bot.media import extract_media
from bot.storage import StorageChannel, StorageChannelError
from core.config import STORAGE_CHANNEL_EXAMPLE_ID, Settings
from core.enums import MediaType
from tests.conftest import ADMIN, OWNER, VIEWER, FakeEvent, media, message

CHANNEL_ID = -1005000000000


async def test_sample_id_skips_forwarding_without_blocking_upload(bot, caplog):
    bot.app.storage = StorageChannel(bot.client, STORAGE_CHANNEL_EXAMPLE_ID)
    await bot.say(ADMIN, Btn.UPLOAD)
    assert (await bot.say(ADMIN, media="photo")).startswith("✅")
    assert not bot.client.forwarded
    assert (await bot.container.uploads.items(ADMIN))[0].storage_message_id == 0
    assert "still has the sample value" in caplog.text


async def test_private_channel_is_retried_after_resolution_failure():
    peer = InputPeerChannel(5000000000, 99)
    resolver = AsyncMock(side_effect=[ValueError("unknown entity"), peer])
    storage = StorageChannel(SimpleNamespace(get_input_entity=resolver), CHANNEL_ID)
    with pytest.raises(StorageChannelError, match="cannot resolve"):
        await storage.peer()
    assert await storage.peer() is peer
    assert await storage.peer() is peer
    assert resolver.await_count == 2


async def test_resolved_peer_must_match_configured_id():
    resolver = AsyncMock(return_value=InputPeerChannel(5000000001, 99))
    storage = StorageChannel(SimpleNamespace(get_input_entity=resolver), CHANNEL_ID)
    with pytest.raises(StorageChannelError, match="different peer"):
        await storage.peer()
    resolver.assert_awaited_once_with(CHANNEL_ID)


@pytest.mark.parametrize("env_value", [None, "", "0"])
def test_missing_blank_and_zero_storage_settings_are_disabled(monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv("STORAGE_CHANNEL_ID", raising=False)
    else:
        monkeypatch.setenv("STORAGE_CHANNEL_ID", env_value)
    assert Settings(_env_file=None).storage_channel_id == 0


async def test_no_storage_channel_still_creates_a_downloadable_link(bot, monkeypatch, caplog):
    bot.container.settings.storage_channel_id = 0
    app = BotApp(bot.container, bot.client, bot.queue, username=bot.app.username)
    monkeypatch.setattr(bot.dispatcher, "_app", app)
    resolver = AsyncMock(side_effect=AssertionError("storage lookup for disabled channel"))
    forward = AsyncMock(side_effect=AssertionError("forward to disabled channel"))
    monkeypatch.setattr(bot.client, "get_input_entity", resolver)
    monkeypatch.setattr(bot.client, "forward_messages", forward)

    await bot.say(OWNER, Btn.UPLOAD)
    assert (await bot.say(OWNER, media="photo")).startswith("✅")
    await bot.say(OWNER, Btn.FINISH_UPLOAD)
    confirmation = await bot.say(OWNER, Btn.NO_LIMIT)
    code = confirmation.split("start=get_")[1].split()[0]
    link = await bot.container.links.get(code)
    assert link.media[0].storage_message_id == 0
    await bot.say(VIEWER, f"/start get_{code}")
    assert any(sent.chat_id == VIEWER and sent.file for sent in bot.client.sent)
    assert "storage channel" not in caplog.text
    resolver.assert_not_awaited()
    forward.assert_not_awaited()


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
    reply = await bot.say(OWNER, media="photo")
    assert reply.startswith("✅")
    items = await bot.container.uploads.items(OWNER)
    assert len(items) == 2
    assert items[0].storage_message_id > 0
    assert items[1].storage_message_id == 0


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


async def test_expired_reference_without_channel_copy_is_not_looked_up(bot, monkeypatch):
    await bot.container.users.ensure(OWNER)
    item = media(MediaType.ANIMATION).model_copy(update={"storage_message_id": 0})
    link = await bot.container.links.create(OWNER, [item], expires_at=None, max_downloads=None)
    bot.client.fail_for[VIEWER] = FileReferenceExpiredError(request=None)
    fetch = AsyncMock(side_effect=AssertionError("lookup for a nonexistent copy"))
    monkeypatch.setattr(bot.client, "get_messages", fetch)
    with pytest.raises(DeliveryError):
        await bot.app.delivery.send(VIEWER, link, "caption")
    fetch.assert_not_awaited()
