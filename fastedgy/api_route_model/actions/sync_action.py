# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""Batch sync action: apply a client outbox in one transactional request.

Offline-first clients (flutter_fastedgy) buffer their writes while
disconnected and replay them on reconnect. This action lets them apply the
buffered updates/deletes of one model in a single request, resolving
conflicts server-side with a per-field three-way merge:

- each operation carries the ``base`` snapshot of the record as the client
  knew it; fields the server changed since that base conflict with the
  buffered ones;
- buffered fields disjoint from the server changes always apply (both writes
  survive);
- overlapping fields are resolved last-writer-wins (server ``updated_at`` vs
  the operation ``created_at``) and the patch is reduced accordingly;
- a delete loses to a fresher server write (the record is returned instead).

Creates are intentionally NOT handled here: they often carry model-specific
semantics (factories, side effects) and stay on their regular POST route.

The action is opt-in: enable it per model with
``@api_route_model(sync=True)``. Custom routes can reuse
:func:`sync_items_action` directly (like the other ``*_action`` helpers) and
pass a pre-scoped ``query`` to restrict the reachable records.

Allowed operations align with the model's route configuration: a model that
disables the ``patch`` (resp. ``delete``) action rejects ``update`` (resp.
``delete``) sync operations with a 403. Override with
``@api_route_model(sync={"ops": ["update"]})`` or the ``ops`` parameter of
:func:`sync_items_action` when a custom route needs a stricter policy.

``@api_route_model(sync={"mode": "partial"})`` declares how much of the model
the client should mirror (see :func:`sync_mode`). It changes nothing
server-side: the mode only travels through the metadata.
"""

import json
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast

from fastapi import APIRouter, Body, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from pydantic_core import to_jsonable_python
from sqlalchemy.exc import IntegrityError

from fastedgy.api_route_model.action import BaseApiRouteAction
from fastedgy.api_route_model.action.generators import generate_input_patch_model
from fastedgy.api_route_model.actions.delete_action import DeleteApiRouteAction, delete_item_action
from fastedgy.api_route_model.actions.patch_action import PatchApiRouteAction, patch_item_action
from fastedgy.api_route_model.registry import (
    CONSOLE_ROUTE_MODEL_REGISTRY_TOKEN,
    RouteModelActionOptions,
    RouteModelOptions,
    RouteModelRegistry,
    TypeModel,
)
from fastedgy.dependencies import get_service
from fastedgy.http import Request
from fastedgy.i18n import _t
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import transaction
from fastedgy.orm.field_selector import filter_selected_fields
from fastedgy.orm.manager import BaseManager
from fastedgy.orm.query import QuerySet
from fastedgy.orm.transaction import with_transaction
from fastedgy.schemas import BaseModel as BaseSchema
from fastedgy.schemas import Field
from fastedgy.text_merge import merge_text_blocks
from fastedgy.timezone import ensure_aware

MAX_SYNC_OPERATIONS = 500

DEFAULT_SYNC_MODE = "full"

# Modes a model may declare. "none" is derived from the absence of the sync
# action, so opting out has a single spelling: dropping the action.
CONFIGURABLE_SYNC_MODES = ("full", "partial")

SYNC_MODES = ("none", *CONFIGURABLE_SYNC_MODES)


class SyncOperation(BaseSchema):
    op: Literal["update", "delete"]
    id: int
    payload: dict[str, Any] | None = None
    base: dict[str, Any] | None = None
    created_at: datetime | None = None


class SyncOperationResult(BaseSchema):
    id: int
    status: Literal["applied", "merged", "conflict", "deleted", "rejected"]
    record: dict[str, Any] | None = None
    applied_fields: list[str] | None = None
    discarded_fields: list[str] | None = None
    detail: str | None = None


class SyncApplyInput(BaseSchema):
    operations: list[SyncOperation] = Field(max_length=MAX_SYNC_OPERATIONS)


class SyncApplyResult(BaseSchema):
    results: list[SyncOperationResult]


class SyncApiRouteAction(BaseApiRouteAction):
    """Action applying a batch of buffered offline writes (opt-in)."""

    name = "sync"

    default_options = False

    @classmethod
    def register_route(cls, router: APIRouter, model_cls: TypeModel, options: RouteModelActionOptions) -> None:
        """Register the sync route."""
        options = cast(RouteModelActionOptions, dict(options))
        ops = cast("Sequence[str] | None", options.pop("ops", None))
        # Client-side directive only (see sync_mode): never a route argument.
        # Validated here so a typo fails the boot, not the first request that
        # happens to generate the metadata.
        mode = options.pop("mode", None)

        if mode is not None:
            validate_sync_mode(str(mode))

        router.add_api_route(
            **{
                "path": "/sync",
                "endpoint": generate_sync_items(model_cls, ops),
                "methods": ["POST"],
                "summary": f"Sync buffered {model_cls.__name__} writes",
                "description": (
                    f"Apply a batch of buffered offline {model_cls.__name__} updates/deletes "
                    "with per-field three-way merge conflict resolution"
                ),
                "response_model": SyncApplyResult,
                **options,
            }
        )


def generate_sync_items[M: BaseModel | BaseView](
    model_cls: type[M],
    ops: Sequence[str] | None = None,
) -> Callable[..., Any]:
    async def sync_items(
        request: Request,
        data: SyncApplyInput = Body(),
    ) -> Any:
        return await sync_items_action(request, model_cls, data.operations, ops=ops)

    return sync_items


@transaction
async def sync_items_action[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    operations: list[SyncOperation],
    query: QuerySet | BaseManager | None = None,
    ops: Sequence[str] | None = None,
) -> SyncApplyResult:
    allowed = tuple(ops) if ops is not None else allowed_sync_ops(model_cls)

    for operation in operations:
        if operation.op not in allowed:
            raise HTTPException(
                status_code=403,
                detail=_t(
                    "Sync operation '{op}' is not allowed for {model}", op=operation.op, model=model_cls.__name__
                ),
            )

    results = [await _guarded_apply(request, model_cls, operation, query) for operation in operations]

    return SyncApplyResult(results=results)


async def _guarded_apply[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    operation: SyncOperation,
    query: QuerySet | BaseManager | None = None,
) -> SyncOperationResult:
    """Apply one operation in its own savepoint.

    An applicative failure (invalid payload, integrity violation, 4xx raised
    by the nested actions) only rejects that operation — the savepoint is
    rolled back and the rest of the batch still applies. Server errors and
    serialization conflicts propagate (the outer transaction handles them)."""
    try:
        return await with_transaction(lambda: _apply(request, model_cls, operation, query))
    except (RequestValidationError, ValidationError) as error:
        detail = str(error)
    except IntegrityError as error:
        detail = str(getattr(error, "orig", error))
    except HTTPException as error:
        if error.status_code >= 500:
            raise

        detail = error.detail if isinstance(error.detail, str) else str(error.detail)

    return SyncOperationResult(id=operation.id, status="rejected", detail=detail)


def is_sync_enabled(model_cls: TypeModel) -> bool:
    """Whether the opt-in ``sync`` action is enabled on the model's route config.

    Drives the ``synchronizable`` metadata flag: a model exposes offline sync as
    soon as its ``api_route_model`` registers the ``sync`` action.
    """
    return SyncApiRouteAction.should_register(registered_actions_options(model_cls))


def validate_sync_mode(mode: str) -> str:
    """Validate a configured replication mode, or raise on a typo.

    ``none`` is derived (the model has no sync action), never configured, so it
    is rejected here to keep a single way of opting out: dropping the action.
    """
    if mode not in CONFIGURABLE_SYNC_MODES:
        allowed = ", ".join(f"'{value}'" for value in CONFIGURABLE_SYNC_MODES)

        raise ValueError(f"Sync mode '{mode}' is not supported, expected one of {allowed}")

    return mode


def sync_mode(model_cls: TypeModel) -> str:
    """The replication regime the client should apply to this model.

    ``full`` mirrors every record (paginated manifest, then a delta fetch),
    ``partial`` mirrors only what the reads happened to return — nothing is
    pre-downloaded — while still buffering the writes. Drives the
    ``synchronizable_mode`` metadata field; a model without the sync action is
    ``none``.
    """
    options = registered_actions_options(model_cls)

    if not SyncApiRouteAction.should_register(options):
        return "none"

    configured = options.get(SyncApiRouteAction.name, SyncApiRouteAction.default_options)

    if not isinstance(configured, dict) or "mode" not in configured:
        return DEFAULT_SYNC_MODE

    return validate_sync_mode(str(configured["mode"]))


def allowed_sync_ops(model_cls: TypeModel) -> tuple[str, ...]:
    """The sync operations the model's route configuration allows.

    Aligns with the other generated actions: ``update`` requires the ``patch``
    action to be enabled, ``delete`` the ``delete`` action. An unregistered
    model falls back to the action defaults (both enabled).
    """
    options = registered_actions_options(model_cls)
    ops: list[str] = []

    if PatchApiRouteAction.should_register(options):
        ops.append("update")

    if DeleteApiRouteAction.should_register(options):
        ops.append("delete")

    return tuple(ops)


def registered_actions_options(model_cls: TypeModel) -> RouteModelOptions:
    for registry_ref in (RouteModelRegistry, CONSOLE_ROUTE_MODEL_REGISTRY_TOKEN):
        try:
            registry = get_service(registry_ref)
        except Exception:
            continue

        if registry.is_model_registered(model_cls):
            return cast(RouteModelOptions, registry.get_model_options(model_cls).get("actions", {}))

    return cast(RouteModelOptions, {})


async def _apply[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    operation: SyncOperation,
    query: QuerySet | BaseManager | None = None,
) -> SyncOperationResult:
    base_query = query if query is not None else model_cls.query  # type: ignore[attr-defined]
    item = await base_query.filter(id=operation.id).get_or_none()

    if item is None:
        return SyncOperationResult(
            id=operation.id,
            status="deleted" if operation.op == "update" else "applied",
        )

    current = await filter_selected_fields(item, None)

    if operation.op == "delete":
        if _server_is_newer(item, operation):
            return SyncOperationResult(id=operation.id, status="conflict", record=_jsonable(current))

        await delete_item_action(request, model_cls, operation.id, query)

        return SyncOperationResult(id=operation.id, status="applied")

    # Reduce to the PATCH schema surface (drops excluded/unknown fields) so
    # the merge and the reported applied_fields only cover real writes.
    writable = generate_input_patch_model(model_cls).model_fields
    payload = {field: value for field, value in (operation.payload or {}).items() if field in writable}
    server_changed = set(payload) if operation.base is None else _changed_fields(model_cls, operation.base, current)
    conflicts = [field for field in payload if field in server_changed]

    # Declared long-text fields resolve conflicts with a three-way line-based
    # merge instead of dropping a whole side.
    if conflicts:
        block_fields = _block_merge_fields(model_cls)
        server_newer = _server_is_newer(item, operation)

        for field in [f for f in conflicts if f in block_fields]:
            base_value = (operation.base or {}).get(field)
            server_value = current.get(field)
            client_value = payload.get(field)

            if isinstance(base_value, str) and isinstance(server_value, str) and isinstance(client_value, str):
                payload[field] = merge_text_blocks(
                    base_value, server_value, client_value, prefer_client=not server_newer
                )
                conflicts.remove(field)

    if conflicts and _server_is_newer(item, operation):
        for field in conflicts:
            payload.pop(field, None)

        if not payload:
            return SyncOperationResult(
                id=operation.id,
                status="conflict",
                record=_jsonable(current),
                discarded_fields=conflicts,
            )

        record = await _patch(request, model_cls, operation.id, payload, query)

        return SyncOperationResult(
            id=operation.id,
            status="merged",
            record=_jsonable(record),
            applied_fields=sorted(payload),
            discarded_fields=conflicts,
        )

    record = await _patch(request, model_cls, operation.id, payload, query)

    return SyncOperationResult(
        id=operation.id,
        status="applied",
        record=_jsonable(record),
        applied_fields=sorted(payload),
    )


async def _patch[M: BaseModel | BaseView](
    request: Request,
    model_cls: type[M],
    item_id: int,
    payload: dict[str, Any],
    query: QuerySet | BaseManager | None = None,
) -> dict[str, Any]:
    try:
        item_data = generate_input_patch_model(model_cls)(**payload)
    except ValidationError as error:
        raise RequestValidationError(error.errors()) from error

    result = await patch_item_action(request, model_cls, item_id, item_data, query)

    if isinstance(result, dict):
        return result

    return await filter_selected_fields(cast(Any, result), None)


def _changed_fields[M: BaseModel | BaseView](
    model_cls: type[M],
    base: dict[str, Any],
    current: dict[str, Any],
) -> set[str]:
    """The fields the server changed since the client snapshot.

    Only the fields the base carries are diffable: a field the client never
    read is a field it cannot be in conflict with."""
    fields = set(base) - _server_managed_fields(model_cls)

    return {field for field in fields if not _same_value(base.get(field), current.get(field))}


def _comparable(value: Any) -> Any:
    """Normalize a value for the three-way diff.

    A to-one relation serializes as an object whose shape depends on the
    selection (the client base may hold ``{"id", "name"}`` where the server
    holds ``{"id"}``): compare relations by id only. Everything else goes
    through the JSON normalization the API responses use, so both sides of the
    diff spell a value the same way."""
    if isinstance(value, dict) and "id" in value:
        return value["id"]

    return to_jsonable_python(value, fallback=str)


def _same_value(base_value: Any, current_value: Any) -> bool:
    """Whether two normalized values mean the same thing.

    Two spellings survive the normalization and must not read as a change: the
    same instant in two timezones (the serializer follows the request), and a
    number the client received as a literal where the server holds a decimal."""
    left = _comparable(base_value)
    right = _comparable(current_value)

    if left == right:
        return True

    if isinstance(left, str) and isinstance(right, str):
        instant = _as_instant(left)

        return instant is not None and instant == _as_instant(right)

    number = _as_number(left)

    return number is not None and number == _as_number(right)


def _as_instant(value: str) -> datetime | None:
    try:
        return ensure_aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _as_number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None

    try:
        return Decimal(str(value))
    except InvalidOperation, ValueError:
        return None


def _block_merge_fields(model_cls: type[BaseModel | BaseView]) -> set[str]:
    fields: dict[str, Any] = getattr(model_cls.meta, "fields", {})

    return {name for name, field in fields.items() if getattr(field, "merge_blocks", False)}


def _server_managed_fields(model_cls: type[BaseModel | BaseView]) -> set[str]:
    from fastedgy.api_route_model.action.relations import is_relation_field

    fields: dict[str, Any] = getattr(model_cls.meta, "fields", {})

    # To-many relations are excluded from the diff: their payload values are
    # operation lists ([["link", id]], ...), not comparable state — they always
    # apply (the relation guard still authorizes them).
    return {
        name
        for name, field in fields.items()
        if getattr(field, "primary_key", False)
        or getattr(field, "read_only", False)
        or getattr(field, "auto_now", False)
        or getattr(field, "auto_now_add", False)
        or is_relation_field(field)
    }


def _server_is_newer(item: BaseModel | BaseView, operation: SyncOperation) -> bool:
    updated_at = getattr(item, "updated_at", None)

    if updated_at is None or operation.created_at is None:
        return False

    return ensure_aware(updated_at) > ensure_aware(operation.created_at)


def _jsonable(record: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(record, default=str))


__all__ = [
    "SyncApiRouteAction",
    "SyncApplyInput",
    "SyncApplyResult",
    "SyncOperation",
    "SyncOperationResult",
    "allowed_sync_ops",
    "is_sync_enabled",
    "registered_actions_options",
    "sync_items_action",
]
