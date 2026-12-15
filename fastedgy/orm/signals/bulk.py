# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""What the bulk writes of a queryset announce.

Edgy sends ``pre_update`` / ``post_update`` and ``pre_delete`` / ``post_delete`` for a queryset ``update()`` and
``delete()``, with the queryset as ``instance`` and no ``model_instance``, but nothing for the records handed in bulk.
"""

from edgy.core.signals import Signal

post_bulk_create = Signal()
"""Sent with ``instance``, the queryset, and ``objs``, what was handed to it: the rows are written in one statement that
gives back no key, so neither the dicts nor the instances carry one."""

pre_bulk_update = Signal()
"""Sent with ``instance``, the queryset, ``objs``, the records as they are about to be written, and ``fields``, the
names of what is written."""

__all__ = [
    "post_bulk_create",
    "pre_bulk_update",
]
