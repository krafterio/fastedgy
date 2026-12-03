# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import json

from fastedgy.app import FastEdgy
from fastedgy.dependencies import get_service
from fastedgy.orm import Registry
from fastedgy.orm.filter import filter_query
from fastedgy.orm.order_by import inject_order_by
from fastedgy.test.factories import create_product
from fastedgy.test.models.product import Product


async def test_fulltext_column_is_populated_on_save(setup_db: FastEdgy) -> None:
    product = Product(name="Widget", description="A blue gadget", price="9.99")
    await product.save()

    database = get_service(Registry).database
    row = await database.fetch_one(
        "SELECT search_value_en FROM test_products WHERE id = :id",
        {"id": product.id},
    )

    assert row is not None

    indexed = str(row[0])

    assert "widget" in indexed
    assert "gadget" in indexed


async def _fetch_col(product_id: int | None, col: str) -> str:
    database = get_service(Registry).database
    row = await database.fetch_one(
        f"SELECT {col} FROM test_products WHERE id = :id",
        {"id": product_id},
    )

    assert row is not None

    return str(row[0])


async def test_fulltext_leaves_out_the_pictures_a_text_carries_inline(setup_db: FastEdgy) -> None:
    import base64
    import os

    picture = base64.b64encode(os.urandom(2_000_000)).decode()
    description = f"A blue gadget ![](data:image/jpeg;base64,{picture}?w=420) on a shelf, ![]({picture}) twice"
    product = Product(name="Widget", description=description, price="9.99")
    await product.save()

    indexed = await _fetch_col(product.id, "search_value_en::text")

    assert "gadget" in indexed
    assert "shelf" in indexed
    assert "twice" in indexed
    assert len(indexed) < 1_000


async def test_fulltext_unchanged_source_writes_nothing(setup_db: FastEdgy) -> None:
    from fastedgy.orm.signals.fulltext import _handle_fulltext_save

    product = Product(name="Widget", description="A blue gadget", price="9.99")
    await product.save()

    ctid_before = await _fetch_col(product.id, "ctid::text")
    tsv_before = await _fetch_col(product.id, "search_value_en::text")

    await _handle_fulltext_save(product)

    assert await _fetch_col(product.id, "ctid::text") == ctid_before
    assert await _fetch_col(product.id, "search_value_en::text") == tsv_before


async def test_fulltext_changed_source_still_recomputes(setup_db: FastEdgy) -> None:
    product = Product(name="Widget", description="A blue gadget", price="9.99")
    await product.save()

    product.name = "Sprocket"
    await product.save()

    assert "sprocket" in await _fetch_col(product.id, "search_value_en::text")


async def test_fulltext_recomputes_on_an_update_of_the_instance(setup_db: FastEdgy) -> None:
    product = Product(name="Widget", description="A blue gadget", price="9.99")
    await product.save()

    await product.update(name="Sprocket")

    assert "sprocket" in await _fetch_col(product.id, "search_value_en::text")


async def test_fulltext_partial_save_keeps_the_fields_it_never_loaded(setup_db: FastEdgy) -> None:
    # The vector is computed from the table, not from the instance. An instance
    # carrying only the field it changes used to rebuild the vector out of what
    # it happened to hold, dropping every word from a column it never read. The
    # next full save put them back, so the record flip-flopped between two
    # vectors and rewrote the GIN index on every single save.
    product = Product(name="Widget", description="A blue gadget", price="9.99")
    await product.save()

    lean = Product(id=product.id, name="Sprocket", price="9.99")
    await lean.save(values={"name": "Sprocket"})

    indexed = await _fetch_col(product.id, "search_value_en::text")

    assert "sprocket" in indexed
    assert "gadget" in indexed


async def test_fulltext_skips_an_update_touching_no_searchable_field(setup_db: FastEdgy) -> None:
    # Nothing indexed changed, so the statement must not run at all. A stored
    # vector that no longer matches the row is the only way to observe it: the
    # IS DISTINCT FROM guard would hide a skip from a ctid comparison.
    product = Product(name="Widget", description="A blue gadget", price="9.99")
    await product.save()

    database = get_service(Registry).database
    await database.execute(
        "UPDATE test_products SET search_value_en = to_tsvector('simple', 'stale') WHERE id = :id",
        {"id": product.id},
    )

    product.quantity = 5
    await product.save(values={"quantity": 5})

    assert "stale" in await _fetch_col(product.id, "search_value_en::text")


async def test_rows_written_without_save_are_indexed_in_one_pass(setup_db: FastEdgy) -> None:
    from fastedgy.orm.fields import recompute_fulltext_rows

    await Product.query.bulk_create(
        [
            {"name": "Sprocket", "description": "A red cog", "price": "1.50"},
            {"name": "Gizmo", "description": "A green tool", "price": "2.50"},
        ]
    )
    database = get_service(Registry).database
    unindexed = "SELECT name FROM test_products WHERE search_value_en IS NULL ORDER BY name"

    assert [row[0] for row in await database.fetch_all(unindexed)] == ["Gizmo", "Sprocket"]

    rewritten = await recompute_fulltext_rows(Product, Product.table.columns.name == "Sprocket", locales=["en"])

    assert rewritten == 1
    assert [row[0] for row in await database.fetch_all(unindexed)] == ["Gizmo"]
    assert await recompute_fulltext_rows(Product, locales=["en"]) == 1
    assert await recompute_fulltext_rows(Product, locales=["en"]) == 0


async def test_order_by_search_relevance(setup_db: FastEdgy) -> None:
    # The filter labels a rank expression in extra_select; ordering by the
    # fulltext field sorts on that label, not on the stored search column.
    await create_product(name="Laptop Pro", price="10.00")
    await create_product(name="Novel", price="5.00")

    query = filter_query(Product.query.get_queryset(), json.dumps(["search_value", "search", "laptop"]))
    items = await inject_order_by(query, "search_value:desc").all()

    assert [item.name for item in items] == ["Laptop Pro"]


async def test_the_rank_reads_an_elided_search_of_several_rules_as_parameters(setup_db: FastEdgy) -> None:
    await create_product(name="Huile d'olive", description="", price="9.99")
    await create_product(name="Olive tapenade", description="", price="4.99")
    condition = ["|", ["search_value", "search", "huile d'olive"], ["search_value", "search", "olive"]]

    query = filter_query(Product.query.get_queryset(), json.dumps(condition))
    items = await inject_order_by(query, "search_value:desc").all()

    assert [item.name for item in items] == ["Huile d'olive", "Olive tapenade"]


async def test_each_search_rule_of_a_condition_keeps_its_own_words(setup_db: FastEdgy) -> None:
    await create_product(name="Widget", description="", price="9.99")
    await create_product(name="Gadget", description="", price="9.99")

    for operator in ("search", "search_fuzzy"):
        for words in (("widget", "gadget"), ("widget gadget", "widget")):
            condition = ["|", ["search_value", operator, words[0]], ["search_value", operator, words[1]]]
            items = await filter_query(Product.query.get_queryset(), json.dumps(condition)).order_by("name").all()

            assert [item.name for item in items] == ["Gadget", "Widget"], (operator, words)


def test_view_backed_models_are_left_alone() -> None:
    # A view computes its tsvector in its own SELECT, and PostgreSQL refuses to
    # update one that returns a window function. Both the reindex command and
    # the save signal read the flag off Meta, not off meta.
    from fastedgy.models.base import BaseView
    from fastedgy.orm.fields.field_fulltext import is_view_model

    class NotAView:
        class Meta:
            tablename = "products"

    class AView(BaseView):
        class Meta(BaseView.Meta):
            tablename = "candidates"

    class ABareMetaView(BaseView):
        # A view is free to declare its own Meta from scratch, and then it
        # inherits no is_view at all. The class still says what it is.
        class Meta:
            tablename = "bare_candidates"

    class AFlaggedModel:
        class Meta:
            tablename = "flagged"
            is_view = True

    assert is_view_model(AView)
    assert is_view_model(ABareMetaView)
    assert is_view_model(AFlaggedModel)
    assert not is_view_model(NotAView)
