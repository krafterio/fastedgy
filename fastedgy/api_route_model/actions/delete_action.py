# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Path

from fastedgy.api_route_model.action import BaseApiRouteAction
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.registry import (
    BaseViewTransformer,
    RouteModelActionOptions,
    TypeModel,
    ViewTransformerRegistry,
)
from fastedgy.api_route_model.view_transformer import (
    PostDeleteTransformer,
    PreDeleteTransformer,
    PreLoadRecordViewTransformer,
)
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.orm.manager import BaseManager
from fastedgy.orm.query import QuerySet
from fastedgy.schemas import ErrorMessage


class DeleteApiRouteAction(BaseApiRouteAction):
    """Action for deleting model instance."""

    name = "delete"

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        """Register the delete route."""
        router.add_api_route(
            **{
                "path": "/{item_id}",
                "endpoint": generate_delete_item(model_cls),
                "methods": ["DELETE"],
                "summary": f"Delete {model_cls.__name__}",
                "description": f"Delete a {model_cls.__name__} by its ID",
                "status_code": 204,
                "responses": {404: {"model": ErrorMessage, "description": "Item not found"}},
                **options,
            }
        )


def generate_delete_item[M: BaseModel | BaseView](
    model_cls: type[M],
) -> Callable[[Request, int], Coroutine[Any, Any, None]]:
    async def delete_item(
        request: Request,
        item_id: int = Path(..., description="Item ID"),
    ) -> None:
        return await delete_item_action(
            request,
            model_cls,
            item_id,
        )

    return delete_item


@transaction
async def delete_item_action[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    item_id: int,
    query: QuerySet | BaseManager | None = None,
    not_found_message: str = "Enregistrement non trouvé",
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> None:
    try:
        await apply_delete_item(request, model_cls, item_id, query, transformers, transformers_ctx)
    except Exception as e:
        handle_action_exception(e, model_cls, not_found_message)


async def apply_delete_item[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    item_id: int,
    query: QuerySet | BaseManager | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> None:
    """The body of the DELETE action, outside any transaction and error mapping."""
    vtr = get_service(ViewTransformerRegistry)
    transformers_ctx = {} if transformers_ctx is None else transformers_ctx
    if query is None:
        query = model_cls.query.get_queryset()
    elif isinstance(query, BaseManager):
        query = query.get_queryset()

    transformers_ctx["item_id"] = item_id
    for transformer in vtr.get_transformers(PreLoadRecordViewTransformer, model_cls, transformers):
        query = await transformer.pre_load_record(request, query, transformers_ctx)

    resolved_id = transformers_ctx.get("item_id", item_id)
    item = await query.filter(id=resolved_id).get()

    for transformer in vtr.get_transformers(PreDeleteTransformer, model_cls, transformers):
        await transformer.pre_delete(request, item, transformers_ctx)
        override = transformers_ctx.pop("override_item", None)
        if override is not None:
            item = override

    if not transformers_ctx.get("skip_delete"):
        await item.delete()

    for transformer in vtr.get_transformers(PostDeleteTransformer, model_cls, transformers):
        await transformer.post_delete(request, item, transformers_ctx)


__all__ = [
    "DeleteApiRouteAction",
    "apply_delete_item",
    "delete_item_action",
    "generate_delete_item",
]
