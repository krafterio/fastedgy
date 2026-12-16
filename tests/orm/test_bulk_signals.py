# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""The bulk writes of a queryset, announced by ``post_bulk_create`` and ``pre_bulk_update``."""

from collections.abc import Iterator
from typing import Any

import pytest

from fastedgy.app import FastEdgy
from fastedgy.orm.filter import R
from fastedgy.orm.signals import (
    deleted_records,
    deleted_values,
    keep_deleted_records,
    kept_records,
    post_bulk_create,
    post_delete,
    pre_bulk_update,
    pre_delete,
)
from fastedgy.test.models.product import Product

ROWS = [{"name": "Chair", "price": "1.00"}, {"name": "Table", "price": "2.00"}]


@pytest.fixture
def announced() -> Iterator[list[tuple[str, Any, dict[str, Any]]]]:
    heard: list[tuple[str, Any, dict[str, Any]]] = []

    async def on_create(sender: Any, **kwargs: Any) -> None:
        heard.append(("create", sender, kwargs))

    async def on_update(sender: Any, **kwargs: Any) -> None:
        stored = {product.id: product.name for product in await Product.query.all()}
        heard.append(("update", sender, kwargs | {"stored": stored}))

    post_bulk_create.connect(on_create, sender=Product)
    pre_bulk_update.connect(on_update, sender=Product)
    yield heard
    post_bulk_create.disconnect(on_create, sender=Product)
    pre_bulk_update.disconnect(on_update, sender=Product)


@pytest.mark.parametrize("method", ["bulk_create", "bulk_insert"])
async def test_rows_created_in_bulk_are_announced_once(setup_db: FastEdgy, announced: list, method: str) -> None:
    await getattr(Product.query, method)(iter(ROWS))

    [(kind, sender, details)] = announced
    assert (kind, sender, details["objs"]) == ("create", Product, ROWS)
    assert await Product.query.count() == 2


async def test_nothing_written_is_not_announced(setup_db: FastEdgy, announced: list) -> None:
    await Product.query.bulk_create([])
    await Product.query.bulk_update([], ["name"])

    assert announced == []


@pytest.mark.parametrize("method", ["bulk_get_or_create", "bulk_select_or_insert"])
async def test_only_the_created_records_are_announced(setup_db: FastEdgy, announced: list, method: str) -> None:
    await Product.query.create(**ROWS[0])

    records = await getattr(Product.query, method)(ROWS, unique_fields=["name"])
    [(_, _, details)] = announced

    assert sorted(record.name for record in records) == ["Chair", "Table"]
    assert [record.name for record in details["objs"]] == ["Table"]


async def test_a_bulk_update_is_announced_before_it_is_written(setup_db: FastEdgy, announced: list) -> None:
    product = await Product.query.create(**ROWS[0])
    product.name = "Stool"

    await Product.query.bulk_update([product], ["name"])
    [(kind, _, details)] = announced

    assert (kind, details["objs"], details["fields"]) == ("update", [product], ["name"])
    assert details["stored"] == {product.id: "Chair"}
    assert (await Product.query.get(id=product.id)).name == "Stool"


async def test_a_delete_handler_reads_the_records_deleted(setup_db: FastEdgy) -> None:
    for row in [*ROWS, {"name": "Lamp", "price": "3.00"}]:
        await Product.query.create(**row)

    before: list[list[Any]] = []
    after: list[list[Any]] = []

    async def on_delete(sender: Any, instance: Any, model_instance: Any = None, **kwargs: Any) -> None:
        names = sorted(await deleted_values(instance, model_instance, "name"))
        assert sorted(one.name for one in await deleted_records(instance, model_instance)) == names
        before.append(names)

    async def on_deleted(sender: Any, instance: Any, model_instance: Any = None, **kwargs: Any) -> None:
        after.append(sorted(one.name for one in kept_records(instance, model_instance)))

    keep_deleted_records(Product)
    pre_delete.connect(on_delete, sender=Product)
    post_delete.connect(on_deleted, sender=Product)

    try:
        await (await Product.query.filter(R("name", "=", "Lamp")).get()).delete()
        await Product.query.filter(R("name", "in", ["Chair", "Table"])).delete()
        lamps = Product.query.filter(R("name", "=", "Lamp"))
        await lamps.delete()
        await Product.query.create(name="Lamp", price="3.00")
        await lamps.delete()
    finally:
        pre_delete.disconnect(on_delete, sender=Product)
        post_delete.disconnect(on_deleted, sender=Product)

    assert before == after == [["Lamp"], ["Chair", "Table"], [], ["Lamp"]]
