"""Alembic helpers used at runtime.

``python main.py`` upgrades the schema once, *before* it starts the Celery
processes, so no two processes ever race to migrate. A restore also uses these
helpers to rebuild a backup's schema in a staging database.
"""
from __future__ import annotations

from importlib import import_module
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import BigInteger, Connection, Integer, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

ROOT = Path(__file__).resolve().parent.parent
LEGACY_REVISIONS = {"0001_sqlalchemy", "0002_redesign"}


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    if connection is not None:
        # migrations/env.py runs on this connection instead of opening its own.
        config.attributes["connection"] = connection
    return config


def head_revision() -> str:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def known_revisions() -> set[str]:
    return LEGACY_REVISIONS | {
        script.revision for script in ScriptDirectory.from_config(alembic_config()).walk_revisions()
    }


def upgrade(connection: Connection, revision: str = "head") -> None:
    if revision in LEGACY_REVISIONS:
        with Operations.context(MigrationContext.configure(connection)):
            import_module("migrations.legacy.0001_sqlalchemy").upgrade()
            if revision == "0002_redesign":
                import_module("migrations.legacy.0002_redesign").upgrade()
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": revision})
        return
    command.upgrade(alembic_config(connection), revision)


def bridge_legacy(connection: Connection) -> None:
    """Advance a published legacy revision into the equivalent current baseline."""
    if not inspect(connection).has_table("alembic_version"):
        return
    revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    if revision not in LEGACY_REVISIONS:
        return
    with Operations.context(MigrationContext.configure(connection)) as operations:
        if revision == "0001_sqlalchemy":
            import_module("migrations.legacy.0002_redesign").upgrade()
        connection.execute(text(
            "UPDATE broadcasts SET source_chat_id = COALESCE(source_chat_id, admin_id), "
            "source_message_id = COALESCE(source_message_id, 0)"
        ))
        with operations.batch_alter_table("broadcasts") as batch:
            batch.alter_column("source_chat_id", existing_type=BigInteger(), nullable=False)
            batch.alter_column("source_message_id", existing_type=Integer(), nullable=False)
        operations.create_index("ix_users_admins", "users", ["id"],
                                postgresql_where=text("is_admin"), sqlite_where=text("is_admin = 1"))
        if connection.dialect.name == "postgresql":
            for table in ("links", "users"):
                connection.exec_driver_sql(f"ALTER TABLE {table} SET (fillfactor = 90)")
    connection.execute(text("UPDATE alembic_version SET version_num = '0001_initial'"))


async def upgrade_to_head(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.run_sync(upgrade)
