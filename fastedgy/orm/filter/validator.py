# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from enum import Enum

from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.orm import Model
from fastedgy.orm.fields import CharChoiceField, ChoiceField, ManyToMany
from fastedgy.orm.filter.expressions import resolve
from fastedgy.orm.filter.operators import ANY_OPERATORS, READABLE_OPERATOR, get_filter_operators
from fastedgy.orm.filter.types import (
    And,
    Filter,
    FilterCondition,
    FilterRule,
    InvalidFilterError,
    Or,
    R,
)
from fastedgy.orm.utils import find_primary_key_field, get_field_from_path


def validate_filters(
    model_cls: type[Model],
    filters: Filter | None,
    allow_excluded: bool = False,
    crossed: int = 0,
) -> FilterRule | FilterCondition | None:
    if filters is not None and not isinstance(filters, (FilterRule, FilterCondition, list)):
        raise InvalidFilterError(f"A filter takes rules (R, And, Or), not {type(filters).__name__}")

    if not filters:
        return None

    # Filter Rule
    if isinstance(filters, FilterRule):
        _check_depth(filters.field, crossed)

        if _crosses_unnamed_relation(model_cls, filters.field):
            raise InvalidFilterError(f"Invalid filter field: {filters.field}")

        # A sub-filter rule names a relation, not a value: what it may read is
        # checked field by field on the model that relation reaches.
        if filters.operator in ANY_OPERATORS:
            if not validate_filter_operator(model_cls, filters.field, filters.operator):
                raise InvalidFilterError(f"Invalid operator {filters.operator} for field {filters.field}")

            return _validate_any_rule(model_cls, filters, allow_excluded=allow_excluded, crossed=crossed)

        if filters.operator == READABLE_OPERATOR:
            reference = model_cls.meta.fields.get(filters.field)

            if not allow_excluded or not getattr(reference, "is_generic_foreign_key", False):
                raise InvalidFilterError(f"Invalid operator {filters.operator} for field {filters.field}")

            return filters

        # The expressions of the value are evaluated here, once per build: a
        # stored `today(-30)` reads the day the filter is applied.
        key_rule = _related_key_rule(model_cls, R(filters.field, filters.operator, resolve(filters.value)))

        if not validate_filter_field(model_cls, key_rule.field, allow_excluded=allow_excluded):
            raise InvalidFilterError(f"Invalid filter field: {filters.field}")

        if not validate_filter_operator(model_cls, filters.field, filters.operator):
            raise InvalidFilterError(f"Invalid operator {filters.operator} for field {filters.field}")

        _check_choice_value(model_cls, key_rule)

        return key_rule

    # Filter Condition
    if isinstance(filters, FilterCondition):
        validated_rules = []

        for rule in filters.rules:
            validated_rule = validate_filters(model_cls, rule, allow_excluded=allow_excluded, crossed=crossed)

            if validated_rule:
                validated_rules.append(validated_rule)

        if validated_rules:
            if filters.condition == "&":
                return And(*validated_rules)
            else:
                return Or(*validated_rules)

    raise InvalidFilterError("Invalid filter expression")


def _check_choice_value(model_cls: type[Model], rule: FilterRule) -> None:
    """A choice is compared with a member of its enum: anything else would reach the database, which refuses it."""
    if rule.operator not in ("=", "!=", "in", "not in"):
        return

    field = get_field_from_path(model_cls, rule.field)
    choices = getattr(field, "choices", None)

    if (
        not isinstance(field, ChoiceField | CharChoiceField)
        or not isinstance(choices, type)
        or not issubclass(choices, Enum)
    ):
        return

    names = {member.name for member in choices}
    values = rule.value if isinstance(rule.value, list | tuple | set) else [rule.value]

    for value in values:
        if value is not None and (value.name if isinstance(value, Enum) else value) not in names:
            raise InvalidFilterError(f"Invalid value {value!r} for field {rule.field}")


def _check_depth(field_path: str, crossed: int) -> None:
    """Refuse a path crossing more relations than the settings allow, the sub-filters it sits in counted."""
    limit = get_service(BaseSettings).filter_max_depth
    depth = crossed + field_path.count(".")

    if depth > limit:
        raise InvalidFilterError(f"Filter path {field_path} crosses {depth} relations, more than {limit}")


def _crosses_unnamed_relation(model_cls: type[Model], field_path: str) -> bool:
    """Whether the path crosses a reverse relation Edgy named itself, one no ``related_name`` declares."""
    from fastedgy.api_route_model.action.relations import is_exposed_relation_field, is_relation_field
    from fastedgy.orm.readable import relation_target

    current_cls = model_cls

    for part in field_path.split("."):
        field_info = current_cls.meta.fields.get(part) if current_cls is not None else None

        if field_info is None:
            return False

        if is_relation_field(field_info) and not is_exposed_relation_field(field_info):
            return True

        current_cls = relation_target(field_info)

    return False


def _related_key_rule(model_cls: type[Model], rule: FilterRule) -> FilterRule:
    """A relation that fans out compares the key of its related records: ``tags`` reads as ``tags.id``."""
    head, _, leaf = rule.field.rpartition(".")
    owner_cls = resolve_relation_target(model_cls, head) if head else model_cls
    field_info = owner_cls.meta.fields.get(leaf) if owner_cls is not None else None

    if not isinstance(field_info, ManyToMany) and not hasattr(field_info, "related_from"):
        return rule

    target_cls = resolve_relation_target(model_cls, rule.field)
    primary_key = find_primary_key_field(target_cls) if target_cls is not None else None

    return R(f"{rule.field}.{primary_key or 'id'}", rule.operator, rule.value)


def _validate_any_rule(
    model_cls: type[Model],
    rule: FilterRule,
    allow_excluded: bool = False,
    crossed: int = 0,
) -> FilterRule:
    """Validate the sub-filter an ``any`` rule carries against the model it reaches.

    The descent is what keeps the field checks honest: without it the sub-filter
    names columns nobody looked at, and a caller reads a field it may not see by
    bisecting on it.
    """
    from fastedgy.orm.filter.parser import parse_filter_input

    target_cls = resolve_relation_target(model_cls, rule.field)

    if target_cls is None:
        raise InvalidFilterError(f"Operator {rule.operator} needs a relation, {rule.field} is not one")

    sub_filters = rule.value

    if sub_filters and not isinstance(sub_filters, (FilterRule, FilterCondition)):
        sub_filters = parse_filter_input(sub_filters)

        if sub_filters is None:
            raise InvalidFilterError(f"Operator {rule.operator} on {rule.field} takes a filter as value")

    within = crossed + rule.field.count(".") + 1

    return R(
        rule.field,
        rule.operator,
        validate_filters(target_cls, sub_filters, allow_excluded=allow_excluded, crossed=within),
    )


def resolve_relation_target(model_cls: type[Model], field_path: str) -> type[Model] | None:
    """The model a relation path reaches, or ``None`` when a hop is not a relation.

    A generic foreign key is not one: it points at any model, so it names no
    single one to resolve a sub-filter against. Its reverse side does.
    """
    from fastedgy.orm.readable import relation_target

    current_cls = model_cls

    for part in field_path.split("."):
        field_info = current_cls.meta.fields.get(part)

        if field_info is None or getattr(field_info, "is_generic_foreign_key", False):
            return None

        if not hasattr(field_info, "target") and not hasattr(field_info, "related_from"):
            return None

        current_cls = relation_target(field_info)

    return current_cls


def validate_filter_field(model_cls: type[Model], field_path: str, allow_excluded: bool = False) -> bool:
    if not field_path:
        return False

    from fastedgy.orm.fields import resolve_generic_pair

    if resolve_generic_pair(model_cls, field_path) is not None:
        return True

    if field_path.startswith("extra_"):
        from fastedgy import context
        from fastedgy.metadata_model.generator import generate_metadata_name

        if "extra" not in model_cls.meta.fields:
            return False

        extra_field_name = field_path[6:]
        extra_fields = context.get_map_workspace_extra_fields(generate_metadata_name(model_cls))

        return extra_field_name in extra_fields

    parts = field_path.split(".")
    current_cls = model_cls

    for i, part in enumerate(parts):
        if part not in current_cls.meta.fields:
            return False

        field_info = current_cls.meta.fields.get(part)

        # Exclude ComputedField (not stored in DB, cannot be filtered)
        if hasattr(field_info, "getter"):
            return False

        if i < len(parts) - 1:
            if hasattr(field_info, "target"):
                current_cls = field_info.target
            elif hasattr(field_info, "related_from"):
                current_cls = field_info.related_from
            else:
                return False
        else:
            # Last field in path: check filterable
            is_excluded = getattr(field_info, "exclude", False)
            if is_excluded and not allow_excluded:
                if not getattr(field_info, "filterable", False):
                    return False
            elif not is_excluded and not getattr(field_info, "filterable", True):
                return False

    return True


def validate_filter_operator(model_cls: type[Model], field_path: str, operator: str) -> bool:
    if not field_path or not operator:
        return False

    from fastedgy.orm.fields import resolve_generic_pair

    generic_pair = resolve_generic_pair(model_cls, field_path)
    if generic_pair is not None:
        generic_field, side = generic_pair
        column_name = generic_field.model_column if side == "model" else generic_field.id_column
        return operator in get_filter_operators(model_cls.meta.fields[column_name])

    if field_path.startswith("extra_"):
        from fastedgy import context
        from fastedgy.metadata_model.generator import generate_metadata_name
        from fastedgy.models.workspace_extra_field import (
            EXTRA_FIELD_TYPE_OPTIONS,
            EXTRA_FIELDS_MAP,
        )

        if "extra" not in model_cls.meta.fields:
            return False

        extra_field_name = field_path[6:]
        extra_fields = context.get_map_workspace_extra_fields(generate_metadata_name(model_cls))

        if extra_field_name not in extra_fields:
            return False

        extra_field = extra_fields[extra_field_name]
        field_type_enum = extra_field.field_type

        if field_type_enum is None:
            return False

        field_type = EXTRA_FIELDS_MAP.get(field_type_enum)

        if not field_type:
            return False

        ft = field_type(**EXTRA_FIELD_TYPE_OPTIONS[field_type_enum])

        return operator in get_filter_operators(ft)

    parts = field_path.split(".")
    current_cls = model_cls

    for i, part in enumerate(parts):
        if part not in current_cls.meta.fields:
            return False

        field_info = current_cls.meta.fields.get(part)

        if i < len(parts) - 1:
            if hasattr(field_info, "target"):
                current_cls = field_info.target
            elif hasattr(field_info, "related_from"):
                current_cls = field_info.related_from
            else:
                return False
        else:
            return operator in get_filter_operators(field_info)

    return False


__all__ = [
    "resolve_relation_target",
    "validate_filter_field",
    "validate_filter_operator",
    "validate_filters",
]
