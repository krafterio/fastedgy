# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Iterable, Sequence
from typing import Any, cast

from fastedgy.orm import BaseModelType, Model
from fastedgy.orm.fields import BaseFieldType
from fastedgy.orm.order_by import OrderByList
from fastedgy.orm.prefetch import Prefetch
from fastedgy.orm.query import QuerySet
from fastedgy.orm.readable import confine_reads, relation_target
from fastedgy.orm.utils import extract_field_names, find_primary_key_field

FIELD_SELECTOR_MAX_DEPTH = 8


def parse_field_selector_input(
    model_cls: type[BaseModelType], fields_expr: str | list[str] | None
) -> dict[str, Any] | None:
    """
    Parse a fields expression into a structured dictionary.

    Args:
        model_cls: The model class to parse fields for
        fields_expr: Comma-separated string or list of field paths
                    (e.g. "name,company.name" or ["name", "company.name"])

    Returns:
        Structured dict representing fields to include, or None if no fields specified
        Example: {"id": True, "name": True, "company": {"id": True, "name": True}}
    """
    if not fields_expr or (isinstance(fields_expr, str) and not fields_expr.strip()):
        return None

    model_cls = _real_model_cls(model_cls)

    # Convert string to list
    if isinstance(fields_expr, str):
        parts = [part.strip() for part in fields_expr.split(",")]
    else:
        parts = fields_expr

    result: dict[str, Any] = {"id": True}

    if "+" in parts:
        for field_name, field in model_cls.meta.fields.items():
            _add_field_selector(result, field)

        # Pydantic @computed_field values are not part of meta.fields (which only
        # holds ORM columns/relations), so the "+" wildcard would otherwise drop
        # them. Include them here so computed properties are emitted like columns.
        for computed_name in getattr(model_cls, "model_computed_fields", {}):
            result[computed_name] = True

    for part in parts:
        if part == "+":
            continue

        # Handle nested fields (e.g., "owner.name")
        field_path = part.split(".")

        if len(field_path) > FIELD_SELECTOR_MAX_DEPTH:
            continue

        current = result
        current_model = model_cls

        if len(field_path) == 1:
            if field_path[0].startswith("extra_"):
                from fastedgy import context
                from fastedgy.metadata_model.generator import generate_metadata_name

                extra_field_name = field_path[0][6:]
                extra_fields = context.get_map_workspace_extra_fields(generate_metadata_name(model_cls))

                if extra_field_name in extra_fields:
                    result[field_path[0]] = True
            elif field_path[0] in getattr(current_model, "model_computed_fields", {}):
                # Explicitly requested @computed_field (not an ORM column, so
                # absent from meta.fields). Mirror the "+" wildcard behaviour.
                result[field_path[0]] = True
            else:
                _add_field_selector(current, current_model.meta.fields.get(field_path[0]))
        else:
            parent_path = field_path[:-1]
            last_field = field_path[-1]
            generic_tail = False

            for i, field_name in enumerate(parent_path):
                if current and (current_model or generic_tail):
                    field = current_model.meta.fields.get(field_name) if current_model else None

                    if _is_hidden_hop(field) or (field is not None and _is_unexposed_relation(field)):
                        current = None
                        break

                    if field_name not in current:
                        _add_field_selector(current, field, True)

                    if field_name in current and isinstance(current[field_name], list):
                        current = current[field_name][0]
                    elif field_name in current and isinstance(current[field_name], dict):
                        current = current[field_name]
                    else:
                        current[field_name] = {"id": True}
                        current = current[field_name]

                    if field and getattr(field, "is_generic_foreign_key", False):
                        # Polymorphic target: sub-fields cannot be validated
                        # against a single model, accept them as-is.
                        current_model = None
                        generic_tail = True
                    elif field and (hasattr(field, "target") or hasattr(field, "related_from")):
                        current_model = relation_target(field)
                        generic_tail = False
                    else:
                        current_model = None
                        generic_tail = False

            if current and current_model:
                field = current_model.meta.fields.get(last_field)
                is_computed = last_field in getattr(current_model, "model_computed_fields", {})

                if (field is not None and _is_selectable_leaf(field)) or is_computed:
                    if isinstance(current, list):
                        current[0][last_field] = True
                    else:
                        current[last_field] = True
            elif current is not None and generic_tail:
                if isinstance(current, list):
                    current[0][last_field] = True
                else:
                    current[last_field] = True

    return result


def selection_includes(fields: str | list[str] | None, *names: str) -> bool:
    """Whether a read asking for `fields` carries any of `names`.

    For what a payload is enriched with after the fact rather than read from a
    column, which a view transformer is the usual place for: a count or a flag
    nobody selected is a query per row that nothing reads, and a sync manifest
    asking for `id,updated_at` is exactly such a read.

    Nothing selected, and the `+` wildcard, both mean everything.
    """
    if not fields:
        return True

    parts = fields.split(",") if isinstance(fields, str) else fields
    selected = {part.strip() for part in parts}

    return "+" in selected or not selected.isdisjoint(names)


def clean_field_names_from_input(model_cls: type[BaseModelType], fields: str | list[str] | None) -> list[str]:
    """
    Clean and validate field paths, returning a flat list.

    Args:
        model_cls: The model class to validate fields for
        fields: Comma-separated string or list of field paths

    Returns:
        List of valid field paths (e.g. ["name", "company.name", "tags.name"])
    """
    if not fields:
        return []

    # Convert to list if string
    if isinstance(fields, str):
        parts = [part.strip() for part in fields.split(",") if part.strip()]
    else:
        parts = fields

    parsed = parse_field_selector_input(model_cls, parts)

    if not parsed:
        return []

    return extract_field_names(parsed)


def optimize_query_filter_fields(
    query: QuerySet,
    fields_expr: str | list[str] | None,
    prune_columns: bool = True,
    keep_fields: Iterable[str] | None = None,
) -> QuerySet:
    """
    Optimize query by preloading requested relationships and pruning unselected columns.

    Args:
        query: The QuerySet to optimize
        fields_expr: Field paths expression
        prune_columns: Restrict the SELECT to the requested columns via defer()

    Returns:
        Optimized QuerySet with select_related() and defer() applied
    """
    if not fields_expr:
        return query

    map_fields = parse_field_selector_input(query.model_class, fields_expr)

    if not map_fields:
        return query

    query = apply_field_map_optimizations(query, map_fields, prune_columns=prune_columns, keep_fields=keep_fields)

    # A to-many relation rides on the queryset as a prefetch: one query per
    # relation for all the rows read, instead of one per row at serialization.
    # Only the rows asked for carry one; a relation of a relation stays with
    # the per-row read.
    for field_name, field_value in map_fields.items():
        if isinstance(field_value, list):
            prefetch = _to_many_prefetch(query.model_class, field_name, field_value[0])

            if prefetch is not None:
                query = query.prefetch_related(prefetch)

    return query


def apply_field_map_optimizations(
    query: QuerySet,
    map_fields: dict[str, Any],
    prune_columns: bool = True,
    keep_fields: Iterable[str] | None = None,
) -> QuerySet:
    """
    Apply select_related() and defer() to a query from a parsed fields map.

    Relation paths are collected recursively for to-one relations. To-many relations
    are excluded: they are loaded by dedicated sub-queries at serialization time,
    which are themselves optimized with their sub-map.

    Column pruning uses defer() rather than only() because the defer flag is the
    only one propagated by Edgy to the nested instances built from joined rows:
    they must be proxy models (no pydantic validation on partial data, lazy load
    allowed on missing attributes).

    Relation querysets (m2m through models) embed their target at the
    embed_parent path: the map is then applied at that prefix.

    ``keep_fields`` names what the caller needs in the SELECT whatever the map
    asked for, a column of this level or a dotted path, which is joined the way
    a computed field's dependency is. An ordering is the reason it exists: a
    relation read is a ``SELECT DISTINCT`` over the link table, and Postgres
    refuses one ordered by a column the selection dropped. They are read from
    the database and never serialized: the response still carries only what was
    asked.
    """
    model_cls = query.model_class
    base_prefix = ""
    embed_parent = getattr(query, "embed_parent", None)

    if embed_parent and embed_parent[0]:
        embedded_model = _resolve_relation_path(model_cls, embed_parent[0])

        if embedded_model is None:
            return query

        model_cls = embedded_model
        base_prefix = embed_parent[0]

    select_paths: set[str] = set()
    levels: dict[str, tuple[type[BaseModelType], set[str] | None]] = {}

    _collect_query_optimizations(model_cls, map_fields, base_prefix, select_paths, levels)

    for field_name in keep_fields or ():
        if field_name.split(".", 1)[0] in model_cls.meta.fields:
            _merge_read_path(model_cls, field_name, base_prefix, select_paths, levels)

    for path in sorted(select_paths):
        try:
            query = query.select_related(path)
        except Exception:
            pass

    from fastedgy.orm.deferred_batch import enable_deferred_batch_loading

    if prune_columns:
        defer_paths = _build_defer_paths(select_paths, levels)

        if defer_paths:
            try:
                query = query.defer(*sorted(defer_paths))
            except Exception:
                pass

    # The rows read together share a batch: a deferred column reloads for all
    # of them at once, and so does a reference no join can resolve.
    return enable_deferred_batch_loading(query)


def _prefetch_attr(field_name: str) -> str:
    return f"fs_prefetch_{field_name}"


def _to_many_prefetch(model_cls: type[BaseModelType], field_name: str, fields_map: dict[str, Any]) -> Prefetch | None:
    from edgy.core.db.relationships.related_field import RelatedField
    from edgy.core.db.relationships.utils import crawl_relationship

    field = model_cls.meta.fields.get(field_name)

    # The key a reverse relation hangs on is what Edgy joins back through to
    # hand each row its share: pruned away, the join has nothing to read.
    back: set[str] = set()

    # What Edgy itself prefetches: a many-to-many, or the reverse side of a
    # foreign key or of a many-to-many. A generic inverse relation is resolved
    # by a reader of its own.
    if not getattr(field, "is_m2m", False) and not isinstance(field, RelatedField):
        return None

    # Edgy joins each related row back to the record it serves, to file it
    # under that record's key: a relation declared without its reverse side
    # has no way back, and is not read (see `_reads_back`).
    crawl = crawl_relationship(model_cls, field_name, traverse_last=True)
    reverse_path = crawl.reverse_path

    if reverse_path is False:
        return None

    # The rows read are those of the model at the end of the relation: the
    # reverse side of a many-to-many hangs off its link table, which is not
    # what the selection names.
    target = crawl.model_class

    if target is None:
        return None

    if isinstance(field, RelatedField) and field.related_from is target:
        back = {field.foreign_key_name}

    order_by = _target_default_order(target)
    queryset = target.meta.managers["query_related"].get_queryset()
    queryset = apply_field_map_optimizations(queryset, fields_map, keep_fields=_relation_order_fields(order_by) | back)

    for name, value in fields_map.items():
        if isinstance(value, list):
            nested = _to_many_prefetch(target, name, value[0])

            if nested is not None:
                queryset = queryset.prefetch_related(nested)

    # The key of the record served is all the join back has to read. Through
    # the reverse side of a many-to-many, Edgy lays the deferral on the records
    # read instead: their join back keeps every column.
    reverse_m2m = isinstance(field, RelatedField) and field.related_from is not target

    if reverse_path and not reverse_m2m:
        pk = find_primary_key_field(model_cls)
        columns_map = model_cls.meta.field_to_column_names
        unread = [f"{reverse_path}__{name}" for name in model_cls.meta.fields if name != pk and columns_map.get(name)]
        queryset = queryset.defer(*queryset._defer, *unread)

    return Prefetch(
        related_name=field_name,
        to_attr=_prefetch_attr(field_name),
        queryset=_inject_relation_default_order(queryset, order_by),
    )


def is_computed_field(model_cls: type, field_name: str) -> bool:
    """Whether the name is a computed value rather than a stored column.

    Two flavours answer yes. A Pydantic ``@computed_field`` property, absent
    from ``meta.fields`` altogether. And an ORM ``ComputedField``, which *is* in
    ``meta.fields`` yet maps to no column: taken for one, the columns its getter
    reads are deferred away, and every instance then reloads its own row.
    """
    real_model_cls = _real_model_cls(model_cls)

    if field_name in getattr(real_model_cls, "model_computed_fields", {}):
        return True

    field = real_model_cls.meta.fields.get(field_name)

    if field is None:
        return False

    try:
        return not field.get_columns(field_name)
    except Exception:
        # A field that cannot say what it maps to is not read as a column: the
        # caller then keeps every column, which is the safe answer.
        return True


def get_computed_field_deps(model_cls: type, field_name: str) -> tuple[str, ...] | None:
    real_model_cls = _real_model_cls(model_cls)
    info = getattr(real_model_cls, "model_computed_fields", {}).get(field_name)

    if info is not None:
        prop = getattr(info, "wrapped_property", None)
        fget = getattr(prop, "fget", None) or prop

        return getattr(fget, "__computed_field_deps__", None)

    # An ORM ComputedField has no property to carry the mark: it names its getter
    # as a method of the owner, and the mark sits on that method.
    getter = getattr(real_model_cls.meta.fields.get(field_name), "getter", None)

    if isinstance(getter, str):
        getter = getattr(real_model_cls, getter, None)

    # Whether it was marked under @classmethod or above it.
    return getattr(getattr(getter, "__func__", getter), "__computed_field_deps__", None)


def _collect_query_optimizations(
    model_cls: type[BaseModelType],
    fields_map: dict[str, Any],
    prefix: str,
    select_paths: set[str],
    levels: dict[str, tuple[type[BaseModelType], set[str] | None]],
) -> None:
    _keep_field(levels, model_cls, prefix, find_primary_key_field(model_cls))

    for field_name, field_value in fields_map.items():
        if isinstance(field_value, list):
            continue

        if isinstance(field_value, dict):
            field = model_cls.meta.fields.get(field_name)
            target = getattr(field, "target", None)

            if field is not None and getattr(field, "is_generic_foreign_key", False):
                # No static join possible: keep the pair of generic columns so
                # the batched prefetch can resolve the target per row.
                _keep_field(levels, model_cls, prefix, field.model_column)
                _keep_field(levels, model_cls, prefix, field.id_column)
                continue

            if field is None or target is None or getattr(field, "is_m2m", False):
                continue

            _keep_field(levels, model_cls, prefix, field_name)
            target_pk = find_primary_key_field(target)

            if target_pk and set(field_value.keys()) <= {target_pk}:
                continue

            path = f"{prefix}__{field_name}" if prefix else field_name
            select_paths.add(path)
            _collect_query_optimizations(target, field_value, path, select_paths, levels)
            continue

        if is_computed_field(model_cls, field_name):
            deps = get_computed_field_deps(model_cls, field_name)

            if deps is None:
                _opt_out_column_pruning(levels, model_cls, prefix)
            else:
                for dep in deps:
                    _merge_read_path(model_cls, dep, prefix, select_paths, levels)
            continue

        if field_name.startswith("extra_") and "extra" in model_cls.meta.fields:
            _keep_field(levels, model_cls, prefix, "extra")
            continue

        if field_name in model_cls.meta.fields:
            _keep_field(levels, model_cls, prefix, field_name)
        else:
            _opt_out_column_pruning(levels, model_cls, prefix)


def _merge_read_path(
    model_cls: type[BaseModelType],
    dep: str,
    prefix: str,
    select_paths: set[str],
    levels: dict[str, tuple[type[BaseModelType], set[str] | None]],
    depth: int = 0,
) -> None:
    if depth > 10:
        _opt_out_column_pruning(levels, model_cls, prefix)
        return

    parts = [part for part in dep.split(".") if part]
    current_model = model_cls
    current_prefix = prefix

    for i, part in enumerate(parts):
        is_last = i == len(parts) - 1

        if is_computed_field(current_model, part):
            sub_deps = get_computed_field_deps(current_model, part)

            if sub_deps is None:
                _opt_out_column_pruning(levels, current_model, current_prefix)
            else:
                for sub_dep in sub_deps:
                    _merge_read_path(current_model, sub_dep, current_prefix, select_paths, levels, depth + 1)
            return

        if part.startswith("extra_") and "extra" in current_model.meta.fields:
            _keep_field(levels, current_model, current_prefix, "extra")
            return

        field = current_model.meta.fields.get(part)

        if field is None:
            _opt_out_column_pruning(levels, current_model, current_prefix)
            return

        if is_last:
            _keep_field(levels, current_model, current_prefix, part)
            return

        target = getattr(field, "target", None)

        if target is None or getattr(field, "is_m2m", False):
            _opt_out_column_pruning(levels, current_model, current_prefix)
            return

        _keep_field(levels, current_model, current_prefix, part)
        current_prefix = f"{current_prefix}__{part}" if current_prefix else part
        select_paths.add(current_prefix)
        current_model = target
        _keep_field(levels, current_model, current_prefix, find_primary_key_field(current_model))


def _keep_field(
    levels: dict[str, tuple[type[BaseModelType], set[str] | None]],
    model_cls: type[BaseModelType],
    prefix: str,
    field_name: str | None,
) -> None:
    level = levels.get(prefix)

    if level is None:
        level = (model_cls, set())
        levels[prefix] = level

    kept_fields = level[1]

    if field_name is not None and kept_fields is not None:
        kept_fields.add(field_name)


def _opt_out_column_pruning(
    levels: dict[str, tuple[type[BaseModelType], set[str] | None]],
    model_cls: type[BaseModelType],
    prefix: str,
) -> None:
    levels[prefix] = (model_cls, None)


def _build_defer_paths(
    select_paths: set[str],
    levels: dict[str, tuple[type[BaseModelType], set[str] | None]],
) -> set[str]:
    defer_paths: set[str] = set()

    for prefix, (model_cls, kept_fields) in levels.items():
        if kept_fields is None:
            continue

        columns_map = getattr(model_cls.meta, "field_to_column_names", {})

        for field_name in model_cls.meta.fields:
            if field_name in kept_fields:
                continue

            if not columns_map.get(field_name):
                continue

            field_path = f"{prefix}__{field_name}" if prefix else field_name

            if field_path in select_paths:
                continue

            defer_paths.add(field_path)

    return defer_paths


async def filter_selected_fields(item: Model, fields_expr: str | list[str] | None) -> dict:
    """
    Filter fields of a model instance based on field paths.

    Args:
        item: Model instance to filter
        fields_expr: Field paths expression

    Returns:
        Filtered dict with only requested fields

    Note: This function does not optimize the query. To optimize queries,
    use optimize_query_filter_fields() function directly on the query
    before executing first(), get(), or all().
    """
    return (await filter_selected_items([item], fields_expr))[0]


async def filter_selected_items(items: Sequence[Model], fields_expr: str | list[str] | None) -> list[dict]:
    """Filter the fields of [items] by the selection, as :func:`filter_selected_fields`
    does for one, what their relations reach narrowed to what the request may
    read: a to-one relation it may not read keeps its key alone, a to-many one
    drops the record. The question is put once per model reached, for all the
    items."""
    if not items:
        return []

    map_fields = parse_field_selector_input(type(items[0]), fields_expr)

    if map_fields is None:
        return [flatten_extra_fields(item, item.model_dump()) for item in items]

    filtered_items: list[dict] = []

    for item in items:
        filtered_item: dict = {}
        await filter_fields(_dump_selected(item, map_fields), item, map_fields, filtered_item)
        filtered_items.append(filtered_item)

    await confine_reads(type(items[0]), filtered_items, map_fields)

    return filtered_items


async def filter_fields(data: dict, data_obj: Model | None, fields: dict, target: dict) -> None:
    """
    Recursively filter fields from data based on fields dict.

    Args:
        data: Source data dict
        data_obj: Source model instance (for lazy loading)
        fields: Fields selector dict
        target: Target dict to populate
    """
    for field_name, field_value in fields.items():
        if isinstance(field_value, dict):
            if data_obj is not None:
                model_field = _real_model_cls(type(data_obj)).meta.fields.get(field_name)
                is_generic = getattr(model_field, "is_generic_foreign_key", False)

                if is_generic:
                    nested_obj = await getattr(data_obj, field_name)
                else:
                    nested_obj = _get_loaded_relation(data_obj, field_name)

                if nested_obj is not None:
                    await _load_key_only_relation(nested_obj, field_value)
                    target[field_name] = {}
                    await filter_fields(
                        _dump_selected(nested_obj, field_value), nested_obj, field_value, target[field_name]
                    )
                    if is_generic and "$model" in field_value:
                        generic_field: Any = model_field
                        target[field_name]["$model"] = getattr(data_obj, generic_field.model_column, None)
                else:
                    target[field_name] = None
        elif isinstance(field_value, list):
            if data_obj and hasattr(data_obj, field_name):
                nested_obj = getattr(data_obj, field_name, None)

                if nested_obj is not None:
                    target[field_name] = []
                    items = _get_loaded_relation(data_obj, _prefetch_attr(field_name))

                    if items is None and not _reads_back(type(data_obj), field_name):
                        items = []

                    if items is None:
                        order_by = _relation_default_order(data_obj, field_name, nested_obj)
                        queryset = nested_obj.limit(1000).all()
                        # The ordering is resolved before the pruning so its columns
                        # survive it: deferred, they leave the SELECT, and the
                        # `SELECT DISTINCT` of a link-table read is then ordered by
                        # a column it does not carry, which Postgres refuses.
                        queryset = apply_field_map_optimizations(
                            queryset, field_value[0], keep_fields=_relation_order_fields(order_by)
                        )
                        queryset = _inject_relation_default_order(queryset, order_by)

                        items = [item async for item in queryset]

                    for obj_item in items:
                        item_data = _dump_selected(obj_item, field_value[0])
                        target[field_name].append({})
                        await filter_fields(item_data, obj_item, field_value[0], target[field_name][-1])
                else:
                    target[field_name] = []
        else:
            if field_name in data:
                target[field_name] = data[field_name]
            elif data_obj and hasattr(data_obj, field_name):
                # Reached for a leaf not resolved by _dump_selected (e.g. a
                # sub-field of a polymorphic generic target). Re-check exclusion
                # here so an excluded scalar can never leak through the fallback.
                leaf_field = _real_model_cls(type(data_obj)).meta.fields.get(field_name)
                if leaf_field is None or _is_selectable_leaf(leaf_field):
                    target[field_name] = getattr(data_obj, field_name)


def _relation_default_order(data_obj: Model, field_name: str, nested_obj: Any) -> OrderByList:
    """The default ordering a to-many relation is read in, parsed.

    The target model owns it; a relation queryset with no resolvable target
    (a through model reached by its own accessor) falls back to the queryset's
    own Meta.
    """
    from fastedgy.orm.order_by import parse_order_by

    field = _real_model_cls(type(data_obj)).meta.fields.get(field_name)
    target_model = None

    if field is not None:
        target_model = relation_target(field)

    if target_model is None or not hasattr(target_model, "Meta"):
        order_by_input = getattr(getattr(nested_obj, "Meta", None), "default_order_by", None)

        model_cls = cast("type[Model]", _real_model_cls(type(nested_obj)))

        return parse_order_by(model_cls, order_by_input) if order_by_input else []

    return _target_default_order(target_model)


def _target_default_order(target_model: Any) -> OrderByList:
    from fastedgy.orm.order_by import parse_order_by

    order_by_input = getattr(target_model.Meta, "default_order_by", None)

    return parse_order_by(target_model, order_by_input) if order_by_input else []


def _relation_order_fields(order_by: OrderByList) -> set[str]:
    """The local columns an ordering names, for the selection to keep.

    A dotted term orders through a join, which brings its own columns: only the
    ones read off the relation's own table are the selection's business.
    """
    return {field_name for field_name, _ in order_by if "." not in field_name}


def _inject_relation_default_order(queryset: Any, order_by: OrderByList) -> Any:
    from fastedgy.orm.order_by import inject_order_by

    return inject_order_by(queryset, order_by) if order_by else queryset


def _real_model_cls(model_cls: type[BaseModelType]) -> type[BaseModelType]:
    if getattr(model_cls, "__is_proxy_model__", False):
        return getattr(model_cls, "__parent__", None) or model_cls

    return model_cls


def _resolve_relation_path(model_cls: type[BaseModelType], path: str) -> type[BaseModelType] | None:
    current_model = model_cls

    for part in path.split("__"):
        field = current_model.meta.fields.get(part)
        target = getattr(field, "target", None)

        if target is None:
            return None

        current_model = target

    return current_model


def _is_hidden_hop(field: Any) -> bool:
    from fastedgy.models.queued_task import BaseQueuedTask

    target = relation_target(field)

    return isinstance(target, type) and issubclass(target, BaseQueuedTask)


def _is_selectable_leaf(field: Any) -> bool:
    """A field kept off the API surface — ``exclude=True`` or ``secret=True``
    (Edgy/Pydantic), e.g. a password — is never selectable through X-Fields,
    even by an explicit path. Relations are unaffected: they are dict/list
    entries in the selector, never a scalar leaf, and their sub-fields are
    filtered recursively."""
    return (
        not getattr(field, "exclude", False)
        and not getattr(field, "secret", False)
        and not _is_unexposed_relation(field)
    )


def _dump_selected(item: Model, fields_map: dict[str, Any]) -> dict:
    model_cls = _real_model_cls(type(item))
    computed_fields = getattr(model_cls, "model_computed_fields", {})
    include: set[str] = set()
    extra_names: list[str] = []

    for field_name, field_value in fields_map.items():
        if field_value is not True:
            continue

        if field_name.startswith("extra_") and "extra" in model_cls.meta.fields:
            include.add("extra")
            extra_names.append(field_name[6:])
        elif field_name in model_cls.meta.fields:
            if _is_selectable_leaf(model_cls.meta.fields[field_name]):
                include.add(field_name)
        elif field_name in computed_fields:
            include.add(field_name)

    pk_name = find_primary_key_field(model_cls)

    if pk_name:
        include.add(pk_name)

    dump = item.model_dump(include=include)

    if extra_names:
        values = dump.get("extra") or {}

        if fields_map.get("extra") is not True:
            dump.pop("extra", None)

        for name in extra_names:
            dump[f"extra_{name}"] = values.get(name)

    return dump


def flatten_extra_fields(item: Model, dump: dict) -> dict:
    model_cls = _real_model_cls(type(item))

    if "extra" not in model_cls.meta.fields or "extra" not in dump:
        return dump

    from fastedgy import context
    from fastedgy.metadata_model.generator import generate_metadata_name

    names = context.get_map_workspace_extra_fields(generate_metadata_name(model_cls))

    if not names:
        return dump

    values = dump.get("extra") or {}
    flattened = {key: value for key, value in dump.items() if key != "extra"}

    for name in names:
        flattened[f"extra_{name}"] = values.get(name)

    return flattened


async def _load_key_only_relation(obj: Any, selection: dict[str, Any]) -> None:
    """Load a relation held by its key only when the selection reads more of it.

    Loaded here, on the request's connection, it sees a row the request wrote in
    its transaction; the lazy load Edgy would run on first access uses another
    connection, which does not, and raised ObjectNotFound."""
    if getattr(obj, "_db_loaded_or_deleted", True) or not getattr(obj, "can_load", False):
        return

    loaded = obj.__dict__

    if any(name == "+" or (not name.startswith("$") and name not in loaded) for name in selection):
        await obj.load()


def _reads_back(model_cls: type, field_name: str) -> bool:
    """Whether a to-many relation can be read for a batch of records.

    Edgy reads one by joining each related row back to the record it serves. A
    relation declared without its reverse side (`related_name=False`) has no way
    back: Edgy refuses to prefetch it, and reading it row by row would be the
    N+1 the prefetch is there to avoid. It is answered empty.
    """
    from edgy.core.db.relationships.utils import crawl_relationship

    return crawl_relationship(_real_model_cls(model_cls), field_name, traverse_last=True).reverse_path is not False


def _get_loaded_relation(data_obj: Model, field_name: str) -> Any:
    from edgy.core.db.context_vars import MODEL_GETATTR_BEHAVIOR

    token = MODEL_GETATTR_BEHAVIOR.set("passdown")

    try:
        return getattr(data_obj, field_name)
    except AttributeError:
        return None
    finally:
        MODEL_GETATTR_BEHAVIOR.reset(token)


def _is_unexposed_relation(field: Any) -> bool:
    """A reverse relation Edgy named itself (``<model>s_set``) or that has no
    reverse name (``+``): an ORM internal kept off the API, never selected, not
    even by an explicit path."""
    from fastedgy.api_route_model.action.relations import is_exposed_relation_field, is_relation_field

    return is_relation_field(field) and not is_exposed_relation_field(field)


def _add_field_selector(fields: dict[str, Any], field: BaseFieldType | None, force: bool = False):
    """
    Add a field to the selector dict with appropriate structure.

    Args:
        fields: Fields dict to add to
        field: Field to add
        force: Force adding even if excluded
    """
    if field and _is_unexposed_relation(field):
        return

    if field and (not field.exclude or force):
        if getattr(field, "is_m2m", False) or hasattr(field, "related_from"):
            field_val = [{"id": True}]
        elif getattr(field, "is_generic_foreign_key", False) or hasattr(field, "target"):
            field_val = {"id": True}
        else:
            field_val = True

        fields.update({field.name: field_val})


__all__ = [
    "apply_field_map_optimizations",
    "clean_field_names_from_input",
    "filter_fields",
    "filter_selected_fields",
    "filter_selected_items",
    "flatten_extra_fields",
    "get_computed_field_deps",
    "is_computed_field",
    "optimize_query_filter_fields",
    "parse_field_selector_input",
    "selection_includes",
]
