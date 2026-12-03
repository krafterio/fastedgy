# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from typing import Any, cast

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel as PydanticBaseModel
from pydantic import ConfigDict, Field
from sqlalchemy import func, select

from fastedgy.api_route_model.action import BaseApiRouteAction, generate_input_patch_model
from fastedgy.api_route_model.actions.delete_action import apply_delete_item
from fastedgy.api_route_model.actions.patch_action import apply_patch_item
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.params import FieldSelectorHeader, FilterHeader
from fastedgy.api_route_model.registry import (
    RouteModelActionOptions,
    RouteModelOptions,
    TypeModel,
    ViewTransformerRegistry,
)
from fastedgy.api_route_model.types import ModelItem
from fastedgy.api_route_model.view_transformer import (
    BaseViewTransformer,
    GetViewTransformer,
    PrePaginateViewTransformer,
)
from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.i18n import _t
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.orm.exceptions import ObjectNotFound
from fastedgy.orm.field_selector import filter_selected_fields
from fastedgy.orm.filter import InvalidFilterError, R, filter_query
from fastedgy.schemas import ErrorMessage, create_model


class BatchRecords(PydanticBaseModel):
    """The records of a batch: named by `ids`, or every record the filter of the
    request answers but those of `except`."""

    model_config = ConfigDict(populate_by_name=True)

    ids: list[int] | None = None
    except_: list[int] | None = Field(default=None, alias="except")


class BatchPatchApiRouteAction(BaseApiRouteAction):
    """The same values written to every record of a batch, in one transaction."""

    name = "batch_patch"

    @classmethod
    def should_register(cls, options: RouteModelOptions) -> bool:
        return bool(options.get(cls.name, options.get("patch", cls.default_options)))

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        router.add_api_route(
            **{
                "path": "/batch",
                "endpoint": generate_batch_patch(model_cls),
                "methods": ["PATCH"],
                "summary": f"Update a batch of {model_cls.__name__}",
                "description": (
                    f"Write the same values to every {model_cls.__name__} named by `ids`, or to every one "
                    "the X-Filter header answers but `except`, in one transaction"
                ),
                "response_model": list[ModelItem[model_cls]],
                "responses": {
                    404: {"model": ErrorMessage, "description": "An item not found"},
                    422: {"model": ErrorMessage, "description": "Batch without records or past its bound"},
                },
                **options,
            }
        )


class BatchDeleteApiRouteAction(BaseApiRouteAction):
    """Every record of a batch deleted, in one transaction."""

    name = "batch_delete"

    @classmethod
    def should_register(cls, options: RouteModelOptions) -> bool:
        return bool(options.get(cls.name, options.get("delete", cls.default_options)))

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        router.add_api_route(
            **{
                "path": "/batch",
                "endpoint": generate_batch_delete(model_cls),
                "methods": ["DELETE"],
                "summary": f"Delete a batch of {model_cls.__name__}",
                "description": (
                    f"Delete every {model_cls.__name__} named by `ids`, or every one the X-Filter header "
                    "answers but `except`, in one transaction"
                ),
                "status_code": 204,
                "responses": {
                    404: {"model": ErrorMessage, "description": "An item not found"},
                    422: {"model": ErrorMessage, "description": "Batch without records or past its bound"},
                },
                **options,
            }
        )


class BatchDuplicateApiRouteAction(BaseApiRouteAction):
    """A copy of every record of a batch, in one transaction. Off unless the
    model asks for it: a copy carries what its fields declare copyable."""

    name = "batch_duplicate"
    default_options = False

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        router.add_api_route(
            **{
                "path": "/batch/duplicate",
                "endpoint": generate_batch_duplicate(cast(type[BaseModel], model_cls)),
                "methods": ["POST"],
                "summary": f"Duplicate a batch of {model_cls.__name__}",
                "description": (
                    f"Create a copy of every {model_cls.__name__} named by `ids`, or of every one the X-Filter "
                    "header answers but `except`, in one transaction"
                ),
                "response_model": list[ModelItem[model_cls]],
                "responses": {
                    404: {"model": ErrorMessage, "description": "An item not found"},
                    422: {"model": ErrorMessage, "description": "Batch without records or past its bound"},
                },
                **options,
            }
        )


def generate_batch_patch[M: BaseModel | BaseView](model_cls: type[M]) -> Callable[..., Any]:
    body_model = create_model(
        f"{model_cls.__name__}-BatchUpdate",
        __base__=BatchRecords,
        values=(generate_input_patch_model(model_cls), ...),
    )

    async def batch_patch(
        request: Request,
        body: Any = Body(),
        fields: str | None = FieldSelectorHeader(),
        filters: str | None = FilterHeader(),
    ) -> Any:
        return await batch_patch_action(request, model_cls, body, body.values, filters=filters, fields=fields)

    batch_patch.__annotations__["body"] = body_model

    return batch_patch


def generate_batch_delete[M: BaseModel | BaseView](model_cls: type[M]) -> Callable[..., Any]:
    async def batch_delete(
        request: Request,
        body: BatchRecords = Body(),
        filters: str | None = FilterHeader(),
    ) -> None:
        await batch_delete_action(request, model_cls, body, filters=filters)

    return batch_delete


def generate_batch_duplicate[M: BaseModel](model_cls: type[M]) -> Callable[..., Any]:
    async def batch_duplicate(
        request: Request,
        body: BatchRecords = Body(),
        fields: str | None = FieldSelectorHeader(),
        filters: str | None = FilterHeader(),
    ) -> Any:
        return await batch_duplicate_action(request, model_cls, body, filters=filters, fields=fields)

    return batch_duplicate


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
        _ensure_within(model_cls, len(wanted), limit)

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
        _ensure_within(
            model_cls, await query.database.fetch_val(select(func.count()).select_from(ids.subquery())), limit
        )

    found = [row[0] for row in await query.database.fetch_all(ids.order_by(table.c.id))]

    if records.ids is not None and len(found) != len(wanted):
        raise ObjectNotFound()

    return found


def _ensure_within(model_cls: type, count: int, limit: int) -> None:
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


@transaction
async def batch_patch_action[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    records: BatchRecords,
    values: BaseModel,
    filters: str | None = None,
    fields: str | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> list[M | dict[str, Any]]:
    try:
        limit = get_service(BaseSettings).orm_max_limit_write
        ids = await batch_record_ids(request, model_cls, records, filters, limit, transformers)

        return [
            await apply_patch_item(
                request,
                model_cls,
                item_id,
                values.model_copy(),
                fields=fields,
                transformers=transformers,
                transformers_ctx=dict(transformers_ctx or {}),
            )
            for item_id in ids
        ]
    except Exception as e:
        handle_action_exception(e, model_cls)


@transaction
async def batch_delete_action[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    records: BatchRecords,
    filters: str | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> None:
    try:
        limit = get_service(BaseSettings).orm_max_limit_delete
        ids = await batch_record_ids(request, model_cls, records, filters, limit, transformers)

        for item_id in ids:
            try:
                await apply_delete_item(
                    request,
                    model_cls,
                    item_id,
                    transformers=transformers,
                    transformers_ctx=dict(transformers_ctx or {}),
                )
            except ObjectNotFound:
                # Read in the batch, then taken by the cascade of a record
                # deleted before it.
                continue
    except Exception as e:
        handle_action_exception(e, model_cls)


@transaction
async def batch_duplicate_action[M: BaseModel](
    request: Request,
    model_cls: type[M],
    records: BatchRecords,
    filters: str | None = None,
    fields: str | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    try:
        limit = get_service(BaseSettings).orm_max_limit_write
        ids = await batch_record_ids(request, model_cls, records, filters, limit, transformers)
        vtr = get_service(ViewTransformerRegistry)
        ctx = {**(transformers_ctx or {}), "fields": fields}
        copies = []

        for record in await model_cls.query.filter(R("id", "in", ids)).order_by("id").all():
            duplicate = await record.duplicate()
            dump = await filter_selected_fields(duplicate, fields)

            for transformer in vtr.get_transformers(GetViewTransformer, model_cls, transformers):
                dump = await transformer.get_view(request, duplicate, dump, ctx)

            copies.append(dump)

        return copies
    except Exception as e:
        handle_action_exception(e, model_cls)


__all__ = [
    "BatchDeleteApiRouteAction",
    "BatchDuplicateApiRouteAction",
    "BatchPatchApiRouteAction",
    "BatchRecords",
    "apply_delete_item",
    "batch_delete_action",
    "batch_duplicate_action",
    "batch_patch_action",
    "batch_record_ids",
    "generate_batch_delete",
    "generate_batch_duplicate",
    "generate_batch_patch",
]
