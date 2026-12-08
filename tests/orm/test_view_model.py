# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from types import SimpleNamespace
from typing import Any

import pytest
from alembic.operations.ops import CreateTableOp, DowngradeOps, DropTableOp, UpgradeOps
from sqlalchemy import Column, Integer, MetaData, Table, Text, cast, exists, func, or_, select
from sqlalchemy.dialects import postgresql

from fastedgy.app import FastEdgy
from fastedgy.dependencies import get_service
from fastedgy.orm import Registry
from fastedgy.orm.migration import view_model
from fastedgy.orm.migration.view_model import (
    CreateViewOperation,
    DropViewOperation,
    ReplaceViewOperation,
    compare_view,
    normalize_sql,
    process_view_model_revision_directives,
)
from fastedgy.orm.view import create_view

# --- order of the view operations (no database) ----------------------------


def test_a_downgrade_drops_a_view_before_the_tables_it_reads() -> None:
    upgrade = UpgradeOps(
        ops=[
            DropViewOperation("old_view", "SELECT 1"),
            CreateTableOp("items", []),
            CreateViewOperation("new_view", "SELECT id FROM items"),
            ReplaceViewOperation("kept_view", "SELECT id FROM items", "SELECT 1"),
        ]
    )
    downgrade = DowngradeOps(ops=[op.reverse() for op in reversed(upgrade.ops)])
    directive = SimpleNamespace(upgrade_ops=upgrade, downgrade_ops=downgrade)

    process_view_model_revision_directives(None, None, [directive])

    assert [type(op) for op in upgrade.ops] == [
        DropViewOperation,
        CreateTableOp,
        CreateViewOperation,
        ReplaceViewOperation,
    ]
    assert [type(op) for op in downgrade.ops] == [
        DropViewOperation,
        ReplaceViewOperation,
        DropTableOp,
        CreateViewOperation,
    ]


# --- normalize_sql: parenthesis handling (no database) ---------------------


def test_normalize_sql_keeps_distinct_on_parentheses_single_table() -> None:
    # Single-table view: qualifiers are dropped, but the `DISTINCT ON (...)`
    # parens are required syntax and must survive.
    sql = "SELECT DISTINCT ON (t.grp) t.id FROM t ORDER BY t.grp"

    assert "distinct on (grp)" in normalize_sql(sql)


def test_normalize_sql_keeps_distinct_on_parentheses_with_join() -> None:
    sql = 'SELECT DISTINCT ON (d."user") u.id FROM devices d JOIN users u ON u.id = d."user" ORDER BY d."user"'

    assert "distinct on (d.user)" in normalize_sql(sql)


def test_normalize_sql_keeps_multi_column_distinct_on_parentheses() -> None:
    sql = "SELECT DISTINCT ON (a.x, a.y) a.x FROM a JOIN b ON a.id = b.id"

    assert "distinct on (a.x, a.y)" in normalize_sql(sql)


def test_normalize_sql_strips_join_on_parentheses_but_not_distinct_on() -> None:
    # The `DISTINCT ON (...)` parens are required syntax and must survive; the
    # `JOIN ... ON (...)` grouping parens are redundant and must still be peeled.
    # This proves the fix is scoped to `distinct on (` and does not blanket-protect
    # every `on (`.
    sql = 'SELECT DISTINCT ON (d."user") u.id FROM devices d JOIN users u ON ((u.id = d."user"))'

    normalized = normalize_sql(sql)

    assert "distinct on (d.user)" in normalized
    assert "on u.id = d.user" in normalized
    assert "on (u.id" not in normalized


def test_normalize_sql_still_strips_redundant_grouping_parentheses() -> None:
    sql = "SELECT a.x FROM a JOIN b ON a.id = b.id WHERE (a.x <> a.y)"

    assert normalize_sql(sql).endswith("where a.x <> a.y")


# --- view change detection: false-positive regression (integration) -------


async def _view_definition(database: Any, name: str) -> str:
    row = await database.fetch_one(
        "SELECT view_definition FROM information_schema.views WHERE table_name = :name",
        {"name": name},
    )

    assert row is not None

    return str(row[0])


async def _assert_no_false_positive(database: Any, name: str, selectable: Any) -> None:
    """Mirror the migration view-change detector for ``selectable``.

    1. Its first-level normalization differs from PostgreSQL's stored form (the
       no-op ``CAST`` the model keeps but PostgreSQL discards) — so the deeper DB
       round-trip is actually exercised, not short-circuited.
    2. After a PostgreSQL round-trip both canonical forms match — the detector
       reports no change, i.e. no false positive.
    """
    compiled = str(selectable.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))

    # The "existing" view, as a previous migration / metadata.create_all built it.
    await database.execute(f"DROP VIEW IF EXISTS {name} CASCADE")
    await database.execute(f"CREATE VIEW {name} AS {compiled}")
    db_def = normalize_sql(await _view_definition(database, name), True)

    assert normalize_sql(compiled, True) != db_def

    # The deeper check recreates the view from the model definition and compares canonical forms.
    await database.execute(f"DROP VIEW IF EXISTS {name} CASCADE")
    await database.execute(f"CREATE VIEW {name} AS {compiled}")
    check_def = normalize_sql(await _view_definition(database, name), True)
    await database.execute(f"DROP VIEW IF EXISTS {name} CASCADE")

    assert check_def == db_def


async def test_single_table_views_have_no_false_positive(setup_db: FastEdgy) -> None:
    database = get_service(Registry).database

    await database.execute("DROP TABLE IF EXISTS test_view_single CASCADE")
    await database.execute("CREATE TABLE test_view_single (id integer PRIMARY KEY, grp integer, val integer)")

    try:
        meta = MetaData()
        src = Table(
            "test_view_single",
            meta,
            Column("id", Integer, primary_key=True),
            Column("grp", Integer),
            Column("val", Integer),
        )

        # `cast(grp AS INTEGER)` is a no-op PostgreSQL drops from its stored form.
        with_distinct = (
            select(src.c.id, cast(src.c.grp, Integer).label("grp"), src.c.val)
            .order_by(src.c.grp, src.c.val.desc())
            .distinct(src.c.grp)
        )
        without_distinct = select(src.c.id, cast(src.c.grp, Integer).label("grp"), src.c.val).where(src.c.val > 0)

        await _assert_no_false_positive(database, "test_view_single_distinct", with_distinct)
        await _assert_no_false_positive(database, "test_view_single_plain", without_distinct)
    finally:
        await database.execute("DROP VIEW IF EXISTS test_view_single_distinct CASCADE")
        await database.execute("DROP VIEW IF EXISTS test_view_single_plain CASCADE")
        await database.execute("DROP TABLE IF EXISTS test_view_single CASCADE")


async def test_join_views_have_no_false_positive(setup_db: FastEdgy) -> None:
    # Mirrors the original bug shape: a JOIN view, with and without `DISTINCT ON`,
    # carrying a no-op cast on the foreign-key column that PostgreSQL discards.
    database = get_service(Registry).database

    await database.execute("DROP TABLE IF EXISTS test_view_device CASCADE")
    await database.execute("DROP TABLE IF EXISTS test_view_owner CASCADE")
    await database.execute("CREATE TABLE test_view_owner (id integer PRIMARY KEY, label text)")
    await database.execute("CREATE TABLE test_view_device (id integer PRIMARY KEY, owner integer, seen_at integer)")

    try:
        meta = MetaData()
        owner = Table("test_view_owner", meta, Column("id", Integer, primary_key=True), Column("label", Text))
        device = Table(
            "test_view_device",
            meta,
            Column("id", Integer, primary_key=True),
            Column("owner", Integer),
            Column("seen_at", Integer),
        )
        joined = device.join(owner, owner.c.id == device.c.owner)

        with_distinct = (
            select(owner.c.id, cast(device.c.owner, Integer).label("owner"), owner.c.label)
            .select_from(joined)
            .order_by(device.c.owner, device.c.seen_at.desc())
            .distinct(device.c.owner)
        )
        without_distinct = (
            select(owner.c.id, cast(device.c.owner, Integer).label("owner"), owner.c.label)
            .select_from(joined)
            .where(device.c.seen_at > 0)
        )

        await _assert_no_false_positive(database, "test_view_join_distinct", with_distinct)
        await _assert_no_false_positive(database, "test_view_join_plain", without_distinct)
    finally:
        await database.execute("DROP VIEW IF EXISTS test_view_join_distinct CASCADE")
        await database.execute("DROP VIEW IF EXISTS test_view_join_plain CASCADE")
        await database.execute("DROP TABLE IF EXISTS test_view_device CASCADE")
        await database.execute("DROP TABLE IF EXISTS test_view_owner CASCADE")


async def test_the_created_view_definition_runs_as_written(setup_db: FastEdgy, monkeypatch: pytest.MonkeyPatch) -> None:
    database = get_service(Registry).database

    await database.execute("DROP TABLE IF EXISTS test_view_member CASCADE")
    await database.execute('CREATE TABLE test_view_member (id integer PRIMARY KEY, "user" integer, team integer)')

    try:
        member = Table(
            "test_view_member",
            MetaData(),
            Column("id", Integer, primary_key=True),
            Column("user", Integer),
            Column("team", Integer),
        )
        other = member.alias("other")
        selectable = select(member.c.id, member.c.user).where(
            member.c.id > 0,
            or_(~exists().where(other.c.team == member.c.team, other.c.id != member.c.id), member.c.user == 1),
        )
        view = SimpleNamespace(
            table=create_view("test_view_emitted", selectable, MetaData()),
            meta=SimpleNamespace(tablename="test_view_emitted"),
        )
        monkeypatch.setattr(view_model, "get_service", lambda _: SimpleNamespace(models={"view": view}))

        def emit(connection: Any) -> list[Any]:
            upgrade_ops = UpgradeOps(ops=[])
            context: Any = SimpleNamespace(connection=connection, dialect=connection.dialect)
            compare_view(context, upgrade_ops, [None])
            return upgrade_ops.ops

        async with database.connection() as connection:
            ops = await connection.run_sync(emit)

        [create] = [op for op in ops if isinstance(op, CreateViewOperation) and op.name == "test_view_emitted"]

        await database.execute(f"CREATE VIEW test_view_emitted AS {create.definition}")
    finally:
        await database.execute("DROP VIEW IF EXISTS test_view_emitted CASCADE")
        await database.execute("DROP TABLE IF EXISTS test_view_member CASCADE")


def test_a_view_keeps_the_primary_key_its_model_declares_over_a_computed_column() -> None:
    expenses = Table(
        "expenses",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("workspace", Integer),
        Column("name", Text),
    )
    groups = select(func.min(expenses.c.id).label("id"), expenses.c.workspace, expenses.c.name).group_by(
        expenses.c.workspace, expenses.c.name
    )

    assert [c.name for c in create_view("groups", groups, None).primary_key] == ["id", "workspace", "name"]
    assert [c.name for c in create_view("groups", groups, None, primary_keys=["id"]).primary_key] == ["id"]


def test_a_view_that_does_not_select_its_declared_key_keeps_the_key_of_its_source() -> None:
    users = Table("users", MetaData(), Column("id", Integer, primary_key=True), Column("name", Text))
    candidates = select(users.c.id.label("source_id"), users.c.name)

    assert [c.name for c in create_view("candidates", candidates, None, primary_keys=["id"]).primary_key] == [
        "source_id"
    ]
