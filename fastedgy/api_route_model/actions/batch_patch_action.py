# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body

from fastedgy.api_route_model.action import BaseApiRouteAction, generate_input_patch_model
from fastedgy.api_route_model.action.batch import BatchRecords, batch_record_ids
from fastedgy.api_route_model.actions.patch_action import apply_patch_item
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.params import FieldSelectorHeader, FilterHeader
from fastedgy.api_route_model.registry import RouteModelActionOptions, RouteModelOptions, TypeModel
from fastedgy.api_route_model.types import ModelItem
from fastedgy.api_route_model.view_transformer import BaseViewTransformer
from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.schemas import ErrorMessage, create_model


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


__all__ = [
    "BatchPatchApiRouteAction",
    "batch_patch_action",
    "generate_batch_patch",
]
