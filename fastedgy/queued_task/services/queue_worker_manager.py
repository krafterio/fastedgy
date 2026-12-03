# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio
import json
import logging
import signal
import socket
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from fastedgy import context
from fastedgy.dependencies import Inject, get_service
from fastedgy.orm import Database, Registry, with_transaction
from fastedgy.queued_task.config import QueuedTaskConfig
from fastedgy.queued_task.models.queued_task import QueuedTaskState
from fastedgy.queued_task.scheduler.cron_scheduler import CronScheduler
from fastedgy.queued_task.services.worker_pool import WorkerPool
from fastedgy.queued_task.services.worker_process import STATUS_INTERRUPTED, STATUS_WORKER_DIED

if TYPE_CHECKING:
    from fastedgy.models.queued_task import BaseQueuedTask as QueuedTask
    from fastedgy.models.queued_task_worker import (
        BaseQueuedTaskWorker as QueuedTaskWorker,
    )


logger = logging.getLogger("queued_task.manager")

# Wall clock, not an attempt count: a single connect attempt can hold for the
# driver's own connect timeout, so counting attempts bounds nothing. Kept well
# under the healthcheck's staleness window (90s) even though the wait touches
# the liveness file, and short enough that a database that is down for real
# still falls through to the container restart, where the entrypoint waits it out.
BOOT_DB_RETRY_BUDGET = 60.0
BOOT_DB_RETRY_DELAY = 3.0


class QueueWorkerManager:
    """
    Main manager for the queue worker system

    Handles:
    - PostgreSQL NOTIFY/LISTEN for instant reactivity
    - Fallback polling for robustness
    - Worker pool management
    - Task distribution
    """

    def __init__(
        self,
        workers: int | None = None,
        concurrency: int | None = None,
        server_name: str | None = None,
        registry: Registry = Inject(Registry),
        config: QueuedTaskConfig = Inject(QueuedTaskConfig),
        database: Database = Inject(Database),
    ):
        self.registry = registry
        self.config = config
        self.database = database
        self.workers = max(workers or self.config.workers, 1)
        self.concurrency = max(concurrency or self.config.concurrency, 1)
        self.server_name = server_name or socket.gethostname()
        self.worker_pool = WorkerPool(self.workers, self.concurrency)
        self.is_running = False
        # Seconds given to in-flight task coroutines to unwind after cancel
        # on a graceful stop, before the SQL safety-net force-marks them. Kept
        # well under the container stop_grace_period (45s in the prod compose).
        self._shutdown_cancel_grace = 10.0
        self.worker_pool.shutdown_grace = self._shutdown_cancel_grace
        self.manager_tasks: list[asyncio.Task] = []
        self.worker_status_record: "QueuedTaskWorker | None" = None
        self.cron_scheduler: CronScheduler | None = None
        self.shutdown_event = asyncio.Event()
        self._last_retention_purge: float | None = None
        # Per-channel running counts on THIS container (channel capacities are
        # per manager, not cluster-wide). Guarded by _claim_lock on the
        # increment side: the saturation check and the claim must be atomic,
        # or concurrent _process_pending_tasks runs would overshoot the caps.
        self._channel_running: Counter[str] = Counter()
        self._claim_lock = asyncio.Lock()
        # Strong refs to the fire-and-forget processing tasks spawned from
        # on_notify. The event loop only weak-refs tasks, so without this set a
        # task could be garbage-collected mid-flight while holding a pooled DB
        # connection (the original GC "non-checked-in connection" leak). Each
        # task removes itself via add_done_callback when it finishes.
        self._notify_tasks: set[asyncio.Task] = set()
        # Strong refs to the in-flight task EXECUTION coroutines (run_task).
        # These are the only handle on running tasks: without it stop_workers
        # had no way to actually cancel them, so a graceful shutdown forced the
        # DB row to 'stopped' while the Python body kept running to the end
        # (async) or burned stop_grace_period in shutdown_default_executor
        # (sync). Cancelling these on stop makes the graceful path honest —
        # run_task's CancelledError handler marks the row 'stopped' itself.
        self._execution_tasks: set[asyncio.Task] = set()

        # Statistics
        self.stats = {
            "started_at": None,
            "tasks_processed": 0,
            "tasks_failed": 0,
            "notifications_received": 0,
            "polling_cycles": 0,
        }

    @property
    def max_slots(self) -> int:
        return self.workers * self.concurrency

    async def start_workers(
        self,
        workers: int | None = None,
        no_scheduler: bool = False,
        concurrency: int | None = None,
    ) -> None:
        """
        Start the worker manager system

        Args:
            workers: Override the worker process count for this session
            no_scheduler: Disable the cron scheduler
            concurrency: Override the per-worker task concurrency
        """
        if self.is_running:
            logger.warning("Worker manager is already running")
            return

        self._configure_logging()

        if workers:
            self.workers = max(workers, 1)
            self.worker_pool.workers = self.workers

        if concurrency:
            self.concurrency = max(concurrency, 1)
            self.worker_pool.concurrency = self.concurrency

        self.is_running = True
        self.stats["started_at"] = datetime.now(context.get_timezone())

        # Install signal handlers FIRST: the whole boot phase (db init,
        # registry, recovery) would otherwise be deaf to SIGTERM — a redeploy
        # landing in that window would burn the full stop_grace_period and
        # end in a non-graceful kill.
        self._setup_signal_handlers()

        logger.info(
            f"Starting QueueWorkerManager with {self.workers} worker(s) running up to {self.concurrency} task(s) each"
        )

        # Initialize database triggers and functions
        try:
            await self._init_db_with_retry()
        except Exception as e:
            self.is_running = False
            logger.error(f"Failed to initialize database, aborting worker startup: {e}")
            raise RuntimeError(f"Queue system initialization failed: {e}")

        # Initialize dedicated manager registry for queue operations
        # (separate DB connection to avoid transaction conflicts)
        try:
            await self.config.init_manager_registry()
            logger.info("Manager registry initialized with dedicated database connection")
        except Exception as e:
            self.is_running = False
            logger.error(f"Failed to initialize manager registry: {e}")
            raise RuntimeError(f"Manager registry initialization failed: {e}")

        # Register this server in the database
        try:
            await self._register_server()
        except Exception:
            # The dedicated manager pool is already connected: close it before
            # propagating, otherwise a failed startup leaks the pool for the
            # lifetime of the process embedding the manager.
            self.is_running = False
            try:
                await self.config.close_manager_registry()
            except Exception as close_err:
                logger.error(f"Error closing manager registry after failed startup: {close_err}")
            raise

        await self.worker_pool.start()

        # Liveness signal available as early as possible for healthchecks
        self._touch_health_file()

        # Recover tasks orphaned in 'doing' by a previous non-graceful shutdown
        try:
            await self._recover_orphaned_doing_tasks()
        except Exception as e:
            logger.error(f"Orphaned 'doing' tasks recovery failed: {e}")

        # Start all manager tasks
        self.manager_tasks = [
            asyncio.create_task(self._notification_listener(), name="notification_listener"),
            asyncio.create_task(self._fallback_polling(), name="fallback_polling"),
            asyncio.create_task(self._maintenance_loop(), name="maintenance_loop"),
            asyncio.create_task(self._heartbeat_task(), name="heartbeat_task"),
        ]

        # Conditionally start CronScheduler
        if not no_scheduler:
            self.cron_scheduler = CronScheduler()
            self.manager_tasks.append(asyncio.create_task(self.cron_scheduler.run(), name="cron_scheduler"))
        else:
            logger.info("CronScheduler disabled (--no-scheduler)")

        logger.info("QueueWorkerManager started successfully")

        # Wait for shutdown signal or task completion
        try:
            # Kickstart: process pending tasks immediately on startup
            try:
                await self._process_pending_tasks()
            except Exception as e:
                logger.error(f"Initial pending tasks processing failed: {e}")

            # Wait for either all manager tasks to complete or shutdown signal
            done, pending = await asyncio.wait(
                self.manager_tasks + [asyncio.create_task(self.shutdown_event.wait(), name="shutdown_event_wait")],
                return_when=asyncio.FIRST_COMPLETED,
            )

            # Log why we are waking up: outside of a shutdown request, the
            # only way to get here is a manager task that died or completed
            # unexpectedly — without this, the cause of a full manager stop
            # is never logged (and asyncio later emits a detached "Task
            # exception was never retrieved").
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    logger.error(
                        f"Manager task '{task.get_name()}' died unexpectedly, shutting down manager: {exc!r}",
                        exc_info=exc,
                    )
                elif not self.shutdown_event.is_set():
                    logger.error(f"Manager task '{task.get_name()}' completed unexpectedly, shutting down manager")

            # Cancel pending tasks
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        except asyncio.CancelledError:
            logger.info("Worker manager tasks cancelled")
        finally:
            # Ensure clean shutdown
            if self.is_running:
                await self.stop_workers()

    async def stop_workers(self) -> None:
        """Stop the worker manager system"""
        if not self.is_running:
            return

        logger.info("Stopping QueueWorkerManager...")
        self.is_running = False

        # Stop CronScheduler if running
        if self.cron_scheduler:
            self.cron_scheduler.stop()
            self.cron_scheduler = None

        # Snapshot before the pool tears down: the SQL net below needs these.
        in_flight_tasks = [worker.current_task for worker in self.worker_pool.get_busy_workers() if worker.current_task]

        # Workers first: only they can cancel the task coroutines, whose
        # CancelledError handler marks each row 'stopped' (resume_requested).
        await self.worker_pool.shutdown()

        running = [t for t in self._execution_tasks if not t.done()]
        if running:
            logger.info(f"Cancelling {len(running)} in-flight task(s) for graceful shutdown")
            for t in running:
                t.cancel()
            try:
                await asyncio.wait(running, timeout=self._shutdown_cancel_grace)
            except Exception:
                pass

        # Mark any still-'doing' rows as stopped before pool shutdown (safety
        # net for tasks whose own CancelledError handler did not get to write —
        # cancellation grace exceeded, sync zombie, write failure). The
        # resume_requested flag distinguishes a process shutdown (deploy /
        # restart → resume on the next boot) from a deliberate per-task stop
        # (QueuedTaskRef.stop → stays terminal), see _reap_stale_tasks.
        for in_flight in in_flight_tasks:
            try:
                from sqlalchemy import text

                sql = text(
                    "UPDATE queued_tasks SET state = 'stopped'::queuedtaskstate, "
                    "resume_requested = TRUE, "
                    "date_stopped = NOW(), date_ended = NOW(), "
                    "execution_time = EXTRACT(EPOCH FROM (NOW() - COALESCE(date_started, NOW()))), "
                    "updated_at = NOW() "
                    "WHERE id = :id AND state = 'doing'::queuedtaskstate"
                )
                await self._bounded_stop_write(
                    self.database.execute(sql.bindparams(id=in_flight.id)),
                    f"mark task {in_flight.id} stopped",
                )
                logger.info(f"Marked task {in_flight.id} as stopped (graceful shutdown)")
            except Exception as e:
                logger.error(f"Failed to mark task {in_flight.id} as stopped: {e}")

        # Cancel all manager tasks
        for task in self.manager_tasks:
            task.cancel()

        # Fast wait with timeout to avoid long shutdown delays
        if self.manager_tasks:
            try:
                await asyncio.wait(self.manager_tasks, timeout=2)
            except Exception:
                pass

        # Mark server as stopped in database
        await self._unregister_server()

        # Pending DB log writes are free-floating tasks holding pooled
        # connections: drain them before the registries close, or SQLAlchemy's
        # GC reports non-checked-in connections at every stop.
        from fastedgy.queued_task.logging import QueuedTaskLogger

        try:
            await QueuedTaskLogger.drain_pending_db_logs()
        except Exception as e:
            logger.error(f"Error draining pending DB logs: {e}")

        # Close manager registry database connection (bounded: the config's
        # try/finally resets its refs even when the disconnect is abandoned)
        try:
            await self._bounded_stop_write(self.config.close_manager_registry(), "close manager registry")
            logger.debug("Manager registry closed")
        except Exception as e:
            logger.error(f"Error closing manager registry: {e}")

        self.manager_tasks.clear()
        logger.info("QueueWorkerManager stopped")

        # Reduce noisy SQLAlchemy termination logs during engine dispose —
        # the deliberately-abandoned case only (a task body swallowing
        # cancellation past the shutdown grace). "sqlalchemy.pool" is the
        # parent of the pool.impl.* loggers that actually emit the GC and
        # termination messages ("sqlalchemy.pool.base" was a sibling miss).
        try:
            logging.getLogger("sqlalchemy.pool").setLevel(logging.CRITICAL)
            logging.getLogger("sqlalchemy.dialects.postgresql.asyncpg").setLevel(logging.CRITICAL)
        except Exception:
            pass

    def _configure_logging(self) -> None:
        """Configure logging levels for queued task loggers."""
        from fastedgy.config import BaseSettings
        from fastedgy.queued_task.logging import configure_queued_task_logging

        configure_queued_task_logging(get_service(BaseSettings))

    async def _notification_listener(self) -> None:
        """Listen for PostgreSQL notifications and trigger processing outside the LISTEN connection.

        Uses the raw asyncpg connection add_listener API so that the LISTEN
        connection stays dedicated and task processing runs on separate pooled
        connections.

        The connection is health-checked periodically and re-established with
        exponential backoff when it dies (PostgreSQL restart, failover, idle
        network cut): a dead LISTEN connection raises nothing by itself, so
        without this the listener would silently stop receiving NOTIFY for the
        rest of the process lifetime, leaving only the fallback polling.
        """
        if not self.config.use_postgresql_notify:
            logger.info("PostgreSQL NOTIFY/LISTEN disabled in config")
            # Don't return: start_workers awaits the manager tasks with
            # FIRST_COMPLETED, so completing here would shut down the whole
            # manager right after startup. Park until shutdown instead.
            await self.shutdown_event.wait()
            return

        channel = self.config.notify_channel
        logger.info(f"Starting PostgreSQL notification listener on channel '{channel}'")

        def on_notify(connection, pid, ch, payload):
            self._on_notification(payload)

        backoff = 1.0
        while not self.shutdown_event.is_set():
            pg_conn = None
            try:
                pg_conn = await self._create_listen_connection()
                await pg_conn.add_listener(channel, on_notify)
                backoff = 1.0  # reset after a successful (re)registration
                logger.info(f"Notification listener registered on channel '{channel}'")

                # Wait for shutdown, waking up periodically to verify the
                # LISTEN connection is still alive (no busy-wait).
                while not self.shutdown_event.is_set():
                    try:
                        await asyncio.wait_for(self.shutdown_event.wait(), timeout=5.0)
                    except TimeoutError:
                        pass
                    if self.shutdown_event.is_set():
                        break
                    if pg_conn.is_closed():
                        raise ConnectionError("LISTEN connection closed by the server")
                    # Active probe: is_closed() only learns about a death via
                    # a TCP event — a half-open connection (idle NAT/firewall
                    # cut, partition without RST) stays "open" for hours and
                    # silently loses every NOTIFY. The round-trip also acts
                    # as a keepalive against idle cuts.
                    try:
                        await asyncio.wait_for(pg_conn.execute("SELECT 1"), timeout=5.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception as probe_err:
                        raise ConnectionError(f"LISTEN connection unresponsive: {probe_err!r}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.shutdown_event.is_set():
                    break
                logger.error(f"Notification listener error: {e}")
                logger.info(
                    f"Re-establishing LISTEN connection in {backoff:.0f}s "
                    f"(fallback polling keeps the queue running meanwhile)"
                )
                try:
                    await asyncio.wait_for(self.shutdown_event.wait(), timeout=backoff)
                    break  # shutdown requested during backoff
                except TimeoutError:
                    pass
                backoff = min(backoff * 2, 60.0)
            finally:
                if pg_conn is not None:
                    try:
                        # Immediate, non-awaiting close: safe under
                        # cancellation, nothing in-flight to flush on a
                        # LISTEN-only connection.
                        pg_conn.terminate()
                    except Exception:
                        pass

    def _on_notification(self, payload: str) -> None:
        try:
            info = _notification(payload)

            # A run stopped or cancelled from outside: the worker holding
            # it, in this process or another one, cancels it.
            if info.get("interrupt"):
                task_id = info.get("task_id")

                if isinstance(task_id, int) and self.worker_pool.interrupt(task_id):
                    logger.info(f"Interrupting task {task_id}, {info.get('state')} while running")

                return

            # Schedule processing immediately outside of the LISTEN connection.
            # Keep a strong ref until completion so the task (and the pooled
            # connection it checks out) is never garbage-collected mid-flight.
            proc_task = asyncio.create_task(self._process_pending_tasks())
            self._notify_tasks.add(proc_task)
            proc_task.add_done_callback(self._notify_tasks.discard)
        except Exception as cb_err:
            logger.error(f"Notification callback error: {cb_err}")

    async def _create_listen_connection(self) -> Any:
        """Open a dedicated raw asyncpg connection for LISTEN/NOTIFY.

        Deliberately NOT taken from the pool: LISTEN needs a persistent
        connection held for the whole process lifetime (holding a pooled
        one forever just shrinks the pool), and a dead pooled connection
        cannot be replaced from the same asyncio task — databasez caches
        the Connection per task, so re-acquiring returns the same closed
        object. A direct connection gives the reconnection loop full
        lifecycle control.
        """
        import asyncpg

        url = str(self.database.url)
        scheme, rest = url.split("://", 1)
        dsn = f"{scheme.split('+')[0]}://{rest}"
        return await asyncpg.connect(dsn)

    async def _handle_notification(self, task_info: dict[str, Any]) -> None:
        """
        Handle notification of new task

        Args:
            task_info: Task information dictionary
        """
        try:
            self.stats["notifications_received"] += 1

            task_id = task_info.get("task_id")
            logger.debug(f"📨 Processing notification for task {task_id}")

            # Process pending tasks immediately
            await self._process_pending_tasks()

        except Exception as e:
            logger.error(f"Error handling notification: {e}")

    async def _fallback_polling(self) -> None:
        """Fallback polling to ensure no tasks are missed"""
        logger.info(f"Starting fallback polling every {self.config.fallback_polling_interval}s")

        while self.is_running:
            try:
                # Small initial delay to interleave with startup kickstart
                await asyncio.sleep(self.config.fallback_polling_interval)

                if self.is_running:
                    self.stats["polling_cycles"] += 1
                    await self._process_pending_tasks()

            except Exception as e:
                logger.error(f"Fallback polling error: {e}")

    async def _maintenance_loop(self) -> None:
        """Periodic stale-task reaping, auto-remove sweep and retention purge"""
        while self.is_running:
            try:
                await asyncio.sleep(60)  # Check every minute

                if self.is_running:
                    stats = await self.get_stats()
                    logger.debug(f"Worker stats: {stats['worker_pool']}")
                    await self._reap_stale_tasks()
                    await self._sweep_auto_removable_tasks()
                    await self._purge_expired_tasks()

            except Exception as e:
                logger.error(f"Cleanup task error: {e}")

    async def _process_pending_tasks(self) -> None:
        """Process pending tasks using atomic claim to avoid concurrency conflicts"""
        try:
            while self.is_running:
                # Acquire a worker first; if none, stop here
                worker = await self.worker_pool.get_available_worker()
                if worker is None:
                    logger.debug("No workers available, stop claiming for now")
                    break

                # Make sure the worker goes back to the pool on every path
                # where the execution task is not started (no ready task,
                # claim failure, cancellation): an escaping exception here
                # would otherwise leak the busy slot forever.
                started = False
                try:
                    # Atomically claim the next ready task
                    task = await self._claim_next_ready_task()
                    if task is None:
                        # Nothing to process - return worker to idle and stop
                        break

                    # Shutdown began while the claim was in flight: launching
                    # now would start an execution missed by the stop_workers
                    # 'stopped' snapshot and joined by nothing. Put the row
                    # back as if it had never been claimed.
                    if not self.is_running:
                        self._channel_release(task)
                        assert task.id is not None
                        await self._release_claimed_task(task.id)
                        break

                    # Start task execution in background
                    logger.debug(
                        f"Assigning claimed task {task.id} to worker {worker.worker_id} (parent: {task.parent_task.id if task.parent_task else 'None'})"
                    )
                    exec_task = asyncio.create_task(self._execute_task_with_worker(worker, task))
                    self._execution_tasks.add(exec_task)
                    exec_task.add_done_callback(self._execution_tasks.discard)
                    started = True
                finally:
                    if not started:
                        await self.worker_pool.return_worker(worker)

        except Exception as e:
            logger.error(f"Error processing pending tasks: {e}")

    async def _claim_next_ready_task(self) -> "QueuedTask | None":
        """Atomically claim the next ready task (state=enqueued and parent done) and mark it as doing.

        Uses SELECT .. FOR UPDATE SKIP LOCKED to avoid double-claim across
        workers/servers. Picks the highest-priority row (oldest first within
        equal priority) among the channels that still have a free slot on
        this container. Returns the claimed task model or None.

        The saturation check, the claim and the counter increment run under
        _claim_lock: _process_pending_tasks is fired concurrently from
        notifications, polling and task completions, and an unguarded
        check-then-claim would overshoot the channel capacities. The work
        held under the lock is BOUNDED (claim abandoned after 15s — same
        deliberate-abandon pattern as _bounded_stop_write): a hung claim on a
        black-holed connection must never hold the lock forever, or every
        subsequent _process_pending_tasks would park its acquired worker on
        the lock acquire and silently freeze the whole container. The model
        load happens outside the lock — the claim RETURNINGs the channel so
        the counter does not need the loaded model.
        """
        claimed_id: int | None = None
        claimed_channel = "default"
        try:
            async with self._claim_lock:
                # Channels that exhausted their per-container capacity (a
                # missing Counter key reads as 0 without inserting it).
                excluded_channels = [
                    name for name, capacity in self.config.channels.items() if self._channel_running[name] >= capacity
                ]

                from sqlalchemy import text

                sql = text(
                    "WITH next_task AS (\n"
                    "  SELECT qt.id\n"
                    "  FROM queued_tasks qt\n"
                    "  WHERE qt.state = 'enqueued'\n"
                    "    AND (qt.date_enqueued IS NULL OR qt.date_enqueued <= NOW())\n"
                    "    AND NOT (qt.channel = ANY(CAST(:excluded AS text[])))\n"
                    "    AND (\n"
                    "      qt.parent_task IS NULL\n"
                    "      OR EXISTS (\n"
                    "        SELECT 1 FROM queued_tasks p\n"
                    "        WHERE p.id = qt.parent_task AND p.state = 'done'\n"
                    "      )\n"
                    "    )\n"
                    "  ORDER BY qt.priority DESC, qt.date_enqueued\n"
                    "  FOR UPDATE SKIP LOCKED\n"
                    "  LIMIT 1\n"
                    ")\n"
                    "UPDATE queued_tasks t\n"
                    "SET state = 'doing'::queuedtaskstate, date_started = NOW(),\n"
                    "    claimed_by = :server_name\n"
                    "FROM next_task\n"
                    "WHERE t.id = next_task.id\n"
                    "RETURNING t.id, t.channel"
                )

                async def _do_claim():
                    # Short transaction with lower isolation to reduce conflicts
                    async with self.database.transaction(isolation_level="READ COMMITTED"):
                        return await self.database.fetch_one(
                            sql.bindparams(
                                server_name=self.server_name,
                                excluded=excluded_channels,
                            )
                        )

                claim_job = asyncio.create_task(_do_claim())
                _done, pending = await asyncio.wait({claim_job}, timeout=15)
                if pending:
                    # Deliberate abandon: cancel without awaiting (the rollback
                    # of a black-holed connection can itself hang). If the
                    # UPDATE actually committed server-side, the orphaned
                    # 'doing' row is recovered by the reaper (TaskReaped →
                    # auto-retry budget).
                    claim_job.cancel()
                    logger.error(
                        "Claim query did not complete within 15s — abandoning this claim round (polling will retry)"
                    )
                    return None
                row = claim_job.result()
                if not row:
                    return None

                try:
                    claimed_id = int(row[0])
                    claimed_channel = str(row[1] or "default")
                except Exception:
                    # Unparseable claim row: the DB row is 'doing' with no
                    # local execution — the reaper recovers it.
                    return None

                # Count the claim against its channel; every exit path of the
                # claimed task must release it (execution finally, shutdown
                # release, load-failure paths below).
                self._channel_running[claimed_channel] += 1
        except Exception as e:
            logger.error(f"Error claiming next ready task: {e}")
            return None

        # Load the task model instance OUTSIDE the lock — a slow load must not
        # block other claims. The claim transaction is already committed: if
        # this load fails, the row would stay 'doing' forever while the caller
        # treats None as "nothing to process" — release it back to 'enqueued'.
        QueuedTask = cast(type["QueuedTask"], self.registry.get_model("QueuedTask"))
        try:
            task = await QueuedTask.query.filter(QueuedTask.columns.id == claimed_id).get_or_none()
        except asyncio.CancelledError:
            # Cancellation between claim commit and model load (shutdown
            # teardown of a fire-and-forget _process_pending_tasks):
            # revert the row, shielded so a re-cancellation cannot
            # interrupt the UPDATE mid-flight.
            self._channel_release_name(claimed_channel)
            await asyncio.shield(self._release_claimed_task(claimed_id))
            raise
        except Exception as e:
            self._channel_release_name(claimed_channel)
            await self._release_claimed_task(claimed_id)
            logger.error(f"Error loading claimed task {claimed_id}: {e}")
            return None
        if task is None:
            # Row deleted between claim and load (concurrent cancel/remove)
            self._channel_release_name(claimed_channel)
            return None
        return task

    def _channel_release(self, task: "QueuedTask") -> None:
        """Give back the per-container channel slot taken by a claimed task."""
        self._channel_release_name(getattr(task, "channel", None) or "default")

    def _channel_release_name(self, channel: str) -> None:
        """Decrement the per-container running count of a channel.

        Counter ops are synchronous (no await between read and write), so no
        lock is needed on the decrement side. Keys are dropped at zero to
        keep the Counter bounded and never negative.
        """
        if self._channel_running[channel] <= 1:
            self._channel_running.pop(channel, None)
        else:
            self._channel_running[channel] -= 1

    async def _release_channel_when_thread_ends(self, finished: asyncio.Event, task: "QueuedTask") -> None:
        """Hold a timed-out sync task's channel slot until its thread ends.

        asyncio cannot kill the executor thread of a sync task that hit
        task_timeout: its body keeps running after the worker is freed.
        Releasing the channel slot at run_task return would let this very
        container claim another task of the same lane (including the 30s
        auto-retry of the SAME task) while the zombie thread still runs —
        breaking the per-container capacity promise exactly where it matters
        (rate-limit lanes of capacity 1). The worker slot, by contrast, is
        deliberately freed immediately (documented run_in_executor
        limitation).
        """
        await finished.wait()
        self._channel_release(task)
        logger.info(f"Channel slot of timed-out sync task {task.id} released (executor thread finished)")
        if self.is_running:
            proc_task = asyncio.create_task(self._process_pending_tasks())
            self._notify_tasks.add(proc_task)
            proc_task.add_done_callback(self._notify_tasks.discard)

    async def _release_claimed_task(self, task_id: int) -> None:
        """Best-effort revert of a freshly claimed task back to 'enqueued'.

        Used when the model load right after the claim commit fails: without
        this, the row would stay 'doing' forever (the claim SQL only targets
        'enqueued' and nothing else ever resets it). The state guard keeps the
        UPDATE a no-op if another path already finalized the task.
        """
        try:
            from sqlalchemy import text

            sql = text(
                "UPDATE queued_tasks SET state = 'enqueued'::queuedtaskstate, "
                "date_started = NULL, claimed_by = NULL, updated_at = NOW() "
                "WHERE id = :id AND state = 'doing'::queuedtaskstate"
            )
            await self.database.execute(sql.bindparams(id=task_id))
            logger.warning(f"Released claimed task {task_id} back to 'enqueued' after load failure")
        except Exception as release_err:
            logger.error(f"Failed to release claimed task {task_id}: {release_err}")

    async def _recover_orphaned_doing_tasks(self) -> None:
        """Boot-time recovery of tasks left in 'doing' by a non-graceful shutdown.

        A graceful shutdown (SIGTERM) marks in-flight tasks as 'stopped' — a
        deliberate terminal state that is only ever restarted manually. Rows
        still in 'doing' at boot therefore come from a hard kill (OOM, SIGKILL,
        crash): without recovery they stay 'doing' forever and silently block
        the cron scheduler dedup for tasks of the same name. Re-enqueue them.

        Ownership-aware (claimed_by lease):
        - Rows claimed by THIS server_name are recovered unconditionally: we
          just booted and hold no claims, so they necessarily belong to a
          previous incarnation of this very container (docker restart keeps
          the hostname).
        - Rows claimed by another server are left to the periodic reaper,
          which recovers them as soon as their owner's heartbeat goes stale
          (start-first deploys legitimately overlap several containers).
        - Legacy rows without owner (claimed_by IS NULL, pre-migration) keep
          the conservative guard: only recovered when no other alive server
          exists.
        """
        from sqlalchemy import text

        # (1) Own rows: always safe to recover.
        own_sql = text(
            "UPDATE queued_tasks "
            "SET state = 'enqueued'::queuedtaskstate, date_started = NULL, "
            "    claimed_by = NULL, updated_at = NOW() "
            "WHERE state = 'doing'::queuedtaskstate AND claimed_by = :self_name "
            "RETURNING id"
        )
        rows = await self.database.fetch_all(own_sql.bindparams(self_name=self.server_name))
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(
                f"Recovered {len(ids)} own task(s) orphaned in 'doing' by a "
                f"previous incarnation of this server, re-enqueued: {ids}"
            )

        # (1b) Own rows stopped by a previous incarnation: same reasoning, a
        # fresh boot holds no claims. The periodic reaper cannot do this one,
        # its dead-owner guard sees this very server alive.
        own_resume_sql = text(
            "UPDATE queued_tasks "
            "SET state = 'enqueued'::queuedtaskstate, "
            "    resume_requested = FALSE, retry_count = 0, claimed_by = NULL, "
            "    date_started = NULL, date_stopped = NULL, date_ended = NULL, "
            "    execution_time = 0, date_enqueued = NOW(), updated_at = NOW() "
            "WHERE state = 'stopped'::queuedtaskstate "
            "  AND resume_requested IS TRUE AND claimed_by = :self_name "
            "RETURNING id"
        )
        rows = await self.database.fetch_all(own_resume_sql.bindparams(self_name=self.server_name))
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(f"Resumed {len(ids)} own task(s) stopped by a previous incarnation: {ids}")

        # (2) Ownerless legacy rows: conservative alive-server guard.
        QueuedTaskWorker = cast(
            type["QueuedTaskWorker"],
            self.registry.get_model("QueuedTaskWorker"),
        )
        alive_threshold = datetime.now(UTC) - timedelta(minutes=2)
        other_alive = await QueuedTaskWorker.query.filter(
            QueuedTaskWorker.columns.last_heartbeat >= alive_threshold,
            QueuedTaskWorker.columns.is_running.is_(True),
            QueuedTaskWorker.columns.server_name != self.server_name,
        ).first()
        if other_alive:
            logger.info(
                "Skipping ownerless 'doing' recovery: another alive server detected "
                f"('{other_alive.server_name}') — the dead-owner reaper handles the rest"
            )
            return

        legacy_sql = text(
            "UPDATE queued_tasks "
            "SET state = 'enqueued'::queuedtaskstate, date_started = NULL, "
            "    claimed_by = NULL, updated_at = NOW() "
            "WHERE state = 'doing'::queuedtaskstate AND claimed_by IS NULL "
            "RETURNING id"
        )
        rows = await self.database.fetch_all(legacy_sql)
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(
                f"Recovered {len(ids)} ownerless task(s) orphaned in 'doing' by a "
                f"previous non-graceful shutdown, re-enqueued: {ids}"
            )

    async def _reap_stale_tasks(self) -> None:
        """Periodic recovery of stuck rows (runs from the cleanup loop).

        (1) 'doing' rows whose owner is dead (claimed_by lease cross-checked
        against queued_task_workers heartbeats) are re-enqueued immediately:
        the owning process died mid-run — same situation as boot recovery,
        detected from a surviving server. Essential with start-first deploys
        where several containers overlap and a hard-killed sibling still
        "looks alive" through its lingering heartbeat for ~2 minutes.

        (1b) 'stopped' rows tagged resume_requested (interrupted by a process
        shutdown — deploy/restart, NOT a per-task manual stop) are re-enqueued
        once their owner is gone, with the same dead-owner lease check as (1).

        (2) Remaining 'doing' rows older than 2x task_timeout are zombies
        (the worker enforces task_timeout on every execution, so no
        legitimate run can last that long): the owner is alive but the
        finalize write was lost. Within the auto-retry budget they are
        re-enqueued with an exponential delay; past it they are marked
        'failed' (TaskReaped) — either way the scheduler dedup is unblocked
        (a delayed-enqueued row still blocks the next tick, which is correct:
        no double-run).

        (3) 'enqueued' children whose parent ended failed/cancelled can never
        be claimed (the claim SQL requires the parent to be 'done'): cascade
        the parent's terminal state to the whole subtree.

        (4) Dead queued_task_workers rows are deleted (stale heartbeat).
        """
        from sqlalchemy import text

        # (1) Dead-owner 'doing' rows → re-enqueued immediately. Safe against
        # double-run: a stale heartbeat (4 missed 30s beats) means the process
        # is dead or being killed — the heartbeat loop also touches the
        # healthcheck liveness file, so a process unable to beat for 2 minutes
        # has already been marked unhealthy and replaced by Swarm (90s).
        dead_owner_sql = text(
            "UPDATE queued_tasks t "
            "SET state = 'enqueued'::queuedtaskstate, date_started = NULL, "
            "    claimed_by = NULL, updated_at = NOW() "
            "WHERE t.state = 'doing'::queuedtaskstate "
            "  AND t.claimed_by IS NOT NULL "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM queued_task_workers w "
            "    WHERE w.server_name = t.claimed_by "
            "      AND w.is_running IS TRUE "
            "      AND w.last_heartbeat >= NOW() - interval '2 minutes'"
            "  ) "
            "RETURNING t.id"
        )
        rows = await self.database.fetch_all(dead_owner_sql)
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(f"Recovered {len(ids)} 'doing' task(s) whose owner is dead, re-enqueued: {ids}")

        # (1b) Deploy/restart stops → resumed once their owner is gone.
        # stop_workers / run_task tag a process-shutdown stop with
        # resume_requested=TRUE (a per-task manual stop leaves it FALSE and
        # stays terminal). Same dead-owner lease check as (1): the stopping
        # server deletes its worker row on graceful shutdown, so the next
        # container's reaper re-enqueues these within one cycle. Guarded so a
        # task stopped by a still-draining sibling is not resumed under it
        # (no double-run). retry_count reset: an interrupted deploy is not a
        # failure. The UPDATE to 'enqueued' fires the NOTIFY trigger → picked
        # up immediately.
        resume_sql = text(
            "UPDATE queued_tasks t "
            "SET state = 'enqueued'::queuedtaskstate, "
            "    resume_requested = FALSE, retry_count = 0, "
            "    claimed_by = NULL, "
            "    date_started = NULL, date_stopped = NULL, date_ended = NULL, "
            "    execution_time = 0, "
            "    date_enqueued = NOW(), updated_at = NOW() "
            "WHERE t.state = 'stopped'::queuedtaskstate "
            "  AND t.resume_requested IS TRUE "
            "  AND ("
            "    t.claimed_by IS NULL "
            "    OR NOT EXISTS ("
            "      SELECT 1 FROM queued_task_workers w "
            "      WHERE w.server_name = t.claimed_by "
            "        AND w.is_running IS TRUE "
            "        AND w.last_heartbeat >= NOW() - interval '2 minutes'"
            "    )"
            "  ) "
            "RETURNING t.id"
        )
        rows = await self.database.fetch_all(resume_sql)
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(f"Resumed {len(ids)} task(s) stopped by a deploy/restart, re-enqueued: {ids}")

        # (2) Timeout-stale 'doing' rows → reaped. Being reaped means infra
        # trouble (the worker couldn't even record the failure — e.g. its
        # finalize write hit a dead DB connection), not necessarily bad task
        # code: within the auto-retry budget the row is re-enqueued with the
        # same exponential delay as worker-side failures (30s*4^n, capped
        # 30min); past the budget it fails terminally (TaskReaped).
        stale_after = max(int(self.config.task_timeout or 0), 1) * 2
        default_max_retries = max(int(self.config.max_retries or 0), 0)
        retry_sql = text(
            "UPDATE queued_tasks "
            "SET state = 'enqueued'::queuedtaskstate, "
            "    retry_count = retry_count + 1, "
            "    claimed_by = NULL, "
            "    date_started = NULL, date_ended = NULL, date_failed = NULL, "
            "    execution_time = 0, "
            "    exception_name = NULL, exception_message = NULL, "
            "    exception_info = NULL, "
            "    date_enqueued = NOW() + make_interval(secs => LEAST(30 * power(4, retry_count), 1800)), "
            "    updated_at = NOW() "
            "WHERE state = 'doing'::queuedtaskstate "
            "  AND date_started < NOW() - make_interval(secs => :stale_after) "
            "  AND retry_count < COALESCE(max_retries, :default_max) "
            "RETURNING id"
        )
        rows = await self.database.fetch_all(
            retry_sql.bindparams(stale_after=stale_after, default_max=default_max_retries)
        )
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(
                f"Reaped {len(ids)} stale 'doing' task(s) (older than {stale_after}s) "
                f"within retry budget, re-enqueued with delay: {ids}"
            )

        # stale_after is a Python-computed int: safe to interpolate in the
        # message (binding it there would be typed as text by Postgres and
        # rejected by asyncpg for an int value).
        sql = text(
            "UPDATE queued_tasks "
            "SET state = 'failed'::queuedtaskstate, "
            "    exception_name = 'TaskReaped', "
            f"    exception_message = 'Task stuck in doing state for more than {stale_after}s, reaped', "
            "    date_failed = NOW(), date_ended = NOW(), "
            "    execution_time = EXTRACT(EPOCH FROM (NOW() - COALESCE(date_started, NOW()))), "
            "    updated_at = NOW() "
            "WHERE state = 'doing'::queuedtaskstate "
            "  AND date_started < NOW() - make_interval(secs => :stale_after) "
            "  AND retry_count >= COALESCE(max_retries, :default_max) "
            "RETURNING id"
        )
        rows = await self.database.fetch_all(sql.bindparams(stale_after=stale_after, default_max=default_max_retries))
        if rows:
            ids = [row[0] for row in rows]
            logger.warning(
                f"Reaped {len(ids)} stale 'doing' task(s) (older than {stale_after}s), "
                f"retry budget exhausted, failed: {ids}"
            )

        # (3) 'enqueued' or 'waiting' children of terminally-failed parents → cascade
        orphan_sql = text(
            "SELECT c.id, p.id, p.state, p.name "
            "FROM queued_tasks c "
            "JOIN queued_tasks p ON p.id = c.parent_task "
            "WHERE c.state IN ('enqueued'::queuedtaskstate, 'waiting'::queuedtaskstate) "
            "  AND p.state IN ('failed'::queuedtaskstate, 'cancelled'::queuedtaskstate)"
        )
        orphans = await self.database.fetch_all(orphan_sql)
        for row in orphans:
            child_id, parent_id, parent_state, parent_name = (
                row[0],
                row[1],
                str(row[2]),
                row[3],
            )
            if parent_state == QueuedTaskState.failed.name:
                new_state = QueuedTaskState.failed
                exception_name: str | None = "ParentTaskFailed"
                exception_message: str | None = f"Parent task {parent_id} failed"
                exception_info: str | None = f"Parent task '{parent_name}' failed, cascading to descendants"
            else:
                new_state = QueuedTaskState.cancelled
                exception_name = None
                exception_message = None
                exception_info = None

            try:
                cascaded = await self._cascade_to_descendants(
                    root_task_id=child_id,
                    new_state=new_state,
                    exception_name=exception_name,
                    exception_message=exception_message,
                    exception_info=exception_info,
                )
                logger.warning(
                    f"Cascaded {parent_state} from parent {parent_id} to "
                    f"{cascaded} stuck descendant(s) (root {child_id})"
                )
            except Exception as e:
                logger.error(
                    f"Error cascading {parent_state} from parent {parent_id} to descendants (root {child_id}): {e}"
                )

        # (4) Dead queued_task_workers rows: the heartbeat beats every 30s,
        # so a row without a beat for 10 minutes belongs to a dead process —
        # typically a hard-killed container whose hostname is never reused,
        # left wrongly frozen at is_running=True. Deleting them keeps the
        # table clean (graceful stops already delete their own row) and the
        # boot-recovery alive-server guard accurate. Runs after (1), whose
        # dead-owner verdict is identical for a missing or a stale row.
        workers_sql = text(
            "DELETE FROM queued_task_workers "
            "WHERE last_heartbeat < NOW() - interval '10 minutes' "
            "  AND server_name != :self_name "
            "RETURNING server_name"
        )
        dead = await self.database.fetch_all(workers_sql.bindparams(self_name=self.server_name))
        if dead:
            names = [row[0] for row in dead]
            logger.warning(f"Removed {len(names)} dead queue worker row(s) (stale heartbeat): {names}")

    async def _sweep_auto_removable_tasks(self) -> None:
        """Remove completed tasks carrying auto_remove, once their grace period is over.

        The worker no longer deletes a task the instant it completes. A row
        that vanishes that fast can be read by a producer and gone by the time
        the producer chains onto it, and the resulting parent_task reference
        is a foreign key violation PostgreSQL logs whatever the producer then
        does with it. Holding the row for `auto_remove_delay` outlasts that
        round trip by orders of magnitude.

        Both keep rules live in the DELETE itself, so they are evaluated
        atomically with the removal instead of being separate checks that can
        go stale in between: a row with children stays (the FK is ON DELETE
        CASCADE, deleting a parent would silently take its subtree), and a row
        carrying an error or critical log stays so the failure remains
        inspectable until the retention purge.

        Chains unwind leaf-first, which is why the statement repeats until it
        removes nothing: each pass makes the parents of the rows it deleted
        childless, and therefore collectable by the next one.
        """
        delay = max(int(self.config.auto_remove_delay or 0), 0)

        from sqlalchemy import text

        sql = text(
            "DELETE FROM queued_tasks t "
            "WHERE t.state = 'done'::queuedtaskstate "
            "  AND t.auto_remove IS TRUE "
            "  AND COALESCE(t.date_done, t.date_ended, t.updated_at) "
            "      < NOW() - make_interval(secs => :delay) "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM queued_tasks c WHERE c.parent_task = t.id"
            "  ) "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM queued_task_logs l "
            "    WHERE l.task = t.id "
            "      AND l.log_type IN ('error', 'critical')"
            "  ) "
            "RETURNING t.id"
        )

        removed = 0
        for _ in range(32):
            rows = await self.database.fetch_all(sql.bindparams(delay=delay))
            if not rows:
                break
            removed += len(rows)

        if removed:
            logger.info(f"Auto-remove sweep: removed {removed} completed task(s)")

    async def _purge_expired_tasks(self) -> None:
        """Hourly purge of terminal tasks past the retention window.

        Nothing else ever deletes failed/cancelled/stopped rows (and done
        rows with auto_remove=False): without retention they accumulate
        forever, along with their queued_task_logs (CASCADE on task delete
        is their only deletion path). Failed tasks remain inspectable and
        retryable inside the window.

        Rows with remaining children are skipped (whatever the children
        state): the FK is ON DELETE CASCADE, so deleting a parent would
        silently take its subtree with it. Chains are therefore collected
        leaf-first across successive runs.
        """
        retention_days = int(self.config.retention_days or 0)
        if retention_days <= 0:
            return

        now = time.monotonic()
        if self._last_retention_purge is not None and now - self._last_retention_purge < 3600:
            return
        self._last_retention_purge = now

        from sqlalchemy import text

        sql = text(
            "DELETE FROM queued_tasks t "
            "WHERE t.state IN ('done'::queuedtaskstate, 'failed'::queuedtaskstate, "
            "                  'cancelled'::queuedtaskstate, 'stopped'::queuedtaskstate) "
            "  AND COALESCE(t.date_ended, t.updated_at, t.created_at) "
            "      < NOW() - make_interval(days => :days) "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM queued_tasks c WHERE c.parent_task = t.id"
            "  ) "
            "RETURNING t.id"
        )
        rows = await self.database.fetch_all(sql.bindparams(days=retention_days))
        if rows:
            logger.info(f"Retention purge: removed {len(rows)} terminal task(s) older than {retention_days} day(s)")

    async def _cascade_to_descendants(
        self,
        root_task_id: int,
        new_state: QueuedTaskState,
        exception_name: str | None = None,
        exception_message: str | None = None,
        exception_info: str | None = None,
        max_depth: int = 100,
    ) -> int:
        """
        Atomically mark a task AND all of its descendants with a terminal
        state via a single recursive CTE UPDATE.

        Replaces the previous N+1 + Python-recursive implementation which:
        - issued one SELECT per tree level and one full-row UPDATE
          (.save()) per node — clobbering columns concurrently written
          by workers and generating "could not serialize access due to
          concurrent update" noise on every collision,
        - had no cap and would recurse forever on a cycle in the
          parent_task graph,
        - was not atomic across the tree (mid-cascade crash left the
          subtree in an inconsistent half-failed state).

        The recursive CTE walks the subtree server-side; the UPDATE
        targets only rows still in (enqueued, waiting, doing), so terminal
        states set by another path (worker finalization, graceful
        shutdown) are preserved. A depth cap protects against accidental
        cycles.

        Args:
            root_task_id: Anchor of the cascade (root itself is included).
            new_state: Must be QueuedTaskState.failed or .cancelled.
            exception_*: Only meaningful for 'failed' (uses COALESCE so
                None doesn't overwrite existing values).
            max_depth: Hard recursion cap — beyond this descendants are
                silently skipped.

        Returns:
            Number of rows actually updated (root included).
        """
        if new_state not in (QueuedTaskState.failed, QueuedTaskState.cancelled):
            raise ValueError(f"_cascade_to_descendants requires failed or cancelled, got {new_state}")

        from sqlalchemy import text

        sql = text(
            "WITH RECURSIVE descendants(id, depth) AS (\n"
            "  SELECT id, 0 FROM queued_tasks WHERE id = :root_id\n"
            "  UNION ALL\n"
            "  SELECT c.id, d.depth + 1\n"
            "  FROM queued_tasks c\n"
            "  INNER JOIN descendants d ON c.parent_task = d.id\n"
            "  WHERE d.depth < :max_depth\n"
            ")\n"
            "UPDATE queued_tasks t\n"
            # CAST(...) form on purpose: SQLAlchemy text() does NOT parse a
            # bind param immediately followed by '::' (':new_state::enum'
            # stays literal and breaks at runtime).
            "SET state = CAST(:new_state AS queuedtaskstate),\n"
            "    date_failed    = CASE WHEN :new_state = 'failed'    THEN NOW() ELSE date_failed    END,\n"
            "    date_cancelled = CASE WHEN :new_state = 'cancelled' THEN NOW() ELSE date_cancelled END,\n"
            "    date_ended     = NOW(),\n"
            "    exception_name    = COALESCE(:exception_name,    exception_name),\n"
            "    exception_message = COALESCE(:exception_message, exception_message),\n"
            "    exception_info    = COALESCE(:exception_info,    exception_info),\n"
            "    updated_at = NOW()\n"
            "FROM descendants d\n"
            "WHERE t.id = d.id\n"
            "  AND t.state IN ('enqueued'::queuedtaskstate, 'waiting'::queuedtaskstate, 'doing'::queuedtaskstate)\n"
            "RETURNING t.id"
        )

        rows = await self.database.fetch_all(
            sql.bindparams(
                root_id=root_task_id,
                new_state=new_state.name,
                exception_name=exception_name,
                exception_message=exception_message,
                exception_info=exception_info,
                max_depth=max_depth,
            )
        )
        return len(rows)

    async def _init_db_with_retry(self) -> None:
        """Wait out a database that is momentarily unreachable at startup.

        The entrypoint already waits for the db before handing over, and keeps
        the liveness file fresh while it waits. Its check can still succeed and
        the name go away again right after, a deploy recreating the db task
        taking it out of the overlay DNS: aborting there costs a container
        restart and two error lines for a condition that clears in seconds.
        Same treatment here, liveness file included, so the healthcheck does
        not replace the container mid-wait. Anything that is not an outage
        aborts on the first try.
        """
        deadline = time.monotonic() + BOOT_DB_RETRY_BUDGET

        while True:
            self._touch_health_file()
            try:
                await self._init_db()
                return
            except Exception as e:
                from fastedgy.http import is_database_unavailable

                if not is_database_unavailable(e) or time.monotonic() >= deadline:
                    raise
                logger.warning(f"Database unavailable at startup, retrying in {BOOT_DB_RETRY_DELAY:.0f}s: {e}")
                await asyncio.sleep(BOOT_DB_RETRY_DELAY)

    async def _init_db(self) -> None:
        """
        Initialize database with required triggers for queue system

        Creates PostgreSQL trigger for NOTIFY/LISTEN if not exists,
        updates if different, does nothing if up to date.
        """

        # PostgreSQL function for notifications (use configured channel)
        channel = self.config.notify_channel.replace("'", "''")
        function_sql = f"""
            CREATE OR REPLACE FUNCTION notify_new_queued_task()
            RETURNS TRIGGER AS $$
            BEGIN
                -- An enqueued task to claim, or a running one stopped or
                -- cancelled from outside, whose worker interrupts it. A
                -- shutdown stops its runs with resume_requested: nothing to
                -- interrupt there.
                IF NEW.state = 'enqueued' THEN
                    PERFORM pg_notify('{channel}',
                        json_build_object(
                            'task_id', NEW.id,
                            'state', NEW.state,
                            'module_name', NEW.module_name,
                            'function_name', NEW.function_name,
                            'created_at', NEW.created_at
                        )::text
                    );
                ELSIF TG_OP = 'UPDATE'
                    AND OLD.state = 'doing'
                    AND NEW.state IN ('stopped', 'cancelled')
                    AND NOT COALESCE(NEW.resume_requested, FALSE) THEN
                    PERFORM pg_notify('{channel}',
                        json_build_object(
                            'task_id', NEW.id,
                            'state', NEW.state,
                            'interrupt', TRUE
                        )::text
                    );
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql; \
        """

        # PostgreSQL trigger - separate commands
        drop_trigger_sql = "DROP TRIGGER IF EXISTS queued_task_notify ON queued_tasks;"
        create_trigger_sql = """
                             CREATE TRIGGER queued_task_notify
                                 AFTER INSERT OR
                             UPDATE ON queued_tasks
                                 FOR EACH ROW
                                 EXECUTE FUNCTION notify_new_queued_task(); \
                             """

        async with self.database.transaction():
            # Create/update function
            await self.database.execute(function_sql)

            # Drop existing trigger
            await self.database.execute(drop_trigger_sql)

            # Create new trigger
            await self.database.execute(create_trigger_sql)

            logger.info("PostgreSQL triggers for queue system initialized successfully")

    async def _execute_task_with_worker(self, worker, task: "QueuedTask") -> None:
        """
        Execute a task with a worker and handle completion

        Args:
            worker: QueueWorker instance
            task: QueuedTask to execute
        """
        try:
            # Execute the task
            result = await worker.run_task(task)

            if result["status"] == "success":
                self.stats["tasks_processed"] += 1
                logger.info(f"Task {task.id} completed by worker {worker.worker_id}")
            elif result["status"] == STATUS_WORKER_DIED:
                assert task.id is not None

                if self.is_running:
                    await self._requeue_after_worker_death(task.id, bool(result.get("started")))
                else:
                    logger.info(f"Task {task.id} left to the shutdown path: its worker is gone")
            elif result["status"] == STATUS_INTERRUPTED:
                logger.info(f"Task {task.id} interrupted in worker {worker.worker_id}")
            elif result["status"] == "retry":
                # Attempt handled, not failed: run_task already re-enqueued the
                # task and logged the auto-retry warning with the backoff delay.
                self.stats["tasks_retried"] = self.stats.get("tasks_retried", 0) + 1
            else:
                self.stats["tasks_failed"] += 1
                logger.error(
                    f"Task {task.id} ({task.module_name}.{task.function_name}) failed in worker "
                    f"{worker.worker_id}: {result.get('error')}"
                )

        except Exception as e:
            self.stats["tasks_failed"] += 1
            logger.error(f"Unexpected error executing task {task.id}: {e}")

        finally:
            # Free the channel slot before re-processing, so the follow-up
            # claim already sees the freed capacity. Exception: a timed-out
            # SYNC task leaves a zombie executor thread behind — its slot is
            # only released when the thread actually ends.
            pending_sync = getattr(worker, "pending_sync_finished", None)
            worker.pending_sync_finished = None
            if pending_sync is not None and not pending_sync.is_set():
                logger.warning(
                    f"Task {task.id} timed out but its sync executor thread "
                    f"is still running — holding its channel slot until the "
                    f"thread finishes"
                )
                asyncio.create_task(self._release_channel_when_thread_ends(pending_sync, task))
            else:
                self._channel_release(task)
            # Return worker to pool
            await self.worker_pool.return_worker(worker)
            # Immediately try to claim next tasks to keep workers busy
            if self.is_running:
                proc_task = asyncio.create_task(self._process_pending_tasks())
                self._notify_tasks.add(proc_task)
                proc_task.add_done_callback(self._notify_tasks.discard)

    async def _requeue_after_worker_death(self, task_id: int, started: bool) -> None:
        """Recover a task whose worker died mid-flight: a run that never started
        burns no attempt, one that did counts as a failed run. Every statement is
        guarded on 'doing' so a task that finalized itself is never resurrected."""
        from sqlalchemy import text

        if not started:
            await self._release_claimed_task(task_id)
            logger.warning(f"Task {task_id} re-enqueued: its worker died before the run started")

            return

        default_max_retries = max(int(self.config.max_retries or 0), 0)

        retry_sql = text(
            "UPDATE queued_tasks "
            "SET state = 'enqueued'::queuedtaskstate, "
            "    retry_count = retry_count + 1, "
            "    claimed_by = NULL, "
            "    date_started = NULL, date_ended = NULL, date_failed = NULL, "
            "    execution_time = 0, "
            "    exception_name = NULL, exception_message = NULL, "
            "    exception_info = NULL, "
            "    date_enqueued = NOW() + make_interval(secs => LEAST(30 * power(4, retry_count), 1800)), "
            "    updated_at = NOW() "
            "WHERE id = :id AND state = 'doing'::queuedtaskstate "
            "  AND retry_count < COALESCE(max_retries, :default_max) "
            "RETURNING id"
        )

        try:
            row = await self.database.fetch_one(retry_sql.bindparams(id=task_id, default_max=default_max_retries))

            if row:
                logger.warning(f"Task {task_id} re-enqueued with delay: its worker died while running it")

                return

            failed_sql = text(
                "UPDATE queued_tasks "
                "SET state = 'failed'::queuedtaskstate, "
                "    exception_name = 'WorkerProcessDied', "
                "    exception_message = 'The worker died while running this task', "
                "    date_failed = NOW(), date_ended = NOW(), "
                "    execution_time = EXTRACT(EPOCH FROM (NOW() - COALESCE(date_started, NOW()))), "
                "    updated_at = NOW() "
                "WHERE id = :id AND state = 'doing'::queuedtaskstate "
                "  AND retry_count >= COALESCE(max_retries, :default_max) "
                "RETURNING id"
            )
            row = await self.database.fetch_one(failed_sql.bindparams(id=task_id, default_max=default_max_retries))

            if row:
                logger.error(f"Task {task_id} failed: its worker died and the retry budget is spent")
        except Exception as e:
            logger.error(f"Failed to recover task {task_id} after its worker process died: {e}")

    async def get_stats(self) -> dict[str, Any]:
        """Get comprehensive manager statistics"""
        worker_stats = await self.worker_pool.get_pool_stats()

        uptime = None
        if self.stats["started_at"]:
            uptime = (datetime.now(UTC) - self.stats["started_at"]).total_seconds()

        return {
            "is_running": self.is_running,
            "uptime_seconds": uptime,
            "max_workers": self.max_slots,
            "worker_pool": worker_stats,
            "tasks_processed": self.stats["tasks_processed"],
            "tasks_failed": self.stats["tasks_failed"],
            "notifications_received": self.stats["notifications_received"],
            "polling_cycles": self.stats["polling_cycles"],
            "config": {
                "use_postgresql_notify": self.config.use_postgresql_notify,
                "polling_interval": self.config.polling_interval,
                "fallback_polling_interval": self.config.fallback_polling_interval,
            },
        }

    async def _register_server(self) -> None:
        """Register this server in the database"""

        QueuedTaskWorker = cast(
            type["QueuedTaskWorker"],
            self.registry.get_model("QueuedTaskWorker"),
        )
        try:
            # Try to get existing record for this server
            self.worker_status_record = await QueuedTaskWorker.query.filter(
                QueuedTaskWorker.columns.server_name == self.server_name
            ).get_or_none()

            if self.worker_status_record:
                # Update existing record
                self.worker_status_record.mark_as_started(self.max_slots)
                await with_transaction(self.worker_status_record.save)
            else:
                # Create new record
                queued_task_worker = QueuedTaskWorker(
                    server_name=self.server_name,
                    max_workers=self.max_slots,
                    is_running=True,
                    started_at=datetime.now(context.get_timezone()),
                    last_heartbeat=datetime.now(context.get_timezone()),
                )
                await with_transaction(queued_task_worker.save)
                self.worker_status_record = queued_task_worker

            logger.info(f"Server '{self.server_name}' registered in database")

        except Exception as e:
            logger.error(f"Failed to register server in database: {e}")
            raise

    def _setup_signal_handlers(self) -> None:
        """Setup signal handlers for graceful shutdown"""

        def signal_handler(signum, frame):
            logger.info(f"Received signal {signum}, initiating graceful shutdown...")
            self.worker_pool.draining = True
            if not self.shutdown_event.is_set():
                self.shutdown_event.set()

        # Setup handlers for SIGINT (Ctrl+C) and SIGTERM
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
        logger.debug("Signal handlers setup for graceful shutdown")

    async def _bounded_stop_write(self, coro: Any, label: str, timeout: float = 5.0) -> Any:
        """Run a shutdown-path DB operation with a hard deadline.

        A TCP-black-holed database at SIGTERM time would otherwise hang the
        stop sequence past stop_grace_period and degrade the graceful path
        into a SIGKILL. The task is abandoned rather than awaited-on-cancel
        (the cancellation unwind itself can hang on a dead socket); every
        stop-path write has a recovery net (reaper, boot recovery, exit).
        """
        task = asyncio.create_task(coro)
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()  # deliberate abandon — do NOT await, see docstring
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            logger.error(f"Shutdown DB write timed out after {timeout}s ({label}), abandoned")
            return None
        return task.result()

    async def _unregister_server(self) -> None:
        """Delete this server's row on graceful shutdown.

        Container hostnames are unique per instance (Docker uses the container
        id), so a stopped server's row is pure garbage: keeping it accumulates
        one dead row per deploy, many wrongly frozen at is_running=True after
        hard kills. Rows from non-graceful deaths are deleted by the periodic
        reaper (stale heartbeat).

        Raw single-statement DELETE on purpose: it is idempotent and needs no
        transaction — and Edgy's instance.delete() is NOT replayable under
        with_transaction (the _db_deleted flag is set before commit, so a
        40001 retry silently no-ops and the row survives).
        """
        if self.worker_status_record:
            try:
                from sqlalchemy import text

                sql = text("DELETE FROM queued_task_workers WHERE server_name = :name")
                await self._bounded_stop_write(
                    self.database.execute(sql.bindparams(name=self.server_name)),
                    "unregister server",
                )
                self.worker_status_record = None
                logger.info(f"Server '{self.server_name}' unregistered (row deleted)")
            except Exception as e:
                logger.error(f"Failed to unregister server: {e}")

    def _touch_health_file(self) -> None:
        """Touch the liveness file consumed by container healthchecks.

        Touched on every heartbeat even when the DB write fails: it signals
        that the event loop and the heartbeat task are alive, not DB health —
        a DB outage must not flap the container (polling/listener already
        log and survive it). Disabled when QUEUED_TASK_HEALTH_FILE is empty.

        Also covers the workers: a manager that cannot respawn its pool
        executes nothing, so it must not report itself healthy.
        """
        health_file = self.config.health_file
        if not health_file:
            return

        if self.is_running and not self.worker_pool.all_workers_alive:
            logger.error(
                f"Only {self.worker_pool.live_workers}/{self.worker_pool.workers} worker(s) alive, "
                f"health file left stale"
            )

            return
        try:
            Path(health_file).touch()
        except Exception as e:
            logger.debug(f"Cannot touch health file '{health_file}': {e}")

    async def _heartbeat_task(self) -> None:
        """Periodic heartbeat to update server status in database"""
        logger.info("Starting heartbeat task (30s interval)")

        while self.is_running:
            try:
                await asyncio.sleep(30)  # Heartbeat every 30 seconds

                self._touch_health_file()

                if self.is_running:
                    self.worker_pool.reap_wedged_workers()

                if self.is_running and self.worker_status_record:
                    # Update worker statistics
                    busy_workers = len(self.worker_pool.busy_workers)
                    idle_workers = self.worker_pool.idle_workers

                    self.worker_status_record.update_stats(active=busy_workers, idle=idle_workers, is_running=True)
                    # Retry on serialization conflicts and deadlocks: a missed
                    # beat shrinks the liveness window used by stats and the
                    # boot-recovery guard. Hard deadline
                    # under the 30s interval: a HANGING write (TCP black hole)
                    # would otherwise also block the health-file touch and
                    # flap the container — the opposite of its purpose.
                    #
                    # READ COMMITTED: this is bookkeeping on the worker's OWN row,
                    # never read back for a decision inside the same transaction.
                    # Under SERIALIZABLE it took predicate locks and got cancelled
                    # as a pivot by unrelated queue traffic, burning its retries
                    # for nothing.
                    try:
                        await asyncio.wait_for(
                            with_transaction(
                                self.worker_status_record.save,
                                isolation_level="READ COMMITTED",
                            ),
                            timeout=20,
                        )
                    except TimeoutError:
                        logger.warning(
                            "Heartbeat DB write timed out (20s); skipping this beat — health file stays liveness-only"
                        )

                    logger.debug(f"Heartbeat: {busy_workers} active, {idle_workers} idle workers")

            except asyncio.CancelledError:
                logger.debug("Heartbeat task cancelled")
                break
            except Exception as e:
                from fastedgy.orm.transaction import is_serialization_error

                # A lost beat is self-healing (the next one is 30s away) and the
                # liveness window tolerates it: logging it as an error made the
                # queue look broken during perfectly normal contention spikes.
                if is_serialization_error(e):
                    logger.warning(f"Heartbeat skipped on serialization conflict: {e}")
                else:
                    logger.error(f"Heartbeat task error: {e}")

    @classmethod
    async def get_global_stats(cls) -> dict[str, Any]:
        """Get global statistics across all servers"""
        try:
            # Get all alive AND running servers (heartbeat within last 2 minutes and is_running=True)
            registry = get_service(Registry)
            QueuedTaskWorker = cast(
                type["QueuedTaskWorker"],
                registry.get_model("QueuedTaskWorker"),
            )
            alive_servers = await QueuedTaskWorker.query.filter(
                QueuedTaskWorker.columns.last_heartbeat >= datetime.now(UTC) - timedelta(minutes=2),
                QueuedTaskWorker.columns.is_running == True,
            ).all()

            total_servers = len(alive_servers)
            total_max_workers = sum(server.max_workers for server in alive_servers)
            total_active_workers = sum(server.active_workers for server in alive_servers)
            total_idle_workers = sum(server.idle_workers for server in alive_servers)

            return {
                "servers": total_servers,
                "max_workers": total_max_workers,
                "active_workers": total_active_workers,
                "idle_workers": total_idle_workers,
                "total_workers": total_active_workers + total_idle_workers,
                "servers_detail": [
                    {
                        "server_name": server.server_name,
                        "max_workers": server.max_workers,
                        "active_workers": server.active_workers,
                        "idle_workers": server.idle_workers,
                        "is_running": server.is_running,
                        "started_at": server.started_at,
                        "last_heartbeat": server.last_heartbeat,
                    }
                    for server in alive_servers
                ],
            }

        except Exception as e:
            logger.error(f"Failed to get global stats: {e}")
            return {
                "servers": 0,
                "max_workers": 0,
                "active_workers": 0,
                "idle_workers": 0,
                "total_workers": 0,
                "servers_detail": [],
            }


def _notification(payload: str) -> dict[str, Any]:
    """The JSON object a NOTIFY of the queue carries, empty when it carries none."""
    try:
        info = json.loads(payload) if payload else {}
    except ValueError:
        return {}

    return info if isinstance(info, dict) else {}
