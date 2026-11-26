from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from datetime import timedelta

import pytest
from sqlalchemy import MetaData, create_engine, insert, text

from bot import texts
from bot.keyboards import Btn
from core.clock import utcnow
from core.security import verify_password
from db.migrations import head_revision, upgrade
from db.models import LinkView
from db.operation_gate import OperationGate
from repositories.redis import keys
from services.backup import encode_value
from services.restore import RestoreError
from tests.conftest import ADMIN, OWNER, VIEWER, FakeClient, make_settings, media
from worker.jobs import backups
from worker.jobs.broadcast import Pacer


async def _link(container, *, cap=None):
    await container.users.ensure(OWNER)
    return await container.links.create(OWNER, [media()], expires_at=None, max_downloads=cap)


@pytest.mark.parametrize("count", [999, 1000, 1001])
async def test_restore_flushes_parents_before_child_batch(container, count):
    link = await _link(container)
    async with container.database.engine.begin() as connection:
        await connection.execute(insert(LinkView), [{"link_id": link.id, "viewer_id": OWNER}] * count)
    staged = container.restores.stage(await container.backups.export_data())
    assert staged.counts["link_views"] == count
    await container.restores.apply(staged)
    assert (await container.stats.dashboard()).views_today == count


@pytest.mark.parametrize("damage", ["manifest", "trailer"])
async def test_rejects_incomplete_manifest_or_trailing_rows(container, damage):
    path = await container.backups.export_data()
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        rows = stream.readlines()
    if damage == "manifest":
        footer = json.loads(rows[-1])
        footer["counts"].pop("links")
        rows[-1] = json.dumps(footer) + "\n"
    else:
        rows.append(rows[-1])
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        stream.writelines(rows)
    with pytest.raises(RestoreError):
        container.restores.stage(path)


def _seed_legacy(connection):
    connection.exec_driver_sql(
        'INSERT INTO "user" (id, userid, created_at, is_staff) VALUES (1, 10, CURRENT_TIMESTAMP, TRUE)'
    )
    connection.execute(text(
        "INSERT INTO file (id, type, size, code, file_id, access_hash, file_reference, message_id, "
        "count, password, album_id, album_order, created_at, owner_id) "
        "VALUES (:id, 'photo', 4, :code, 12, 13, :reference, 20, 3, 'pw', 'album', :position, CURRENT_TIMESTAMP, 10)"
    ), [
        {"id": 1, "code": "old", "reference": b"first", "position": 0},
        {"id": 2, "code": "old_part1", "reference": b"second", "position": 1},
    ])


@pytest.mark.parametrize("revision", ["0001_sqlalchemy", "0002_redesign"])
def test_published_revisions_upgrade_preserving_album(tmp_path, revision):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.sqlite'}")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            upgrade(connection, revision)
            if revision == "0001_sqlalchemy":
                _seed_legacy(connection)
            else:
                connection.exec_driver_sql("INSERT INTO users (id) VALUES (10)")
                connection.exec_driver_sql("INSERT INTO links (owner_id, code, download_count) VALUES (10, 'old', 3)")
            upgrade(connection)
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == head_revision()
            owner, count, password = connection.execute(text(
                "SELECT owner_id, download_count, password_hash FROM links WHERE code = 'old'"
            )).one()
            assert (owner, count) == (10, 3)
            if revision == "0001_sqlalchemy":
                assert verify_password("pw", password)
                assert list(connection.scalars(text(
                    "SELECT tg_file_reference FROM link_media ORDER BY position"
                ))) == [b"first", b"second"]
    finally:
        engine.dispose()


async def test_restores_october_snapshot(container, tmp_path):
    legacy = create_engine("sqlite://")
    path = tmp_path / "october.jsonl.gz"
    try:
        with legacy.begin() as connection:
            upgrade(connection, "0001_sqlalchemy")
            _seed_legacy(connection)
            metadata = MetaData()
            metadata.reflect(connection)
            tables = [table for table in metadata.sorted_tables if table.name != "alembic_version"]
            digest = hashlib.sha256()
            counts = {}
            with gzip.open(path, "wt", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps({"format": "cutly-data", "version": 2, "tables": [t.name for t in tables]}) + "\n")
                for table in tables:
                    rows = connection.execute(table.select()).mappings().all()
                    counts[table.name] = len(rows)
                    for row in rows:
                        line = json.dumps({
                            "table": table.name, "row": {key: encode_value(value) for key, value in row.items()},
                        }) + "\n"
                        stream.write(line)
                        digest.update(line.encode("utf-8"))
                stream.write(json.dumps({"end": True, "counts": counts, "sha256": digest.hexdigest()}) + "\n")
    finally:
        legacy.dispose()
    await container.restores.apply(container.restores.stage(path))
    link = await container.links.current("old")
    assert link and verify_password("pw", link.password_hash)
    assert [item.tg_file_reference for item in link.media] == [b"first", b"second"]


async def test_batch_refusal_and_old_upload_leave_current_session_unchanged(container):
    store = container.uploads
    previous = await store.start(OWNER)
    generation = await store.start(OWNER)
    items = [media(), media()]
    assert await store.add(OWNER, items, limit=3, generation=previous) is None
    assert await store.add(OWNER, items, limit=3, generation=generation) == 2
    assert await store.add(OWNER, [media(), media()], limit=3, generation=generation) is None
    assert await store.items(OWNER, generation) == items


async def test_failed_upload_commit_is_retryable(bot, monkeypatch):
    await bot.say(OWNER, Btn.UPLOAD)
    await bot.say(OWNER, media="photo")
    await bot.say(OWNER, Btn.FINISH_UPLOAD)
    create = bot.container.links.create

    async def fail(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(bot.container.links, "create", fail)
    assert await bot.say(OWNER, "- 2") == texts.UPLOAD_SAVE_FAILED
    assert len(await bot.container.uploads.items(OWNER)) == 1
    monkeypatch.setattr(bot.container.links, "create", create)
    assert "start=get_" in await bot.say(OWNER, "- 2")


async def test_authorization_reads_current_role_and_password_even_with_stale_cache(bot, monkeypatch):
    link = await _link(bot.container, cap=1)
    await bot.container.users.ensure(VIEWER)
    await bot.container.users.set_admin(VIEWER, True)

    async def unavailable(*args):
        from redis.exceptions import ConnectionError
        raise ConnectionError("write unavailable")

    monkeypatch.setattr(bot.container.users._cache, "invalidate_key", unavailable)
    monkeypatch.setattr(bot.container.links._cache, "invalidate_key", unavailable)
    await bot.container.users.set_admin(VIEWER, False)
    await bot.container.links.set_password(link, "pw")
    assert not await bot.container.users.is_admin(VIEWER)
    assert await bot.say(VIEWER, f"/start get_{link.code}") == texts.ASK_LINK_PASSWORD
    assert await bot.container.deliveries.reserve(link, VIEWER) is None


async def test_late_cache_fill_cannot_overwrite_new_caption(container):
    link = await _link(container)
    cache = container.links._cache
    version = await cache.revision(keys.link(link.code))
    await container.links.set_caption(link, "current")
    await cache.fill_link(link.code, version, link)
    assert (await cache.get(link.code)).caption == "current"


async def test_pending_slots_stay_out_of_backup(container):
    link = await _link(container, cap=1)
    token, count = await container.deliveries.reserve(link, OWNER)
    assert count == 1 and await container.deliveries.reserve(link, OWNER) is None
    path = await container.backups.export_data()
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        assert all(
            record["row"]["download_count"] == 0
            for line in stream if (record := json.loads(line)).get("table") == "links"
        )
    await container.deliveries.release(token)
    assert await container.deliveries.reserve(link, OWNER)


async def test_deletion_remains_due_when_queue_and_view_logging_fail(bot, monkeypatch):
    link = await _link(bot.container, cap=1)

    async def fail(*args, **kwargs):
        raise OSError("down")

    monkeypatch.setattr(bot.queue, "delete_messages_later", fail)
    monkeypatch.setattr(bot.container.links, "record_view", fail)
    monkeypatch.setattr("services.deliveries.utcnow", lambda: utcnow() - timedelta(minutes=1))
    await bot.say(VIEWER, f"/start get_{link.code}")
    monkeypatch.undo()
    due = await bot.container.deliveries.due()
    assert [ids for _, ids in due] == [[msg.id for msg in bot.client.sent if msg.file]]
    assert not await bot.container.deliveries.reserve(link, VIEWER)


async def test_restore_reset_error_reports_committed_data(container, monkeypatch):
    snapshot = await container.backups.export_data()
    staged = container.restores.stage(snapshot)
    await container.users.ensure(OWNER)
    await container.staged_restores.put(ADMIN, staged)
    assert await container.staged_restores.confirm(ADMIN, staged)
    client = FakeClient()

    async def fail():
        raise OSError("reset unavailable")

    with monkeypatch.context() as context:
        context.setattr(container, "reset_after_restore", fail)
        await backups.apply_restore(container, client, ADMIN, staged)
    assert client.texts_to(ADMIN) == [texts.RESTORE_CLEANUP_PENDING]
    assert await container.users.profile(OWNER) is None and await container.maintenance.reset_required()
    assert await container.restores.applied(staged)
    await backups.finish_restore_reset(container)
    assert not await container.maintenance.is_on()


async def test_independent_sqlite_gates_wait_for_active_reader(tmp_path):
    from sqlalchemy import make_url
    url = make_url(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")
    reader, writer = OperationGate(url), OperationGate(url)
    entered = asyncio.Event()

    async def restore():
        async with writer.restoration():
            entered.set()

    async with reader.operation():
        task = asyncio.create_task(restore())
        await asyncio.sleep(0.05)
        assert not entered.is_set()
    await asyncio.wait_for(task, 3)
    assert entered.is_set()


async def test_pacer_queued_sender_rechecks_flood_pause():
    pacer = Pacer(100)
    await pacer.wait()
    waiting = asyncio.create_task(pacer.wait())
    await asyncio.sleep(0)
    pacer.pause(0.08)
    await asyncio.sleep(0.025)
    assert not waiting.done()
    await asyncio.wait_for(waiting, 1)


async def test_sqlite_export_keeps_one_snapshot_when_another_connection_writes(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncConnection

    from container import Container

    container = Container(make_settings(tmp_path, db_url=f"sqlite+aiosqlite:///{tmp_path / 'snapshot.sqlite'}"))
    await container.startup()
    await container.database.create_all()
    original = AsyncConnection.stream
    wrote = False

    async def stream(connection, statement, *args, **kwargs):
        result = await original(connection, statement, *args, **kwargs)
        nonlocal wrote
        if not wrote:
            wrote = True
            await container.users.ensure(OWNER)
        return result

    try:
        monkeypatch.setattr(AsyncConnection, "stream", stream)
        path = await container.backups.export_data()
        assert container.restores.stage(path).counts["users"] == 0
        assert await container.users.profile(OWNER) is not None
    finally:
        await container.shutdown()


async def test_schema_only_dump_is_not_accepted_as_empty_backup(container, tmp_path):
    path = tmp_path / "schema.sql"
    path.write_text("\n".join([
        "-- PostgreSQL database dump",
        *[f"CREATE TABLE public.{table} (id bigint);" for table in (
            "users", "links", "link_media", "link_views", "bot_settings", "mandatory_channels", "broadcasts",
        )],
        "-- PostgreSQL database dump complete",
        "",
    ]), encoding="utf-8")
    with pytest.raises(RestoreError):
        container.restores.stage(path)
