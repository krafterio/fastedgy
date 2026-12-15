# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Self, cast

from edgy.core.db.querysets import (
    Prefetch,
    Q,
    and_,
    not_,
    or_,
)
from edgy.core.db.querysets import (
    QuerySet as BaseQuerySet,
)

from fastedgy.orm.fields.field_translatable import translated


class QuerySet(BaseQuerySet):
    """The queryset every FastEdgy manager hands out.

    `filter()` takes the query-builder rules directly: `R`, `And` and `Or` route
    through `filter_query`, which validates the field and the operator, resolves
    relation paths and dedupes the joins a to-many rule would otherwise repeat.
    Everything else falls through to the ORM, so SQLAlchemy clauses and keyword
    lookups keep working unchanged.

    `order_by()` also accepts a path that fans out (reverse one-to-many,
    many-to-many). The ORM resolves every ordering term to a join, which for
    such a path repeats the record once per related row: the page comes back
    short and `count()` counts join rows. Those terms are kept out of the join
    crawler and compiled to a correlated aggregate instead.
    """

    if TYPE_CHECKING:
        # Edgy annotates every chaining method with its own base queryset,
        # which drops this type from the chain and makes the next `filter()`
        # look like the ORM's. They all clone `self`, so `Self` is the honest
        # annotation; these are declarations only, the ORM keeps the bodies.
        def and_(self, *args: Any, **kwargs: Any) -> Self: ...
        def batch_size(self, *args: Any, **kwargs: Any) -> Self: ...
        def defer(self, *args: Any, **kwargs: Any) -> Self: ...
        def distinct(self, *args: Any, **kwargs: Any) -> Self: ...
        def exclude(self, *args: Any, **kwargs: Any) -> Self: ...
        def exclude_secrets(self, *args: Any, **kwargs: Any) -> Self: ...
        def extra_select(self, *args: Any, **kwargs: Any) -> Self: ...
        def group_by(self, *args: Any, **kwargs: Any) -> Self: ...
        def limit(self, *args: Any, **kwargs: Any) -> Self: ...
        def local_or(self, *args: Any, **kwargs: Any) -> Self: ...
        def lookup(self, *args: Any, **kwargs: Any) -> Self: ...
        def not_(self, *args: Any, **kwargs: Any) -> Self: ...
        def offset(self, *args: Any, **kwargs: Any) -> Self: ...
        def only(self, *args: Any, **kwargs: Any) -> Self: ...
        def or_(self, *args: Any, **kwargs: Any) -> Self: ...
        def prefetch_related(self, *args: Any, **kwargs: Any) -> Self: ...
        def reference_select(self, *args: Any, **kwargs: Any) -> Self: ...
        def reverse(self, *args: Any, **kwargs: Any) -> Self: ...
        def select_for_update(self, *args: Any, **kwargs: Any) -> Self: ...
        def select_related(self, *args: Any, **kwargs: Any) -> Self: ...
        def using(self, *args: Any, **kwargs: Any) -> Self: ...
        def using_with_db(self, *args: Any, **kwargs: Any) -> Self: ...
        def where(self, *args: Any, **kwargs: Any) -> Self: ...

    filter_allow_excluded: bool = False
    """Whether `filter()` reaches fields the API hides (`exclude=True`).

    False on the scoped managers, so a rule built from request input cannot
    name a field the model keeps off its API surface. `global_query` sets it
    True: that manager already answers for the system, and the internal
    columns are exactly what a scheduler or a service filters on."""

    confines_relation_paths: bool = False
    """Whether the relations a filter rule or an ordering term crosses only
    reach the rows the request may read.

    True on `Model.query`, which answers for a request; False on
    `global_query`, which answers for the system."""

    _readonly_overrides: Mapping[str, Any] = MappingProxyType({})

    def apply_readonly_values(self, values: dict[str, Any]) -> Self:
        """Stage values for ``read_only`` fields, written by every ``update()`` of the queryset returned.

        The queryset counterpart of ``BaseModel.apply_readonly_values``: ``update()`` drops a
        ``read_only`` field it is handed, as a save does, and writes the values staged here."""
        for name in values:
            if name not in self.model_class.meta.fields:
                raise ValueError(f"Unknown field '{name}' on {self.model_class.__name__}")

        queryset = self._clone()
        queryset._readonly_overrides = MappingProxyType({**self._readonly_overrides, **values})

        return cast(Self, queryset)

    def _clone(self) -> QuerySet:
        queryset = cast(QuerySet, super()._clone())
        queryset._readonly_overrides = self._readonly_overrides

        return queryset

    async def bulk_create(self, objs: Iterable[dict[str, Any] | Any]) -> None:
        """``bulk_create``, announced by ``post_bulk_create``: Edgy writes the rows without a signal."""
        objs = list(objs)
        await super().bulk_create(objs)
        await self._announce_bulk_create(objs)

    bulk_insert = bulk_create

    async def bulk_get_or_create(
        self, objs: Sequence[dict[str, Any] | Any], unique_fields: Iterable[str] | None = None
    ) -> list[Any]:
        """``bulk_get_or_create``, announced by ``post_bulk_create`` for the records it created."""
        records = await super().bulk_get_or_create(objs, unique_fields)
        await self._announce_bulk_create([record for record in records if not record._db_loaded])

        return records

    bulk_select_or_insert = bulk_get_or_create

    async def bulk_update(self, objs: Sequence[Any], fields: Iterable[str]) -> None:
        """``bulk_update``, announced by ``pre_bulk_update``: Edgy writes the rows without a signal."""
        from fastedgy.orm.signals import pre_bulk_update

        objs, fields = list(objs), list(fields)

        if objs and fields:
            await pre_bulk_update.send_async(self.model_class, instance=self, objs=objs, fields=fields)

        await super().bulk_update(objs, fields)

    async def _announce_bulk_create(self, objs: list[Any]) -> None:
        from fastedgy.orm.signals import post_bulk_create

        if objs:
            await post_bulk_create.send_async(self.model_class, instance=self, objs=objs)

    def filter(self, *clauses: Any, allow_excluded: bool | None = None, **kwargs: Any) -> QuerySet:
        # Deferred: the filter builder imports this module.
        from fastedgy.orm.filter import filter_query

        rules = [clause for clause in clauses if _is_rule(clause)]

        if not rules:
            # Edgy types every chaining method as its own base queryset while it
            # really clones `self`, so the rule-aware type survives the chain.
            return cast(QuerySet, super().filter(*clauses, **kwargs))

        others = tuple(clause for clause in clauses if not _is_rule(clause))
        queryset = cast(QuerySet, super().filter(*others, **kwargs)) if others or kwargs else self

        excluded = self.filter_allow_excluded if allow_excluded is None else allow_excluded

        for rule in rules:
            queryset = filter_query(queryset, rule, allow_excluded=excluded)

        return cast(QuerySet, queryset)

    def order_by(self, *order_by: str) -> QuerySet:
        aggregated = tuple(term for term in order_by if self._orders_on_aggregate(term))

        if not aggregated:
            return cast(QuerySet, super().order_by(*order_by))

        queryset = super().order_by(*(term for term in order_by if term not in aggregated))
        # The terms stay in the ordering, they just never reach the crawler that
        # would join them; `_prepare_order_by` compiles them at build time.
        queryset._order_by = order_by

        return cast(QuerySet, queryset)

    def _prepare_order_by(self, order_by: str, tables_and_models: Any) -> Any:
        column = self._rank_column(order_by)

        if column is None:
            column = self._aggregate_column(order_by, order_by.startswith("-"))

        if column is None:
            column = super()._prepare_order_by(order_by, tables_and_models)

            # A descending term already went through the column's comparator;
            # an ascending one is the bare column, a translatable document.
            return translated(column)

        return column.desc() if order_by.startswith("-") else column

    def _rank_column(self, order_by: str) -> Any | None:
        """The relevance of a fulltext search, ranked by the label the filter added."""
        label = f"_{order_path(order_by)}_rank"

        return next((extra for extra in (self._extra_select or ()) if getattr(extra, "name", None) == label), None)

    def _aggregate_column(self, term: str, descending: bool) -> Any | None:
        from fastedgy.orm.order_by import aggregated_relation_column

        if not self._orders_on_aggregate(term):
            return None

        return aggregated_relation_column(self.model_class, order_path(term), descending, self.confines_relation_paths)

    def _orders_on_aggregate(self, order_by: str) -> bool:
        from fastedgy.orm.filter.utils import has_duplicating_relation_path

        # PostgreSQL wants the DISTINCT ON expressions to lead the ORDER BY, so
        # the aggregate cannot: a query the caller deduped keeps the join-based
        # ordering. Filters leave no DISTINCT ON behind (a fanning-out path
        # compiles to an EXISTS), so the aggregate is normally free.
        if self.distinct_on:
            return False

        return has_duplicating_relation_path(self.model_class, order_path(order_by))


def _is_rule(clause: Any) -> bool:
    """Whether `filter()` routes a clause through the query builder.

    An unparsed filter payload counts, not just a built rule: it is what
    `filter_query` takes, and a route handing its `X-Filter` header straight to
    `filter()` would otherwise reach the ORM, which reads a bare string as
    textual SQL and raises on the JSON.
    """
    from fastedgy.orm.filter import FilterCondition, FilterRule

    return isinstance(clause, FilterRule | FilterCondition | str | list)


def order_path(order_by: str) -> str:
    """The dotted field path an ordering term names, without its direction."""
    return order_by.lstrip("-").replace("__", ".")


__all__ = [
    "BaseQuerySet",
    "Prefetch",
    "Q",
    "QuerySet",
    "and_",
    "not_",
    "or_",
    "order_path",
]
