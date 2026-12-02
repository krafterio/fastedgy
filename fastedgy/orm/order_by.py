# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from typing import Any, Literal, TypeAlias

from fastedgy.orm import Model
from fastedgy.orm.query import QuerySet

OrderByDirection: TypeAlias = Literal["asc", "desc"]
OrderByTerm: TypeAlias = tuple[str, OrderByDirection]
OrderByList: TypeAlias = list[OrderByTerm]
OrderByInput: TypeAlias = str | OrderByList | None


def extra_field_column(model_cls: type[Model], field_path: str) -> Any | None:
    from fastedgy.orm.extra_fields import extra_field_column as resolve

    return resolve(model_cls, field_path)


def aggregated_relation_column(
    model_cls: type[Model], field_path: str, descending: bool, confine: bool = False
) -> Any | None:
    """Correlated scalar subquery ordering a record by an aggregate of a fanning-out path.

    Joining a reverse one-to-many (or a many-to-many) to sort by one of its
    columns repeats the record once per related row: ``count()`` then counts
    join rows, and a page holds fewer records than its limit. Aggregating in a
    correlated subquery keeps one row per record and reproduces the order the
    join used to yield, since the first row a record reached carried its
    smallest related value ascending and its largest descending.

    ``descending`` picks the aggregate, not the sort direction: the caller
    applies that. ``confine`` aggregates only the related rows the request may
    read. Returns ``None`` when the path fans out nowhere (a plain column or a
    forward relation, neither of which duplicates) or cannot be resolved.
    """
    from sqlalchemy import func
    from sqlalchemy import select as sa_select

    from fastedgy.orm.filter.builder import relation_path_source
    from fastedgy.orm.filter.utils import has_duplicating_relation_path

    if not has_duplicating_relation_path(model_cls, field_path):
        return None

    source = relation_path_source(model_cls, field_path, confine)

    if source is None:
        return None

    from fastedgy.orm.fields import translated

    select_from, root_link_condition, final_column = source
    aggregate = func.max if descending else func.min

    return (
        sa_select(aggregate(translated(final_column)))
        .select_from(select_from)
        .where(root_link_condition)
        .scalar_subquery()
    )


def inject_order_by(query: QuerySet, order_by: OrderByInput) -> QuerySet:
    order_by_fields = parse_order_by(query.model_class, order_by)

    if order_by_fields:
        formatted_fields = []
        distinct_fields = []

        for field, direction in order_by_fields:
            formatted_fields.append(("-" if direction == "desc" else "") + field.replace(".", "__"))
            distinct_fields.append(field.replace(".", "__"))

        if query.distinct_on is not None and len(query.distinct_on) > 0:
            distinct_on_fields = [field.replace(".", "__") for field in query.distinct_on]

            first_order_direction = ""
            if formatted_fields and formatted_fields[0].startswith("-"):
                first_order_direction = "-"

            for distinct_field in distinct_on_fields:
                if distinct_field not in formatted_fields and f"-{distinct_field}" not in formatted_fields:
                    formatted_fields.insert(len(formatted_fields), first_order_direction + distinct_field)
                    distinct_fields.insert(len(formatted_fields), distinct_field)

            query = query.distinct(*distinct_fields)

        if formatted_fields:
            query = query.order_by(*formatted_fields)

    return query


def parse_order_by(model_cls: type[Model], order_by_input: OrderByInput) -> OrderByList:
    """
    Parse order_by into a list of tuples (field_name, direction).

    Format: field1:asc,field2:desc,field3

    Args:
        model_cls: The model class to validate field names against
        order_by_input: The order by string to parse

    Returns:
        List of tuples (field_name, direction)
    """
    if not order_by_input and hasattr(model_cls, "Meta"):
        order_by_input = getattr(model_cls.Meta, "default_order_by", None)

    if not order_by_input:
        return []

    if not isinstance(order_by_input, str):
        return order_by_input

    order_terms = []

    for term in order_by_input.split(","):
        term = term.strip()

        if not term:
            continue

        # Parse field and direction
        if ":" in term:
            field, direction = term.split(":", 1)
            direction = direction.lower()

            if direction not in ("asc", "desc"):
                direction = "asc"
        else:
            field = term
            direction = "asc"

        # Validate field exists in model
        if _is_valid_field_path(model_cls, field):
            order_terms.append((field, direction))

    return order_terms


def _is_valid_field_path(model_cls: type[Model], field_path: str) -> bool:
    """
    Check if a field path (including relations) is valid and orderable.

    Args:
        model_cls: The model class
        field_path: Field path like 'name' or 'relation.field'

    Returns:
        True if valid and orderable (stored in DB), False otherwise
    """
    if extra_field_column(model_cls, field_path) is not None:
        return True

    parts = field_path.split(".")
    current_cls = model_cls

    try:
        for part in parts:
            if part not in current_cls.meta.fields:
                return False

            # Get the field type and check if it's a relation
            field = current_cls.meta.fields.get(part)

            # Exclude ComputedField (not stored in DB, cannot be ordered)
            if hasattr(field, "getter"):
                return False

            is_relation = hasattr(field, "target") or hasattr(field, "related_from")

            if not is_relation and (getattr(field, "exclude", False) or getattr(field, "secret", False)):
                return False

            # Accept FulltextField (dynamic columns, ordered via extra_select rank)
            if getattr(field, "is_fulltext_field", False):
                return True

            if hasattr(field, "target") or hasattr(field, "related_from"):
                from fastedgy.orm.readable import relation_target

                current_cls = relation_target(field)

        return True
    except Exception:
        return False


__all__ = [
    "OrderByDirection",
    "OrderByInput",
    "OrderByList",
    "OrderByTerm",
    "aggregated_relation_column",
    "inject_order_by",
    "parse_order_by",
]
