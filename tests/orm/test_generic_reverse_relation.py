# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""The reverse side of a GenericForeignKey declared by an abstract model, which a
package offers for an application to extend."""

from copy import copy
from types import SimpleNamespace
from typing import Any

import pytest

from fastedgy.orm.fields import GenericForeignKey
from fastedgy.orm.fields.field_generic_foreign_key import GenericRelation


def _model(name: str, *bases: type, abstract: bool = False) -> Any:
    meta = SimpleNamespace(abstract=abstract, fields={}, tablename=name.lower(), registry=None)

    return type(name, bases, {"meta": meta})


def _reference(owner: Any, target: Any) -> Any:
    field = GenericForeignKey(to=lambda: [target], related_name="events")
    field.name = "target"
    field.owner = owner
    owner.meta.fields["target"] = field

    return field


@pytest.mark.parametrize("abstract_first", [True, False])
def test_the_relation_reads_the_model_that_has_rows(abstract_first: bool) -> None:
    target = _model("Target")
    base = _model("BaseEvent", abstract=True)
    event = _model("Event", base)
    references = [_reference(base, target), _reference(event, target)]

    for reference in references if abstract_first else reversed(references):
        reference.targets()

    assert target.meta.fields["events"].related_from is event


@pytest.mark.parametrize("living", [True, False])
def test_a_copy_of_a_resolved_reference_is_resolved_for_its_model(living: bool) -> None:
    target = _model("Target")
    base = _model("BaseEvent", abstract=True)
    event = _model("Event", base)
    resolved = _reference(base, target)

    if not living:
        resolved.to = [target]

    resolved.targets()
    inherited = copy(resolved)
    inherited.owner = event
    event.meta.fields["target"] = inherited
    inherited.targets()

    assert target.meta.fields["events"].related_from is event


def test_the_relation_of_an_extended_model_stays_on_the_first_one() -> None:
    target = _model("Target")
    event = _model("Event")
    special = _model("SpecialEvent", event)

    for reference in [_reference(event, target), _reference(special, target)]:
        reference.targets()

    assert target.meta.fields["events"].related_from is event


def test_an_error_while_building_the_queryset_is_raised_as_it_is() -> None:
    target = _model("Target")
    event = _model("Event")
    _reference(event, target).targets()

    with pytest.raises(AttributeError, match="query"):
        GenericRelation(target(), target.meta.fields["events"]).limit(10)
