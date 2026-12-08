# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import json
from collections.abc import Callable
from typing import Any

import httpx

from fastedgy.dependencies import get_service
from fastedgy.metadata_model import MetadataModelRegistry

from .helpers import get_product, make_category, make_product, make_tag, tag_ids


def _filter(rule: Any) -> dict[str, str]:
    return {"X-Filter": json.dumps(rule)}


async def _names(client: httpx.AsyncClient) -> list[str]:
    response = await client.get("/api/test_categories", headers={"X-Fields": "name"}, params={"order_by": "id"})

    return [item["name"] for item in response.json()["items"]]


async def test_batch_create_creates_one_record_per_item(auth_http: httpx.AsyncClient) -> None:
    response = await auth_http.post(
        "/api/test_categories/batch", json=[{"name": "Books"}, {"name": "Games"}], headers={"X-Fields": "name"}
    )

    assert response.status_code == 200, response.text
    assert [item["name"] for item in response.json()] == ["Books", "Games"]
    assert await _names(auth_http) == ["Books", "Games"]


async def test_a_batch_create_failing_on_one_item_creates_none(auth_http: httpx.AsyncClient) -> None:
    response = await auth_http.post(
        "/api/test_products/batch",
        json=[{"name": "Laptop", "price": "999.00"}, {"name": "Phone", "price": "499.00", "category": 999999}],
    )
    listed = await auth_http.get("/api/test_products")

    assert response.status_code >= 400, response.text
    assert listed.json()["total"] == 0


async def test_batch_patch_writes_the_same_values_to_the_records_named(auth_http: httpx.AsyncClient) -> None:
    books = await make_category(auth_http, "Books")
    games = await make_category(auth_http, "Games")
    await make_category(auth_http, "Music")

    response = await auth_http.request(
        "PATCH",
        "/api/test_categories/batch",
        json={"ids": [books["id"], games["id"]], "values": {"name": "Sold"}},
        headers={"X-Fields": "name"},
    )

    assert response.status_code == 200, response.text
    assert [item["name"] for item in response.json()] == ["Sold", "Sold"]
    assert await _names(auth_http) == ["Sold", "Sold", "Music"]


async def test_batch_patch_reaches_what_the_filter_answers_but_the_records_excepted(
    auth_http: httpx.AsyncClient,
) -> None:
    books = await make_category(auth_http, "Books")
    await make_category(auth_http, "Boats")
    await make_category(auth_http, "Music")

    response = await auth_http.request(
        "PATCH",
        "/api/test_categories/batch",
        json={"except": [books["id"]], "values": {"name": "Sold"}},
        headers=_filter(["name", "ilike", "Bo%"]),
    )

    assert response.status_code == 200, response.text
    assert await _names(auth_http) == ["Books", "Sold", "Music"]


async def test_a_batch_naming_a_record_out_of_reach_writes_nothing(auth_http: httpx.AsyncClient) -> None:
    books = await make_category(auth_http, "Books")

    response = await auth_http.request(
        "PATCH", "/api/test_categories/batch", json={"ids": [books["id"], 999999], "values": {"name": "Sold"}}
    )

    assert response.status_code == 404
    assert await _names(auth_http) == ["Books"]


async def test_a_batch_without_records_is_refused(auth_http: httpx.AsyncClient) -> None:
    response = await auth_http.request("PATCH", "/api/test_categories/batch", json={"values": {"name": "Sold"}})

    assert response.status_code == 422


async def test_a_batch_past_its_bound_is_refused_whole(
    auth_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(orm_max_limit_write=1, orm_max_limit_delete=1)
    await make_category(auth_http, "Books")
    await make_category(auth_http, "Games")

    patched = await auth_http.request(
        "PATCH", "/api/test_categories/batch", json={"except": [], "values": {"name": "Sold"}}
    )
    deleted = await auth_http.request("DELETE", "/api/test_categories/batch", json={"except": []})
    created = await auth_http.post("/api/test_categories/batch", json=[{"name": "Music"}, {"name": "Films"}])

    assert patched.status_code == 422
    assert deleted.status_code == 422
    assert created.status_code == 422
    assert await _names(auth_http) == ["Books", "Games"]


async def test_batch_delete_removes_the_records_named(auth_http: httpx.AsyncClient) -> None:
    books = await make_category(auth_http, "Books")
    games = await make_category(auth_http, "Games")
    await make_category(auth_http, "Music")

    response = await auth_http.request("DELETE", "/api/test_categories/batch", json={"ids": [books["id"], games["id"]]})

    assert response.status_code == 204
    assert await _names(auth_http) == ["Music"]


async def test_batch_duplicate_copies_each_record_with_its_links(auth_http: httpx.AsyncClient) -> None:
    await make_tag(auth_http, "new")
    laptop = await make_product(auth_http, name="Laptop", tags=["new"])
    await make_product(auth_http, name="Phone")

    response = await auth_http.post(
        "/api/test_products/batch/duplicate", json={"ids": [laptop["id"]]}, headers={"X-Fields": "name"}
    )

    assert response.status_code == 200, response.text
    [copy] = response.json()
    assert copy["id"] != laptop["id"]
    assert copy["name"] == "Laptop"
    assert tag_ids(await get_product(auth_http, copy["id"])) == tag_ids(await get_product(auth_http, laptop["id"]))


async def test_batch_duplicate_is_off_unless_the_model_asks_for_it(auth_http: httpx.AsyncClient) -> None:
    books = await make_category(auth_http, "Books")

    response = await auth_http.post("/api/test_categories/batch/duplicate", json={"ids": [books["id"]]})

    assert response.status_code in (404, 405)
    assert await _names(auth_http) == ["Books"]


async def test_the_metadata_names_the_actions_of_a_model(auth_http: httpx.AsyncClient) -> None:
    registry = get_service(MetadataModelRegistry)
    product = await registry.get_metadata("product")
    category = await registry.get_metadata("category")

    assert {"batch_create", "batch_patch", "batch_delete", "batch_duplicate"} <= set(product.actions)
    assert "batch_duplicate" not in category.actions


def test_a_batch_route_keeps_the_dependencies_of_the_action_it_repeats() -> None:
    from fastapi import Depends

    from fastedgy.api_route_model.actions import BatchCreateApiRouteAction, BatchPatchApiRouteAction
    from fastedgy.api_route_model.registry import RouteModelOptions

    guard = [Depends(lambda: None)]

    assert BatchCreateApiRouteAction.route_options(RouteModelOptions(create={"dependencies": guard})) == {
        "dependencies": guard
    }
    assert BatchCreateApiRouteAction.route_options(
        RouteModelOptions(create={"dependencies": guard}, batch_create={"dependencies": []})
    ) == {"dependencies": []}
    assert BatchCreateApiRouteAction.should_register(RouteModelOptions(create={"dependencies": guard}))
    assert not BatchPatchApiRouteAction.should_register(RouteModelOptions(patch=False))
