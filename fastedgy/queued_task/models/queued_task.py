# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from fastedgy.i18n import _t, _ts
from fastedgy.models.base import BaseModel
from fastedgy.orm import fields
from fastedgy.orm.filter import R
from fastedgy.orm.signals import pre_save

if TYPE_CHECKING:
    from fastedgy.models.queued_task import BaseQueuedTask as QueuedTask


class QueuedTaskState(fields.ChoiceEnum):
    enqueued = _ts("Enqueued")
    waiting = _ts("Waiting")
    doing = _ts("Doing")
    stopped = _ts("Stopped")
    done = _ts("Done")
    failed = _ts("Failed")
    cancelled = _ts("Cancelled")


class QueuedTaskMixin(BaseModel):
    """
    Mixin for queues task functionality.
    This provides all the queues task logic without registering as a model.
    """

    class Meta(BaseModel.Meta):
        abstract = True
        label = _ts("Queued task")
        label_plural = _ts("Queued tasks")
        indexes = [
            fields.Index(fields=["state", "date_enqueued"], name="idx_queued_tasks_state_date"),
            fields.Index(fields=["parent_task"], name="idx_queued_tasks_parent"),
            fields.Index(fields=["parent_task", "state"], name="idx_queued_tasks_parent_state"),
            fields.Index(fields=["state"], name="idx_queued_tasks_state"),
            fields.Index(fields=["date_enqueued"], name="idx_queued_tasks_date_enqueued"),
            fields.Index(fields=["date_ended"], name="idx_queued_tasks_date_ended"),
            # Serves the claim's ORDER BY priority DESC, date_enqueued ASC —
            # a mixed-direction sort that a uniform-direction btree cannot
            # provide (every claim would top-1 sort the whole ready backlog).
            # The TextClause carries the per-column direction.
            fields.Index(
                fields=["state", text("priority DESC"), "date_enqueued"],
                name="idx_queued_tasks_state_priority",
            ),
        ]

    name: str | None = fields.CharField(max_length=255, null=True, label=_ts("Task name"))

    module_name: str | None = fields.CharField(max_length=255, null=True, label=_ts("Module name"))

    function_name: str | None = fields.CharField(max_length=255, null=True, label=_ts("Function name"))

    serialized_function: bytes | None = fields.BinaryField(null=True, label=_ts("Serialized function"))

    state: QueuedTaskState = fields.ChoiceField(
        choices=QueuedTaskState, default=QueuedTaskState.enqueued, copy=False, label=_ts("State")
    )

    args: list = fields.JSONField(default=[], label=_ts("Positional arguments"))

    kwargs: dict = fields.JSONField(default={}, label=_ts("Keyword arguments"))

    context: dict = fields.JSONField(default={}, label=_ts("Task context"))

    # Execution lane and ordering: the claim picks the highest-priority ready
    # row among the channels that still have a free slot on the claiming
    # container (capacities from QUEUED_TASK_CHANNELS), oldest first within
    # equal priority. Channels are concurrency caps, priority is the global
    # order — see QueuedTaskConfig.channels.
    channel: str = fields.CharField(max_length=64, default="default", label=_ts("Execution channel"))

    priority: int = fields.IntegerField(default=0, label=_ts("Priority"))

    parent_task: "QueuedTask | None" = fields.ForeignKey(
        "QueuedTask", on_delete="CASCADE", null=True, label=_ts("Parent task")
    )

    exception_name: str | None = fields.CharField(max_length=255, null=True, copy=False, label=_ts("Exception name"))

    exception_message: str | None = fields.TextField(null=True, copy=False, label=_ts("Exception message"))

    exception_info: str | None = fields.TextField(null=True, copy=False, label=_ts("Exception info"))

    execution_time: float = fields.FloatField(default=0.0, copy=False, label=_ts("Execution time (seconds)"))

    date_enqueued: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("Enqueued date"))

    date_started: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("Start date"))

    date_stopped: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("Stop date"))

    date_ended: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("End date"))

    auto_remove: bool = fields.BooleanField(default=False, label=_ts("Auto remove after success"))

    # Lease ownership: server_name of the worker manager that claimed the
    # task (set by the claim UPDATE, cleared on release/re-enqueue).
    # Cross-checked against queued_task_workers heartbeats, it lets the
    # reaper recover a 'doing' row immediately when its owner dies instead
    # of waiting for the task-timeout criterion — essential with start-first
    # deploys where several containers (= servers) briefly overlap.
    claimed_by: str | None = fields.CharField(max_length=255, null=True, copy=False, label=_ts("Owner server"))

    # Bounded auto-retry: a failed run is re-enqueued with an exponential
    # delay until retry_count reaches the budget, then fails terminally.
    # max_retries NULL → the QUEUED_TASK_MAX_RETRIES config default applies
    # at failure time. Manual restart/retry resets retry_count (fresh budget).
    retry_count: int = fields.IntegerField(default=0, copy=False, label=_ts("Automatic retry count"))

    max_retries: int | None = fields.IntegerField(null=True, label=_ts("Maximum automatic retries"))

    # Distinguishes WHY a task is in 'stopped'. Set TRUE only by the process
    # shutdown path (SIGTERM → stop_workers / run_task CancelledError): a
    # deploy or restart interrupted it and it must resume on the next boot. A
    # deliberate per-task stop (QueuedTaskRef.stop) leaves it FALSE → 'stopped'
    # stays a terminal voluntary state, restarted manually only. The reaper
    # re-enqueues stopped+resume_requested rows once their owner is dead.
    resume_requested: bool = fields.BooleanField(
        default=False, copy=False, label=_ts("Resume requested after shutdown")
    )

    date_done: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("Success date"))

    date_cancelled: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("Cancellation date"))

    date_failed: datetime | None = fields.DateTimeField(null=True, copy=False, label=_ts("Failure date"))

    def mark_as_doing(self):
        """Mark task as running"""
        self.state = QueuedTaskState.doing

    def mark_as_done(self):
        """Mark task as successfully completed"""
        self.state = QueuedTaskState.done

    def mark_as_failed(
        self,
        exception_name: str | None = None,
        exception_message: str | None = None,
        exception_info: str | None = None,
    ):
        """Mark task as failed"""
        self.state = QueuedTaskState.failed
        if exception_name:
            self.exception_name = exception_name
        if exception_message:
            self.exception_message = exception_message
        if exception_info:
            self.exception_info = exception_info

    def mark_as_stopped(self):
        """Mark task as stopped"""
        self.state = QueuedTaskState.stopped

    def mark_as_cancelled(self):
        """Mark task as cancelled"""
        self.state = QueuedTaskState.cancelled

    def mark_as_waiting(self):
        """Mark task as waiting"""
        self.state = QueuedTaskState.waiting

    @property
    def is_finished(self) -> bool:
        """Check if task is in a final state"""
        return getattr(self, "state", None) in [
            QueuedTaskState.done,
            QueuedTaskState.failed,
            QueuedTaskState.cancelled,
        ]

    @property
    def is_active(self) -> bool:
        """Check if task is active (running or waiting)"""
        return getattr(self, "state", None) in [
            QueuedTaskState.enqueued,
            QueuedTaskState.waiting,
            QueuedTaskState.doing,
        ]

    @property
    def can_be_restarted(self) -> bool:
        """Check if task can be restarted"""
        return getattr(self, "state", None) in [
            QueuedTaskState.stopped,
            QueuedTaskState.failed,
        ]

    @property
    def can_be_cancelled(self) -> bool:
        """Check if task can be cancelled"""
        return getattr(self, "state", None) in [
            QueuedTaskState.enqueued,
            QueuedTaskState.waiting,
            QueuedTaskState.doing,
        ]


# The changes of state a write through the ORM may make. The worker moves its
# tasks in SQL and writes their dates itself: these rules never see it.
_TRANSITIONS: dict[QueuedTaskState, tuple[QueuedTaskState, ...]] = {
    QueuedTaskState.enqueued: (QueuedTaskState.waiting, QueuedTaskState.doing, QueuedTaskState.cancelled),
    QueuedTaskState.waiting: (QueuedTaskState.enqueued, QueuedTaskState.cancelled),
    QueuedTaskState.doing: (
        QueuedTaskState.done,
        QueuedTaskState.failed,
        QueuedTaskState.stopped,
        QueuedTaskState.cancelled,
    ),
    QueuedTaskState.stopped: (QueuedTaskState.enqueued, QueuedTaskState.cancelled),
    QueuedTaskState.failed: (QueuedTaskState.enqueued,),
    QueuedTaskState.cancelled: (QueuedTaskState.enqueued,),
}

# The states a task leaves to run again as itself, its last run wiped.
_RERUN_FROM = (QueuedTaskState.stopped, QueuedTaskState.failed, QueuedTaskState.cancelled)

_END_DATES: dict[QueuedTaskState, str] = {
    QueuedTaskState.done: "date_done",
    QueuedTaskState.failed: "date_failed",
    QueuedTaskState.stopped: "date_stopped",
    QueuedTaskState.cancelled: "date_cancelled",
}

_RUN_FIELDS: dict[str, Any] = {
    "date_stopped": None,
    "date_ended": None,
    "date_done": None,
    "date_cancelled": None,
    "date_failed": None,
    "execution_time": 0.0,
    "exception_name": None,
    "exception_message": None,
    "exception_info": None,
}


async def on_queued_task_pre_save(
    sender: type[QueuedTaskMixin], model_instance: Any, column_values: dict[str, Any], is_update: bool, **kwargs: Any
) -> None:
    """Derive from the state a task takes the fields that follow it, and refuse
    a change of state its life does not allow.

    Written into ``column_values``, which Edgy has already read off the
    instance: it writes them, then copies them back onto the instance."""
    if not column_values.get("name") and (not is_update or "name" in column_values):
        module_name, function_name = column_values.get("module_name"), column_values.get("function_name")
        column_values["name"] = f"{module_name}.{function_name}" if module_name and function_name else "local_function"

    if "state" not in column_values:
        return

    state = column_values["state"]
    stored: Any = None

    if is_update:
        record_id = column_values.get("id", model_instance.__dict__.get("id"))
        stored = (
            await sender.global_query.only("state", "date_started", "date_enqueued")
            .filter(R("id", "=", record_id))
            .get()
        )

        if state == stored.state:
            return

        if state not in _TRANSITIONS.get(stored.state, ()):
            raise ValueError(
                _t("A task cannot go from {previous} to {state}", previous=stored.state.name, state=str(state))
            )

    def current(name: str) -> Any:
        return column_values[name] if name in column_values else getattr(stored, name, None)

    now = datetime.now(UTC)

    if state == QueuedTaskState.enqueued:
        if stored is not None and stored.state in _RERUN_FROM:
            column_values.update(
                _RUN_FIELDS,
                date_started=None,
                date_enqueued=now,
                retry_count=0,
                resume_requested=False,
                claimed_by=None,
            )
        elif not current("date_enqueued"):
            column_values["date_enqueued"] = now
    elif state == QueuedTaskState.doing:
        column_values.update(_RUN_FIELDS, date_started=current("date_started") or now)
    elif date_field := _END_DATES.get(state):
        ended = column_values.get(date_field) or now
        started = current("date_started")
        column_values[date_field] = ended
        column_values["date_ended"] = ended
        column_values["execution_time"] = (ended - started).total_seconds() if started else 0.0

        if state in (QueuedTaskState.stopped, QueuedTaskState.cancelled):
            column_values["resume_requested"] = False


_registered_queued_task_models: set[type] = set()


def register_all_queued_task_signals() -> None:
    """Wire the state rules on every concrete queued task model: Edgy sends a
    signal with the concrete class, never the mixin."""
    from fastedgy.dependencies import get_service
    from fastedgy.orm import Registry

    for model_cls in get_service(Registry).models.values():
        if issubclass(model_cls, QueuedTaskMixin) and model_cls not in _registered_queued_task_models:
            _registered_queued_task_models.add(model_cls)
            pre_save.connect(on_queued_task_pre_save, sender=model_cls)
