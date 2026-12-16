# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""What the bulk writes of a queryset announce.

Edgy sends ``pre_update`` / ``post_update`` and ``pre_delete`` / ``post_delete`` for a queryset ``update()`` and
``delete()``, with the queryset as ``instance`` and no ``model_instance``, but nothing for the records handed in bulk.
"""

from typing import Any

from edgy.core.signals import Signal, pre_delete

post_bulk_create = Signal()
"""Sent with ``instance``, the queryset, and ``objs``, what was handed to it: the rows are written in one statement that
gives back no key, so neither the dicts nor the instances carry one."""

pre_bulk_update = Signal()
"""Sent with ``instance``, the queryset, ``objs``, the records as they are about to be written, and ``fields``, the
names of what is written."""


async def deleted_values(instance: Any, model_instance: Any, field: str = "id") -> list[Any]:
    """The ``field`` of every record a delete takes, for a ``pre_delete`` handler: the one deleted on its own, or the
    rows of the queryset deleted in bulk. A ``post_delete`` handler comes too late for these, the rows are gone.

    ``instance`` is not the record deleted: it is the queryset, or the record a cascade comes from."""
    if model_instance is not None:
        values = [model_instance.__dict__.get(field)]
    else:
        values = [row.get(field) for row in await instance.values(fields=[field])]

    return [value for value in values if value is not None]


async def deleted_records(instance: Any, model_instance: Any) -> list[Any]:
    """Every record a delete takes, for a ``pre_delete`` handler (see ``deleted_values``). A ``post_delete`` handler
    reads them with ``kept_records``."""
    return [model_instance] if model_instance is not None else await instance.all()


def keep_deleted_records(*models: Any) -> None:
    """Read the records a bulk delete of ``models`` takes before they go, for their ``post_delete`` handlers."""
    for model in models:
        pre_delete.connect(_keep_records, sender=model)


async def _keep_records(sender: Any, instance: Any, model_instance: Any = None, **kwargs: Any) -> None:
    if model_instance is None:
        instance._kept_records = await instance.all()


def kept_records(instance: Any, model_instance: Any) -> list[Any]:
    """Every record a delete took, for a ``post_delete`` handler: those of a queryset are only known for the models
    given to ``keep_deleted_records``."""
    return [model_instance] if model_instance is not None else getattr(instance, "_kept_records", [])


__all__ = [
    "deleted_records",
    "deleted_values",
    "keep_deleted_records",
    "kept_records",
    "post_bulk_create",
    "pre_bulk_update",
]
