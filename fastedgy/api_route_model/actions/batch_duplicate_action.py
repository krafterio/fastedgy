# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from typing import Any, cast

from fastapi import APIRouter, Body

from fastedgy.api_route_model.action import BaseApiRouteAction
from fastedgy.api_route_model.action.batch import BatchRecords, batch_record_ids
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.params import FieldSelectorHeader, FilterHeader
from fastedgy.api_route_model.registry import RouteModelActionOptions, TypeModel, ViewTransformerRegistry
from fastedgy.api_route_model.types import ModelItem
from fastedgy.api_route_model.view_transformer import BaseViewTransformer, GetViewTransformer
from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.models.base import BaseModel
from fastedgy.orm import transaction
from fastedgy.orm.field_selector import filter_selected_fields
from fastedgy.orm.filter import R
from fastedgy.schemas import ErrorMessage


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


def generate_batch_duplicate[M: BaseModel](model_cls: type[M]) -> Callable[..., Any]:
    async def batch_duplicate(
        request: Request,
        body: BatchRecords = Body(),
        fields: str | None = FieldSelectorHeader(),
        filters: str | None = FilterHeader(),
    ) -> Any:
        return await batch_duplicate_action(request, model_cls, body, filters=filters, fields=fields)

    return batch_duplicate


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
    "BatchDuplicateApiRouteAction",
    "batch_duplicate_action",
    "generate_batch_duplicate",
]
