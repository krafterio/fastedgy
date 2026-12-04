# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body

from fastedgy.api_route_model.action import BaseApiRouteAction
from fastedgy.api_route_model.action.batch import ensure_batch_within
from fastedgy.api_route_model.actions.create_action import apply_create_item
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.params import FieldSelectorHeader
from fastedgy.api_route_model.registry import RouteModelActionOptions, RouteModelOptions, TypeModel
from fastedgy.api_route_model.types import ModelCreate, ModelItem
from fastedgy.api_route_model.view_transformer import BaseViewTransformer
from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.schemas import ErrorMessage


class BatchCreateApiRouteAction(BaseApiRouteAction):
    """Several records created, in one transaction."""

    name = "batch_create"

    @classmethod
    def should_register(cls, options: RouteModelOptions) -> bool:
        return bool(options.get(cls.name, options.get("create", cls.default_options)))

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        router.add_api_route(
            **{
                "path": "/batch",
                "endpoint": generate_batch_create(model_cls),
                "methods": ["POST"],
                "summary": f"Create a batch of {model_cls.__name__}",
                "description": f"Create one {model_cls.__name__} per item of the body, in one transaction",
                "response_model": list[ModelItem[model_cls]],
                "responses": {
                    400: {"model": ErrorMessage, "description": "Invalid relation operation"},
                    422: {"model": ErrorMessage, "description": "Batch past its bound"},
                },
                **options,
            }
        )


def generate_batch_create[M: BaseModel | BaseView](model_cls: type[M]) -> Callable[..., Any]:
    async def batch_create(
        request: Request,
        items: Any = Body(),
        fields: str | None = FieldSelectorHeader(),
    ) -> Any:
        return await batch_create_action(request, model_cls, items, fields=fields)

    batch_create.__annotations__["items"] = list[ModelCreate[model_cls]]

    return batch_create


@transaction
async def batch_create_action[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    items: list[BaseModel],
    fields: str | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> list[M | dict[str, Any]]:
    try:
        ensure_batch_within(model_cls, len(items), get_service(BaseSettings).orm_max_limit_write)

        return [
            await apply_create_item(
                request,
                model_cls,
                item_data,
                fields=fields,
                transformers=transformers,
                transformers_ctx=dict(transformers_ctx or {}),
            )
            for item_data in items
        ]
    except Exception as e:
        handle_action_exception(e, model_cls)


__all__ = [
    "BatchCreateApiRouteAction",
    "batch_create_action",
    "generate_batch_create",
]
