# Cutly — Telegram file storage bot

Upload files (single or albums) to the bot and get one share link. Links can have
a password, a caption, an expiry date and a download cap. Admins get mandatory
channel membership, a global caption, scheduled broadcasts, statistics, per-user
access logs, and backup/restore — all from inside Telegram.

**Stack:** Telethon 1.45 · SQLAlchemy 2 (async) · Alembic · PostgreSQL · Redis ·
Celery + Celery Beat · Pydantic.

The design (layers, cache, database, background jobs) and the reasons behind
each decision are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Run

Requirements: Python 3.11+ and Docker.

```bash
cp .env.example .env          # fill in API_ID, API_HASH, BOT_TOKEN and ADMIN_MASTER
docker compose up -d          # PostgreSQL + Redis (cache) + Redis (state)
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

`python main.py` upgrades the database schema, starts the Celery worker and beat
processes, and runs the bot; Ctrl+C stops all of them.

Storage copies are optional. To enable them, set `STORAGE_CHANNEL_ID` to the
channel's real marked ID (including the negative `-100…` prefix) and grant the
bot permission to post. With an unset, empty or zero value, uploads and share
links work without posting to a channel. If forwarding fails, the bot logs the
failure and continues the upload. A file saved without a channel copy has no
channel source to refresh its Telegram reference if it expires.

If Telethon cannot resolve a private channel from its ID, post a new message in
that channel while the bot is running so its session can see the channel. Keep
the session file between restarts. See
[Telethon's explanation of entity resolution](https://docs.telethon.dev/en/stable/concepts/entities.html).

The Docker services listen on localhost only, on fixed ports that avoid the
usual defaults:

| Service | Port | Used by |
| --- | --- | --- |
| postgres | 25432 | `DB_URL` |
| redis-cache | 26379 | `REDIS_CACHE_URL` |
| redis-state | 26380 | `REDIS_STATE_URL` (also the Celery queue) |

To run the background processes yourself (for example on other machines), set
`EMBEDDED_WORKERS=false` and start them with the commands in `worker/app.py`.

The full database backup uses `pg_dump`. Use client tools that support the
server version or set `PG_DUMP_PATH`. The restore panel imports Cutly snapshots
and logical PostgreSQL dumps (SQL COPY, INSERT, custom and tar, including gzip).
Set `PG_RESTORE_PATH` for archive formats. Use the same or a newer archive client
than the one that created the archive. See the
[PostgreSQL archive documentation](https://www.postgresql.org/docs/current/app-pgrestore.html).

Start with a backup before upgrading a deployed bot. Startup can upgrade
`0001_sqlalchemy`, `0002_redesign` and `0001_initial` databases. Bot and workers
must use the same database, state Redis and shared `BACKUP_DIR` for restore jobs.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
ruff check .
```

Tests run on in-memory SQLite and fakeredis, with Telegram faked. To also run the
PostgreSQL suite, point `CUTLY_TEST_POSTGRES_URL` at a test database server
(`postgresql+asyncpg://…`) with permission to create databases. The tests
operate on randomly named databases that they create and drop themselves.
Cross-major dump tests also take `CUTLY_TEST_POSTGRES_OTHER_URL` and the
`CUTLY_TEST_PG16_WSL_RUNTIME` / `CUTLY_TEST_PG18_WSL_RUNTIME` test client paths
on Windows.

## License

[MIT](LICENSE)
