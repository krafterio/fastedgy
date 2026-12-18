# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import (
    TYPE_CHECKING,
    Any,
    ParamSpec,
    Protocol,
    cast,
)

from fastedgy import context as fastedgy_context
from fastedgy.dependencies import Inject, get_service
from fastedgy.lifecycle import AppLifecycle
from fastedgy.orm import Registry
from fastedgy.queued_task.callables import TaskFunctionError, resolve_task_function
from fastedgy.queued_task.models.queued_task import QueuedTaskState
from fastedgy.queued_task.services.queue_hooks import QueueHookRegistry
from fastedgy.queued_task.services.queued_task_ref import QueuedTaskRef

if TYPE_CHECKING:
    from fastedgy.models.queued_task import BaseQueuedTask as QueuedTask


P = ParamSpec("P")
logger = logging.getLogger("queued_tasks")


class SerializableCallable(Protocol):
    """Protocol for functions that can be serialized for queues tasks"""

    __module__: str
    __name__: str

    def __call__(self, *args: Any, **kwargs: Any) -> Any: ...


def _task_reference(func: Callable[..., Any]) -> tuple[str, str]:
    module_name = getattr(func, "__module__", None)
    function_name = getattr(func, "__name__", None)

    if not module_name or not function_name or resolve_task_function(module_name, function_name) is not func:
        raise TaskFunctionError(f"{func} is not a function of a task module")

    return module_name, function_name


@dataclass
class TaskCreationRequest:
    """Request for creating a task in the creation queue"""

    ref: QueuedTaskRef
    func: Callable
    args: list[Any]
    kwargs: dict[str, Any]
    parent_ref: QueuedTaskRef | None = None
    max_retries: int | None = None
    channel: str | None = None
    priority: int | None = None
    auto_remove: bool = False

    def __post_init__(self):
        if self.args is None:
            self.args = []
        if self.kwargs is None:
            self.kwargs = {}


class QueuedTasks:
    """Queued task management service."""

    def __init__(
        self,
        hook_registry: QueueHookRegistry = Inject(QueueHookRegistry),
        registry: Registry = Inject(Registry),
    ):
        self._creation_queue: list[TaskCreationRequest] = []
        self._creation_task: asyncio.Task | None = None
        self.hook_registry = hook_registry
        self.registry = registry

    def add_task(
        self,
        func: Callable[..., Any],
        *args: Any,
        parent: QueuedTaskRef | None = None,
        max_retries: int | None = None,
        channel: str | None = None,
        priority: int | None = None,
        auto_remove: bool = False,
        **kwargs: Any,
    ) -> QueuedTaskRef:
        """
        Add task to queue - supports both regular functions and local functions.
        Returns a QueuedTaskRef for task control and dependency management.

        max_retries overrides the QUEUED_TASK_MAX_RETRIES auto-retry budget
        for this task (None = config default, 0 = no auto-retry).
        channel selects the concurrency lane (None = 'default', capacities
        from QUEUED_TASK_CHANNELS); priority orders the claim (higher runs
        first, None = 0).
        auto_remove drops the row once the task succeeds. It defaults to False
        like `create_task`, so a fire-and-forget housekeeping task enqueued from
        a signal otherwise leaves one row per call in `queued_tasks` forever.
        """
        if "QueuedTask" not in self.registry.models:
            raise RuntimeError(
                "QueuedTask feature is not configured. "
                "Please add QueuedTask, QueuedTaskLog, and QueuedTaskWorker models to your project."
            )

        # Validation: No instance methods
        if hasattr(func, "__self__"):
            raise ValueError(f"Instance methods are not supported: {func}")

        _task_reference(func)

        # Validation: Serializable arguments
        try:
            json.dumps({"args": args, "kwargs": kwargs})
        except (TypeError, ValueError) as e:
            raise ValueError(f"Non-serializable arguments for {func.__name__}: {e}")

        # Create task reference
        task_ref = QueuedTaskRef(self)

        # Create creation request
        creation_request = TaskCreationRequest(
            ref=task_ref,
            func=func,
            args=list(args),
            kwargs=dict(kwargs),
            parent_ref=parent,
            max_retries=max_retries,
            channel=channel,
            priority=priority,
            auto_remove=auto_remove,
        )

        # Add to creation queue
        self._creation_queue.append(creation_request)

        # Start creation processor if not already running
        if not self._creation_task or self._creation_task.done():
            self._creation_task = asyncio.create_task(self._process_creation_queue())
            lifecycle: AppLifecycle = get_service(AppLifecycle)
            lifecycle.lock()

        return task_ref

    async def _process_creation_queue(self) -> None:
        """Process the task creation queue, resolving dependencies in correct order"""
        try:
            while self._creation_queue:
                # Take all current requests
                requests = self._creation_queue.copy()
                self._creation_queue.clear()

                if not requests:
                    break

                # Separate requests: no parent vs with parent
                no_parent_requests = [r for r in requests if r.parent_ref is None]
                with_parent_requests = [r for r in requests if r.parent_ref is not None]

                # 1. Create tasks without parents first
                for request in no_parent_requests:
                    try:
                        task_id = await self._create_task_for_request(request)
                        request.ref._set_task_id(task_id)
                        logger.debug(f"Created task {task_id} (no parent)")
                    except Exception as e:
                        logger.error(f"Failed to create task: {e}")
                        request.ref._set_creation_error(e)

                # 2. Create tasks with parents (after parent IDs are resolved)
                for request in with_parent_requests:
                    try:
                        if request.parent_ref:
                            # Wait for parent to be created
                            parent_id = await request.parent_ref.get_task_id()
                            task_id = await self._create_task_for_request(request, parent_id)
                            request.ref._set_task_id(task_id)
                            logger.debug(f"Created task {task_id} (parent: {parent_id})")
                    except Exception as e:
                        logger.error(f"Failed to create task with parent: {e}")
                        request.ref._set_creation_error(e)

        except Exception as e:
            logger.error(f"Error in creation queue processor: {e}")
        finally:
            self._creation_task = None
            lifecycle: AppLifecycle = get_service(AppLifecycle)
            lifecycle.unlock()

    async def _create_task_for_request(self, request: TaskCreationRequest, parent_id: int | None = None) -> int:
        """Create a task in database from a creation request"""
        func = request.func
        args = request.args
        kwargs = request.kwargs

        module_name, function_name = _task_reference(func)

        # Get parent task if specified
        parent_task = None
        if parent_id:
            parent_task = await self.get_task_by_id(parent_id)
            if not parent_task:
                raise ValueError(f"Parent task {parent_id} not found")

        # Create the task
        task = await self.create_task(
            module_name=module_name,
            function_name=function_name,
            args=args,
            kwargs=kwargs,
            parent_task=parent_task,
            max_retries=request.max_retries,
            channel=request.channel,
            priority=request.priority,
            auto_remove=request.auto_remove,
        )

        return task.id or 0

    async def add_task_async(
        self,
        func: Callable[..., Any],
        *args: Any,
        max_retries: int | None = None,
        channel: str | None = None,
        priority: int | None = None,
        auto_remove: bool = False,
        **kwargs: Any,
    ) -> "QueuedTask":
        """
        Async version of add_task - creates task immediately and returns it
        """
        if "QueuedTask" not in self.registry.models:
            raise RuntimeError(
                "QueuedTask feature is not configured. "
                "Please add QueuedTask, QueuedTaskLog, and QueuedTaskWorker models to your project."
            )

        # Validation: No instance methods
        if hasattr(func, "__self__"):
            raise ValueError(f"Instance methods are not supported: {func}")

        _task_reference(func)

        # Validation: Serializable arguments
        try:
            json.dumps({"args": args, "kwargs": kwargs})
        except (TypeError, ValueError) as e:
            raise ValueError(f"Non-serializable arguments for {func.__name__}: {e}")

        serializable_func = cast(SerializableCallable, func)
        return await self._create_queued_task(
            serializable_func,
            args,
            kwargs,
            max_retries=max_retries,
            channel=channel,
            priority=priority,
            auto_remove=auto_remove,
        )

    async def _create_queued_task(
        self,
        func: SerializableCallable,
        args: tuple,
        kwargs: dict,
        max_retries: int | None = None,
        channel: str | None = None,
        priority: int | None = None,
        auto_remove: bool = False,
    ):
        """Create queued task - supports both regular and local functions"""
        try:
            module_name, function_name = _task_reference(func)

            task = await self.create_task(
                module_name=module_name,
                function_name=function_name,
                args=list(args),
                kwargs=dict(kwargs),
                max_retries=max_retries,
                channel=channel,
                priority=priority,
                auto_remove=auto_remove,
            )

            return task
        except Exception as e:
            func_name = getattr(func, "__name__", "unnamed")
            logger.error(f"Error creating queued task for {func_name}: {e}")
            raise

    async def create_task(
        self,
        module_name: str,
        function_name: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        name: str | None = None,
        parent_task: "QueuedTask | None" = None,
        auto_remove: bool = False,
        date_enqueued: datetime | None = None,
        max_retries: int | None = None,
        channel: str | None = None,
        priority: int | None = None,
    ) -> "QueuedTask":
        """Create a new task in the queue"""
        resolve_task_function(module_name, function_name)

        QueuedTask = cast(type["QueuedTask"], self.registry.get_model("QueuedTask"))
        task = QueuedTask(
            name=name,
            module_name=module_name,
            function_name=function_name,
            args=args or [],
            kwargs=kwargs or {},
            context=context or {},
            parent_task=parent_task,
            state=QueuedTaskState.enqueued,
            date_enqueued=date_enqueued or datetime.now(fastedgy_context.get_timezone()),
            auto_remove=auto_remove,
            max_retries=max_retries,
            channel=channel or "default",
            priority=priority if priority is not None else 0,
        )

        await self.hook_registry.trigger_pre_create(task)

        # Isolated transaction with serialization-conflict retry: a transient
        # 40001 must neither bubble up to the producer nor lose a cron fire. A
        # rolled-back INSERT leaves its pk and column defaults on the instance,
        # turning the replay into an UPDATE of a nonexistent row (silently lost
        # task) and any bookkeeping read into a lazy-load of it
        # (ObjectNotFound), so every attempt restarts from the pristine
        # pre-insert state.
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        from fastedgy.orm import with_transaction

        # The row is inserted unchained and linked afterwards, in the same
        # transaction. A chained parent runs to completion and auto-removes
        # itself on its own schedule, so the id the producer read can already
        # be gone by the time this insert reaches the server: carrying it in
        # the INSERT turns that race into a foreign key violation, logged by
        # PostgreSQL whatever the caller then does with the exception. The
        # link resolves the parent in the statement that writes it, where a
        # scalar subquery with no match is NULL, so a parent that vanished
        # leaves the task unchained instead of raising. That is the right
        # outcome anyway: the chain exists to order the child after the
        # parent, and a removed parent has already run.
        parent_id = getattr(parent_task, "id", None)
        task.parent_task = None
        pristine_state = dict(vars(task))

        link_sql = text(
            "UPDATE queued_tasks SET parent_task = "
            "(SELECT p.id FROM queued_tasks p WHERE p.id = :parent) "
            "WHERE id = :id RETURNING parent_task"
        )

        async def _persist() -> None:
            state = vars(task)
            state.clear()
            state.update(pristine_state)
            await task.save()

            if parent_id is None:
                return

            linked = await self.registry.database.fetch_val(link_sql.bindparams(parent=parent_id, id=task.id))
            if linked is None:
                logger.info(f"Task {task.id} enqueued unchained: parent {parent_id} is gone")
            else:
                task.parent_task = parent_task

        try:
            await with_transaction(_persist)
        except IntegrityError as e:
            # Last resort: the parent can still be deleted between the
            # subquery and the deferred foreign key check of the same
            # statement. Retry unchained rather than bubble it up.
            if parent_id is None or "parent_task" not in str(e):
                raise
            parent_id = None
            await with_transaction(_persist)

        await self.hook_registry.trigger_post_create(task)

        return task

    async def debounce_task(
        self,
        func: Callable[..., Any],
        *,
        name: str,
        delay: timedelta,
        items: list[Any],
        kwargs: dict[str, Any] | None = None,
        max_retries: int | None = None,
        channel: str | None = None,
        priority: int | None = None,
        auto_remove: bool = False,
    ) -> int:
        """
        Run a function once, `delay` after the last call made under `name`, with the items of every call.

        The first call enqueues the task in the future; a later one adds its items to the pending task and pushes its
        date back. The function gets them in its `items` keyword argument, beside `kwargs`, where the last call wins.
        A task already running takes no more items: the call opens the next one. Returns the id of the task.
        """
        from sqlalchemy import text

        from fastedgy.orm import with_transaction

        module_name, function_name = _task_reference(func)
        merge_sql = text(
            "UPDATE queued_tasks SET "
            "kwargs = kwargs || CAST(:kwargs AS jsonb) || jsonb_build_object("
            "'items', COALESCE(kwargs -> 'items', '[]') || CAST(:items AS jsonb)), "
            "date_enqueued = :run_at, updated_at = NOW() "
            "WHERE name = :name AND state = 'enqueued' RETURNING id"
        ).bindparams(name=name, kwargs=json.dumps(kwargs or {}), items=json.dumps(items))

        async def _merge_or_create() -> int:
            # Nothing is there to lock before the first insert: the advisory
            # lock keeps two first calls from creating a task each.
            await self.registry.database.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:name))").bindparams(name=name)
            )
            run_at = datetime.now(fastedgy_context.get_timezone()) + delay
            merged = await self.registry.database.fetch_val(merge_sql.bindparams(run_at=run_at))

            if merged is not None:
                return merged

            task = await self.create_task(
                module_name=module_name,
                function_name=function_name,
                kwargs={**(kwargs or {}), "items": items},
                name=name,
                auto_remove=auto_remove,
                date_enqueued=run_at,
                max_retries=max_retries,
                channel=channel,
                priority=priority,
            )

            return task.id or 0

        return await with_transaction(_merge_or_create, isolation_level="READ COMMITTED")

    async def create_child_task(
        self,
        parent_task_id: int,
        module_name: str,
        function_name: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        name: str | None = None,
        auto_remove: bool = False,
    ) -> "QueuedTask":
        """Create a child task that depends on a parent task"""
        parent_task = await self.get_task_by_id(parent_task_id)
        if not parent_task:
            raise ValueError(f"Parent task {parent_task_id} not found")

        return await self.create_task(
            module_name=module_name,
            function_name=function_name,
            args=args,
            kwargs=kwargs,
            context=context,
            name=name,
            parent_task=parent_task,
            auto_remove=auto_remove,
        )

    async def add_child_task_async(
        self,
        parent_task_id: int,
        func: Callable[P, Any],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> "QueuedTask":
        """Add a child task using a function (async version)"""
        parent_task = await self.get_task_by_id(parent_task_id)
        if not parent_task:
            raise ValueError(f"Parent task {parent_task_id} not found")

        # Validation: No instance methods
        if hasattr(func, "__self__"):
            raise ValueError(f"Instance methods are not supported: {func}")

        module_name, function_name = _task_reference(func)

        # Validation: Serializable arguments
        try:
            json.dumps({"args": args, "kwargs": kwargs})
        except (TypeError, ValueError) as e:
            raise ValueError(f"Non-serializable arguments for {func.__name__}: {e}")

        return await self.create_task(
            module_name=module_name,
            function_name=function_name,
            args=list(args),
            kwargs=dict(kwargs),
            parent_task=parent_task,
        )

    async def retry_task(self, task_id: int) -> "QueuedTask":
        """
        Retry a task by ID. A done task is cloned; a stopped, failed or
        cancelled one is re-enqueued as itself.

        Args:
            task_id: ID of the task to retry

        Returns:
            QueuedTask: The retried task (original or cloned)
        """
        task = await self.get_task_by_id(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        if task.state == QueuedTaskState.enqueued:
            raise ValueError(f"Task {task_id} is already enqueued")
        elif task.state == QueuedTaskState.doing:
            raise ValueError(f"Task {task_id} is currently running")
        elif task.state in (QueuedTaskState.stopped, QueuedTaskState.failed, QueuedTaskState.cancelled):
            task.state = QueuedTaskState.enqueued

            # Isolated transaction with serialization-conflict retry
            from fastedgy.orm import with_transaction

            await with_transaction(task.save)
            return task
        else:
            # A task done is never run again: a copy of it is.
            from fastedgy.orm import with_transaction

            return await with_transaction(partial(task.duplicate, {"name": f"{task.name}_retry"}))

    async def get_pending_tasks_count(self) -> int:
        """Count pending tasks"""
        QueuedTask = cast(type["QueuedTask"], self.registry.get_model("QueuedTask"))
        return await QueuedTask.query.filter(QueuedTask.columns.state == QueuedTaskState.enqueued).count()

    async def get_task_by_id(self, task_id: int) -> "QueuedTask | None":
        """Get task by ID"""
        QueuedTask = cast(type["QueuedTask"], self.registry.get_model("QueuedTask"))
        return await QueuedTask.query.filter(QueuedTask.columns.id == task_id).get_or_none()

    async def get_task_status(self, task_id: int) -> dict[str, Any] | None:
        """Get task status"""
        task = await self.get_task_by_id(task_id)

        if not task:
            return None

        return {
            "id": task.id,
            "name": task.name,
            "module_name": task.module_name,
            "function_name": task.function_name,
            "state": task.state,
            "args": task.args,
            "kwargs": task.kwargs,
            "context": task.context,
            "execution_time": task.execution_time,
            "exception_name": task.exception_name,
            "exception_message": task.exception_message,
            "created_at": task.created_at,
            "date_enqueued": task.date_enqueued,
            "date_started": task.date_started,
            "date_ended": task.date_ended,
            "parent_task": task.parent_task.id if task.parent_task else None,
            "is_finished": task.is_finished,
            "is_active": task.is_active,
            "can_be_restarted": task.can_be_restarted,
            "can_be_cancelled": task.can_be_cancelled,
        }
