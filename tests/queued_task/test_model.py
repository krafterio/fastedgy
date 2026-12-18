# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from fastedgy.app import FastEdgy
from fastedgy.queued_task.models.queued_task import QueuedTaskState
from fastedgy.test.models.queued_task import QueuedTask

# --- state helpers ----------------------------------------------------------


async def _saved(state: QueuedTaskState = QueuedTaskState.enqueued, **values: Any) -> QueuedTask:
    task = QueuedTask(module_name="module", function_name="func", state=state, **values)
    await task.save()

    return task


async def _moved(task: QueuedTask, state: QueuedTaskState) -> QueuedTask:
    task.state = state
    await task.save()
    assert task.id is not None
    reloaded = await QueuedTask.global_query.get(id=task.id)

    return reloaded


async def test_mark_as_helpers_set_the_state_alone(setup_db: FastEdgy) -> None:
    task = QueuedTask(module_name="module", function_name="func")
    task.mark_as_done()

    assert task.state == QueuedTaskState.done
    assert "date_done" not in task.__dict__


async def test_mark_as_failed_captures_exception(setup_db: FastEdgy) -> None:
    task = QueuedTask(module_name="module", function_name="func")
    task.mark_as_failed(exception_name="ValueError", exception_message="boom")

    assert task.state == QueuedTaskState.failed
    assert task.exception_name == "ValueError"
    assert task.exception_message == "boom"
    assert task.can_be_restarted is True


async def test_a_run_dates_its_start_then_its_end(setup_db: FastEdgy) -> None:
    doing = await _moved(await _saved(), QueuedTaskState.doing)
    done = await _moved(doing, QueuedTaskState.done)

    assert doing.date_started is not None
    assert done.date_done is not None
    assert done.date_ended == done.date_done
    assert done.execution_time >= 0


async def test_stopping_and_cancelling_drop_the_resume_request(setup_db: FastEdgy) -> None:
    stopped = await _moved(await _saved(QueuedTaskState.doing, resume_requested=True), QueuedTaskState.stopped)
    cancelled = await _moved(await _saved(QueuedTaskState.doing, resume_requested=True), QueuedTaskState.cancelled)

    assert stopped.date_stopped is not None
    assert stopped.date_ended == stopped.date_stopped
    assert stopped.resume_requested is False
    assert cancelled.date_cancelled is not None
    assert cancelled.resume_requested is False


async def test_enqueuing_a_stopped_task_resets_its_run(setup_db: FastEdgy) -> None:
    task = await _saved(QueuedTaskState.doing, retry_count=3, claimed_by="server")
    task = await _moved(task, QueuedTaskState.stopped)
    task.exception_name = "ValueError"
    task = await _moved(task, QueuedTaskState.enqueued)

    assert task.state == QueuedTaskState.enqueued
    assert task.date_started is None
    assert task.date_stopped is None
    assert task.date_ended is None
    assert task.exception_name is None
    assert task.retry_count == 0
    assert task.claimed_by is None


@pytest.mark.parametrize("start", [QueuedTaskState.failed, QueuedTaskState.cancelled])
async def test_enqueuing_a_failed_or_cancelled_task_resets_its_run(setup_db: FastEdgy, start: QueuedTaskState) -> None:
    task = await _saved(QueuedTaskState.doing, retry_count=3, claimed_by="server")
    task.exception_name = "ValueError"
    task = await _moved(await _moved(task, start), QueuedTaskState.enqueued)

    assert task.state == QueuedTaskState.enqueued
    assert (task.date_started, task.date_ended, task.date_failed, task.date_cancelled) == (None, None, None, None)
    assert task.exception_name is None
    assert task.retry_count == 0
    assert task.claimed_by is None


async def test_resuming_a_paused_task_keeps_its_place(setup_db: FastEdgy) -> None:
    task = await _saved()
    enqueued_at = task.date_enqueued
    task = await _moved(await _moved(task, QueuedTaskState.waiting), QueuedTaskState.enqueued)

    assert task.date_enqueued == enqueued_at


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (QueuedTaskState.done, QueuedTaskState.enqueued),
        (QueuedTaskState.failed, QueuedTaskState.doing),
        (QueuedTaskState.failed, QueuedTaskState.done),
        (QueuedTaskState.enqueued, QueuedTaskState.done),
        (QueuedTaskState.waiting, QueuedTaskState.doing),
    ],
)
async def test_a_change_of_state_out_of_the_life_of_a_task_is_refused(
    setup_db: FastEdgy, start: QueuedTaskState, target: QueuedTaskState
) -> None:
    task = await _saved(start)

    with pytest.raises(ValueError):
        await _moved(task, target)


async def test_can_be_cancelled_only_for_active_states(setup_db: FastEdgy) -> None:
    task = QueuedTask(module_name="module", function_name="func", state=QueuedTaskState.enqueued)

    assert task.can_be_cancelled is True

    task.mark_as_done()

    assert task.can_be_cancelled is False


# --- auto-save computations -------------------------------------------------


async def test_save_auto_generates_name_from_module_and_function(setup_db: FastEdgy) -> None:
    task = QueuedTask(module_name="module", function_name="func", state=QueuedTaskState.enqueued)
    await task.save()

    assert task.name == "module.func"
    assert task.date_enqueued is not None


async def test_save_name_falls_back_for_serialized_function(setup_db: FastEdgy) -> None:
    task = QueuedTask(serialized_function=b"blob", state=QueuedTaskState.enqueued)
    await task.save()

    assert task.name == "local_function"


async def test_save_computes_execution_time(setup_db: FastEdgy) -> None:
    task = QueuedTask(module_name="module", function_name="func", state=QueuedTaskState.enqueued)
    task.date_started = datetime.now(UTC) - timedelta(seconds=5)
    task.mark_as_done()
    await task.save()

    assert task.date_ended == task.date_done
    assert 4 <= task.execution_time <= 8


async def test_drain_pending_db_logs_waits_then_cancels(setup_db) -> None:
    import asyncio

    from fastedgy.queued_task.logging import QueuedTaskLogger

    done: list[str] = []

    async def short() -> None:
        await asyncio.sleep(0.05)
        done.append("short")

    async def hung() -> None:
        await asyncio.sleep(3600)

    short_task = asyncio.get_running_loop().create_task(short())
    hung_task = asyncio.get_running_loop().create_task(hung())
    QueuedTaskLogger._pending_db_logs.add(short_task)
    QueuedTaskLogger._pending_db_logs.add(hung_task)
    short_task.add_done_callback(QueuedTaskLogger._pending_db_logs.discard)
    hung_task.add_done_callback(QueuedTaskLogger._pending_db_logs.discard)

    await QueuedTaskLogger.drain_pending_db_logs(timeout=0.5)

    assert done == ["short"]
    assert hung_task.cancelled()


async def test_save_keeps_the_changes_made_on_an_unloaded_instance(setup_db: FastEdgy) -> None:
    from .helpers import queue

    # Built in memory with a subset of the fields, so the dates it never
    # received are unloaded: reading one through hasattr would lazy-load the
    # row and discard the state set just above.
    task = QueuedTask(name="x", module_name="m", function_name="f", state=QueuedTaskState.enqueued)
    await task.save()

    task.state = QueuedTaskState.cancelled
    task.date_cancelled = datetime.now(UTC)
    await task.save()

    assert task.id is not None
    reloaded = await queue().get_task_by_id(task.id)
    assert reloaded is not None
    assert reloaded.state == QueuedTaskState.cancelled
    assert reloaded.date_ended == reloaded.date_cancelled
