# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import logging
from abc import abstractmethod
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any, ClassVar, Self

from edgy.core.db.models.metaclasses import BaseModelMeta
from sqlalchemy import MetaData, Selectable, Table

from fastedgy.i18n import _ts
from fastedgy.orm import Meta, Model, fields
from fastedgy.orm.manager import (
    AccessControlManager,
    AccessControlRedirectManager,
    BaseManager,
    GlobalManager,
)
from fastedgy.orm.registry import lazy_register_model
from fastedgy.orm.view import create_view
from fastedgy.schemas import ConfigDict, PrivateAttr

logger = logging.getLogger("fastedgy.models")


def _stored_key(value: Any) -> Any:
    """The primary key a saved model instance already carries, else ``None``.

    Read from ``__dict__`` so an unloaded column stays unloaded: the question is
    what the instance holds, never what the database could give.
    """
    if not isinstance(value, Model):
        return None

    columns = type(value).pkcolumns

    if len(columns) != 1:
        return None

    return value.__dict__.get(columns[0])


def _relations_as_keys(values: dict[str, Any]) -> dict[str, Any]:
    """The same values, with every stored model instance replaced by its key."""
    keyed: dict[str, Any] | None = None

    for name, value in values.items():
        key = _stored_key(value)

        if key is None:
            continue

        if keyed is None:
            keyed = dict(values)

        keyed[name] = key

    return values if keyed is None else keyed


def _optimize_edgy_field_extraction() -> None:
    """Make Edgy's field/manager extraction visit each class only once.

    Upstream ``extract_fields_and_managers`` recurses ``base.__mro__[1:]`` for
    every base and, for meta-less classes, calls ``inspect.getmembers(base)``
    (which itself walks the whole MRO). With several mixins sharing ancestors
    the same classes get rescanned O(MRO²) times — tens of thousands of
    ``getmembers`` calls across a real model set, about half of model-import
    (and therefore CLI/app startup) time.

    This drop-in replacement threads a ``seen`` set through the recursion so
    each class is processed once. It does not change *what* is extracted:
    under the upstream "first occurrence wins" rule the skipped revisits were
    already no-ops, so the resulting attrs (and their order) are identical.
    """
    import inspect

    from edgy.core.db.models import metaclasses as _mc

    if getattr(_mc.extract_fields_and_managers, "_fastedgy_optimized", False):
        return

    base_field_type = getattr(_mc, "BaseFieldType")
    base_manager = getattr(_mc, "BaseManager")
    base_model_meta = _mc.BaseModelMeta
    occluded = _mc._occluded_sentinel

    def _extract(base: type, attrs: dict, seen: set) -> None:
        if base in seen:
            return
        seen.add(base)

        from edgy.core.db.fields.composite_field import CompositeField

        meta = getattr(base, "meta", None)
        if not meta:
            for key, value in inspect.getmembers(base):
                if key not in attrs:
                    if isinstance(value, base_field_type):
                        attrs[key] = value
                    elif isinstance(value, base_manager):
                        attrs[key] = value.__class__()
                    elif isinstance(value, base_model_meta):
                        attrs[key] = CompositeField(
                            inner_fields=value,
                            prefix_embedded=f"{key}_",
                            inherit=value.meta.inherit,
                            name=key,
                            owner=value,
                        )
                elif attrs[key] is occluded:
                    if isinstance(value, base_field_type) and value.inherit:
                        attrs[key] = value
                    elif isinstance(value, base_manager) and value.inherit:
                        attrs[key] = value.__class__()
                    elif isinstance(value, base_model_meta) and value.meta.inherit:
                        attrs[key] = CompositeField(
                            inner_fields=value,
                            prefix_embedded=f"{key}_",
                            inherit=value.meta.inherit,
                            name=key,
                            owner=value,
                        )
        else:
            for key, value in meta.fields.items():
                if key not in attrs:
                    if meta.abstract or value.inherit:
                        attrs[key] = value
                        assert value.owner is not None
                    else:
                        attrs[key] = occluded
                elif attrs[key] is occluded and value.inherit:
                    attrs[key] = value
                    assert value.owner is not None
            for key, value in meta.managers.items():
                if key not in attrs:
                    if meta.abstract or value.inherit:
                        attrs[key] = value
                    else:
                        attrs[key] = occluded
                elif attrs[key] is occluded and value.inherit:
                    attrs[key] = value

        for parent in base.__mro__[1:]:
            _extract(parent, attrs, seen)

    def extract_fields_and_managers(bases, attrs=None):
        from edgy.core.db.fields.composite_field import CompositeField

        attrs = {} if attrs is None else {**attrs}
        for key in list(attrs.keys()):
            value = attrs[key]
            if isinstance(value, base_model_meta):
                attrs[key] = CompositeField(
                    inner_fields=value,
                    prefix_embedded=f"{key}_",
                    inherit=value.meta.inherit,
                    owner=value,
                )
        seen: set[type] = set()
        for base in bases:
            _extract(base, attrs, seen)
        for key in list(attrs.keys()):
            if attrs[key] is occluded:
                attrs.pop(key)
        return attrs

    extract_fields_and_managers._fastedgy_optimized = True  # type: ignore[attr-defined]
    _mc.extract_fields_and_managers = extract_fields_and_managers


_optimize_edgy_field_extraction()


class ModelMeta(BaseModelMeta):
    def __new__(mcs, name: str, bases: tuple[type, ...], attrs: dict[str, Any], **kwargs: Any) -> type:
        _fix_meta_abstract_before_build(attrs)
        new_class = super().__new__(mcs, name, bases, attrs, **kwargs)
        _rebuild_for_embedded_fields(new_class)
        _register_extendable_model(new_class)
        return new_class

    if TYPE_CHECKING:

        def __hash__(self) -> int: ...


def _register_extendable_model(cls: type) -> None:
    """A model holding the ``extra`` JSON column joins the choices a custom
    field is declared against.

    The column is the whole declaration, whether it comes from
    ``ExtendableMixin`` or is written by hand. Placed by name rather than
    appended: the order members arrive in is the order the models are imported,
    and a Postgres enum keeps the order it was declared in."""
    meta = getattr(cls, "meta", None)
    fields = getattr(meta, "fields", None)

    if not fields or "extra" not in fields:
        return

    if getattr(meta, "abstract", False) or getattr(cls, "__is_proxy_model__", False):
        return

    from fastedgy.metadata_model.generator import generate_metadata_name
    from fastedgy.models.extra_field_model import WorkspaceExtraFieldModel

    name = generate_metadata_name(cls)
    members = WorkspaceExtraFieldModel.__members__

    if name in members:
        logger.warning(
            "Two models answer to the metadata name '%s': only the first accepts custom fields.",
            name,
        )

        return

    WorkspaceExtraFieldModel.extend(
        name,
        getattr(getattr(cls, "Meta", None), "label", None) or cls.__name__,
        before=next((one for one in members if one > name), None),
    )


def _rebuild_for_embedded_fields(cls: type) -> None:
    """Fields injected through ``get_embedded_fields`` (e.g. the columns of a
    ``GenericForeignKey``) miss the annotation pass run for class-namespace
    fields, so the pydantic-core schema compiled during the build treats them
    as non-nullable. Their ``FieldInfo.annotation`` is correct by the end of
    the build — one forced rebuild realigns the compiled validator."""
    meta = getattr(cls, "meta", None)
    fields = getattr(meta, "fields", None)
    if not fields:
        return

    generic_fields = [field for field in fields.values() if getattr(field, "is_generic_foreign_key", False)]
    if not generic_fields:
        return

    cls.model_rebuild(force=True)

    for field in generic_fields:
        try:
            field.targets()
        except ValueError:
            continue


def _fix_meta_abstract_before_build(attrs: dict[str, Any]) -> None:
    """A ``Meta`` extending ``BaseModel.Meta`` silently inherits ``abstract = True``,
    which makes Edgy's metaclass skip its whole non-abstract block (implicit pk,
    ``get_embedded_fields`` injection) before ``_fix_inherited_abstract`` can flip
    the flag back. When the class declares its own fields and did not explicitly
    opt into abstract, correct the flag before the build so the native path runs."""
    from edgy.core.db.fields.types import BaseFieldType

    meta_class = attrs.get("Meta")
    if (
        meta_class is None
        or not isinstance(meta_class, type)
        or "abstract" in meta_class.__dict__
        or not getattr(meta_class, "abstract", False)
    ):
        return

    if any(isinstance(value, BaseFieldType) for value in attrs.values()):
        meta_class.abstract = False


def _fix_inherited_abstract(cls: type) -> None:
    """Edgy's metaclass detects ``abstract`` via ``getattr(meta_class, "abstract", False)``
    which traverses the MRO. Subclasses that extend ``BaseModel.Meta`` or
    ``BaseView.Meta`` therefore silently inherit ``abstract = True`` and are
    excluded from registration. Reset it for concrete subclasses that have
    their own fields but did not explicitly opt into abstract.

    The metaclass also skips its whole non-abstract block for these classes,
    so the two side effects it would have produced are replayed here: the
    implicit ``pk`` field and the fields contributed by ``get_embedded_fields``
    (e.g. the columns of a ``GenericForeignKey``).
    """
    own_meta = cls.__dict__.get("Meta")
    if (
        own_meta is None
        or not isinstance(own_meta, type)
        or "abstract" in own_meta.__dict__
        or not getattr(cls, "meta", None)
        or not cls.meta.abstract
        or not cls.meta.fields
    ):
        return

    cls.meta.abstract = False

    model_fields_on_class = getattr(cls, "__pydantic_fields__", None)
    if model_fields_on_class is None:
        model_fields_on_class = getattr(cls, "model_fields", None)

    if "pk" not in cls.meta.fields:
        from edgy.core.db.fields.base import PKField

        pk_field = PKField(exclude=True, name="pk", inherit=False, no_copy=True)
        pk_field.owner = cls
        cls.meta.fields["pk"] = pk_field
        if model_fields_on_class is not None:
            model_fields_on_class["pk"] = pk_field

    for field_name, field in list(cls.meta.fields.items()):
        embedded_fields = field.get_embedded_fields(field_name, cls.meta.fields)
        if not embedded_fields:
            continue
        for sub_field_name, sub_field in embedded_fields.items():
            if sub_field_name == "pk" or sub_field_name in cls.meta.fields:
                continue
            sub_field.name = sub_field_name
            sub_field.owner = cls
            cls.meta.fields[sub_field_name] = sub_field
            if model_fields_on_class is not None:
                model_fields_on_class[sub_field_name] = sub_field


_PARTIAL_OBJECT: dict[str, Any] = {"type": "object", "additionalProperties": True}


# Local copies of api_route_model.action.relations, inlined so the schema hooks
# can run at model-build time without importing that package (which imports back
# into models.base, a circular import).
def _is_foreign_key_field(field: Any) -> bool:
    from edgy.core.db.fields.foreign_keys import ForeignKey

    return isinstance(field, ForeignKey)


def _is_exposed_relation_field(field: Any) -> bool:
    from edgy.core.db.relationships.related_field import RelatedField

    is_m2m = getattr(field, "is_m2m", False) is True
    if not (is_m2m or getattr(field, "is_generic_related", False) or isinstance(field, RelatedField)):
        return False

    if is_m2m:
        return True

    related_name = getattr(field, "related_name", None) or getattr(field, "name", None)
    if not related_name or related_name == "+":
        return False

    return not related_name.endswith("_set")


def _related_model_name(field: Any) -> str | None:
    """The ``__name__`` of the model on the other side of a relation (FK / O2M / M2M).

    A reverse M2M's ``related_from`` is the auto-generated junction model, not the
    target, so it is resolved through the junction's other foreign key."""
    from edgy.core.db.relationships.related_field import RelatedField

    if getattr(field, "is_generic_related", False):
        return getattr(field.related_from, "__name__", None)

    if not isinstance(field, RelatedField):
        target = getattr(field, "target", None)
        return getattr(target, "__name__", None)

    related_from = field.related_from
    multi_related = getattr(getattr(related_from, "meta", None), "multi_related", None)

    if multi_related:
        fk_name = getattr(field, "foreign_key_name", None)
        target_fk = next((name for name in next(iter(multi_related)) if name != fk_name), None)
        fields = getattr(related_from, "model_fields", {})
        target = getattr(fields.get(target_fk), "target", None) if target_fk else None
        return getattr(target, "__name__", None)

    return getattr(related_from, "__name__", None)


def _target_ref(field: Any) -> dict[str, Any]:
    """A ``$ref`` to the related model's schema, or a bare object when it is unknown."""
    name = _related_model_name(field)
    return {"$ref": f"#/components/schemas/{name}"} if name else dict(_PARTIAL_OBJECT)


def _foreign_key_json_schema(
    prop: dict[str, Any], title: str, target_ref: dict[str, Any], nullable: bool
) -> dict[str, Any]:
    """A foreign key renders as ``related model | object`` — the full related model
    or a partial ``{...}`` from an X-Fields selection — plus ``null`` when nullable.
    Built explicitly (not from the model's own rendering, which degrades to ``any``
    for a cyclic relation). The title comes from the field: the one Pydantic renders
    is the related model's, the field's or none, depending on the order the models
    were built in."""
    variants: list[dict[str, Any]] = [target_ref, dict(_PARTIAL_OBJECT)]
    if nullable:
        variants.append({"type": "null"})

    result: dict[str, Any] = {"anyOf": variants, "title": title}
    if "default" in prop:
        result["default"] = prop["default"]
    return result


def _relation_json_schema(title: str, target_ref: dict[str, Any]) -> dict[str, Any]:
    """An exposed O2M/M2M relation renders as a list of ``related model | object``
    (each record full or a partial ``{...}`` from an X-Fields selection)."""
    return {
        "anyOf": [
            {"type": "array", "items": {"anyOf": [target_ref, dict(_PARTIAL_OBJECT)]}},
            {"type": "null"},
        ],
        "default": None,
        "title": title,
    }


def _generic_reference_json_schema(title: str, field: Any) -> dict[str, Any]:
    """A generic reference renders as ``one of the target models | object`` (full
    record or a partial ``{...}`` from an X-Fields selection), plus ``null``.
    The partial object documents ``$model``, injected when selected through
    X-Fields (``<field>.$model``) to discriminate the serialized target."""
    variants: list[dict[str, Any]] = []

    try:
        targets = field.targets()
    except ValueError:
        targets = {}

    target_names = sorted(name for name in targets)

    for target_cls in targets.values():
        name = getattr(target_cls, "__name__", None)
        if name:
            variants.append({"$ref": f"#/components/schemas/{name}"})

    partial_object = dict(_PARTIAL_OBJECT)
    partial_object["properties"] = {
        "$model": {
            "type": "string",
            "description": "Generic target model name, present when selected through X-Fields",
            **({"enum": target_names} if target_names else {}),
        }
    }
    variants.append(partial_object)
    variants.append({"type": "null"})

    description = "Polymorphic reference to the serialized target record."
    if target_names:
        description += " Allowed models: " + ", ".join(f"`{name}`" for name in target_names) + "."

    return {"anyOf": variants, "default": None, "title": title, "description": description}


def _enrich_serialization_json_schema(model_cls: type, json_schema: dict[str, Any]) -> dict[str, Any]:
    """Enrich a model's serialization JSON schema in place: render foreign keys as
    ``related model | object`` and expose O2M/M2M relations as ``list[related model | object]``.

    Keeps a single schema per model (the Edgy model itself, no generated output
    class), so no two same-named schemas force FastAPI to module-qualify them."""
    properties = json_schema.get("properties")
    if properties is None:
        return json_schema

    for field_name, field in model_cls.model_fields.items():
        if _is_foreign_key_field(field):
            if field_name in properties:
                properties[field_name] = _foreign_key_json_schema(
                    properties[field_name],
                    getattr(field, "title", None) or field_name.replace("_", " ").title(),
                    _target_ref(field),
                    bool(field.null),
                )
        elif getattr(field, "is_generic_foreign_key", False):
            properties[field_name] = _generic_reference_json_schema(field_name.replace("_", " ").title(), field)
        elif _is_exposed_relation_field(field):
            properties[field_name] = _relation_json_schema(field_name.replace("_", " ").title(), _target_ref(field))

        # auto_now / auto_now_add fields are read-only but always present in a
        # response; Pydantic drops them from `required` because they carry a
        # default_factory (for the ORM), so restore them here for the READ schema.
        if field_name in properties and (getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False)):
            required = json_schema.setdefault("required", [])
            if field_name not in required:
                required.append(field_name)

    return json_schema


_FACTORYIZED_MARK = "fastedgy_callable_defaults_factoryized"


def _factoryize_callable_defaults(core_schema: Any, seen: set[int]) -> None:
    """Turn a callable literal ``default`` in a core schema into a ``default_factory``.

    Edgy stores auto_now / auto_now_add as ``default=partial(datetime.now, tz)`` — a
    callable, i.e. a factory rather than a literal value. Pydantic warns when it tries
    to JSON-encode such a default into the schema; moving it to a ``default_factory``
    (which Pydantic calls, never encodes) drops the warning while the ORM keeps reading
    ``field.default`` for its own value computation.

    A schema already walked carries a mark in its metadata and is skipped: Pydantic hands
    back the cached schema of a model each time another schema nests it, which would
    otherwise be walked again in full every time."""
    if id(core_schema) in seen:
        return

    seen.add(id(core_schema))

    if isinstance(core_schema, dict):
        metadata = core_schema.get("metadata")
        if isinstance(metadata, dict) and metadata.get(_FACTORYIZED_MARK):
            return

        if (
            core_schema.get("type") == "default"
            and "default_factory" not in core_schema
            and callable(core_schema.get("default"))
        ):
            core_schema["default_factory"] = core_schema.pop("default")

        for value in core_schema.values():
            _factoryize_callable_defaults(value, seen)
    elif isinstance(core_schema, (list, tuple)):
        for value in core_schema:
            _factoryize_callable_defaults(value, seen)


class BaseModel(Model, metaclass=ModelMeta):
    id: int | None = fields.IntegerField(primary_key=True, autoincrement=True, copy=False, label=_ts("ID"))

    created_at: datetime | None = fields.DateTimeField(
        default_factory=datetime.now,
        read_only=True,
        auto_now_add=True,
        copy=False,
        label=_ts("Created at"),
    )

    updated_at: datetime | None = fields.DateTimeField(
        default_factory=datetime.now, auto_now=True, copy=False, label=_ts("Updated at")
    )

    class Meta(Meta):
        abstract = True
        exclude_secrets = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        _fix_inherited_abstract(cls)
        lazy_register_model(cls)

    model_config = ConfigDict(
        extra="ignore",
    )

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        schema = handler(source)
        _factoryize_callable_defaults(schema, set())
        schema.setdefault("metadata", {})[_FACTORYIZED_MARK] = True
        return schema

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        json_schema = handler(core_schema)
        if getattr(handler, "mode", None) != "serialization":
            return json_schema
        json_schema = handler.resolve_ref_schema(json_schema)
        return _enrich_serialization_json_schema(cls, json_schema)

    def model_dump(self, show_pk: bool | None = None, **kwargs: Any) -> dict[str, Any]:
        """Override model_dump to serialize datetime with timezone, and date/time to ISO strings.

        `warnings=False` is set by default to silence Pydantic's
        `PydanticSerializationUnexpectedValue` for ForeignKey fields. Edgy
        annotates them with `SkipValidation()`, which re-runs the related
        model's serialiser on the raw FK id when the relation isn't loaded
        via `select_related` — the dump is correct (the int IS the FK id)
        but Pydantic flags the type mismatch on every CRUD response.
        Callers can still pass `warnings=True` (or `'error'`) explicitly to
        opt back in.
        """
        from fastedgy.serializers import datetime_serializer

        kwargs.setdefault("warnings", False)
        data = super().model_dump(show_pk=show_pk, **kwargs)

        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, datetime):
                    data[key] = datetime_serializer(value)
                elif isinstance(value, (date, time)):
                    data[key] = value.isoformat()

        return data

    async def load(self, only_needed: bool = False) -> None:
        from fastedgy.orm.deferred_batch import consume_batch_load

        # Instances materialized by a column-pruned queryset reload their
        # deferred columns for the whole batch in one query (no N+1).
        if await consume_batch_load(self):
            return

        await super().load(only_needed)

    query = AccessControlManager()

    query_related = AccessControlRedirectManager(redirect_name="query")

    global_query: ClassVar[BaseManager] = GlobalManager()

    _readonly_overrides: dict[str, Any] = PrivateAttr(default_factory=dict)

    def apply_readonly_values(self, values: dict[str, Any]) -> Self:
        """Stage values for ``read_only`` fields, persisted by the next ``save()``.

        Edgy silently drops ``read_only`` fields on every write path (create
        kwargs, attribute assignment, ``save(values=...)``): this is the
        explicit code-side escape hatch, e.g. to set an immutable relation at
        creation time. API inputs never reach it (``read_only`` fields are
        excluded from the generated input schemas)."""
        for name in values:
            if name not in self.meta.fields:
                raise ValueError(f"Unknown field '{name}' on {type(self).__name__}")

        self._readonly_overrides.update(values)

        for name, value in values.items():
            setattr(self, name, value)

        return self

    @classmethod
    def extract_column_values(
        cls,
        extracted_values: dict[str, Any],
        is_update: bool = False,
        is_partial: bool = False,
        phase: str = "",
        instance: Any = None,
        model_instance: Any = None,
        evaluate_values: bool = False,
    ) -> dict[str, Any]:
        validated = super().extract_column_values(
            extracted_values,
            is_update=is_update,
            is_partial=is_partial,
            phase=phase,
            instance=instance,
            model_instance=model_instance,
            evaluate_values=evaluate_values,
        )

        if isinstance(model_instance, BaseModel):
            overrides = getattr(model_instance, "_readonly_overrides", None)
        elif model_instance is None and phase == "prepare_update":
            overrides = getattr(instance, "_readonly_overrides", None)
        else:
            overrides = None

        # Edgy re-injects the default of every `read_only` field holding one on
        # an update, so saving one column rewrites the others: an avatar upload
        # would send a user's role back to its default. Only an explicit
        # override writes a read_only column on an existing row, timestamps kept
        # since they exist to be rewritten on every update.
        if phase == "prepare_update":
            for name, field in cls.meta.fields.items():
                if (
                    getattr(field, "read_only", False)
                    and not getattr(field, "auto_now", False)
                    and not getattr(field, "auto_now_add", False)
                    and not (overrides and name in overrides)
                ):
                    for column in field.get_column_names(name):
                        validated.pop(column, None)

        if overrides and phase in ("prepare_insert", "prepare_update"):
            for name, value in overrides.items():
                field = cls.meta.fields[name]
                validated.update(field.clean(name, value))

        return validated

    async def execute_pre_save_hooks(
        self, column_values: dict[str, Any], original: dict[str, Any], is_update: bool
    ) -> dict[str, Any]:
        """Point a relation at the row it already has instead of saving it again.

        Edgy saves whatever a foreign key holds before saving its owner, so a
        relation given as an unsaved instance gets a primary key to point at. It
        saves a stored target too, and that write is never harmless: it rewrites
        every column of the target row from the instance in memory. A relation
        the query never selected is a proxy carrying its key alone, so every
        column it did not load goes back to its field default.

        Handing the key over instead keeps the relation intact, leaves the
        target row alone and reads nothing: the key is already in memory.
        """
        return await super().execute_pre_save_hooks(
            _relations_as_keys(column_values),
            _relations_as_keys(original),
            is_update,
        )

    async def save(
        self,
        force_insert: bool = False,
        values: dict[str, Any] | set[str] | None = None,
        force_save: bool | None = None,
    ) -> Self:
        from fastedgy.orm.access_guard import ModelAction, acheck_access
        from fastedgy.orm.filter.global_filters import validate_write_references

        is_update = bool(getattr(self, "_db_loaded", False) and self.pk is not None)
        await acheck_access(type(self), ModelAction.update if is_update else ModelAction.create, self)
        await validate_write_references(self)
        await super().save(force_insert=force_insert, values=values, force_save=force_save)
        self._readonly_overrides.clear()
        return self

    async def delete(self, skip_post_delete_hooks: bool = False) -> int:
        from fastedgy.orm.access_guard import ModelAction, acheck_access

        await acheck_access(type(self), ModelAction.delete, self)
        return await super().delete(skip_post_delete_hooks=skip_post_delete_hooks)

    def duplicate_values(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        """The scalar values a copy of this record starts from.

        Reads what the fields declare copyable (see ``is_copyable_field``), then
        applies ``values``, which always wins — that is where a caller, or an
        overriding model, states what a copy must not inherit.

        A generic reference is read through its own two columns: the field itself
        resolves to the awaitable that loads the target.
        """
        from fastedgy.orm.copy import is_copyable_field, is_copyable_to_many_field

        copied = {
            name: getattr(self, name, None)
            for name, field in self.meta.fields.items()
            if is_copyable_field(field)
            and not is_copyable_to_many_field(field)
            and not getattr(field, "is_generic_foreign_key", False)
        }
        copied.update(values or {})

        return copied

    async def duplicate_to_many(self, target: Self) -> None:
        """Re-create this record's to-many links on ``target``.

        Runs once the copy exists: a link needs both of its ends saved.
        """
        from fastedgy.orm.copy import is_copyable_to_many_field

        for name, field in self.meta.fields.items():
            if not is_copyable_to_many_field(field):
                continue

            for record in await getattr(self, name).all():
                await getattr(target, name).add(record)

    async def duplicate(self, values: dict[str, Any] | None = None) -> Self:
        """Persist a copy of this record and return it.

        Not Pydantic's in-memory ``copy``/``model_copy``: this one inserts a new
        row from the fields declared copyable, then re-creates the to-many links.
        Models override it to place their own rules — a status reset, a date left
        empty, related records duplicated alongside.
        """
        target = type(self)(**self.duplicate_values(values))
        await target.save(force_insert=True)
        await self.duplicate_translations(target, values)
        await self.duplicate_to_many(target)

        return target

    async def duplicate_translations(self, target: Self, values: dict[str, Any] | None = None) -> None:
        """Carry every locale of the translatable fields over to ``target``.

        A copy starts from what the record reads, the text of the current
        locale: the other locales are copied from the row itself. A field
        ``values`` states is the caller's, and is left as it was written.
        """
        from sqlalchemy import select, type_coerce
        from sqlalchemy.dialects.postgresql import JSONB

        from fastedgy.orm.copy import is_copyable_field
        from fastedgy.orm.fields import is_translatable

        names = [
            name
            for name, field in self.meta.fields.items()
            if is_translatable(field) and is_copyable_field(field) and name not in (values or {})
        ]

        if not names:
            return

        table = self.table
        source = table.alias("source")
        pkcolumns = type(self).pkcolumns
        documents = {
            table.columns[name]: select(type_coerce(source.columns[name], JSONB))
            .where(*(source.columns[pk] == getattr(self, pk) for pk in pkcolumns))
            .scalar_subquery()
            for name in names
        }
        statement = table.update().where(*(table.columns[pk] == getattr(target, pk) for pk in pkcolumns))

        await self.database.execute(statement.values(documents))


class BaseView(Model, metaclass=ModelMeta):
    """
    Base class for defining SQL views.

    This class allows you to define SQL views directly in ORM models, without them being treated as tables by Alembic.

    Example usage:

    ```python
    from fastedgy.orm import fields
    from sqlalchemy import literal, null, select, Selectable
    from models.contact import Contact
    from models.user import User


    class MergedUserContactView(BaseView):
        class Meta(BaseView.Meta):
            tablename = "merged_user_contact_view"

        # Common Fields
        id: int = fields.IntegerField(primary_key=True)
        name: str = fields.CharField(max_length=255)
        active: bool = fields.BooleanField(default=True)

        # Contact Fields
        first_name: str | None = fields.CharField(max_length=255, null=True)
        last_name: str | None = fields.CharField(max_length=255, null=True)

        @classmethod
        def view_query(cls) -> Selectable:
            user_select = select(
                literal('user').label('source_type'),
                User.columns.id,
                User.columns.name,
                null().label('first_name'),
                null().label('last_name'),
            ).where(
                User.columns.active == True
            )

            contact_select = select(
                literal('contact').label('source_type'),
                Contact.columns.id,
                Contact.columns.full_name.label('name'),
                Contact.columns.first_name,
                Contact.columns.last_name,
            ).where(
                Contact.columns.active == True
            )

            return user_select.union(contact_select)
    ```
    """

    class Meta(Meta):
        abstract = True
        exclude_secrets = True
        is_view = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        _fix_inherited_abstract(cls)
        lazy_register_model(cls)

    model_config = ConfigDict(
        extra="ignore",
    )

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        schema = handler(source)
        _factoryize_callable_defaults(schema, set())
        schema.setdefault("metadata", {})[_FACTORYIZED_MARK] = True
        return schema

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        json_schema = handler(core_schema)
        if getattr(handler, "mode", None) != "serialization":
            return json_schema
        json_schema = handler.resolve_ref_schema(json_schema)
        return _enrich_serialization_json_schema(cls, json_schema)

    def model_dump(self, show_pk: bool | None = None, **kwargs: Any) -> dict[str, Any]:
        """Override model_dump to serialize datetime with timezone, and date/time to ISO strings.

        `warnings=False` is set by default to silence Pydantic's
        `PydanticSerializationUnexpectedValue` for ForeignKey fields. Edgy
        annotates them with `SkipValidation()`, which re-runs the related
        model's serialiser on the raw FK id when the relation isn't loaded
        via `select_related` — the dump is correct (the int IS the FK id)
        but Pydantic flags the type mismatch on every CRUD response.
        Callers can still pass `warnings=True` (or `'error'`) explicitly to
        opt back in.
        """
        from fastedgy.serializers import datetime_serializer

        kwargs.setdefault("warnings", False)
        data = super().model_dump(show_pk=show_pk, **kwargs)

        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, datetime):
                    data[key] = datetime_serializer(value)
                elif isinstance(value, (date, time)):
                    data[key] = value.isoformat()

        return data

    query = AccessControlManager()

    query_related = AccessControlRedirectManager(redirect_name="query")

    global_query: ClassVar[BaseManager] = GlobalManager()

    @classmethod
    def build(
        cls,
        schema: str | None = None,
        metadata: MetaData | None = None,
    ) -> Table:
        return create_view(
            name=cls.meta.tablename,
            selectable=cls.view_query(),
            metadata=metadata,
            replace=True,
            primary_keys=[name for name, field in cls.meta.fields.items() if getattr(field, "primary_key", False)],
        )

    @classmethod
    @abstractmethod
    def view_query(cls) -> Selectable:
        pass


__all__ = [
    "BaseModel",
    "BaseView",
]
