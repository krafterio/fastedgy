# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""The bulk writes of a queryset, announced by ``post_bulk_create`` and ``pre_bulk_update``."""

from collections.abc import Iterator
from typing import Any

import pytest

from fastedgy.app import FastEdgy
from fastedgy.orm.signals import post_bulk_create, pre_bulk_update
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
