# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from fastedgy.app import FastEdgy
from fastedgy.dependencies import get_service
from fastedgy.orm import Registry
from fastedgy.test import tasks

from .helpers import queue

DELAY = timedelta(minutes=5)


async def _pending(name: str) -> list[Any]:
    QueuedTask = get_service(Registry).get_model("QueuedTask")

    return await QueuedTask.query.filter(QueuedTask.columns.name == name).order_by("id").all()


async def _debounce(*items: Any, name: str = "group", **options: Any) -> int:
    return await queue().debounce_task(tasks.add_numbers, name=name, delay=DELAY, items=list(items), **options)


async def test_the_first_call_enqueues_the_task_after_the_delay(setup_db: FastEdgy) -> None:
    before = datetime.now(UTC)
    task_id = await _debounce(1, kwargs={"kind": "fridge"}, channel="realtime", auto_remove=True)
    [task] = await _pending("group")

    assert task.id == task_id
    assert task.kwargs == {"kind": "fridge", "items": [1]}
    assert (task.channel, task.auto_remove) == ("realtime", True)
    assert before + DELAY <= task.date_enqueued <= datetime.now(UTC) + DELAY


async def test_a_later_call_adds_its_items_and_pushes_the_date_back(setup_db: FastEdgy) -> None:
    first_id = await _debounce(1, kwargs={"kind": "fridge", "label": "old"})
    [first] = await _pending("group")
    second_id = await _debounce({"id": 2}, 3, kwargs={"label": "new"})
    [merged] = await _pending("group")

    assert first_id == second_id
    assert merged.kwargs == {"kind": "fridge", "label": "new", "items": [1, {"id": 2}, 3]}
    assert merged.date_enqueued > first.date_enqueued


async def test_each_name_has_its_own_task(setup_db: FastEdgy) -> None:
    assert await _debounce(1, name="one") != await _debounce(1, name="two")


async def test_a_running_task_takes_no_more_items(setup_db: FastEdgy) -> None:
    await _debounce(1)
    [running] = await _pending("group")
    running.mark_as_doing()
    await running.save()

    await _debounce(2)

    assert [task.kwargs["items"] for task in await _pending("group")] == [[1], [2]]


async def test_simultaneous_first_calls_share_one_task(setup_db: FastEdgy) -> None:
    await asyncio.gather(*(_debounce(item) for item in range(8)))
    [task] = await _pending("group")

    assert sorted(task.kwargs["items"]) == list(range(8))
