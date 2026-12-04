# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, HTTPException

from fastedgy.api_route_model.action import (
    BaseApiRouteAction,
    clean_empty_strings,
)
from fastedgy.api_route_model.exception import handle_action_exception
from fastedgy.api_route_model.params import FieldSelectorHeader
from fastedgy.api_route_model.registry import (
    RouteModelActionOptions,
    TypeModel,
    ViewTransformerRegistry,
)
from fastedgy.api_route_model.types import ModelCreate, ModelItem
from fastedgy.api_route_model.view_transformer import (
    BaseViewTransformer,
    GetViewTransformer,
    PostSaveTransformer,
    PreSaveTransformer,
)
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.orm.field_selector import filter_selected_fields
from fastedgy.schemas import ErrorMessage
from fastedgy.timezone import ensure_aware


class CreateApiRouteAction(BaseApiRouteAction):
    """Action for creating model instance."""

    name = "create"

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        """Register the create route."""
        router.add_api_route(
            **{
                "path": "",
                "endpoint": generate_create_item(model_cls),
                "methods": ["POST"],
                "summary": f"Create {model_cls.__name__}",
                "description": f"Create a new {model_cls.__name__} item",
                "response_model": ModelItem[model_cls],
                "responses": {400: {"model": ErrorMessage, "description": "Invalid relation operation"}},
                **options,
            }
        )


def generate_create_item[M: BaseModel | BaseView](
    model_cls: type[M],
) -> Callable[..., Any]:
    async def create_item(
        request: Request,
        item_data: Any = Body(...),
        fields: str | None = FieldSelectorHeader(),
    ) -> Any:
        return await create_item_action(
            request,
            model_cls,
            item_data,
            fields=fields,
        )

    create_item.__annotations__["item_data"] = ModelCreate[model_cls]

    return create_item


@transaction
async def create_item_action[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    item_data: BaseModel,
    fields: str | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> M | dict[str, Any]:
    try:
        return await apply_create_item(request, model_cls, item_data, fields, transformers, transformers_ctx)
    except Exception as e:
        handle_action_exception(e, model_cls)


async def apply_create_item[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    item_data: BaseModel,
    fields: str | None = None,
    transformers: list[type[BaseViewTransformer]] | None = None,
    transformers_ctx: dict[str, Any] | None = None,
) -> M | dict[str, Any]:
    """The body of the POST action, outside any transaction and error mapping."""
    from fastedgy.api_route_model.action import (
        is_foreign_key_field,
        is_relation_field,
        process_foreign_key_fields,
        process_relational_fields,
    )

    transformers_ctx = transformers_ctx or {}
    transformers_ctx["fields"] = fields

    from fastedgy.api_route_model.action.files import (
        FileWrites,
        begin_file_writes,
        discard_file_writes,
        end_file_writes,
        take_file_writes,
    )
    from fastedgy.orm.extra_fields import (
        complete_extra_field_values,
        merge_extra_field_values,
        pop_extra_field_values,
    )
    from fastedgy.orm.fields import validate_generic_reference_payload

    writes: FileWrites = {}

    try:
        clean_empty_strings(model_cls, item_data)

        dumped = item_data.model_dump(exclude_unset=True, warnings=False)
        validate_generic_reference_payload(model_cls, dumped)

        # Separate relational, foreign key and scalar fields
        relational_data = {}
        foreign_key_data = {}
        scalar_data = {}

        for key, value in dumped.items():
            field = model_cls.model_fields.get(key)

            if isinstance(value, datetime):
                value = ensure_aware(value)

            if field and is_relation_field(field):
                relational_data[key] = value
            elif field and is_foreign_key_field(field):
                foreign_key_data[key] = value
            else:
                scalar_data[key] = value

        extra_values = complete_extra_field_values(model_cls, pop_extra_field_values(model_cls, scalar_data))

        if extra_values:
            scalar_data["extra"] = merge_extra_field_values(None, extra_values)

        # Resolve foreign keys to their ids (creating/updating related records as needed)
        resolved_fk, deferred_fk_deletes = await process_foreign_key_fields(model_cls, foreign_key_data)
        scalar_data.update(resolved_fk)

        uploads = take_file_writes(model_cls, scalar_data)

        # Create instance with scalar fields only. A ValueError raised by a
        # field's input transformation (e.g. a generic reference pointing to a
        # model outside its allowed targets) is invalid client data, not a
        # server error.
        try:
            item = model_cls(**scalar_data)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

        writes = await begin_file_writes(request, model_cls, item, uploads, transformers_ctx, transformers)

        for name, write in writes.items():
            setattr(item_data, name, write.path)

        vtr = get_service(ViewTransformerRegistry)

        for transformer in vtr.get_transformers(PreSaveTransformer, model_cls, transformers):
            await transformer.pre_save(request, item, item_data, transformers_ctx, True)
            override = transformers_ctx.pop("override_item", None)
            if override is not None:
                item = override

        if not transformers_ctx.get("skip_save"):
            await item.save()
            await item.load()

            # Delete records targeted by a foreign key delete operation, now that
            # the instance no longer references them.
            for record in deferred_fk_deletes:
                await record.delete()

            await end_file_writes(request, model_cls, item, writes, transformers_ctx, transformers)
        else:
            await discard_file_writes(writes)

        # Process relational fields after save
        await process_relational_fields(item, model_cls, relational_data)

        for transformer in vtr.get_transformers(PostSaveTransformer, model_cls, transformers):
            await transformer.post_save(request, item, item_data, transformers_ctx, True)

        item_dump = await filter_selected_fields(item, fields)

        for transformer in vtr.get_transformers(GetViewTransformer, model_cls, transformers):
            item_dump = await transformer.get_view(request, item, item_dump, transformers_ctx)

        return item_dump
    except Exception:
        await discard_file_writes(writes)
        raise


__all__ = [
    "CreateApiRouteAction",
    "apply_create_item",
    "create_item_action",
    "generate_create_item",
]
