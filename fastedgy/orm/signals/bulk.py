# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""What the bulk writes of a queryset announce.

Edgy sends ``pre_update`` / ``post_update`` and ``pre_delete`` / ``post_delete`` for a queryset ``update()`` and
``delete()``, with the queryset as ``instance`` and no ``model_instance``, but nothing for the records handed in bulk.
"""

from typing import Any

from edgy.core.signals import Signal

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


__all__ = [
    "deleted_values",
    "post_bulk_create",
    "pre_bulk_update",
]
