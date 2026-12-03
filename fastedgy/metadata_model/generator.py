# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import re
from enum import Enum
from typing import Any, cast

from fastedgy import context
from fastedgy.models.base import BaseModel, BaseView
from fastedgy.orm import BaseModelType, Model
from fastedgy.orm.fields import (
    BaseFieldType,
    ForeignKey,
    ManyToMany,
    OneToOne,
    available_locales,
    get_searchable_fields,
    is_translatable,
)
from fastedgy.orm.filter import FILTER_FIELD_TYPE_NAME_MAP, get_filter_operators
from fastedgy.orm.utils import find_primary_key_field
from fastedgy.schemas import PydanticUndefined
from fastedgy.schemas.dataset import MetadataField, MetadataModel


class MetadataFieldError(Exception): ...


def generate_metadata_name(model_cls: type[BaseModelType] | BaseModelType) -> str:
    class_name = model_cls.__name__
    return re.sub(r"(?<!^)(?=[A-Z])", "_", class_name).lower()


def generate_class_name(metadata_name: str) -> str:
    return re.sub(r"_", " ", metadata_name).title().replace(" ", "")


async def generate_metadata_model(model_cls: type[BaseModel | BaseView]) -> MetadataModel:
    from fastedgy.orm.extra_fields import has_extra_fields

    class_name = model_cls.__name__
    name = generate_metadata_name(model_cls)
    api_name = str(model_cls.meta.tablename)
    label = re.sub(r"(?<!^)(?=[A-Z])", " ", class_name)
    label_plural = f"{label}s"
    sortable_field = None

    if hasattr(model_cls.Meta, "label"):
        label = model_cls.Meta.label

    if hasattr(model_cls.Meta, "label_plural"):
        label_plural = model_cls.Meta.label_plural

    if hasattr(model_cls.Meta, "sortable_field"):
        sortable_field = model_cls.Meta.sortable_field
    elif "sequence" in model_cls.meta.fields:
        sortable_field = "sequence"

    fields = generate_metadata_fields(model_cls)

    # Resolve searchable_fields and search_field from FulltextField discovery
    searchable_fields_map = get_searchable_fields(model_cls)
    searchable_fields_list = list(searchable_fields_map.keys())

    # Find the first FulltextField for search_field (or use Meta.search_field override)
    search_field = getattr(model_cls.Meta, "search_field", None) if hasattr(model_cls, "Meta") else None
    if search_field is None:
        for field_name, field_info in model_cls.meta.fields.items():
            if getattr(field_info, "is_fulltext_field", False):
                search_field = field_name
                break

    # Model is searchable if it has a FulltextField AND at least one searchable source field
    has_fulltext_field = search_field is not None
    is_searchable = has_fulltext_field and len(searchable_fields_list) > 0

    synchronizable_mode = resolve_synchronizable_mode(model_cls)

    metadata = MetadataModel(
        name=name,
        api_name=api_name,
        label=str(label),
        label_plural=str(label_plural),
        searchable=is_searchable,
        searchable_fields=searchable_fields_list,
        search_field=search_field if is_searchable else None,
        sortable=sortable_field is not None,
        sortable_field=sortable_field,
        synchronizable=synchronizable_mode != "none",
        synchronizable_mode=synchronizable_mode,
        has_extra_fields=has_extra_fields(model_cls),
        actions=resolve_actions(model_cls),
        fields=fields,
    )

    return metadata


def resolve_actions(model_cls: type[BaseModel | BaseView]) -> list[str]:
    """The actions of the API the routes of the model answer, by name: what a
    client offers on its records."""
    from fastedgy.api_route_model.action import ApiRouteActionRegistry
    from fastedgy.api_route_model.actions.sync_action import registered_actions_options
    from fastedgy.dependencies import get_service

    options = registered_actions_options(model_cls)

    return [
        name
        for name, action in get_service(ApiRouteActionRegistry).get_all_actions().items()
        if action.should_register(options)
    ]


def resolve_synchronizable_mode(model_cls: type[BaseModel | BaseView]) -> str:
    """How much of this model the client should replicate offline.

    ``none`` (no replication), ``full`` (every record) or ``partial`` (only
    what the reads returned, writes still buffered). Auto-derived from the
    ``sync`` action options; overridable with ``Meta.synchronizable_mode``, or
    with the boolean ``Meta.synchronizable`` for models synced through custom
    routes (their public action is disabled).
    """
    from fastedgy.api_route_model.actions.sync_action import (
        DEFAULT_SYNC_MODE,
        sync_mode,
        validate_sync_mode,
    )

    meta = getattr(model_cls, "Meta", None)
    mode_override = getattr(meta, "synchronizable_mode", None)

    if mode_override is not None:
        return validate_sync_mode(str(mode_override))

    override = getattr(meta, "synchronizable", None)

    if override is not None:
        return DEFAULT_SYNC_MODE if override else "none"

    return sync_mode(model_cls)


def _ordered_model_fields(model_cls: type[BaseModel | BaseView]) -> list[tuple[str, Any]]:
    """Declared fields in declaration order, then the generic reverse relations.

    A ``GenericForeignKey`` installs its reverse side on each target the first
    time it resolves, so where those land among the model fields follows import
    order rather than anything declared, and it is not stable between runs.
    Sorting them by name pins the generated metadata without disturbing the
    declared fields, whose order the clients read as the column order.
    """
    declared: list[tuple[str, Any]] = []
    generic_reverse: list[tuple[str, Any]] = []

    for field_name, field_info in model_cls.meta.fields.items():
        target = generic_reverse if getattr(field_info, "is_generic_related", False) else declared
        target.append((field_name, field_info))

    return declared + sorted(generic_reverse, key=lambda field: field[0])


def generate_metadata_fields(model_cls: type[BaseModel | BaseView]) -> dict[str, MetadataField]:
    from fastedgy.orm.extra_fields import has_extra_fields

    hide_extra_column = has_extra_fields(model_cls)
    fields = {}
    for field_name, field_info in _ordered_model_fields(model_cls):
        # The storage of the extra fields, never a field of its own: the API
        # exposes the `extra_<name>` entries apply_workspace_extra_fields adds on read.
        if field_name == "extra" and hide_extra_column:
            continue

        is_filterable = getattr(field_info, "filterable", not getattr(field_info, "exclude", False))
        if not field_info.exclude or getattr(field_info, "is_m2m", False) or is_filterable:
            fields[field_name] = generate_metadata_field(model_cls, field_info)

    return fields


def apply_workspace_extra_fields(metadata: MetadataModel, declared: list[Any] | None = None) -> MetadataModel:
    """A copy of the metadata carrying the fields the *current* workspace declared.

    Generated metadata is built once and cached for the whole process, while
    extra fields belong to one workspace and change without a restart: baking
    them into the cache would both leak them across tenants and freeze them at
    the first read. They are applied here instead, on every read, on a copy.

    `declared` is what the caller already read out of the context, so walking
    the whole catalogue opens it once rather than once per model."""
    from fastedgy.models.workspace_extra_field import EXTRA_FIELDS_MAP
    from fastedgy.orm.extra_fields import has_extendable_models

    if not has_extendable_models():
        return metadata

    if declared is None:
        declared = context.get_workspace_extra_fields(metadata.name)

    if not declared:
        return metadata

    fields = dict(metadata.fields)

    for extra_field in declared:
        field_type = extra_field.field_type

        if field_type is None:
            continue

        field_class = EXTRA_FIELDS_MAP.get(field_type)

        if not field_class:
            continue

        fields[f"extra_{extra_field.name}"] = MetadataField(
            name=f"extra_{extra_field.name}",
            label=str(extra_field.label),
            type=generate_metadata_field_type(field_class),
            readonly=False,
            required=extra_field.required,
            searchable=True,
            extra=True,
            filter_operators=get_filter_operators_for_extra_field(field_type),
            target=None,
            choices=extra_field.metadata_choices(),
            default=getattr(extra_field, "default_value", None),
        )

    return metadata.model_copy(update={"fields": fields})


def get_filter_operators_for_extra_field(field_type) -> list[str]:
    from fastedgy.models.workspace_extra_field import EXTRA_FIELDS_MAP
    from fastedgy.orm.filter import FILTER_OPERATORS_FIELD_MAP

    field_class = EXTRA_FIELDS_MAP.get(field_type)
    if not field_class:
        return []

    return next(
        (FILTER_OPERATORS_FIELD_MAP[cls] for cls in field_class.__mro__ if cls in FILTER_OPERATORS_FIELD_MAP), []
    )


def get_field_choices(field: BaseFieldType) -> dict[str, str] | None:
    """
    Extract choices from a ChoiceField.

    Returns a dict {value: label} or None if not a choice field.
    Order is preserved (Python 3.7+ dicts maintain insertion order).
    """
    choices = getattr(field, "choices", None)
    if choices is None:
        return None

    # Check if we have custom labels (from fastedgy's ChoiceField)
    choice_labels = getattr(field, "_choice_labels", None)
    if choice_labels:
        return {name: str(label) for name, label in choice_labels.items()}

    # Fallback for standard edgy ChoiceField (enum without custom labels)
    return {member.name: str(member.value) for member in choices}


def get_field_default(field: BaseFieldType) -> Any:
    """The static default of a field, a choice by its member name. A callable
    default is computed on save, so it has no value to give ahead of it."""
    default = field.default

    if default is None or default == PydanticUndefined or callable(default):
        return None

    return default.name if isinstance(default, Enum) else default


def generate_metadata_field_type(field: BaseFieldType) -> str:
    field = getattr(field, "stands_for", None) or field

    if name := FILTER_FIELD_TYPE_NAME_MAP.get(field.__class__.__name__):
        return name

    field_type = type(field).__name__

    if field_type == "FieldFactoryMeta":
        field_type = field.__name__

    field_type = field_type.removesuffix("Field")

    return re.sub(r"(?<!^)(?=[A-Z])", "_", field_type).lower()


def generate_metadata_field(model_cls: type[Model], field: BaseFieldType) -> MetadataField:
    name_parts = field.name.split("_")
    label = name_parts[0].capitalize()
    if len(name_parts) > 1:
        label = " ".join([name_parts[0].capitalize()] + [word.lower() for word in name_parts[1:]])

    field_type = generate_metadata_field_type(field)
    readonly = field.read_only
    has_default = field.default is not None and field.default != PydanticUndefined
    required = not field.null and not field.read_only and not getattr(field, "input_optional", False)

    if find_primary_key_field(model_cls) == field.name:
        readonly = True

    target_model = getattr(field, "target", None)
    targets: list[str] | None = None

    if getattr(field, "is_generic_foreign_key", False):
        targets = sorted(cast(Any, field).targets().keys())
    elif getattr(field, "is_generic_related", False):
        target_model = cast(Any, field).related_from

    label = getattr(field, "label", label)
    filter_operators = get_filter_operators(field)
    searchable = getattr(field, "searchable", len(filter_operators) > 0)

    if searchable and not filter_operators:
        raise MetadataFieldError(f"Metadata field {field.name} must have a filter operator if searchable is enabled")

    local_placeholder = getattr(field, "local_placeholder", None)

    return MetadataField(
        name=field.name,
        label=str(label),
        type=field_type,
        readonly=readonly,
        required=required and not readonly and not has_default,
        searchable=searchable,
        translatable=is_translatable(field),
        locales=available_locales() if is_translatable(field) else None,
        extra=False,
        filter_operators=filter_operators,
        target=generate_metadata_name(target_model) if target_model else None,
        targets=targets,
        choices=get_field_choices(field),
        default=get_field_default(field),
        local_placeholder=str(local_placeholder) if local_placeholder is not None else None,
    )


def add_inverse_relations(models: dict[type[BaseModel | BaseView], MetadataModel]) -> None:
    """
    Add inverse relations (one2many and many2many) to metadata models.

    Args:
        models: Dictionary mapping Model classes to their MetadataModel
    """
    # Collect all relation modifications to avoid "dictionary changed size during iteration"
    relations_to_add = []

    for model_cls, metadata_model in models.items():
        for field_name, metadata_field in list(metadata_model.fields.items()):
            if not metadata_field.target:
                continue

            original_field = model_cls.meta.fields.get(field_name)
            if not original_field:
                continue

            target_model_name = metadata_field.target
            target_model_cls = _find_model_by_metadata_name(models, target_model_name)
            if not target_model_cls:
                continue

            target_metadata = models[target_model_cls]

            if isinstance(original_field, ForeignKey):
                relation_data = _prepare_one_to_many_relation(
                    original_field, model_cls, metadata_model, target_metadata
                )
                if relation_data:
                    relations_to_add.append((target_metadata, relation_data))
            elif isinstance(original_field, ManyToMany):
                relation_data = _prepare_many_to_many_relation(
                    original_field, model_cls, metadata_model, target_metadata
                )
                if relation_data:
                    relations_to_add.append((target_metadata, relation_data))
            elif isinstance(original_field, OneToOne):
                relation_data = _prepare_one_to_one_relation(original_field, model_cls, metadata_model, target_metadata)
                if relation_data:
                    relations_to_add.append((target_metadata, relation_data))

        for field_name, original_field in model_cls.meta.fields.items():
            if field_name in metadata_model.fields or not getattr(original_field, "exclude", False):
                continue

            if not isinstance(original_field, ForeignKey) or isinstance(original_field, OneToOne):
                continue

            hidden_target_metadata = models.get(cast(Any, original_field).target)

            if hidden_target_metadata is None:
                continue

            relation_data = _prepare_one_to_many_relation(
                original_field, model_cls, metadata_model, hidden_target_metadata
            )

            if relation_data:
                relations_to_add.append((hidden_target_metadata, relation_data))

    # Apply all collected relations after iteration is complete
    for target_metadata, (field_name, metadata_field) in relations_to_add:
        target_metadata.fields[field_name] = metadata_field

    _link_inverse_relations(models)


def _link_inverse_relations(models: dict[type[BaseModel | BaseView], MetadataModel]) -> None:
    """Name on each relation the one that leads back, on both sides where both are described.

    Walking a relation then its inverse comes back to the records it started
    from: what offers the relations to walk needs to know which one that is.
    """
    for model_cls, metadata_model in models.items():
        for field_name, original_field in model_cls.meta.fields.items():
            if isinstance(original_field, ManyToMany):
                inverse = getattr(original_field, "back_populates", None) or getattr(
                    original_field, "related_name", None
                )
            elif isinstance(original_field, ForeignKey):
                inverse = getattr(original_field, "related_name", None)
            else:
                continue

            target_metadata = models.get(cast(Any, original_field).target)

            if not isinstance(inverse, str) or target_metadata is None:
                continue

            back = target_metadata.fields.get(inverse)

            if back is None or back.target != metadata_model.name:
                continue

            target_metadata.fields[inverse] = back.model_copy(update={"inverse": field_name})
            own = metadata_model.fields.get(field_name)

            if own is not None:
                metadata_model.fields[field_name] = own.model_copy(update={"inverse": inverse})


def _find_model_by_metadata_name(
    models: dict[type[BaseModel | BaseView], MetadataModel], metadata_name: str
) -> type[BaseModel | BaseView] | None:
    """Find a Model class by its metadata name."""
    for model_cls, metadata_model in models.items():
        if metadata_model.name == metadata_name:
            return model_cls
    return None


def _prepare_one_to_many_relation(
    foreign_key_field: ForeignKey,
    source_model_cls: type[BaseModel | BaseView],
    source_metadata: MetadataModel,
    target_metadata: MetadataModel,
) -> tuple[str, MetadataField] | None:
    """Prepare one-to-many inverse relation data for target metadata."""
    related_name = getattr(foreign_key_field, "related_name", None)
    if not related_name or related_name == "+" or related_name.endswith("_set"):
        return None

    if related_name in target_metadata.fields:
        return None

    if hasattr(source_model_cls.Meta, "label_plural"):
        source_label_plural = source_model_cls.Meta.label_plural
    else:
        source_label_plural = f"{source_metadata.label}s"

    metadata_field = MetadataField(
        name=related_name,
        label=str(source_label_plural),
        type=FILTER_FIELD_TYPE_NAME_MAP["OneToMany"],
        readonly=True,
        required=False,
        searchable=True,
        extra=False,
        filter_operators=get_filter_operators("OneToMany"),
        target=source_metadata.name,
    )

    return (related_name, metadata_field)


def _add_one_to_many_relation(
    foreign_key_field: ForeignKey,
    source_model_cls: type[BaseModel | BaseView],
    source_metadata: MetadataModel,
    target_metadata: MetadataModel,
) -> None:
    """Add one-to-many inverse relation to target metadata."""
    relation_data = _prepare_one_to_many_relation(foreign_key_field, source_model_cls, source_metadata, target_metadata)
    if relation_data:
        field_name, metadata_field = relation_data
        target_metadata.fields[field_name] = metadata_field


def _prepare_many_to_many_relation(
    many_to_many_field: ManyToMany,
    source_model_cls: type[BaseModel | BaseView],
    source_metadata: MetadataModel,
    target_metadata: MetadataModel,
) -> tuple[str, MetadataField] | None:
    """Prepare many-to-many inverse relation data for target metadata."""
    back_populates = getattr(many_to_many_field, "back_populates", None)
    if not back_populates:
        return None

    if back_populates in target_metadata.fields:
        return None

    if hasattr(source_model_cls.Meta, "label_plural"):
        source_label_plural = source_model_cls.Meta.label_plural
    else:
        source_label_plural = f"{source_metadata.label}s"

    metadata_field = MetadataField(
        name=back_populates,
        label=str(source_label_plural),
        type=FILTER_FIELD_TYPE_NAME_MAP["ManyToMany"],
        readonly=True,
        required=False,
        searchable=True,
        extra=False,
        filter_operators=get_filter_operators(many_to_many_field),
        target=source_metadata.name,
    )

    return (back_populates, metadata_field)


def _add_many_to_many_relation(
    many_to_many_field: ManyToMany,
    source_model_cls: type[BaseModel | BaseView],
    source_metadata: MetadataModel,
    target_metadata: MetadataModel,
) -> None:
    """Add many-to-many inverse relation to target metadata."""
    relation_data = _prepare_many_to_many_relation(
        many_to_many_field, source_model_cls, source_metadata, target_metadata
    )
    if relation_data:
        field_name, metadata_field = relation_data
        target_metadata.fields[field_name] = metadata_field


def _prepare_one_to_one_relation(
    one_to_one_field: OneToOne,
    source_model_cls: type[BaseModel | BaseView],
    source_metadata: MetadataModel,
    target_metadata: MetadataModel,
) -> tuple[str, MetadataField] | None:
    """Prepare one-to-one inverse relation data for target metadata."""
    related_name = getattr(one_to_one_field, "related_name", None)
    if not related_name or related_name.endswith("_set"):
        return None

    if related_name in target_metadata.fields:
        return None

    metadata_field = MetadataField(
        name=related_name,
        label=str(source_metadata.label),
        type=FILTER_FIELD_TYPE_NAME_MAP["OneToOne"],
        readonly=True,
        required=False,
        searchable=True,
        extra=False,
        filter_operators=get_filter_operators(one_to_one_field),
        target=source_metadata.name,
    )

    return (related_name, metadata_field)


def _add_one_to_one_relation(
    one_to_one_field: OneToOne,
    source_model_cls: type[BaseModel | BaseView],
    source_metadata: MetadataModel,
    target_metadata: MetadataModel,
) -> None:
    """Add one-to-one inverse relation to target metadata."""
    relation_data = _prepare_one_to_one_relation(one_to_one_field, source_model_cls, source_metadata, target_metadata)
    if relation_data:
        field_name, metadata_field = relation_data
        target_metadata.fields[field_name] = metadata_field


__all__ = [
    "MetadataFieldError",
    "add_inverse_relations",
    "apply_workspace_extra_fields",
    "generate_class_name",
    "generate_metadata_field",
    "generate_metadata_field_type",
    "generate_metadata_fields",
    "generate_metadata_model",
    "generate_metadata_name",
    "get_field_choices",
    "get_filter_operators_for_extra_field",
]
