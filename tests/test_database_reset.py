# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio

from fastedgy.app import FastEdgy
from fastedgy.orm.transaction import run_signal_side_effect
from fastedgy.test.database import truncate_all_tables


async def test_emptying_the_database_waits_for_the_side_effects_still_running(setup_db: FastEdgy) -> None:
    finished: list[bool] = []

    async def late() -> None:
        await asyncio.sleep(0.05)
        finished.append(True)

    run_signal_side_effect(late, "late")
    await truncate_all_tables()

    assert finished == [True]


async def test_emptying_the_database_waits_for_the_logs_the_tasks_are_still_writing(setup_db: FastEdgy) -> None:
    from fastedgy.queued_task.logging import QueuedTaskLogger

    finished: list[bool] = []

    async def late() -> None:
        await asyncio.sleep(0.05)
        finished.append(True)

    write = asyncio.get_running_loop().create_task(late())
    QueuedTaskLogger._pending_db_logs.add(write)
    write.add_done_callback(QueuedTaskLogger._pending_db_logs.discard)
    await truncate_all_tables()

    assert finished == [True]


async def test_emptying_the_database_waits_for_the_tasks_the_queue_is_still_writing(setup_db: FastEdgy) -> None:
    from fastedgy.dependencies import get_service
    from fastedgy.queued_task import QueuedTasks

    finished: list[bool] = []

    async def late() -> None:
        await asyncio.sleep(0.05)
        finished.append(True)

    get_service(QueuedTasks)._creation_task = asyncio.get_running_loop().create_task(late())
    await truncate_all_tables()

    assert finished == [True]


async def test_emptying_the_database_keeps_the_files_of_its_tables_and_restarts_their_ids(setup_db: FastEdgy) -> None:
    from fastedgy.dependencies import get_service
    from fastedgy.orm import Registry
    from fastedgy.test.factories import create_user, create_workspace, create_workspace_user

    database = get_service(Registry).database
    files = "SELECT relname, relfilenode FROM pg_class WHERE relname IN ('users', 'workspaces', 'workspace_users')"
    before = {row[0]: row[1] for row in await database.fetch_all(files)}
    first = await create_user()
    await create_workspace_user(first, await create_workspace())

    await truncate_all_tables()

    assert {row[0]: row[1] for row in await database.fetch_all(files)} == before
    assert await database.fetch_val("SELECT count(*) FROM workspace_users") == 0
    assert await database.fetch_val("SELECT count(*) FROM workspaces") == 0
    assert (await create_user(email="other@example.io")).id == first.id
