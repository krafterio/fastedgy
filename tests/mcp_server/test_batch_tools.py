# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""The batch tools go through the batch actions of the generated REST routes."""

import pytest

from tests.mcp_server.helpers import payload, rpc

pytestmark = pytest.mark.anyio


async def _call(agent, tool: str, **arguments) -> dict:
    client, token, slug = agent

    return await rpc(
        client,
        token,
        "tools/call",
        {"name": tool, "arguments": {"model": "product", "workspace": slug, **arguments}},
    )


async def _names(agent) -> list[str]:
    records = payload(await _call(agent, "list_records", fields="name", order_by="id:asc"))

    return [record["name"] for record in records["items"]]


async def test_create_records_creates_one_record_per_item(agent):
    created = payload(
        await _call(
            agent,
            "create_records",
            items=[{"name": "Laptop", "price": "999.00"}, {"name": "Phone", "price": "499.00"}],
            fields="name",
        )
    )

    assert [item["name"] for item in created] == ["Laptop", "Phone"]
    assert await _names(agent) == ["Laptop", "Phone"]


async def test_update_records_writes_the_records_named_or_filtered(agent):
    laptop, _, _ = payload(
        await _call(
            agent,
            "create_records",
            items=[
                {"name": "Laptop", "price": "999.00"},
                {"name": "Phone", "price": "499.00"},
                {"name": "Tablet", "price": "299.00"},
            ],
        )
    )

    by_ids = payload(await _call(agent, "update_records", ids=[laptop["id"]], values={"name": "Sold"}, fields="name"))
    by_filter = await _call(agent, "update_records", filter=["name", "=", "Tablet"], values={"name": "Gone"})

    assert [item["name"] for item in by_ids] == ["Sold"]
    assert by_filter["result"]["isError"] is False
    assert await _names(agent) == ["Sold", "Phone", "Gone"]


async def test_delete_and_duplicate_records(agent):
    laptop, _ = payload(
        await _call(
            agent,
            "create_records",
            items=[{"name": "Laptop", "price": "999.00"}, {"name": "Phone", "price": "499.00"}],
        )
    )

    copies = payload(await _call(agent, "duplicate_records", ids=[laptop["id"]], fields="name"))
    deleted = await _call(agent, "delete_records", filter=["name", "=", "Phone"])

    assert [copy["name"] for copy in copies] == ["Laptop"]
    assert deleted["result"]["content"][0]["text"] == "Deleted"
    assert await _names(agent) == ["Laptop", "Laptop"]


async def test_a_batch_names_its_records_by_ids_or_by_a_filter(agent):
    [laptop] = payload(await _call(agent, "create_records", items=[{"name": "Laptop", "price": "999.00"}]))

    for arguments in ({}, {"filter": []}, {"ids": [laptop["id"]], "filter": ["name", "=", "Laptop"]}):
        result = (await _call(agent, "delete_records", **arguments))["result"]

        assert result["isError"] is True, arguments

    assert await _names(agent) == ["Laptop"]


async def test_a_rejected_batch_filter_comes_back_with_its_grammar(agent):
    result = (await _call(agent, "delete_records", filter=["nope", "=", 1]))["result"]

    assert result["isError"] is True
    assert "Expected shape" in result["content"][0]["text"]
