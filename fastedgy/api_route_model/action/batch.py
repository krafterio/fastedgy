# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel as PydanticBaseModel
from pydantic import ConfigDict, Field
from sqlalchemy import func, select

from fastedgy.api_route_model.registry import ViewTransformerRegistry
from fastedgy.api_route_model.view_transformer import BaseViewTransformer, PrePaginateViewTransformer
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.i18n import _t
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm.exceptions import ObjectNotFound
from fastedgy.orm.filter import InvalidFilterError, R, filter_query


class BatchRecords(PydanticBaseModel):
    """The records of a batch: named by `ids`, or every record the filter of the
    request answers but those of `except`."""

    model_config = ConfigDict(populate_by_name=True)

    ids: list[int] | None = None
    except_: list[int] | None = Field(default=None, alias="except")


async def batch_record_ids[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    records: BatchRecords,
    filters: str | None,
    limit: int,
    transformers: list[type[BaseViewTransformer]] | None = None,
) -> list[int]:
    """The ids of a batch, as the list route reads its records, in their order.

    Named ids are bounded as they are sent, a filter by the records it answers,
    counted before any is read: past `limit` (0 for none), the batch is refused
    whole. A named id the list does not reach refuses it whole too."""
    if records.ids is None and records.except_ is None:
        raise HTTPException(status_code=422, detail=_t("A batch names its records by ids or by a filter"))

    wanted = list(dict.fromkeys(records.ids)) if records.ids is not None else []

    if records.ids is not None:
        ensure_batch_within(model_cls, len(wanted), limit)

    vtr = get_service(ViewTransformerRegistry)
    query = model_cls.query.get_queryset()
    transformers_ctx: dict[str, Any] = {"filters": filters}

    try:
        for transformer in vtr.get_transformers(PrePaginateViewTransformer, model_cls, transformers):
            query = await transformer.pre_paginate(request, query, transformers_ctx)

        if records.ids is not None:
            query = query.filter(R("id", "in", wanted))
        else:
            query = filter_query(query, transformers_ctx.get("filters"))

            if records.except_:
                query = query.filter(R("id", "not in", records.except_))

        statement, tables = await query.as_select_with_tables()
    except InvalidFilterError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    table = tables[""][0]
    ids = statement.with_only_columns(table.c.id).order_by(None).limit(None).offset(None)

    if records.ids is None:
        ensure_batch_within(
            model_cls, await query.database.fetch_val(select(func.count()).select_from(ids.subquery())), limit
        )

    found = [row[0] for row in await query.database.fetch_all(ids.order_by(table.c.id))]

    if records.ids is not None and len(found) != len(wanted):
        raise ObjectNotFound()

    return found


def ensure_batch_within(model_cls: type, count: int, limit: int) -> None:
    if limit and count > limit:
        raise HTTPException(
            status_code=422,
            detail=_t(
                "The batch reaches {count} records of {model_name}, more than {limit}",
                count=count,
                model_name=model_cls.__name__,
                limit=limit,
            ),
        )


__all__ = [
    "BatchRecords",
    "batch_record_ids",
    "ensure_batch_within",
]
