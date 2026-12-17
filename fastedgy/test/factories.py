# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""Factories and auth helpers shared by the test suite.

These helpers create records through the ORM so they work both for API tests
(seed data, then authenticate as a chosen user) and for pure database/ORM tests
that never touch the HTTP layer.
"""

from collections.abc import Generator
from contextlib import contextmanager
from functools import cache
from typing import Any

import httpx

from fastedgy import context
from fastedgy.http import Request


def make_request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    """Build a minimal ASGI request usable to drive the context in tests."""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": headers or [],
        }
    )


@contextmanager
def use_request(
    *,
    locale: str | None = None,
    timezone: str | None = None,
    user: Any = None,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Generator[Request]:
    """Run a block within a request context, optionally seeding locale/timezone/user/headers."""
    request = make_request(headers)
    token = context.set_request(request)

    try:
        if locale is not None:
            context.set_locale(locale)

        if timezone is not None:
            context.set_timezone(timezone)

        if user is not None:
            context.set_user(user)

        yield request
    finally:
        context.reset_request(token)


@cache
def hashed_password(raw: str) -> str:
    """The stored form of ``raw``, hashed once per distinct value.

    The password column only accepts a hash, and a KDF costs tens of
    milliseconds by design: hashing per test would dominate the suite runtime.
    A value that is already a hash is returned untouched, so a caller can pass
    either a clear password or one it hashed itself.
    """
    from fastedgy.depends.hasher import get_hasher_registry

    registry = get_hasher_registry()

    return raw if registry.is_hashed(raw) else registry.hash(raw)


async def create_user(
    email: str = "user@example.io",
    name: str | None = "John Doe",
    password: str = "secret",
    **extra,
):
    """Create and persist a User through the ORM (the dedicated user flow)."""
    from fastedgy.test.models.user import User

    user = User(email=email, name=name, password=hashed_password(password), **extra)
    await user.save()

    return user


async def create_workspace(slug: str = "acme", name: str | None = None, **extra):
    from fastedgy.test.models.workspace import Workspace

    workspace = Workspace(slug=slug, name=name, **extra)
    await workspace.save()

    return workspace


async def create_workspace_user(user, workspace, **extra):
    from fastedgy.test.models.workspace_user import WorkspaceUser

    workspace_user = WorkspaceUser(user=user, workspace=workspace, **extra)
    await workspace_user.save()

    return workspace_user


async def create_category(name: str = "Books", **extra):
    from fastedgy.test.models.category import Category

    category = Category(name=name, **extra)
    await category.save()

    return category


async def create_tag(name: str = "tag", **extra):
    from fastedgy.test.models.tag import Tag

    tag = Tag(name=name, **extra)
    await tag.save()

    return tag


async def create_product(name: str = "Laptop", price: str = "999.00", **extra):
    from fastedgy.test.models.product import Product

    product = Product(name=name, price=price, **extra)
    await product.save()

    return product


async def settle_queued_tasks() -> None:
    """Wait for the side effects of the last commits and for the queue to write the tasks they added."""
    from fastedgy.dependencies import get_service
    from fastedgy.orm.transaction import drain_signal_side_effects
    from fastedgy.queued_task import QueuedTasks

    await drain_signal_side_effects()
    queue = get_service(QueuedTasks)

    while (creation := queue._creation_task) is not None and not creation.done():
        await creation


async def run_queued_tasks(rounds: int = 10) -> int:
    """Run the tasks waiting in the queue as a worker does, those they queue in turn included, once the side effects
    of the last commits have queued theirs. Returns how many ran."""
    from fastedgy.dependencies import get_service
    from fastedgy.orm import Registry
    from fastedgy.orm.filter import R
    from fastedgy.queued_task import QueuedTaskState
    from fastedgy.queued_task.services.queue_worker import QueueWorker

    task_cls: Any = get_service(Registry).get_model("QueuedTask")
    ran = 0

    for _ in range(rounds):
        await settle_queued_tasks()
        tasks = await task_cls.global_query.filter(R("state", "=", QueuedTaskState.enqueued)).order_by("id").all()

        if not tasks:
            break

        for task in tasks:
            task.mark_as_doing()
            await task.save()
            await QueueWorker("test-worker").run_task(task)
            ran += 1

    return ran


def auth_token(user) -> str:
    """Mint an access token for an existing user, as a login would: with `auth_revoke_tokens_on_password_change`
    on, a change of its password revokes it."""
    from fastedgy.depends.security import create_access_token, token_claims

    return create_access_token(token_claims(user))


def authenticate(client: httpx.AsyncClient, user) -> httpx.AsyncClient:
    """Authenticate an HTTP client as the given user for subsequent requests."""
    client.headers["Authorization"] = f"Bearer {auth_token(user)}"

    return client


__all__ = [
    "run_queued_tasks",
    "settle_queued_tasks",
    "auth_token",
    "authenticate",
    "create_category",
    "create_product",
    "create_tag",
    "create_user",
    "hashed_password",
    "create_workspace",
    "create_workspace_user",
    "make_request",
    "use_request",
]
