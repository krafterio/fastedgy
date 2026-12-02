# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import httpx

from fastedgy.app import FastEdgy
from fastedgy.orm.field_selector import (
    apply_field_map_optimizations,
    filter_selected_fields,
    optimize_query_filter_fields,
    parse_field_selector_input,
)
from fastedgy.orm.query import QuerySet
from fastedgy.test.models.fs_optimize import FsoBrand, FsoCategory, FsoProduct, FsoTag
from tests.api_route_model.helpers import make_category, make_product, make_tag


async def _sql(query: QuerySet) -> str:
    return str(await query.as_select())


def _select_part(sql: str) -> str:
    return sql.split("FROM")[0]


async def _create_product_graph() -> FsoProduct:
    brand = await FsoBrand.query.create(name="Acme", motto="Boom", rank=3)
    category = await FsoCategory.query.create(name="Tools", summary="Hardware", brand=brand)

    return await FsoProduct.query.create(
        name="Hammer",
        sku="HAM-1",
        price=10.0,
        quantity=4,
        internal_note="fragile",
        category=category,
    )


async def test_deep_to_one_joins_and_prunes_columns(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category.brand.name")
    sql = await _sql(query)

    assert sql.count("JOIN") == 2
    assert "test_fso_categories" in sql
    assert "test_fso_brands" in sql
    assert "DISTINCT" not in sql

    select_part = _select_part(sql)
    assert "test_fso_products.name" in select_part
    assert "sku" not in select_part
    assert "summary" not in select_part
    assert "motto" not in select_part
    assert "rank" not in select_part


async def test_pk_only_fk_keeps_column_without_join(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category")
    sql = await _sql(query)

    assert "JOIN" not in sql

    select_part = _select_part(sql)
    assert "category" in select_part
    assert "sku" not in select_part


async def test_to_many_relation_is_not_joined(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,tags.name")
    sql = await _sql(query)

    assert "JOIN" not in sql
    assert "test_fso_tags" not in sql
    assert "DISTINCT" not in sql


async def test_computed_field_deps_are_selected(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "stock_value")
    sql = await _sql(query)

    select_part = _select_part(sql)
    assert "price" in select_part
    assert "quantity" in select_part
    assert "sku" not in select_part


async def test_computed_field_relation_deps_join_and_prune(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "brand_name")
    sql = await _sql(query)

    assert sql.count("JOIN") == 2

    select_part = _select_part(sql)
    assert "name" in select_part
    assert "motto" not in select_part
    assert "summary" not in select_part
    assert "sku" not in select_part


async def test_computed_field_without_deps_disables_level_pruning(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "display_label")
    sql = await _sql(query)

    select_part = _select_part(sql)
    assert "sku" in select_part
    assert "quantity" in select_part
    assert "price" in select_part


async def test_prune_columns_false_keeps_all_columns(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category.brand.name", prune_columns=False)
    sql = await _sql(query)

    assert sql.count("JOIN") == 2

    select_part = _select_part(sql)
    assert "sku" in select_part
    assert "summary" in select_part
    assert "motto" in select_part


async def test_orm_computed_field_deps_are_selected(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "stock_label")
    sql = await _sql(query)

    select_part = _select_part(sql)
    assert "price" in select_part
    assert "quantity" in select_part
    assert "sku" not in select_part


async def test_orm_computed_field_deps_survive_a_relation(setup_db: FastEdgy) -> None:
    # What a list of records reading a related computed value asks for. Left to
    # be taken for a column of its own, the columns its getter reads are pruned
    # away and every row goes back for them one by one.
    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category.brand.tagline")
    sql = await _sql(query)

    # `motto` is read by the getter and by nothing else, so its presence is the
    # whole point; `rank` is the brand column no one asked for.
    select_part = _select_part(sql)
    assert "motto" in select_part
    assert "rank" not in select_part
    assert "summary" not in select_part
    assert "sku" not in select_part


async def test_orm_computed_field_without_deps_disables_level_pruning(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "undeclared_label")
    sql = await _sql(query)

    select_part = _select_part(sql)
    assert "sku" in select_part
    assert "price" in select_part


async def test_wildcard_keeps_all_root_columns(setup_db: FastEdgy) -> None:
    query = optimize_query_filter_fields(FsoProduct.query.all(), "+")
    sql = await _sql(query)

    select_part = _select_part(sql)
    assert "sku" in select_part
    assert "category" in select_part

    assert sql.count("JOIN") == 2
    assert "motto" not in select_part


async def test_deep_chain_response_shape(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()

    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category.brand.name")
    item = await query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "name,category.brand.name")

    assert dump == {
        "id": product.id,
        "name": "Hammer",
        "category": {
            "id": item.category.id,
            "brand": {
                "id": item.category.brand.id,
                "name": "Acme",
            },
        },
    }


async def test_null_to_one_relation_emits_none(setup_db: FastEdgy) -> None:
    product = await FsoProduct.query.create(name="Loose", price=1.0)

    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category.brand.name")
    item = await query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "name,category.brand.name")

    assert dump == {"id": product.id, "name": "Loose", "category": None}


async def test_pk_only_fk_serialization(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()

    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,category")
    item = await query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "name,category")

    assert dump["category"] == {"id": (await FsoCategory.query.get()).id}


async def test_to_many_serialization_is_pruned_and_ordered(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()
    tag_b = await FsoTag.query.create(name="beta", color="blue")
    tag_a = await FsoTag.query.create(name="alpha", color="red")
    await product.tags.add(tag_b)
    await product.tags.add(tag_a)

    query = optimize_query_filter_fields(FsoProduct.query.all(), "name,tags.name")
    item = await query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "name,tags.name")

    assert dump["tags"] == [
        {"id": tag_a.id, "name": "alpha"},
        {"id": tag_b.id, "name": "beta"},
    ]


async def test_to_many_subquery_is_pruned_through_embed(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()
    await product.tags.add(await FsoTag.query.create(name="promo", color="red"))

    item = await FsoProduct.query.get(id=product.id)
    subquery = apply_field_map_optimizations(item.tags.limit(1000).all(), {"id": True, "name": True})
    sql = await _sql(subquery)

    assert "name" in sql
    assert "color" not in sql
    assert "created_at" not in sql


async def test_computed_values_survive_pruning(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()

    query = optimize_query_filter_fields(FsoProduct.query.all(), "stock_value,brand_name,display_label")
    item = await query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "stock_value,brand_name,display_label")

    assert dump == {
        "id": product.id,
        "stock_value": 40.0,
        "brand_name": "Acme",
        "display_label": "Hammer x4",
    }


async def test_excluded_field_stays_out_of_wildcard_response(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()

    query = optimize_query_filter_fields(FsoProduct.query.all(), "+")
    item = await query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "+")

    assert "internal_note" not in dump
    assert dump["name"] == "Hammer"


async def test_optimized_query_matches_unoptimized_response(setup_db: FastEdgy) -> None:
    product = await _create_product_graph()
    fields_expr = "name,sku,stock_value,category.name,category.brand.name"

    optimized = await optimize_query_filter_fields(FsoProduct.query.all(), fields_expr).filter(id=product.id).get()
    plain = await FsoProduct.query.filter(id=product.id).get()

    assert await filter_selected_fields(optimized, fields_expr) == await filter_selected_fields(plain, fields_expr)


async def test_apply_field_map_optimizations_from_parsed_map(setup_db: FastEdgy) -> None:
    map_fields = parse_field_selector_input(FsoProduct, "name,category.brand.name")
    assert map_fields is not None

    query = apply_field_map_optimizations(FsoProduct.query.all(), map_fields)
    sql = await _sql(query)

    assert sql.count("JOIN") == 2
    assert "sku" not in _select_part(sql)


async def test_orm_computed_field_deps_in_a_to_many_sub_query(setup_db: FastEdgy) -> None:
    # A to-many relation is not joined: its rows are read by their own query,
    # built from the sub-map. Same pruning, so the same columns have to survive.
    query = apply_field_map_optimizations(FsoBrand.query.all(), {"id": True, "tagline": True})
    sql = await _sql(query)

    select_part = _select_part(sql)
    assert "motto" in select_part
    assert "rank" not in select_part


async def test_list_endpoint_with_x_fields(auth_http: httpx.AsyncClient) -> None:
    category = await make_category(auth_http, "Tools")
    tag = await make_tag(auth_http, "promo")
    product = await make_product(auth_http, name="Hammer", category=category["id"], tags=[tag["id"]])

    response = await auth_http.get(
        "/api/test_products",
        headers={"X-Fields": "name,category.name,tags.name"},
    )
    assert response.status_code == 200

    item = next(entry for entry in response.json()["items"] if entry["id"] == product["id"])
    assert item == {
        "id": product["id"],
        "name": "Hammer",
        "category": {"id": category["id"], "name": "Tools"},
        "tags": [{"id": tag["id"], "name": "promo"}],
    }


async def test_get_endpoint_with_x_fields(auth_http: httpx.AsyncClient) -> None:
    category = await make_category(auth_http, "Tools")
    product = await make_product(auth_http, name="Hammer", category=category["id"])

    response = await auth_http.get(
        f"/api/test_products/{product['id']}",
        headers={"X-Fields": "name,category.name"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "id": product["id"],
        "name": "Hammer",
        "category": {"id": category["id"], "name": "Tools"},
    }


async def test_patch_endpoint_saves_fully_and_filters_response(auth_http: httpx.AsyncClient) -> None:
    product = await make_product(auth_http, name="Hammer", description="Steel head", quantity=1)

    response = await auth_http.patch(
        f"/api/test_products/{product['id']}",
        json={"quantity": 7},
        headers={"X-Fields": "name,quantity"},
    )
    assert response.status_code == 200
    assert response.json() == {"id": product["id"], "name": "Hammer", "quantity": 7}

    from fastedgy.test.models.product import Product

    reloaded = await Product.query.get(id=product["id"])
    assert reloaded.quantity == 7
    assert reloaded.description == "Steel head"


async def test_a_to_many_read_carries_the_columns_its_ordering_names(setup_db: FastEdgy) -> None:
    """A relation read is a `SELECT DISTINCT` over the link table, and the
    target's `default_order_by` is injected into it. Pruned away, the ordering
    column leaves the SELECT and Postgres refuses the statement outright.

    `FsoTag` orders itself by `name`, so asking for the colour alone is what
    used to answer `for SELECT DISTINCT, ORDER BY expressions must appear in
    select list`.
    """
    product = await _create_product_graph()
    red = await FsoTag.query.create(name="Red", color="#f00")
    blue = await FsoTag.query.create(name="Blue", color="#00f")
    await product.tags.add(red)
    await product.tags.add(blue)

    item = await FsoProduct.query.filter(id=product.id).get()
    dump = await filter_selected_fields(item, "name,tags.color")

    # Ordered by a name the response never carries: the column is read, not
    # serialized.
    assert [tag["color"] for tag in dump["tags"]] == ["#00f", "#f00"]
    assert all(set(tag) == {"id", "color"} for tag in dump["tags"])


async def test_a_join_keeps_the_to_many_in_a_single_read(setup_db: FastEdgy) -> None:
    """Every model built from a row is handed the prefetch, the joined ones
    included, and it is baked for whichever arrives first: keyed by a joined
    model, the rows that own the relation find nothing under their own keys and
    read it again, one by one. A row whose relation is empty is never in the
    batch, and that read is what a many-to-many cannot express.
    """
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    tagged = await _create_product_graph()
    category = await FsoCategory.query.get()
    await tagged.tags.add(await FsoTag.query.create(name="promo"))

    fields = "name,category.brand.name,tags.name"

    async def read():
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(statement)

        event.listen(Engine, "before_cursor_execute", record)

        try:
            items = await optimize_query_filter_fields(FsoProduct.query.all(), fields).all()
            dumps = [await filter_selected_fields(item, fields) for item in items]
        finally:
            event.remove(Engine, "before_cursor_execute", record)

        return {dump["name"]: dump for dump in dumps}, len(statements)

    _, alone = await read()

    for index in range(4):
        await FsoProduct.query.create(name=f"More {index}", category=category)

    dumps, many = await read()

    assert many == alone
    assert [tag["name"] for tag in dumps["Hammer"]["tags"]] == ["promo"]
    assert dumps["More 0"]["tags"] == []
    assert dumps["More 0"]["category"]["brand"]["name"] == "Acme"


async def test_a_joined_model_leaves_the_prefetch_to_the_model_queried(setup_db: FastEdgy) -> None:
    """Edgy hands the prefetch of a row to the model joined two levels deep
    too, which then reads the relation as its own and fails on a field it does
    not carry. Which join is built first follows the hash of its path, so a
    selection of `category` and `category__brand` broke in one process out of
    two: the deep join alone breaks every time.
    """
    from fastedgy.orm.prefetch import Prefetch

    product = await _create_product_graph()
    await product.tags.add(await FsoTag.query.create(name="promo"))

    item = await (
        FsoProduct.query.select_related("category__brand")
        .prefetch_related(Prefetch(related_name="tags", to_attr="fs_tags"))
        .filter(id=product.id)
        .get()
    )

    assert item.category.brand.name == "Acme"
    assert [tag.name for tag in item.fs_tags] == ["promo"]


async def test_a_to_many_read_reads_only_the_key_of_the_record_it_serves(setup_db: FastEdgy) -> None:
    """Edgy joins each row of a to-many relation back to the record it serves,
    to know whose it is: the key is all it reads there, the other columns of
    that record were read once per related row, a text or a search vector
    included."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    product = await _create_product_graph()
    await product.tags.add(await FsoTag.query.create(name="promo"))

    cases = [
        (FsoProduct.query.all(), "name,tags.name", "tags", ["sku", "internal_note", "price"]),
        (FsoProduct.query.filter(id=product.id), "name,tags.name", "tags", ["sku", "internal_note", "price"]),
        (FsoCategory.query.all(), "name,products.name", "products", ["summary"]),
    ]

    for query, fields, relation, unread in cases:
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(statement)

        event.listen(Engine, "before_cursor_execute", record)

        try:
            items = await optimize_query_filter_fields(query, fields).all()
            dumps = [await filter_selected_fields(item, fields) for item in items]
        finally:
            event.remove(Engine, "before_cursor_execute", record)

        selects = " ".join(_select_part(statement) for statement in statements)

        assert not [column for column in unread if column in selects], fields
        assert any(dump[relation] for dump in dumps), fields


async def test_a_page_reads_its_to_many_from_the_link_table_alone(auth_http: httpx.AsyncClient) -> None:
    """The link table holds the key of the record each of its rows serves:
    filtered on the record's key instead, the read joined the records back and
    took every column of theirs, a text and a search vector included."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    tag = await make_tag(auth_http, "promo")
    await make_product(auth_http, name="Hammer", description="Steel head", tags=[tag["id"]])

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)

    try:
        response = await auth_http.get("/api/test_products", headers={"X-Fields": "name,tags.name"})
    finally:
        event.remove(Engine, "before_cursor_execute", record)

    assert response.status_code == 200
    assert [tag["name"] for tag in response.json()["items"][0]["tags"]] == ["promo"]

    selects = " ".join(_select_part(statement) for statement in statements)

    assert not [column for column in ("description", "price", "quantity") if column in selects]


async def test_a_batch_longer_than_a_chunk_reads_its_to_many_in_chunks(setup_db: FastEdgy, monkeypatch) -> None:
    """The batch read names every row of the batch in a bound parameter, and
    PostgreSQL takes 32767 of them at most: a longer list failed before it read
    anything. Past a chunk the batch is read in several queries, merged into the
    relation of every row."""
    from fastedgy.orm import prefetch

    tag = await FsoTag.query.create(name="promo")
    product = await _create_product_graph()
    category = await FsoCategory.query.get()
    await product.tags.add(tag)

    for index in range(4):
        other = await FsoProduct.query.create(name=f"More {index}", category=category)

        if index % 2:
            await other.tags.add(tag)

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    fields = "name,tags.name"

    async def read(chunk_size: int) -> tuple[dict, int]:
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(statement)

        monkeypatch.setattr(prefetch, "PREFETCH_CHUNK_SIZE", chunk_size)
        event.listen(Engine, "before_cursor_execute", record)

        try:
            items = await optimize_query_filter_fields(FsoProduct.query.all(), fields).all()
            dumps = [await filter_selected_fields(item, fields) for item in items]
        finally:
            event.remove(Engine, "before_cursor_execute", record)

        return {dump["name"]: dump for dump in dumps}, len(statements)

    _, whole = await read(100)
    dumps, chunked = await read(2)

    assert chunked == whole + 2
    assert {name: [t["name"] for t in dump["tags"]] for name, dump in dumps.items()} == {
        "Hammer": ["promo"],
        "More 0": [],
        "More 1": ["promo"],
        "More 2": [],
        "More 3": ["promo"],
    }


async def test_a_relation_without_reverse_side_is_answered_empty(setup_db: FastEdgy) -> None:
    """Edgy prefetches a to-many by joining each row back to the record it
    serves: a many-to-many declared with `related_name=False` has no way back,
    and Edgy raised on it. It is answered empty, not read row by row.
    """
    from fastedgy.test.models.fs_optimize import FsoKit

    kit = await FsoKit.query.create(name="Starter")
    await kit.tags.add(await FsoTag.query.create(name="promo"))

    query = optimize_query_filter_fields(FsoKit.query.all(), "name,tags.name")
    item = await query.filter(id=kit.id).get()
    dump = await filter_selected_fields(item, "name,tags.name")

    assert dump["tags"] == []


async def test_the_reverse_side_of_a_many_to_many_reads_the_records_it_names(setup_db: FastEdgy) -> None:
    """The reverse side of a many-to-many hangs off its link table: read from
    there, the selection named fields of the records the link table does not
    carry, and Edgy refused the query.
    """
    product = await _create_product_graph()
    tag = await FsoTag.query.create(name="promo")
    await product.tags.add(tag)

    query = optimize_query_filter_fields(FsoTag.query.all(), "name,fso_products.name")
    item = await query.filter(id=tag.id).get()
    dump = await filter_selected_fields(item, "name,fso_products.name")

    assert dump["fso_products"] == [{"id": product.id, "name": "Hammer"}]


async def test_a_relation_without_reverse_side_is_answered_empty_from_its_rows(setup_db: FastEdgy) -> None:
    """The rows answer it as the models do: a relation declared without its
    reverse side is not read."""
    from fastedgy.orm.row_selector import read_rows
    from fastedgy.test.models.fs_optimize import FsoKit

    kit = await FsoKit.query.create(name="Starter")
    await kit.tags.add(await FsoTag.query.create(name="promo"))

    reads, _ = await read_rows(FsoKit.query.all(), {"id": True, "name": True, "tags": [{"id": True, "name": True}]})

    assert reads[0]["tags"] == []
