# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import AsyncIterator, Awaitable, Callable

import asyncpg
import pytest
from sqlalchemy import text

from fastedgy.app import FastEdgy
from fastedgy.dependencies import get_service
from fastedgy.orm import Registry, with_transaction

PROBE = text("SELECT value FROM stale_plan_probe")


@pytest.fixture
async def migrate_elsewhere(setup_db: FastEdgy) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """A migration run by another process: it changes the type of a column the app has already read."""
    engine = get_service(Registry).database.engine
    assert engine is not None
    other = await asyncpg.connect(engine.url.set(drivername="postgresql").render_as_string(hide_password=False))
    await other.execute("CREATE TABLE stale_plan_probe (value integer)")
    await other.execute("INSERT INTO stale_plan_probe VALUES (1)")

    async def migrate() -> None:
        await other.execute("ALTER TABLE stale_plan_probe ALTER COLUMN value TYPE bigint")

    try:
        yield migrate
    finally:
        await other.execute("DROP TABLE stale_plan_probe")
        await other.close()


async def test_a_statement_a_migration_made_stale_runs_again(
    migrate_elsewhere: Callable[[], Awaitable[None]],
) -> None:
    db = get_service(Registry).database

    async with db.connection() as connection:
        assert await connection.fetch_val(PROBE) == 1
        await migrate_elsewhere()

        assert await connection.fetch_val(PROBE) == 1


async def test_a_transaction_a_migration_made_stale_is_replayed(
    migrate_elsewhere: Callable[[], Awaitable[None]],
) -> None:
    db = get_service(Registry).database

    async def read() -> int:
        return await db.fetch_val(PROBE)

    async with db.connection():
        assert await with_transaction(read) == 1
        await migrate_elsewhere()

        assert await with_transaction(read) == 1
