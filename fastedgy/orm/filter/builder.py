# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable, Iterable
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import cache, reduce
from typing import Any, NamedTuple, cast

from sqlalchemy import (
    JSON as SaJSON,
)
from sqlalchemy import (
    Text as SaText,
)
from sqlalchemy import (
    Uuid as SaUuid,
)
from sqlalchemy import (
    and_ as sa_and,
)
from sqlalchemy import (
    bindparam,
    exists,
    func,
    literal,
    literal_column,
    text,
    type_coerce,
)
from sqlalchemy import (
    cast as sa_cast,
)
from sqlalchemy import (
    false as sa_false,
)
from sqlalchemy import (
    not_ as sa_not,
)
from sqlalchemy import (
    or_ as sa_or,
)
from sqlalchemy import (
    select as sa_select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import CompileError
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, BooleanClauseList

from fastedgy.orm import Model
from fastedgy.orm.fields import (
    BaseFieldType,
    BigIntegerField,
    DateField,
    DateTimeField,
    DecimalField,
    FloatField,
    IntegerField,
    JSONField,
    ManyToMany,
    SmallIntegerField,
    TimeField,
    UUIDField,
    generic_target_name,
    resolve_generic_pair,
)
from fastedgy.orm.fields.field_fulltext import get_pg_language
from fastedgy.orm.filter.global_filters import global_filter_rules
from fastedgy.orm.filter.operators import (
    ANY_OPERATORS,
    FILTER_DICT_OPERATORS_SQL,
    FILTER_OPERATORS_SQL,
    FILTER_OPERATORS_SQL_UNPACK,
    READABLE_OPERATOR,
)
from fastedgy.orm.filter.parser import parse_filter_input
from fastedgy.orm.filter.search_parser import FUZZY_MAX_CORRECTIONS, parse_search_input, search_pieces
from fastedgy.orm.filter.types import (
    Filter,
    FilterCondition,
    FilterRule,
    FilterTuple,
    InvalidFilterError,
)
from fastedgy.orm.filter.utils import (
    _convert_value,
    has_duplicating_relation_path,
)
from fastedgy.orm.filter.validator import validate_filters
from fastedgy.orm.manager import BaseManager
from fastedgy.orm.query import QuerySet
from fastedgy.orm.utils import find_primary_key_field


def _get_cond_query(model_cls: type[Model]) -> QuerySet:
    """Helper to get the query object for building conditions."""
    return cast(
        QuerySet,
        model_cls.global_query if hasattr(model_cls, "global_query") else model_cls.query,
    )


_PATTERN_OPERATORS = {
    "like",
    "ilike",
    "not like",
    "not ilike",
    "starts with",
    "ends with",
    "not starts with",
    "not ends with",
    "contains",
    "icontains",
    "not contains",
    "not icontains",
}

_LIST_OPERATORS = {
    "in",
    "not in",
}


_NULLABILITY_OPERATORS = {
    "is empty",
    "is not empty",
}

_FULLTEXT_OPERATORS = {
    "search",
    "search_fuzzy",
}

_JSON_OPERATORS = {
    "contains",
    "not contains",
}


def _json_contains(column: Any, operator: str, value: Any) -> Any:
    """A JSON column holds the value (``@>``): a scalar is an element of its
    array, a list or an object is contained as a whole."""
    held = type_coerce(column, JSONB).contains(value if isinstance(value, list | dict) else [value])

    return held if operator == "contains" else sa_not(held)


def build_filter_expression(
    model_cls: type[Model],
    filters: FilterRule | FilterCondition | None,
    confine: bool = False,
) -> Any | None:
    """Compile a filter into what ``QuerySet.filter()`` takes.

    A rule whose path crosses a relation that fans out compiles to its own
    correlated EXISTS: a join would repeat the source record once per related
    row, and sharing that join between two ANDed rules would quietly make them
    mean "the same related row satisfies both". ``A & B`` stays the
    intersection of A and B, whatever their neighbours; ``any`` is the operator
    that asks for one related record satisfying a whole sub-filter.

    ``confine`` narrows every relation those subqueries cross to the rows the
    request may read (see ``_readable_rows``).
    """
    if filters is None:
        return None

    if isinstance(filters, FilterRule):
        field = filters.field

        if filters.operator in ANY_OPERATORS:
            return _build_any_expression(_root_scope(model_cls, confine), filters)

        if filters.operator == READABLE_OPERATOR:
            return _build_readable_reference(_root_scope(model_cls), filters)

        if filters.operator in _FULLTEXT_OPERATORS and "." in field:
            return _build_relation_fulltext_expression(_root_scope(model_cls, confine), filters)

        if "." in field and has_duplicating_relation_path(model_cls, field):
            expression = _build_exists_expression(model_cls, filters, _root_scope(model_cls, confine))

            if expression is not None:
                return expression

        operator_method = FILTER_OPERATORS_SQL.get(filters.operator, None)
        operator_dict_method = FILTER_DICT_OPERATORS_SQL.get(filters.operator, None)

        # Special case: fulltext search operators
        if filters.operator == "search":
            return _build_fulltext_search_expression(model_cls, field, filters.value)

        if filters.operator == "search_fuzzy":
            return _build_fulltext_fuzzy_expression(model_cls, field, filters.value)

        if not operator_method or not operator_dict_method:
            raise InvalidFilterError(f"Operator '{filters.operator}' is not supported")

        # Paths crossing a generic reverse relation cannot be delegated to the
        # ORM lookup joins: route them through the EXISTS builder, which knows
        # how to join on the (model, id) column pair.
        if "." in field and _path_crosses_generic_relation(model_cls, field):
            expression = _build_exists_expression(model_cls, filters, _root_scope(model_cls, confine))
            if expression is None:
                raise InvalidFilterError(f"Cannot filter through the generic relation path '{field}'")
            return expression

        field_type = _find_field_type_in_model(model_cls, field)

        use_col = (
            field.startswith("extra_")
            or resolve_generic_pair(model_cls, field) is not None
            # The ORM coerces a lookup value as a single scalar, and its date
            # cleaner raises on a list, so a set of dates is built on the column.
            # Only on a direct field: a relation path needs the join the lookup
            # is what produces.
            or (
                filters.operator in _LIST_OPERATORS
                and "." not in field
                and isinstance(field_type, (DateField, DateTimeField))
            )
        )

        if "." not in field and getattr(field_type, "is_generic_foreign_key", False):
            return _build_generic_reference_expression(model_cls, cast(Any, field_type), filters)

        if "." not in field and filters.operator in _JSON_OPERATORS and isinstance(field_type, JSONField):
            return _json_contains(_find_column_in_model(model_cls, field), filters.operator, filters.value)

        # Pattern operators build a LIKE: a UUID column must be compared as
        # text (PostgreSQL has no uuid ~~ text operator).
        if "." not in field and filters.operator in _PATTERN_OPERATORS and isinstance(field_type, UUIDField):
            column = _find_column_in_model(model_cls, field)
            return operator_method(sa_cast(column, SaText()), str(filters.value))

        related_columns = getattr(field_type, "related_columns", None)
        # A foreign key already holds the target's key, so comparing it needs no
        # join. Appending that key turns the rule into an ORM lookup, which joins
        # the target and reads the source table through it: under SERIALIZABLE
        # that takes a predicate lock per page read, and a large table exhausts
        # `max_pred_locks_per_transaction` before the locks escalate. Only the
        # model's own field takes the shortcut; a relation path still needs the
        # joins it names.
        fk_column = None

        if related_columns and "." not in field:
            fk_column = model_cls.table.columns.get(field, None)

        if related_columns:
            field += "." + next(iter(related_columns.keys()))

        if fk_column is not None:
            # The column holds a key, so a record passed as the value would only
            # surface as a driver type error once the query runs. Refuse it here,
            # where the builder already refuses an unknown field or operator.
            candidates = filters.value if isinstance(filters.value, (list, tuple, set)) else (filters.value,)

            if any(isinstance(candidate, Model) for candidate in candidates):
                raise InvalidFilterError(f"Field '{field}' compares on the key it holds, not on a record")

            use_col = True
            column = fk_column
        else:
            column = _find_column_in_model(model_cls, field)

        value = _convert_value_by_field_type(model_cls, field, filters.value)

        if filters.operator in FILTER_OPERATORS_SQL_UNPACK:
            unpack_count = FILTER_OPERATORS_SQL_UNPACK[filters.operator]

            if not isinstance(value, (list, tuple)) or len(value) < unpack_count:
                raise InvalidFilterError(f"Operator '{filters.operator}' requires {unpack_count} values in list")

            if use_col:
                return _confined_path(model_cls, filters, column.between(*value), confine)
            return _confined_path(
                model_cls, filters, operator_dict_method(_get_cond_query(model_cls), field, value), confine
            )

        if use_col:
            return _confined_path(model_cls, filters, operator_method(column, value), confine)
        return _confined_path(
            model_cls, filters, operator_dict_method(_get_cond_query(model_cls), field, value), confine
        )

    if not filters.rules:
        return None

    is_or = filters.condition == "|"
    expressions = []

    for rule in filters.rules:
        # For OR conditions, use EXISTS subqueries for relation-based rules
        # to ensure each branch evaluates independently with its own JOIN context
        if is_or and isinstance(rule, FilterRule) and "." in rule.field:
            expr = _build_exists_expression(model_cls, rule, _root_scope(model_cls, confine))
        else:
            expr = None

        if expr is None:
            expr = build_filter_expression(model_cls, rule, confine)

        if expr is not None:
            expressions.append(expr)

    if not expressions:
        return None

    if len(expressions) == 1:
        return expressions[0]

    cond_query = _get_cond_query(model_cls)

    if is_or:
        return cond_query.or_(*expressions)

    return cond_query.and_(*expressions)


def _confined_path(model_cls: type[Model], filters: FilterRule, expression: Any, confine: bool) -> Any:
    """A to-one path keeps the join its lookup reads through, and only matches
    when the rows it crosses are ones the request may read."""
    if not confine or "." not in filters.field:
        return expression

    confined = _build_exists_expression(model_cls, filters, _root_scope(model_cls, True))

    return expression if confined is None else _get_cond_query(model_cls).and_(expression, confined)


@dataclass(frozen=True)
class ExistsScope:
    """The row a correlated subquery hangs from.

    ``model`` and ``table`` name it (the table is an alias whenever the path
    came back to one the query already used), and ``seen`` carries the tables
    the enclosing query names, so a nested subquery knows what it has to alias
    apart. ``confine`` narrows the relations the subquery crosses to the rows
    the request may read.
    """

    model: Any
    table: Any
    seen: set[int] = field(default_factory=set)
    confine: bool = False


def _root_scope(model_cls: type[Model], confine: bool = False) -> ExistsScope:
    return ExistsScope(model_cls, model_cls.table, confine=confine)


@dataclass
class RelationWalk:
    """How far a dotted relation path has been compiled into joins.

    A confined walk keeps the tables it lands on in ``landed`` until the path
    is compiled, then narrows each to the rows the request may read.
    """

    current_model: Any
    outer_table: Any = None
    from_table: Any = None
    root_link_condition: Any = None
    join_entries: list[tuple[Any, Any]] = field(default_factory=list)
    current_table: Any = None
    seen_tables: set[int] = field(default_factory=set)
    confine: bool = False
    landed: list[tuple[Any, Any]] = field(default_factory=list)

    def use(self, model: Any, outer_table: Any) -> Any:
        """The table of ``model`` this hop lands on, aliased when it is already in scope.

        A path may come back to a table the query already names -- the outer row's
        own table (``workspace.workspace_users`` on the membership model) or one an
        earlier hop joined. Unaliased, that second occurrence shadows the first, so
        the correlation back to the outer row compares it to itself and the whole
        EXISTS degenerates to "any such row exists at all": the filter silently
        stops filtering.
        """
        table = model.table
        key = id(table)
        aliased = table is outer_table or key in self.seen_tables
        self.seen_tables.add(key)
        landed = table.alias() if aliased else table
        self.landed.append((model, landed))

        return landed

    def select_from(self) -> Any:
        select_from = self.from_table

        for table, condition in self.join_entries:
            select_from = select_from.join(table, condition)

        return select_from


def walk_relation_path(
    model_cls: type[Model], hops: list[str], walk: RelationWalk | None = None
) -> RelationWalk | None:
    """Compile the relation hops of a path into joins, or ``None`` if one cannot
    be resolved.

    The first hop correlates back to the walk's outer table (the model's own,
    unless a scope named another) and becomes the subquery's FROM, every later
    one is a plain JOIN onto it.
    """
    walk = RelationWalk(current_model=model_cls) if walk is None else walk
    outer_table = walk.outer_table if walk.outer_table is not None else model_cls.table

    if walk.current_table is None:
        walk.current_table = outer_table

    for part in hops:
        current_model = walk.current_model
        current_table = walk.current_table
        from_table = walk.from_table
        join_entries = walk.join_entries
        field_info = current_model.meta.fields.get(part)

        if field_info is None:
            return None

        if isinstance(field_info, ManyToMany):
            # Many-to-many: hop through the intermediate table, then to the target.
            # A M2M field also exposes `target`, so it must be handled before the
            # forward-FK branch or it would be mistaken for one (and lacks
            # `related_columns`, which that branch relies on).
            through_model = getattr(field_info, "through", None)
            target_model = getattr(field_info, "target", None)
            from_fk = getattr(field_info, "from_foreign_key", None)  # through -> current model
            to_fk = getattr(field_info, "to_foreign_key", None)  # through -> target model

            if (
                through_model is None
                or target_model is None
                or not from_fk
                or not to_fk
                or not hasattr(through_model, "table")
                or not hasattr(target_model, "table")
            ):
                return None

            current_pk = find_primary_key_field(current_model)
            target_pk = find_primary_key_field(target_model)

            if current_pk is None or target_pk is None:
                return None

            through_table = walk.use(through_model, outer_table)
            target_table = walk.use(target_model, outer_table)

            if from_table is None:
                walk.from_table = through_table
                walk.root_link_condition = through_table.columns[from_fk] == outer_table.columns[current_pk]
            else:
                join_entries.append(
                    (
                        through_table,
                        through_table.columns[from_fk] == current_table.columns[current_pk],
                    )
                )

            join_entries.append(
                (
                    target_table,
                    target_table.columns[target_pk] == through_table.columns[to_fk],
                )
            )

            walk.current_model = target_model
            walk.current_table = target_table

        elif hasattr(field_info, "related_from"):
            # Reverse relation (OneToMany): related_model has FK pointing back
            related_model = getattr(field_info, "related_from")

            fk_field_name = getattr(field_info, "foreign_key_name", None)
            fk_field = related_model.meta.fields.get(fk_field_name) if fk_field_name else None

            if fk_field is None:
                fk_field_name = next(
                    (
                        fname
                        for fname, finfo in related_model.meta.fields.items()
                        if getattr(finfo, "related_name", None) == part
                    ),
                    None,
                )
                fk_field = related_model.meta.fields.get(fk_field_name) if fk_field_name else None

            if fk_field_name is None:
                return None

            current_pk = find_primary_key_field(current_model)

            if current_pk is None:
                return None

            related_table = walk.use(related_model, outer_table)

            if getattr(fk_field, "is_generic_foreign_key", False):
                # Generic reverse relation: join on the id column AND pin the
                # model column to the current model's generic target name.
                generic_field = cast(Any, fk_field)
                target_name = generic_target_name(current_model)
                source_table = outer_table if from_table is None else current_table
                link_condition = sa_and(
                    related_table.columns[generic_field.id_column] == source_table.columns[current_pk],
                    related_table.columns[generic_field.model_column] == target_name,
                )

                if from_table is None:
                    walk.from_table = related_table
                    walk.root_link_condition = link_condition
                else:
                    join_entries.append((related_table, link_condition))
            elif from_table is None:
                walk.from_table = related_table
                walk.root_link_condition = related_table.columns[fk_field_name] == outer_table.columns[current_pk]
            else:
                join_entries.append(
                    (
                        related_table,
                        related_table.columns[fk_field_name] == current_table.columns[current_pk],
                    )
                )

            walk.current_model = related_model
            walk.current_table = related_table

        elif hasattr(field_info, "target"):
            # Forward FK
            related_model = getattr(field_info, "target")
            pk_col = next(iter(getattr(field_info, "related_columns").keys()))
            related_table = walk.use(related_model, outer_table)

            if from_table is None:
                walk.from_table = related_table
                walk.root_link_condition = related_table.columns[pk_col] == outer_table.columns[part]
            else:
                join_entries.append(
                    (
                        related_table,
                        related_table.columns[pk_col] == current_table.columns[part],
                    )
                )

            walk.current_model = related_model
            walk.current_table = related_table

        elif hasattr(field_info, "related_model"):
            related_model = getattr(field_info, "related_model")
            related_table = walk.use(related_model, outer_table)

            if from_table is None:
                walk.from_table = related_table
                walk.root_link_condition = related_table.columns["id"] == outer_table.columns[part]
            else:
                join_entries.append(
                    (
                        related_table,
                        related_table.columns["id"] == current_table.columns[part],
                    )
                )

            walk.current_model = related_model
            walk.current_table = related_table
        else:
            return None

    if walk.confine and walk.root_link_condition is not None:
        # The joins are inner, so narrowing every landed table in the WHERE
        # reads the same as narrowing each in its own ON.
        readable = [
            condition
            for model, table in walk.landed
            if (condition := _readable_rows(model, table, walk.seen_tables)) is not None
        ]

        if readable:
            walk.root_link_condition = sa_and(walk.root_link_condition, *readable)

    walk.landed.clear()

    return walk


def _readable_rows(model: Any, table: Any, seen: set[int]) -> Any | None:
    """What the request may read of ``model``, as a condition on ``table``.

    A relation path only crosses the rows the request could read through the
    model's own query: in a workspace, the workspace itself and the rows keyed
    to it, then the rows the model's global filters let through.

    The global filters are the model's own rules: they compile unconfined.
    """
    from fastedgy import context
    from fastedgy.orm.access_guard import AccessDeniedError, ModelAction, check_access

    try:
        check_access(model, ModelAction.read)
    except AccessDeniedError:
        return sa_false()

    conditions = []
    workspace_id = context.get_workspace_id()

    if workspace_id is not None:
        column = _workspace_column(model, table)

        if column is not None:
            conditions.append(column == workspace_id)

    scope = ExistsScope(model, table, set(seen))

    for rules in global_filter_rules(model):
        if not isinstance(rules, (FilterRule, FilterCondition)):
            rules = parse_filter_input(cast(Any, rules))

        condition = _build_scoped_expression(scope, validate_filters(model, rules, allow_excluded=True))

        if condition is not None:
            conditions.append(condition)

    if not conditions:
        return None

    return conditions[0] if len(conditions) == 1 else sa_and(*conditions)


def _named_models(clauses: Iterable[Any], column: Any) -> frozenset[str] | None:
    """The models that ``column`` names in every row ``clauses`` keep, none when they leave it open."""
    for clause in clauses:
        names = None
        # An AND of several rules is a queryset of its own, passed by the method that builds its condition.
        nested = getattr(clause, "__self__", None)

        if isinstance(nested, QuerySet):
            names = _named_models(nested.filter_clauses, column)
        elif isinstance(clause, BooleanClauseList) and clause.operator is sa_operators.and_:
            names = _named_models(clause.clauses, column)
        elif (
            isinstance(clause, BinaryExpression)
            and clause.left is column
            and isinstance(clause.right, BindParameter)
            and clause.operator in (sa_operators.eq, sa_operators.in_op)
        ):
            value: Any = clause.right.value
            names = frozenset(value if clause.operator is sa_operators.in_op else [value])

        if names is not None:
            return names

    return None


def _defer_readable_reference(model_cls: Any, filters: FilterRule) -> Callable[[Any, Any], Any]:
    """``is readable`` as a whole filter, compiled when the query runs: the
    queryset then holds its other conditions, and the list of what is said about
    one record only asks the rules of the model of this record.

    It answers for the request the filter was put on, whatever the context
    became since. The count and the page of a list share what it compiled."""
    from fastedgy.orm.transaction import _restore_request_state, _snapshot_request_state

    column = model_cls.table.columns[model_cls.meta.fields[filters.field].model_column]
    context, state = copy_context(), _snapshot_request_state()

    @cache
    def build(names: frozenset[str] | None) -> Any:
        current = _snapshot_request_state()
        _restore_request_state(state)

        try:
            return _build_readable_reference(_root_scope(model_cls), filters, names)
        finally:
            _restore_request_state(current)

    def clause(queryset: Any, _tables_and_models: Any) -> Any:
        return context.run(build, _named_models(queryset.filter_clauses, column))

    return clause


def _build_readable_reference(scope: ExistsScope, filters: FilterRule, names: frozenset[str] | None = None) -> Any:
    """``is readable``: the record a generic reference points at is one the
    request may read through this record's own model.

    One EXISTS per target model, on the primary key of the record: a row only
    meets the one of the model it names. A target read through a reference of
    its own nests, so references may not come back to a model they left.
    ``names`` are the only models the rows may name, when the query tells it.
    """
    reference = cast(Any, scope.model.meta.fields[filters.field])
    named = scope.table.columns[reference.model_column]
    pointed = scope.table.columns[reference.id_column]
    conditions = []

    for name, target in reference.targets().items():
        if names is not None and name not in names:
            continue

        walk = RelationWalk(target, seen_tables=set(scope.seen) | {id(scope.model.table)})
        table = walk.use(target, scope.table)
        subquery = (
            sa_select(literal_column("1"))
            .select_from(table)
            .where(table.columns[find_primary_key_field(target) or "id"] == pointed)
        )
        readable = _readable_rows(target, table, walk.seen_tables)

        if readable is not None:
            subquery = subquery.where(readable)

        conditions.append(sa_and(named == name, exists(subquery)))

    return sa_or(sa_false(), *conditions)


def _workspace_column(model: Any, table: Any) -> Any | None:
    """The column naming the workspace a row belongs to: the key of the workspace
    model itself, the ``workspace`` key of a model holding one."""
    from fastedgy.models.workspace import BaseWorkspace

    if issubclass(model, BaseWorkspace):
        primary_key = find_primary_key_field(model)

        return table.columns[primary_key] if primary_key else None

    target = getattr(model.meta.fields.get("workspace"), "target", None)

    if isinstance(target, type) and issubclass(target, BaseWorkspace):
        return table.columns["workspace"]

    return None


def _scope_walk(scope: ExistsScope, hops: list[str]) -> RelationWalk | None:
    """Walk ``hops`` from the scope's row, correlating the first one back to it."""
    return walk_relation_path(
        scope.model,
        hops,
        RelationWalk(
            current_model=scope.model,
            outer_table=scope.table,
            current_table=scope.table,
            seen_tables=set(scope.seen) | {id(scope.model.table)},
            confine=scope.confine,
        ),
    )


def relation_path_source(
    model_cls: type[Model], resolved_field: str, confine: bool = False
) -> tuple[Any, Any, Any] | None:
    """Compile a dotted relation path into the pieces a correlated subquery needs.

    Returns ``(select_from, root_link_condition, final_column)``: the joined
    source for the far side of the path, the condition correlating it back to
    ``model_cls`` (and, ``confine`` given, narrowing what the path crosses to
    the rows the request may read), and the column the leaf names. Returns
    ``None`` when a hop cannot be resolved."""
    return _scoped_relation_path_source(_root_scope(model_cls, confine), resolved_field)


def _scoped_relation_path_source(scope: ExistsScope, resolved_field: str) -> tuple[Any, Any, Any] | None:
    parts = resolved_field.split(".")
    walk = _scope_walk(scope, parts[:-1])

    if walk is None or walk.from_table is None or walk.root_link_condition is None:
        return None

    return walk.select_from(), walk.root_link_condition, walk.current_table.columns[parts[-1]]


def _exists_leaf_condition(filters: FilterRule, final_column: Any, value: Any) -> Any:
    """The predicate a rule puts on the column its path ends at."""
    operator_method = FILTER_OPERATORS_SQL[filters.operator]

    if filters.operator in _JSON_OPERATORS and isinstance(getattr(final_column, "type", None), SaJSON):
        return _json_contains(final_column, filters.operator, value)

    if filters.operator in _PATTERN_OPERATORS and isinstance(getattr(final_column, "type", None), SaUuid):
        # A UUID column compares as text under pattern operators (PostgreSQL
        # has no uuid ~~ text operator).
        return operator_method(sa_cast(final_column, SaText()), str(filters.value))

    if filters.operator in FILTER_OPERATORS_SQL_UNPACK:
        return final_column.between(*value)

    if filters.operator in ("is true", "is false", "is empty", "is not empty"):
        return operator_method(final_column)

    return operator_method(final_column, value)


def _build_exists_expression(
    model_cls: type[Model], filters: FilterRule, scope: ExistsScope | None = None
) -> Any | None:
    """A correlated EXISTS for a rule whose field crosses a relation path.

    ``scope`` names the row to correlate back to: the queried model at the top
    level, the related row of an enclosing ``any`` inside one.
    """
    scope = _root_scope(model_cls) if scope is None else scope
    model_cls = scope.model
    field = filters.field
    operator_method = FILTER_OPERATORS_SQL.get(filters.operator, None)

    if not operator_method:
        return None

    value = _convert_value_by_field_type(model_cls, field, filters.value)

    # Resolve field type and append related column if the leaf is a relation
    field_type = _find_field_type_in_model(model_cls, field)
    resolved_field = field

    related_columns = getattr(field_type, "related_columns", None)

    # A nullability test on a relation leaf stays on the foreign key column of
    # the parent: hopping to the target primary key would add a JOIN inside the
    # EXISTS, and that JOIN drops the very rows "is empty" is meant to match
    # (the target row does not exist), making the predicate unsatisfiable.
    if related_columns and filters.operator not in _NULLABILITY_OPERATORS:
        resolved_field += "." + next(iter(related_columns.keys()))

    source = _scoped_relation_path_source(scope, resolved_field)

    if source is None:
        return None

    select_from, root_link_condition, final_column = source

    # "is empty" over a relation path means "nothing at the end of the path":
    # it must also match rows whose intermediate hops are missing, which an
    # EXISTS can never express (no row to test). Compile it as the negation of
    # "something is there", mirroring the ORM lookup semantics (outer join).
    negate = filters.operator == "is empty"

    if negate:
        filter_cond = FILTER_OPERATORS_SQL["is not empty"](final_column)
    else:
        filter_cond = _exists_leaf_condition(filters, final_column, value)

    subq = sa_select(literal_column("1")).select_from(select_from).where(root_link_condition).where(filter_cond)

    if negate:
        return sa_not(exists(subq))

    return exists(subq)


def _build_any_expression(scope: ExistsScope, filters: FilterRule) -> Any:
    """``any`` / ``not any``: one EXISTS carrying a whole sub-filter.

    The field names a relation, the value a filter of the model it reaches, and
    the pair asks for a related record satisfying all of it at once -- the
    reading a conjunction of separate rules deliberately does not have. An
    empty sub-filter asks only that the relation carries something, so
    ``not any`` of one matches a record with nothing related.
    """
    walk = _scope_walk(scope, filters.field.split("."))

    if walk is None or walk.from_table is None or walk.root_link_condition is None:
        raise InvalidFilterError(f"Operator '{filters.operator}' needs a relation, '{filters.field}' is not one")

    sub_filters = filters.value

    if sub_filters and not isinstance(sub_filters, (FilterRule, FilterCondition)):
        sub_filters = parse_filter_input(cast(Any, sub_filters))

    condition = (
        _build_scoped_expression(
            ExistsScope(walk.current_model, walk.current_table, walk.seen_tables, scope.confine), sub_filters
        )
        if sub_filters
        else None
    )

    subquery = sa_select(literal_column("1")).select_from(walk.select_from()).where(walk.root_link_condition)

    if condition is not None:
        subquery = subquery.where(condition)

    return exists(subquery) if filters.operator == "any" else sa_not(exists(subquery))


def _build_scoped_expression(scope: ExistsScope, filters: FilterRule | FilterCondition | None) -> Any | None:
    """Compile a sub-filter into plain SQL conditions on the scope's row.

    The top-level builder hands most rules to the ORM lookups, which need a
    queryset to hang from; inside a subquery there is none. Every rule lands on
    a column of the scope's table, and every rule leaving it on its own nested
    EXISTS -- the same law as the top level, one hop down.
    """
    if filters is None:
        return None

    if isinstance(filters, FilterCondition):
        expressions = [
            expression
            for expression in (_build_scoped_expression(scope, rule) for rule in filters.rules)
            if expression is not None
        ]

        if not expressions:
            return None

        if len(expressions) == 1:
            return expressions[0]

        return sa_or(*expressions) if filters.condition == "|" else sa_and(*expressions)

    if filters.operator in ANY_OPERATORS:
        return _build_any_expression(scope, filters)

    if filters.operator == READABLE_OPERATOR:
        return _build_readable_reference(scope, filters)

    if filters.operator in _FULLTEXT_OPERATORS:
        if "." in filters.field:
            return _build_relation_fulltext_expression(scope, filters)

        matched = _fulltext_matches(scope.model, filters.field, filters.operator, filters.value)

        return None if matched is None else _scope_column(scope, "id").in_(matched)

    if FILTER_OPERATORS_SQL.get(filters.operator, None) is None:
        raise InvalidFilterError(f"Operator '{filters.operator}' is not supported inside a sub-filter")

    if "." in filters.field:
        expression = _build_exists_expression(scope.model, filters, scope)

        if expression is None:
            raise InvalidFilterError(f"Cannot filter on '{filters.field}' inside a sub-filter")

        return expression

    field_type = _find_field_type_in_model(scope.model, filters.field)

    if getattr(field_type, "is_generic_foreign_key", False):
        return _build_generic_reference_expression(scope.model, cast(Any, field_type), filters, scope.table)

    return _exists_leaf_condition(
        filters,
        _scope_column(scope, filters.field),
        _convert_value_by_field_type(scope.model, filters.field, filters.value),
    )


def _fulltext_matches(model_cls: type[Model], field: str, operator: str, value: Any) -> Any | None:
    """The ids of the rows of [model_cls] a fulltext search on its own [field]
    matches, read on its table under its own name: the search writes that name
    into its SQL, which an alias given to the table elsewhere would not carry."""
    build = _build_fulltext_search_expression if operator == "search" else _build_fulltext_fuzzy_expression
    condition = build(model_cls, field, value)

    if condition is None:
        return None

    return sa_select(_find_column_in_model(model_cls, "id")).where(condition)


def _build_relation_fulltext_expression(scope: ExistsScope, filters: FilterRule) -> Any | None:
    """A fulltext search on a relation path: an EXISTS along the path whose end
    is one of the rows the search matches on the related model."""
    relation, _, field = filters.field.rpartition(".")
    target_cls, _tablename, _field = _resolve_fulltext_field(scope.model, filters.field)
    matched = _fulltext_matches(target_cls, field, filters.operator, filters.value)

    if matched is None:
        return None

    source = _scoped_relation_path_source(scope, f"{relation}.id")

    if source is None:
        raise InvalidFilterError(f"Cannot search through '{filters.field}'")

    select_from, root_link_condition, final_column = source
    subquery = (
        sa_select(literal_column("1"))
        .select_from(select_from)
        .where(root_link_condition)
        .where(final_column.in_(matched))
    )

    return exists(subquery)


def _scope_column(scope: ExistsScope, field: str) -> Any:
    """The scope's own column for a leaf, read off the alias when there is one."""
    column = _find_column_in_model(scope.model, field)

    if scope.table is scope.model.table:
        return column

    return scope.table.columns.get(getattr(column, "key", None), column)


def filter_query[Q: (QuerySet, BaseManager)](
    query: Q,
    filters: str | list | FilterTuple | Filter | None,
    restrict_error: bool = False,
    allow_excluded: bool = False,
) -> Q:
    """Applies filters to a query, giving back the type it was handed.

    A manager in, a manager out. Edgy declares `QuerySet` concrete while its
    methods still reference the unbound `EdgyEmbedTarget`, so a plain
    `-> QuerySet` leaves every `await filter_query(...).first()` on the caller
    side resolving to `Never`. Echoing the input type restores the ergonomics
    `Model.query.filter(...)` already had.

    On a query answering for a request (`Model.query`), the relations a rule
    crosses only reach the rows that request may read. A rule allowed to reach
    excluded fields is the system's own, `global_query` and the global filters
    included, and crosses everything.
    """
    has_filters = filters is not None
    built = cast(QuerySet, query)

    try:
        if not isinstance(filters, FilterCondition) and not isinstance(filters, FilterRule):
            filters = parse_filter_input(filters)

        if not has_filters and not filters:
            return query

        if has_filters and not filters:
            raise InvalidFilterError("Invalid format of filters")

        filters = validate_filters(built.model_class, filters, allow_excluded=allow_excluded)
    except InvalidFilterError:
        if has_filters and restrict_error:
            primary_key = find_primary_key_field(built.model_class)

            if primary_key:
                return cast(Q, built.filter({f"{primary_key}__is": None}))

        raise

    if isinstance(filters, FilterRule) and filters.operator == READABLE_OPERATOR:
        return cast(Q, built.filter(_defer_readable_reference(built.model_class, filters)))

    confine = not allow_excluded and _confines_relation_paths(query)
    expression = build_filter_expression(built.model_class, filters, confine)

    if expression is not None:
        # No dedup to add: a path that fans out compiles to an EXISTS, which
        # tests the outer row instead of joining rows onto it. Nothing repeats
        # the record, so `count()` counts records and the ORDER BY stays free
        # (PostgreSQL requires a DISTINCT ON expression to lead it).
        built = built.filter(expression)

    # Add ts_rank extra_select for fulltext search fields
    built = _add_fulltext_rank_extra_select(built, filters)

    return cast(Q, built)


def _confines_relation_paths(query: Any) -> bool:
    queryset_class = query.queryset_class if isinstance(query, BaseManager) else type(query)

    return bool(getattr(queryset_class, "confines_relation_paths", False))


def _get_fulltext_locale() -> str:
    """Get the current locale from the fastedgy execution context."""
    try:
        from fastedgy import context

        return context.get_locale()
    except Exception:
        return "en"


def _resolve_fulltext_field(model_cls: type[Model], field_path: str) -> tuple[type[Model], str, str]:
    """
    Resolve a fulltext field path (e.g. "search_value" or "task_category.search_value")
    to the target model class, tablename, and leaf field name.

    Returns:
        (target_model_cls, tablename, leaf_field_name)
    """
    parts = field_path.split(".")
    current_cls = model_cls

    for part in parts[:-1]:
        field_info = current_cls.meta.fields.get(part)
        if field_info is None:
            break
        if hasattr(field_info, "target"):
            current_cls = field_info.target
        elif hasattr(field_info, "related_from"):
            current_cls = field_info.related_from
        else:
            break

    return current_cls, str(current_cls.meta.tablename), parts[-1]


class FulltextColumn(NamedTuple):
    model: type[Model]
    table: str
    column: str
    language: str

    @property
    def qualified(self) -> str:
        return f"{self.table}.{self.column}"


def fulltext_column(model_cls: type[Model], field_path: str = "search_value") -> FulltextColumn:
    """The tsvector column a fulltext search of `field_path` reads, in the locale of the request."""
    target_cls, tablename, field_name = _resolve_fulltext_field(model_cls, field_path)
    locale = _get_fulltext_locale()

    return FulltextColumn(target_cls, tablename, f"{field_name}_{locale}", get_pg_language(locale))


def _build_fulltext_search_expression(model_cls: type[Model], field_path: str, value: Any) -> Any:
    """
    Build a fulltext search WHERE expression:
    tablename.column_locale @@ to_tsquery('language', unaccent('parsed_tsquery'))
    """
    column = fulltext_column(model_cls, field_path)

    parsed = parse_search_input(value)
    if not parsed:
        return None

    # Unique, so that each search rule of a condition keeps its own words.
    return text(f"{column.qualified} @@ to_tsquery('{column.language}', unaccent(:search_value))").bindparams(
        bindparam("search_value", parsed, unique=True)
    )


def fuzzy_vocabulary_sql(model_cls: type[Model], field_path: str = "search_value") -> str | None:
    """The query `ts_stat` reads the words of `field_path` from, over the rows the request may read."""
    from fastedgy import context
    from fastedgy.models.mixins import WorkspaceableMixin, _workspace_filter_applies

    column = fulltext_column(model_cls, field_path)
    target_cls = column.model

    if (
        issubclass(target_cls, WorkspaceableMixin)
        and _workspace_filter_applies(target_cls)
        and context.get_workspace_id() is None
    ):
        return None

    table = target_cls.table
    query = sa_select(literal_column(column.qualified)).select_from(table)
    readable = _readable_rows(target_cls, table, set())

    if readable is not None:
        query = query.where(readable)

    try:
        return str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    except CompileError, NotImplementedError:
        return None


def fuzzy_correct_sql(term: str, words: str = "ts_stat(:_fuzzy_vocabulary)") -> str:
    """
    The SQL that swaps `term` (any SQL expression) for its closest word of `words`, a relation
    with a `word` column, through pg_trgm similarity, or keeps it when none is close enough.
    """
    return (
        f"coalesce("
        f"(SELECT word FROM {words} "
        f"WHERE similarity(word, {term}) > 0.3 "
        f"ORDER BY similarity(word, {term}) DESC LIMIT 1), "
        f"{term})"
    )


def _build_fulltext_fuzzy_expression(model_cls: type[Model], field_path: str, value: Any) -> Any:
    """
    Build a fulltext search expression with inline fuzzy term correction: a row matches the
    tsquery as typed, or the tsquery whose first words are corrected against the vocabulary
    of the column. All in one SQL query, no round-trip.
    """
    column = fulltext_column(model_cls, field_path)

    if not value.strip():
        return None

    vocabulary = fuzzy_vocabulary_sql(model_cls, field_path)
    pieces = search_pieces(value, FUZZY_MAX_CORRECTIONS if vocabulary is not None else 0)

    if not pieces:
        return None

    # Unique, or a second fuzzy rule of the same condition overwrites the pieces of the first.
    binds = [bindparam("_original_search", "".join(piece.text for piece in pieces), unique=True)]
    corrected = []

    for index, piece in enumerate(pieces):
        param_name = f"ft_{index}"
        binds.append(bindparam(param_name, piece.text, unique=True))
        corrected.append(fuzzy_correct_sql(f":{param_name}") if piece.correctable else f":{param_name}")

    if any(piece.correctable for piece in pieces):
        binds.append(bindparam("_fuzzy_vocabulary", vocabulary, unique=True))

    combined_tsquery = " || ".join(corrected)
    sql_expr = (
        f"({column.qualified} @@ to_tsquery('{column.language}', unaccent(:_original_search))"
        f" OR "
        f"{column.qualified} @@ to_tsquery('{column.language}', unaccent({combined_tsquery})))"
    )

    return text(sql_expr).bindparams(*binds)


def _collect_fulltext_search_rules(
    filters: Filter | None,
) -> dict[str, list[str]]:
    """
    Collect all fulltext search rules from parsed filters.
    Returns dict mapping field_name to list of parsed tsquery strings.
    """
    result: dict[str, list[str]] = {}

    if filters is None:
        return result

    if isinstance(filters, FilterRule):
        if filters.operator in ("search", "search_fuzzy") and filters.value:
            parsed = parse_search_input(filters.value)
            if parsed:
                result.setdefault(filters.field, []).append(parsed)
        return result

    if isinstance(filters, FilterCondition):
        for rule in filters.rules:
            for field_name, tsqueries in _collect_fulltext_search_rules(rule).items():
                result.setdefault(field_name, []).extend(tsqueries)

    return result


def _add_fulltext_rank_extra_select(query: QuerySet, filters: Filter | None) -> QuerySet:
    """
    Scan filters for fulltext search operators and add ts_rank() as extra_select.
    This makes the rank available for ordering via inject_order_by().
    """
    search_rules = _collect_fulltext_search_rules(filters)

    if not search_rules:
        return query

    for field_path, tsqueries in search_rules.items():
        # The rows of a related model rank nothing of the queried one.
        if "." in field_path:
            continue

        column = fulltext_column(query.model_class, field_path)
        label_name = f"_{field_path}_rank"

        # Each tsquery comes from the search box, so the rank reads it as a bound parameter.
        language = sa_cast(literal(column.language), postgresql.REGCONFIG)
        tsquery = reduce(
            lambda left, right: left.op("||")(right),
            (func.to_tsquery(language, func.unaccent(literal(tq))) for tq in tsqueries),
        )
        rank_expr = func.ts_rank(literal_column(column.qualified), tsquery).label(label_name)

        query = cast(QuerySet, query.extra_select(cast(Any, rank_expr)))

    return query


def _build_generic_reference_expression(
    model_cls: type[Model], generic_field: Any, filters: FilterRule, table: Any = None
) -> Any:
    """Filter on a GenericForeignKey field itself: references are ``[model, id]``
    pairs (or ``{model, id}`` objects), compiled onto the underlying column pair
    (``in`` groups the ids per target model)."""
    table = model_cls.table if table is None else table
    model_col = table.columns[generic_field.model_column]
    id_col = table.columns[generic_field.id_column]
    operator = filters.operator
    value = filters.value

    def _pair(reference: Any) -> tuple[Any, Any]:
        if not isinstance(reference, (list, tuple)) or len(reference) != 2:
            raise InvalidFilterError(
                f"Filter value for '{filters.field}' must be a [model, id] pair, got {reference!r}"
            )
        try:
            decomposed = generic_field._decompose({"model": reference[0], "id": reference[1]})
        except ValueError as e:
            raise InvalidFilterError(str(e))
        return decomposed[generic_field.model_column], decomposed[generic_field.id_column]

    if operator in ("=", "!="):
        model_name, record_id = _pair(value)
        expression = sa_and(model_col == model_name, id_col == record_id)
        return expression if operator == "=" else sa_not(expression)

    if operator in ("in", "not in"):
        if not isinstance(value, (list, tuple)):
            raise InvalidFilterError(f"Operator '{operator}' on '{filters.field}' requires a list of references")

        ids_by_model: dict[Any, list[Any]] = {}
        for reference in value:
            model_name, record_id = _pair(reference)
            ids_by_model.setdefault(model_name, []).append(record_id)

        if not ids_by_model:
            raise InvalidFilterError(f"Operator '{operator}' on '{filters.field}' requires at least one reference")

        expression = sa_or(
            *(sa_and(model_col == model_name, id_col.in_(ids)) for model_name, ids in ids_by_model.items())
        )
        return expression if operator == "in" else sa_not(expression)

    if operator == "is empty":
        return id_col.is_(None)

    if operator == "is not empty":
        return id_col.is_not(None)

    raise InvalidFilterError(f"Operator '{operator}' is not supported on the reference field '{filters.field}'")


def _path_crosses_generic_relation(model_cls: type[Model], field_path: str) -> bool:
    current_model = model_cls

    for part in field_path.split(".")[:-1]:
        field_info = current_model.meta.fields.get(part)
        if field_info is None:
            return False
        if getattr(field_info, "is_generic_related", False):
            return True
        if hasattr(field_info, "related_model"):
            current_model = getattr(field_info, "related_model")
        elif hasattr(field_info, "target"):
            current_model = getattr(field_info, "target")
        elif hasattr(field_info, "related_from"):
            current_model = getattr(field_info, "related_from")
        else:
            return False

    return False


def _resolve_generic_pair_column(model_cls: type[Model], field_path: str) -> Any | None:
    pair = resolve_generic_pair(model_cls, field_path)
    if pair is None:
        return None

    generic_field, side = pair
    column_name = generic_field.model_column if side == "model" else generic_field.id_column
    return model_cls.table.columns[column_name]


def _find_field_type_in_model(model_cls: type[Model], field_path: str) -> type[BaseFieldType]:
    """
    Recursively find a field type in a model by its field path.
    Virtual generic pair paths (``<field>.$model`` / ``<field>.id``) resolve to
    the underlying column field.

    Args:
        model_cls: The model class to search in
        field_path: The field path (e.g. 'contact.company.name')

    Returns:
        The column object

    Raises:
        InvalidFilterError: If the field path is invalid
    """
    generic_pair = resolve_generic_pair(model_cls, field_path)
    if generic_pair is not None:
        generic_field, side = generic_pair
        column_name = generic_field.model_column if side == "model" else generic_field.id_column
        return cast(Any, model_cls.meta.fields[column_name])

    field_parts = field_path.split(".")
    current_model = model_cls

    for i, part in enumerate(field_parts):
        if i == 0 and part.startswith("extra_"):
            from fastedgy import context
            from fastedgy.metadata_model.generator import generate_metadata_name
            from fastedgy.models.workspace_extra_field import EXTRA_FIELDS_MAP

            if "extra" in model_cls.meta.fields:
                extra_field_name = part[6:]
                extra_fields = context.get_map_workspace_extra_fields(generate_metadata_name(current_model))

                if extra_field_name in extra_fields:
                    extra_field = extra_fields[extra_field_name]

                    if extra_field.field_type is not None:
                        field_type = EXTRA_FIELDS_MAP.get(extra_field.field_type)

                        if field_type:
                            return field_type

            raise InvalidFilterError(f"Field '{part}' not found in model {current_model.__name__}")
        elif i == len(field_parts) - 1:
            fields = current_model.meta.fields

            if part in fields:
                return fields.get(part)
            else:
                raise InvalidFilterError(f"Field '{part}' not found in model {current_model.__name__}")
        else:
            if part not in current_model.meta.fields:
                raise InvalidFilterError(f"Field '{part}' not found in model {current_model.__name__}")

            field_info = current_model.meta.fields[part]

            if hasattr(field_info, "related_model"):
                current_model = getattr(field_info, "related_model")
            elif hasattr(field_info, "target"):
                current_model = getattr(field_info, "target")
            elif hasattr(field_info, "related_from"):
                current_model = getattr(field_info, "related_from")
            else:
                raise InvalidFilterError(f"Field '{part}' is not a relationship field")

    raise InvalidFilterError(f"Field '{field_path}' not found")


def _find_column_in_model(model_cls: type[Model], field_path: str) -> Any:
    """
    Recursively find a column in a model by its field path.

    Args:
        model_cls: The model class to search in
        field_path: The field path (e.g. 'contact.company.name')

    Returns:
        The column object

    Raises:
        InvalidFilterError: If the field path is invalid
    """
    generic_column = _resolve_generic_pair_column(model_cls, field_path)
    if generic_column is not None:
        return generic_column

    field_parts = field_path.split(".")
    current_model = model_cls

    for i, part in enumerate(field_parts):
        if i == 0 and part.startswith("extra_"):
            from fastedgy.orm.extra_fields import extra_field_column

            column = extra_field_column(current_model, part)

            if column is not None:
                return column

            raise InvalidFilterError(f"Field '{part}' not found in model {current_model.__name__}")
        elif i == len(field_parts) - 1:
            columns = current_model.table.columns

            if hasattr(columns, part):
                return columns[part]
            else:
                raise InvalidFilterError(f"Field '{part}' not found in model {current_model.__name__}")
        else:
            if part not in current_model.meta.fields:
                raise InvalidFilterError(f"Field '{part}' not found in model {current_model.__name__}")

            field_info = current_model.meta.fields[part]

            if hasattr(field_info, "related_model"):
                current_model = getattr(field_info, "related_model")
            elif hasattr(field_info, "target"):
                current_model = getattr(field_info, "target")
            elif hasattr(field_info, "related_from"):
                current_model = getattr(field_info, "related_from")
            else:
                raise InvalidFilterError(f"Field '{part}' is not a relationship field")

    raise InvalidFilterError(f"Field '{field_path}' not found")


def _convert_value_by_field_type(model_cls: type[Model], field_path: str, value: Any) -> Any:
    """
    Converts a value based on the field type.

    Args:
        model_cls: The model class to search in
        field_path: The field path (e.g. 'contact.company.name')
        value: The value to convert

    Returns:
        The converted value
    """
    field = None
    parts = field_path.split(".")
    current_cls = model_cls

    for part in parts:
        if field_path.startswith("extra_"):
            from fastedgy import context
            from fastedgy.metadata_model.generator import generate_metadata_name
            from fastedgy.models.workspace_extra_field import (
                EXTRA_FIELD_TYPE_OPTIONS,
                EXTRA_FIELDS_MAP,
            )

            extra_field_name = field_path[6:]
            extra_fields = context.get_map_workspace_extra_fields(generate_metadata_name(model_cls))

            if extra_field_name in extra_fields:
                extra_field = extra_fields[extra_field_name]

                if extra_field.field_type is not None:
                    field_type = EXTRA_FIELDS_MAP.get(extra_field.field_type)

                    if field_type:
                        field = field_type(**EXTRA_FIELD_TYPE_OPTIONS[extra_field.field_type])
        else:
            field = current_cls.meta.fields.get(part)
            if not field:
                return value  # Field not found, return value as-is

        if field and hasattr(field, "target"):
            current_cls = field.target
        elif field and hasattr(field, "related_from"):
            current_cls = field.related_from

    if isinstance(field, (DateField, DateTimeField)):
        from datetime import datetime

        return _convert_value(value, lambda val: datetime.fromisoformat(val))
    elif isinstance(field, TimeField):
        from datetime import time

        return _convert_value(value, time.fromisoformat)
    elif isinstance(field, (IntegerField, SmallIntegerField, BigIntegerField)):
        return _convert_value(value, lambda val: int(val))
    elif isinstance(field, (FloatField, DecimalField)):
        return _convert_value(value, lambda val: float(val))

    return value


__all__ = [
    "build_filter_expression",
    "filter_query",
]
