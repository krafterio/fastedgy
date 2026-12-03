# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio
import json

import pytest

from fastedgy.app import FastEdgy
from fastedgy.dependencies import get_service
from fastedgy.queued_task.models.queued_task import QueuedTaskState
from fastedgy.queued_task.services.queue_worker_manager import QueueWorkerManager

from .helpers import queue


def _interrupts(monkeypatch: pytest.MonkeyPatch, manager: QueueWorkerManager) -> list[int]:
    interrupted: list[int] = []

    def interrupt(task_id: int) -> bool:
        interrupted.append(task_id)

        return True

    monkeypatch.setattr(manager.worker_pool, "interrupt", interrupt)

    return interrupted


async def test_an_interrupt_notification_reaches_the_pool(setup_db: FastEdgy, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = get_service(QueueWorkerManager)
    interrupted = _interrupts(monkeypatch, manager)

    manager._on_notification(json.dumps({"task_id": 42, "state": "stopped", "interrupt": True}))

    assert interrupted == [42]
    assert not manager._notify_tasks


@pytest.mark.parametrize(
    ("target", "notified"),
    [
        (QueuedTaskState.stopped, True),
        (QueuedTaskState.cancelled, True),
        (QueuedTaskState.done, False),
    ],
)
async def test_a_running_task_stopped_from_outside_is_notified_for_interruption(
    setup_db: FastEdgy, target: QueuedTaskState, notified: bool
) -> None:
    manager = get_service(QueueWorkerManager)
    await manager._init_db()
    received: asyncio.Queue[dict] = asyncio.Queue()
    connection = await manager._create_listen_connection()
    await connection.add_listener(manager.config.notify_channel, lambda *args: received.put_nowait(json.loads(args[3])))

    try:
        task = await queue().create_task(module_name="fastedgy.test.tasks", function_name="wait")
        task.mark_as_doing()
        await task.save()
        task.state = target
        await task.save()
        await asyncio.sleep(0.2)

        interrupts = []

        while not received.empty():
            message = received.get_nowait()

            if message.get("interrupt"):
                interrupts.append(message)

        assert interrupts == ([{"task_id": task.id, "state": target.name, "interrupt": True}] if notified else [])
    finally:
        await connection.close()
