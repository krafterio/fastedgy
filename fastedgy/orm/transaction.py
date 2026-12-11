# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable, Coroutine, Hashable
from contextvars import ContextVar
from functools import wraps
from typing import Any, TypeVar, overload

from asyncpg.exceptions import InterfaceError, InternalClientError, InvalidCachedStatementError
from databasez.sqlalchemy import SQLAlchemyConnection, SQLAlchemyTransaction
from sqlalchemy import event
from sqlalchemy.engine import Engine, ExceptionContext
from sqlalchemy.exc import DBAPIError

from fastedgy.dependencies import get_service
from fastedgy.orm import Registry

T = TypeVar("T")

logger = logging.getLogger("fastedgy.transaction")

# PostgreSQL SQLSTATE codes that are safe to retry by replaying the whole
# transactional unit (read + modify + write):
#   40001 = serialization_failure  ("could not serialize access ...", incl. the
#           SSI "canceled on identification as a pivot" variant)
#   40P01 = deadlock_detected
_RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})

# Valid arguments for SET TRANSACTION ISOLATION LEVEL (also guards the f-string
# below against SQL injection through `isolation_level`).
_ISOLATION_LEVELS = frozenset({"READ UNCOMMITTED", "READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"})

# A serialization failure aborts the *whole* Postgres transaction, not just a
# savepoint. Only the outermost call can therefore retry meaningfully; nested
# ones run once and let the root replay the entire unit. Task-local (ContextVar)
# so concurrent requests/workers never see each other's flag.
_in_retrying_transaction: ContextVar[bool] = ContextVar("fastedgy_in_retrying_transaction", default=False)
_after_commit_callbacks: ContextVar[list[Callable[[], Any]] | None] = ContextVar("after_commit_callbacks", default=None)
_after_commit_keys: ContextVar[set[Hashable] | None] = ContextVar("after_commit_keys", default=None)
_after_rollback_ops: ContextVar[list[tuple[Callable[[], Awaitable[Any]], str]] | None] = ContextVar(
    "after_rollback_ops", default=None
)


async def _start_without_isolation_shortcut(self: SQLAlchemyTransaction, is_root: bool, **extra_options: Any) -> None:
    """databasez's ``start``, minus the shortcut that skips applying the
    isolation level when it already matches the connection's.

    The engine runs in AUTOCOMMIT, and applying ``isolation_level`` through
    ``execution_options`` is what takes a connection out of it. Vendor code
    drops that call when the requested level equals what the connection
    reports, which is exactly the case for the level PostgreSQL already
    defaults to: ``begin()`` then hands back a transaction that never started,
    and the first ``SAVEPOINT`` fails with ``NoActiveSQLTransactionError``.
    Invisible while the default was ``SERIALIZABLE``, fatal the moment it is
    ``READ COMMITTED``. The rest is the vendor sequence.
    """
    connection = self.async_connection
    assert connection is not None, "Connection is not acquired"
    assert self.raw_transaction is None, "Transaction is already initialized"
    in_transaction = connection.in_transaction()

    self.old_transaction_level = await connection.get_isolation_level()

    if "isolation_level" not in extra_options and not in_transaction:
        extra_options["isolation_level"] = self.get_default_transaction_isolation_level(is_root, **extra_options)

    if extra_options.get("isolation_level") is None:
        extra_options.pop("isolation_level", None)
        self.old_transaction_level = ""

    if extra_options:
        await connection.execution_options(**extra_options)

    try:
        if in_transaction:
            self.raw_transaction = await connection.begin_nested()
        else:
            self.raw_transaction = await connection.begin()
    except BaseException:
        if self.old_transaction_level:
            with contextlib.suppress(Exception):
                await connection.execution_options(isolation_level=self.old_transaction_level)
            self.old_transaction_level = ""
        raise


def _configured_isolation_level(self: SQLAlchemyTransaction, is_root: bool, **extra_options: Any) -> str | None:
    return self.default_isolation_level  # type: ignore[attr-defined]


def set_default_isolation_level(level: str) -> None:
    """Set the isolation level every transaction starts with, process-wide.

    databasez hard-codes ``SERIALIZABLE`` as its default, so every concurrent
    read-modify-write touching the same rows becomes a 40001 that the caller
    has to replay, and a replay costs whatever the whole callable costs. That
    applies to a plain ``model.save()`` too, not only to the transactions
    opened through :func:`with_transaction`: those are the ones nothing can
    retry. ``READ COMMITTED`` makes the second writer wait for the first to
    commit instead of aborting; a unit that genuinely needs SSI asks for it per
    transaction through ``isolation_level=``.

    Call it once at application setup. It patches the backend class in place
    rather than swapping it: databasez resolves that class by name from its own
    module and may already hold a reference by the time settings are read.
    """
    level = level.upper()

    if level not in _ISOLATION_LEVELS:
        raise ValueError(f"Invalid isolation level: {level!r}")

    SQLAlchemyTransaction.default_isolation_level = level  # type: ignore[attr-defined]
    SQLAlchemyTransaction.get_default_transaction_isolation_level = _configured_isolation_level  # type: ignore[method-assign]
    SQLAlchemyTransaction.start = _start_without_isolation_shortcut  # type: ignore[method-assign]


def defer_after_commit(callback: Callable[[], Any], key: Hashable | None = None) -> None:
    """Run ``callback`` once the enclosing retried transaction has committed.

    Inside :func:`with_transaction` / :func:`transaction`, the callback is
    queued on the current attempt and executed only after the outermost
    transaction commits; a rollback or a serialization replay discards the
    attempt's queue, so side effects never fire for attempts that did not
    commit. Outside any retried transaction it runs immediately.

    A ``key`` the attempt already queued is not queued again: a side effect
    that several writes of one transaction ask for runs once.

    The callback must be synchronous — typically it schedules background work
    (push, notifications). Its exceptions are logged, never propagated.
    """
    queue = _after_commit_callbacks.get()
    if queue is None:
        _run_after_commit_callback(callback)
        return
    keys = _after_commit_keys.get()
    if key is not None and keys is not None:
        if key in keys:
            return
        keys.add(key)
    queue.append(callback)


def run_after_rollback(op: Callable[[], Awaitable[Any]], label: str) -> None:
    """Run ``op`` once the enclosing retried transaction is rolled back for good, for what a refusal must keep that
    the rollback would take back (the empty record of a refused file). A replay or a commit drops it, and its failure
    is logged without masking the error that rolled the transaction back. Outside any retried transaction nothing is
    rolled back: it runs as a signal side effect."""
    queue = _after_rollback_ops.get()

    if queue is None:
        run_signal_side_effect(op, label)
        return

    queue.append((op, label))


def _run_after_commit_callback(callback: Callable[[], Any]) -> None:
    try:
        callback()
    except Exception:
        logger.exception("after-commit callback failed")


# Driver/dialect message fragments identifying a dead or dropped connection.
# Used as fallback when SQLAlchemy didn't set `connection_invalidated` (e.g.
# errors raised while *starting* a transaction on a stale pooled connection).
_DISCONNECT_MARKERS = (
    "connection was closed",
    "connection is closed",
    "connection does not exist",
    "connection reset",
    "server closed the connection",
    "connection refused",
)


def is_disconnect_error(exc: BaseException) -> bool:
    """Return True for errors caused by a dead/dropped database connection.

    Retrying after a disconnect does acquire a fresh connection: databasez
    discards its per-task Connection wrapper once fully released, and
    SQLAlchemy invalidates the pool generation when a dialect-recognized
    disconnect occurs.

    CAUTION — unlike a serialization failure (whose transaction is guaranteed
    rolled back), a disconnect during COMMIT is ambiguous: the transaction may
    have been applied. Only replay operations that are idempotent (e.g.
    state-guarded UPDATEs, DELETE by id); never use it to retry non-idempotent
    inserts without a unique constraint.
    """
    if getattr(exc, "connection_invalidated", False):
        return True
    orig = getattr(exc, "orig", None)
    text = f"{exc} {orig}".lower()
    return any(marker in text for marker in _DISCONNECT_MARKERS)


def is_desynchronized_connection_error(exc: BaseException | None) -> bool:
    """Return True when the driver reports a connection still caught in an
    earlier operation ("another operation is in progress"): a statement left
    half done, by a plan a migration invalidated or a cancelled request, has the
    connection answer every later statement with the same error.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, InternalClientError) or (
            isinstance(exc, InterfaceError) and "another operation is in progress" in str(exc)
        ):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def invalidate_desynchronized_connection(context: ExceptionContext) -> None:
    """Have the pool discard a desynchronized connection, and it alone, instead
    of handing it to the next request: the database itself is fine."""
    if is_desynchronized_connection_error(context.original_exception):
        context.is_disconnect = True
        context.invalidate_pool_on_disconnect = False


def register_connection_invalidation() -> None:
    if not event.contains(Engine, "handle_error", invalidate_desynchronized_connection):
        event.listen(Engine, "handle_error", invalidate_desynchronized_connection)


def is_stale_plan_error(exc: BaseException) -> bool:
    """Return True when PostgreSQL refused a prepared statement whose result
    type a migration changed ("cached plan must not change result type").

    Every process still serving while the migration runs meets it, once per
    statement it had prepared. The statement ran nothing, and the dialect drops
    its prepared statements as the error comes up: run again, it is prepared
    against the new schema.
    """
    return isinstance(getattr(getattr(exc, "orig", None), "__cause__", None), InvalidCachedStatementError)


_vendor_execute_raw = SQLAlchemyConnection.execute_raw


async def _execute_raw_replaying_stale_plan(self: SQLAlchemyConnection, stmt: Any, value: Any = None) -> Any:
    """databasez's ``execute_raw``, run once more on a stale plan outside a
    transaction, as asyncpg does for its own queries but not for the statements
    SQLAlchemy prepares. Inside a transaction the error aborted it: the
    replay is :func:`with_transaction`'s, on the whole unit."""
    try:
        return await _vendor_execute_raw(self, stmt, value)
    except DBAPIError as e:
        if not is_stale_plan_error(e):
            raise

        raw = await self.get_raw_connection()

        if raw.driver_connection.is_in_transaction():
            raise

        return await _vendor_execute_raw(self, stmt, value)


def register_stale_plan_replay() -> None:
    SQLAlchemyConnection.execute_raw = _execute_raw_replaying_stale_plan  # type: ignore[method-assign]


def is_serialization_error(exc: BaseException) -> bool:
    """Return True for transient Postgres serialization/deadlock errors.

    These carry SQLSTATE 40001/40P01, and Postgres's own hint says they
    "might succeed if retried" — but only when the entire read-modify-write
    unit is replayed so that reads observe fresh data. Retrying just the
    failing statement reissues stale values and silently defeats SERIALIZABLE.
    """
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate in _RETRYABLE_SQLSTATES:
        return True
    # Fallback on the message when the driver doesn't surface a sqlstate.
    text = f"{exc} {orig}".lower()
    return "could not serialize access" in text or "deadlock detected" in text


# The fastedgy context (user, workspace, workspace_user, ...) lives on
# request.state and is NOT rolled back with the transaction: a workspace set
# during an attempt leaks into its replay, where the workspaceable save hook
# forces it — pointing new rows at a workspace whose INSERT was rolled back
# (FK violation). Each replay therefore restarts from the pre-transaction
# context state.
def _snapshot_request_state() -> dict[str, Any] | None:
    from fastedgy import context

    request = context.get_request()
    return dict(request.state._state) if request is not None else None


def _restore_request_state(snapshot: dict[str, Any] | None) -> None:
    from fastedgy import context

    if snapshot is None:
        return
    request = context.get_request()
    if request is None:
        return
    request.state._state.clear()
    request.state._state.update(snapshot)


async def with_transaction(
    factory: Callable[[], Awaitable[T]],
    *,
    retries: int = 3,
    base_delay: float = 0.05,
    isolation_level: str | None = None,
) -> T:
    """Run ``factory()`` inside a database transaction, replaying it on conflict.

    On a transient serialization/deadlock conflict (SQLSTATE 40001/40P01), or a
    plan a migration made stale (:func:`is_stale_plan_error`), the
    **whole callable is replayed** in a fresh transaction (up to ``retries``
    extra attempts, exponential backoff + jitter). Replaying the entire callable
    — not just the failing statement — is what makes the retry correct: every
    read it performs is re-executed against fresh data, so the retry boundary is
    the full read-modify-write unit, the only place a serialization failure can
    be retried without reintroducing lost updates.

    The fastedgy request context (``request.state``: user, workspace,
    workspace_user, ...) is restored to its pre-transaction snapshot before
    each replay, so context mutations made by a rolled-back attempt never leak
    into the next one. Mutations of the committed attempt are kept. Python
    objects mutated by the factory are NOT restored — rebuild them inside the
    factory, like the data it reads.

    This is the callable form shared by the :func:`transaction` decorator; use
    it to scope the retry precisely around a block — typically the DB
    read-modify-write of a task whose expensive/external work must stay out of
    the replayed region.

    Args:
        factory: A zero-arg async callable holding the read-modify-write. It is
            re-invoked on each attempt, so keep non-database side effects (HTTP,
            push, payment captures, ...) OUTSIDE it — they would otherwise be
            repeated on every retry.
        retries: Extra attempts after the first (total tries = ``retries + 1``).
        base_delay: Base backoff in seconds (exponential, with jitter).
        isolation_level: Optional Postgres isolation level for the transaction
            (e.g. ``"SERIALIZABLE"`` to get SSI on a unit that needs it).
            Defaults to the process-wide level set by
            :func:`set_default_isolation_level` from the
            ``database_isolation_level`` setting. Ignored
            for a nested call — a savepoint inherits the outer level. Applied
            via ``SET TRANSACTION`` as the first statement of the transaction:
            databasez's own ``transaction(isolation_level=...)`` yields a
            phantom transaction with the asyncpg dialect (statements autocommit
            individually and nested savepoints fail) — never use it.

    Example:
        async def _persist():
            spot = await Spot.query.get_or_none(id=spot_id)  # re-read on retry
            if not spot or spot.position is not None:
                return
            spot.position = (lat, lng)
            await spot.save()

        await with_transaction(_persist)
    """
    db = get_service(Registry).database

    if isolation_level is not None:
        isolation_level = isolation_level.upper()
        if isolation_level not in _ISOLATION_LEVELS:
            raise ValueError(f"Invalid isolation level: {isolation_level!r}")

    # Nested call → savepoint only. A serialization failure poisons the whole
    # transaction, so retrying here is futile; let the outermost call replay.
    if _in_retrying_transaction.get():
        async with db.transaction():
            return await factory()

    token = _in_retrying_transaction.set(True)
    request_state = _snapshot_request_state()
    rolled_back: list[tuple[Callable[[], Awaitable[Any]], str]] = []
    try:
        for attempt in range(retries + 1):
            try:
                tx = db.transaction()
                callbacks_token = _after_commit_callbacks.set([])
                keys_token = _after_commit_keys.set(set())
                rollback_token = _after_rollback_ops.set([])
                try:
                    async with tx:
                        if isolation_level is not None:
                            await db.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation_level}")
                        result = await factory()
                    for callback in _after_commit_callbacks.get() or []:
                        _run_after_commit_callback(callback)
                    return result
                except Exception:
                    rolled_back = _after_rollback_ops.get() or []
                    raise
                finally:
                    _after_rollback_ops.reset(rollback_token)
                    _after_commit_keys.reset(keys_token)
                    _after_commit_callbacks.reset(callbacks_token)
            except DBAPIError as e:
                if attempt == retries or not (is_serialization_error(e) or is_stale_plan_error(e)):
                    raise
                rolled_back = []
                _restore_request_state(request_state)
                delay = base_delay * (2**attempt) + random.uniform(0, base_delay)
                logger.debug(
                    "Serialization conflict in %s, retry %d/%d in %.3fs",
                    getattr(factory, "__qualname__", factory),
                    attempt + 1,
                    retries,
                    delay,
                )
                await asyncio.sleep(delay)
    finally:
        _in_retrying_transaction.reset(token)

        for op, label in rolled_back:
            try:
                await retry_on_serialization(op)
            except Exception as e:
                logger.error(f"{label}: {e}")
    # The loop above always returns or raises.
    raise AssertionError("unreachable")  # pragma: no cover


async def retry_on_serialization(
    op: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.1,
    retry_on_disconnect: bool = False,
) -> T:
    """Replay an idempotent operation on serialization conflicts (40001/40P01)
    WITHOUT wrapping it in a transaction.

    Companion to :func:`with_transaction` for operations that manage their own
    transactions or catch integrity errors internally (e.g. an idempotent
    upsert handling its unique-race with a caught IntegrityError): wrapping
    those in an outer transaction would leave it poisoned after the internally
    caught error. The op must be idempotent or refetch its own data — exactly
    like a :func:`with_transaction` factory.

    Args:
        retry_on_disconnect: Also replay on a dropped/dead connection
            (see :func:`is_disconnect_error`). OFF by default because a
            disconnect during COMMIT is ambiguous (the write may have landed);
            only enable it when ``op`` is idempotent — e.g. a single-row
            state-overwrite UPDATE/DELETE by id — so a replay on a fresh
            connection is safe.
    """
    from sqlalchemy.exc import DBAPIError

    for attempt in range(max_attempts):
        try:
            return await op()
        except DBAPIError as e:
            retryable = (
                is_serialization_error(e) or is_stale_plan_error(e) or (retry_on_disconnect and is_disconnect_error(e))
            )
            if not retryable or attempt == max_attempts - 1:
                raise
            delay = base_delay * (2**attempt) + random.uniform(0, base_delay)
            logger.debug(
                "Transient DB error in %s, retry %d/%d in %.3fs",
                getattr(op, "__qualname__", op),
                attempt + 1,
                max_attempts,
                delay,
            )
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


@overload
def transaction(
    func: Callable[..., Coroutine[Any, Any, T]],
) -> Callable[..., Coroutine[Any, Any, T]]: ...


@overload
def transaction(
    *,
    retries: int = ...,
    base_delay: float = ...,
    isolation_level: str | None = ...,
) -> Callable[[Callable[..., Coroutine[Any, Any, T]]], Callable[..., Coroutine[Any, Any, T]]]: ...


def transaction(
    func: Callable[..., Coroutine[Any, Any, T]] | None = None,
    *,
    retries: int = 3,
    base_delay: float = 0.05,
    isolation_level: str | None = None,
) -> Any:
    """
    Decorator to wrap an async function in a database transaction.

    The transaction will:
    - COMMIT if the function completes successfully
    - ROLLBACK if an exception is raised

    On a transient serialization/deadlock conflict the whole decorated function
    is replayed (see :func:`with_transaction`, of which this is the decorator
    sugar). Use it for functions whose body is the read-modify-write unit
    (most API actions, pure-DB tasks). For functions that perform expensive or
    external work before their write, prefer calling :func:`with_transaction`
    around just the write so that work is not replayed.

    Caveat: non-database side effects inside the function are repeated on each
    retry. Nested ``@transaction`` calls run as a single savepoint within the
    outermost transaction; only that outermost one owns the retry loop.

    Examples:
        @transaction
        async def patch_item_action(request, model_cls, item_id, item_data):
            item = await model_cls.query.get(id=item_id)   # re-read on retry
            item.name = item_data.name
            await item.save()
            return item

        @transaction(retries=5, isolation_level="READ COMMITTED")
        async def heavy_contended_update(...):
            ...
    """

    def decorator(
        fn: Callable[..., Coroutine[Any, Any, T]],
    ) -> Callable[..., Coroutine[Any, Any, T]]:
        @wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            return await with_transaction(
                lambda: fn(*args, **kwargs),
                retries=retries,
                base_delay=base_delay,
                isolation_level=isolation_level,
            )

        return wrapper

    # Support both @transaction and @transaction(retries=..., isolation_level=...)
    return decorator(func) if func is not None else decorator


__all__ = [
    "invalidate_desynchronized_connection",
    "is_desynchronized_connection_error",
    "is_disconnect_error",
    "is_serialization_error",
    "is_stale_plan_error",
    "register_connection_invalidation",
    "register_stale_plan_replay",
    "retry_on_serialization",
    "track_side_effect",
    "transaction",
    "with_transaction",
]

_side_effect_tasks: set[asyncio.Task] = set()


def run_signal_side_effect(op: Callable[[], Awaitable[Any]], label: str, key: Hashable | None = None) -> None:
    """Schedule a non-critical signal side effect after the enclosing
    transaction commits.

    Running it inside the transaction poisons it on failure and puts the side
    effect's tables in the request's serialization footprint; post-commit it
    runs in its own context: serialization conflicts are replayed, an entity
    deleted in the meantime is an expected skip (the deletion signals own the
    remote cleanup), and real failures are logged without breaking the
    request. Nothing fires for an attempt that rolled back.
    """
    from fastedgy.orm.exceptions import ObjectNotFound

    def _spawn() -> None:
        async def _run() -> None:
            try:
                await retry_on_serialization(op)
            except ObjectNotFound:
                logger.info(f"{label}: entity deleted before the side effect ran, skipping")
            except asyncio.CancelledError:
                # The shutdown drain cancelled us mid-flight: nothing to log
                # beyond the drain's own summary.
                raise
            except Exception as e:
                logger.error(f"{label}: {e}")

        track_side_effect(asyncio.get_running_loop().create_task(_run()))

    defer_after_commit(_spawn, key)


def track_side_effect(task: asyncio.Task) -> None:
    _side_effect_tasks.add(task)
    task.add_done_callback(_side_effect_tasks.discard)


async def drain_signal_side_effects(timeout: float = 5.0) -> None:
    """Let in-flight deferred side effects finish before the engines dispose.

    They are free-floating asyncio tasks holding pooled connections: torn
    down with the process, SQLAlchemy's GC logs "non-checked-in connection"
    errors during shutdown. Short writes get a grace to complete; stragglers
    are cancelled.
    """
    tasks = [t for t in _side_effect_tasks if not t.done()]
    if not tasks:
        return

    _, pending = await asyncio.wait(tasks, timeout=timeout)
    if not pending:
        return

    for task in pending:
        task.cancel()
    await asyncio.wait(pending, timeout=2)
    logger.warning(f"Cancelled {len(pending)} signal side effect(s) still running at shutdown")
