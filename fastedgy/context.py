# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from fastedgy.http import Request
    from fastedgy.models.user import BaseUser as User
    from fastedgy.models.workspace import BaseWorkspace as Workspace
    from fastedgy.models.workspace_extra_field import (
        BaseWorkspaceExtraField as WorkspaceExtraField,
    )
    from fastedgy.models.workspace_user import BaseWorkspaceUser as WorkspaceUser


_current_request: "ContextVar[Request | None]" = ContextVar("current_request", default=None)


def set_request(request: "Request | None") -> Token:
    return _current_request.set(request)


def get_request() -> "Request | None":
    return _current_request.get()


def reset_request(token: Token) -> None:
    _current_request.reset(token)


def set_timezone(timezone: str | ZoneInfo) -> None:
    req = get_request()
    if req:
        req.state.timezone = ZoneInfo(timezone) if isinstance(timezone, str) else timezone


def has_timezone() -> bool:
    req = get_request()
    return req is not None and hasattr(req.state, "timezone") and req.state.timezone is not None


def get_timezone() -> ZoneInfo:
    req = get_request()

    if req and hasattr(req.state, "timezone"):
        return req.state.timezone

    from fastedgy.timezone import get_timezone_info

    return get_timezone_info()


_locale: ContextVar[str | None] = ContextVar("context_locale", default=None)
_scoped_locale: ContextVar[str | None] = ContextVar("context_scoped_locale", default=None)


def set_locale(locale: str | None) -> None:
    """Set the locale of the request, or of the current context outside one (a queued task, a command)."""
    req = get_request()
    if req:
        req.state.locale = locale
    else:
        _locale.set(locale)


@contextmanager
def locale(code: str) -> Generator[None]:
    """Read and write in another locale for the duration of a `with` block.

    Wins over the locale of the request, so a route, a task or a command can
    write the translation of another language:

        with context.locale("fr"):
            product.name = "Chaise"
            await product.save()
    """
    token = _scoped_locale.set(code)

    try:
        yield
    finally:
        _scoped_locale.reset(token)


def get_locale() -> str:
    from fastedgy.config import BaseSettings
    from fastedgy.dependencies import get_service

    scoped = _scoped_locale.get()

    if scoped:
        return scoped

    req = get_request()

    if req and getattr(req.state, "locale", None):
        return req.state.locale

    # Set outside a request, it yields to the requests made within its context: a test calling the app in process.
    return _locale.get() or get_service(BaseSettings).fallback_locale


def get_fallback_locale() -> str:
    from fastedgy.config import BaseSettings
    from fastedgy.dependencies import get_service

    return get_service(BaseSettings).fallback_locale


def set_user(user: "User | None") -> None:
    req = get_request()
    if req:
        req.state.user = user


def get_user() -> "User | None":
    req = get_request()

    return req.state.user if req and hasattr(req.state, "user") else None


def get_user_id() -> int | None:
    user = get_user()
    return user.id if user else None


def set_workspace(workspace: "Workspace | None") -> None:
    req = get_request()
    if req:
        req.state.workspace = workspace


def get_workspace() -> "Workspace | None":
    req = get_request()

    return req.state.workspace if req and hasattr(req.state, "workspace") else None


def get_workspace_id() -> int | None:
    workspace = get_workspace()
    return workspace.id if workspace else None


def set_workspace_user(workspace_user: "WorkspaceUser | None") -> None:
    req = get_request()
    if req:
        req.state.workspace_user = workspace_user


def get_workspace_user() -> "WorkspaceUser | None":
    req = get_request()

    return req.state.workspace_user if req and hasattr(req.state, "workspace_user") else None


def set_workspace_extra_fields(
    extra_fields: "list[WorkspaceExtraField] | None",
) -> None:
    fields_map: "dict[str, list[WorkspaceExtraField]] | None" = None

    if extra_fields:
        fields_map = {}

        for field in extra_fields:
            if not field.model:
                continue

            model_name = field.model.name

            if model_name not in fields_map:
                fields_map[model_name] = []

            fields_map[model_name].append(field)

    req = get_request()
    if req:
        req.state.workspace_extra_fields = fields_map


def get_workspace_extra_fields_by_model() -> "dict[str, list[WorkspaceExtraField]]":
    """Every declared field, grouped by the model it extends.

    Read once by whoever walks the whole catalogue, rather than once per model."""
    req = get_request()

    return (req.state.workspace_extra_fields if req and hasattr(req.state, "workspace_extra_fields") else None) or {}


def get_workspace_extra_fields(
    model_name: str | None = None,
) -> "list[WorkspaceExtraField]":
    all_fields = []
    current_fields = get_workspace_extra_fields_by_model()

    if not model_name:
        for fields in current_fields.values():
            all_fields.extend(fields)
    else:
        if model_name in current_fields:
            all_fields.extend(current_fields[model_name])

    return all_fields


def get_map_workspace_extra_fields(model_name: str) -> "dict[str, WorkspaceExtraField]":
    fields = get_workspace_extra_fields(model_name)

    return {str(field.name): field for field in fields}


_params: ContextVar[dict[str, Any]] = ContextVar("context_params", default={})


@contextmanager
def params(**values: Any) -> Generator[None]:
    """Scope extra context parameters to a `with` block.

    Available anywhere via `get_param(...)` for the duration of the block
    (request, queue task or plain call), then automatically restored. Lets a
    trusted flow toggle a global filter from its `apply` predicate:

        with context.params(skip_access_control=True):
            await membership.save()
    """
    token = _params.set({**_params.get(), **values})

    try:
        yield
    finally:
        _params.reset(token)


def get_param(name: str, default: Any = None) -> Any:
    return _params.get().get(name, default)


def get_params() -> dict[str, Any]:
    return dict(_params.get())


__all__ = [
    "get_fallback_locale",
    "get_locale",
    "get_map_workspace_extra_fields",
    "get_workspace_extra_fields_by_model",
    "get_param",
    "get_params",
    "get_request",
    "get_timezone",
    "get_user",
    "get_workspace",
    "get_workspace_extra_fields",
    "get_workspace_user",
    "locale",
    "params",
    "reset_request",
    "set_locale",
    "set_request",
    "set_timezone",
    "set_user",
    "set_workspace",
    "set_workspace_extra_fields",
    "set_workspace_user",
]
