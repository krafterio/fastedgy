# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body

from fastedgy.api_route_model.action import BaseApiRouteAction
from fastedgy.api_route_model.action.batch import BatchRecords, batch_record_ids
from fastedgy.api_route_model.actions.delete_action import apply_delete_item
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.params import FilterHeader
from fastedgy.api_route_model.registry import RouteModelActionOptions, RouteModelOptions, TypeModel
from fastedgy.api_route_model.view_transformer import BaseViewTransformer
from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.orm.exceptions import ObjectNotFound
from fastedgy.schemas import ErrorMessage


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


def generate_batch_delete[M: BaseModel | BaseView](model_cls: type[M]) -> Callable[..., Any]:
    async def batch_delete(
        request: Request,
        body: BatchRecords = Body(),
        filters: str | None = FilterHeader(),
    ) -> None:
        await batch_delete_action(request, model_cls, body, filters=filters)

    return batch_delete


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


__all__ = [
    "BatchDeleteApiRouteAction",
    "batch_delete_action",
    "generate_batch_delete",
]
