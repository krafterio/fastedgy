# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine.url import make_url

DEFAULT_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/fastedgy"
TEST_DATABASE_SUFFIX = "-test"

_PROJECT_ROOT = Path.cwd()


def _resolve_base_database_url() -> str:
    # The toolkit points DATABASE_URL at the worker database, so a worker or the template build cannot derive anything
    # from it once the tests are active. FASTEDGY_TEST_DATABASE_URL is never rewritten: it holds in every process of a
    # run, which is how two runs at once keep their databases apart.
    explicit_url = os.environ.get("FASTEDGY_TEST_DATABASE_URL")

    if explicit_url:
        return explicit_url

    env_url = os.environ.get("DATABASE_URL")

    if env_url and "FASTEDGY_TEST_ACTIVE" not in os.environ:
        return env_url

    env_file = _PROJECT_ROOT / ".env"

    if env_file.exists():
        dotenv_url = dotenv_values(env_file).get("DATABASE_URL")

        if dotenv_url:
            return dotenv_url

    return DEFAULT_DATABASE_URL


def _base_test_database_name() -> str:
    name = make_url(_resolve_base_database_url()).database or "fastedgy"

    if not name.endswith(TEST_DATABASE_SUFFIX):
        name = f"{name}{TEST_DATABASE_SUFFIX}"

    return name


def _url_for(database_name: str) -> str:
    return make_url(_resolve_base_database_url()).set(database=database_name).render_as_string(hide_password=False)


def template_database_name() -> str:
    return f"{_base_test_database_name()}-tpl"


def _worker_suffix(worker_id: str) -> str:
    if not worker_id or worker_id == "main":
        return ""

    digits = "".join(char for char in worker_id if char.isdigit())

    return f"-{int(digits) + 1}" if digits else f"-{worker_id}"


def worker_database_name(worker_id: str) -> str:
    return f"{_base_test_database_name()}{_worker_suffix(worker_id)}"


def template_database_url() -> str:
    return _url_for(template_database_name())


def worker_database_url(worker_id: str) -> str:
    return _url_for(worker_database_name(worker_id))


def admin_database_url() -> str:
    return _url_for("postgres")


def configure_database_env(worker_id: str) -> str:
    url = worker_database_url(worker_id)
    os.environ["FASTEDGY_TEST_ACTIVE"] = "1"
    os.environ["DATABASE_URL"] = url

    return url


async def _terminate_connections(admin, database_name: str) -> None:
    await admin.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :name AND pid <> pg_backend_pid()",
        {"name": database_name},
    )


async def _recreate_database(database_name: str) -> None:
    from fastedgy.orm import Database

    admin = Database(admin_database_url())
    await admin.connect()

    try:
        await _terminate_connections(admin, database_name)
        await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
        await admin.execute(f'CREATE DATABASE "{database_name}"')
    finally:
        await admin.disconnect()


async def _clone_database(database_name: str, template_name: str) -> None:
    from fastedgy.orm import Database

    admin = Database(admin_database_url())
    await admin.connect()

    try:
        await _terminate_connections(admin, template_name)
        await _terminate_connections(admin, database_name)
        await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
        await admin.execute(f'CREATE DATABASE "{database_name}" TEMPLATE "{template_name}"')
    finally:
        await admin.disconnect()


async def _drop_database(database_name: str) -> None:
    from fastedgy.orm import Database

    admin = Database(admin_database_url())
    await admin.connect()

    try:
        await _terminate_connections(admin, database_name)
        await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
    finally:
        await admin.disconnect()


async def _can_connect() -> bool:
    from fastedgy.orm import Database

    admin = Database(admin_database_url())

    try:
        await admin.connect()
    except Exception:
        return False

    await admin.disconnect()

    return True


def can_connect() -> bool:
    return asyncio.run(_can_connect())


def recreate_template_database() -> None:
    asyncio.run(_recreate_database(template_database_name()))


def create_worker_database(worker_id: str) -> None:
    asyncio.run(_clone_database(worker_database_name(worker_id), template_database_name()))


def drop_worker_database(worker_id: str) -> None:
    asyncio.run(_drop_database(worker_database_name(worker_id)))


def _build_template_subprocess(storage_template: Path | None = None) -> None:
    # Propagate the parent's import paths so the subprocess can resolve the
    # project app factory (e.g. ``main:app``) — pytest's ``pythonpath`` only
    # mutates the current process's ``sys.path``, not the environment.
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)

    # What the build stores (a migration or a data load writing files) lands in the storage template, which each
    # worker copies next to its clone of the template database.
    if storage_template is not None:
        shutil.rmtree(storage_template, ignore_errors=True)
        storage_template.mkdir(parents=True)
        env["DATA_PATH"] = str(storage_template)

    result = subprocess.run(
        [sys.executable, "-m", "fastedgy.test.build_template"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to build the migrated template database:\nstdout:\n{result.stdout}\n\nstderr:\n{result.stderr}"
        )


def _wait_for_marker(marker: Path, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if marker.exists():
            if marker.read_text(encoding="utf-8").strip() == "ok":
                return

            raise RuntimeError("Template database build failed in another worker")

        time.sleep(0.5)

    raise TimeoutError("Timed out waiting for the template database to be built")


def ensure_template_database(shared_dir: Path | None, worker_id: str, storage_template: Path | None = None) -> None:
    if worker_id == "main" or shared_dir is None:
        _build_template_subprocess(storage_template)
        return

    ready = shared_dir / f"{template_database_name()}.ready"
    lock = shared_dir / f"{template_database_name()}.lock"

    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        _wait_for_marker(ready)
        return

    try:
        _build_template_subprocess(storage_template)
        ready.write_text("ok", encoding="utf-8")
    except Exception:
        ready.write_text("failed", encoding="utf-8")
        raise
    finally:
        os.close(fd)


# The sequences of the columns of the tables, restarted once they handed out a value.
_RESTART_USED_SEQUENCES = """
SELECT setval(seq.seqrelid::regclass, seq.seqstart, false)
FROM pg_sequence seq
JOIN pg_depend dep ON dep.objid = seq.seqrelid
    AND dep.classid = 'pg_class'::regclass
    AND dep.refclassid = 'pg_class'::regclass
    AND dep.deptype IN ('a', 'i')
JOIN pg_class tab ON tab.oid = dep.refobjid
JOIN pg_namespace ns ON ns.oid = tab.relnamespace
WHERE ns.nspname = 'public'
    AND tab.relname <> 'alembic_version'
    AND pg_sequence_last_value(seq.seqrelid) IS NOT NULL
"""


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def truncate_all_tables() -> None:
    # Driven by the live database catalog rather than the ORM metadata: a real
    # app may spread tables across several metadata groups with cross-group
    # foreign keys, which breaks ``metadata.sorted_tables``.
    #
    # Only the tables holding rows are emptied, by a DELETE rather than a
    # TRUNCATE: a TRUNCATE gives every table and index a new file, thousands per
    # test, which every checkpoint then syncs and the DROP DATABASE of the end of
    # the session waits for. One statement deletes them all, so the foreign keys
    # are checked once every row is gone, whatever their order.
    from fastedgy.dependencies import get_service
    from fastedgy.orm import Registry
    from fastedgy.orm.extra_fields import invalidate_workspace_extra_fields
    from fastedgy.queued_task.logging import QueuedTaskLogger
    from fastedgy.test.factories import settle_queued_tasks

    # What the previous test left may still be writing on the loop the runner
    # shares: the side effects of its commits, the tasks they queued, the logs
    # of the tasks it ran. Emptied under one of them, a table is locked by both
    # sides at once, and Postgres kills one.
    await settle_queued_tasks()
    await QueuedTaskLogger.drain_pending_db_logs()

    registry = get_service(Registry)
    rows = await registry.database.fetch_all(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
    )
    tables = [row[0] for row in rows]

    if not tables:
        return

    filled = await registry.database.fetch_all(
        " UNION ALL ".join(
            f"SELECT {index} WHERE EXISTS (SELECT 1 FROM {_quote(name)})" for index, name in enumerate(tables)
        )
    )

    if filled:
        deletes = ", ".join(f"d{row[0]} AS (DELETE FROM {_quote(tables[row[0]])})" for row in filled)
        await registry.database.execute(f"WITH {deletes} SELECT 1")

    await registry.database.fetch_all(_RESTART_USED_SEQUENCES)

    # What a worker read for a workspace outlives the rows it read: emptied
    # with them, or the next test would be served the previous one's fields.
    invalidate_workspace_extra_fields()


__all__ = [
    "DEFAULT_DATABASE_URL",
    "TEST_DATABASE_SUFFIX",
    "admin_database_url",
    "can_connect",
    "configure_database_env",
    "create_worker_database",
    "drop_worker_database",
    "ensure_template_database",
    "recreate_template_database",
    "template_database_name",
    "template_database_url",
    "truncate_all_tables",
    "worker_database_name",
    "worker_database_url",
]
