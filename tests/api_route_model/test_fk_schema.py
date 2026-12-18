# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from typing import get_args

from fastedgy.api_route_model.action import (
    generate_input_create_model,
    generate_input_patch_model,
)
from fastedgy.api_route_model.action.generators import (
    ForeignKeyInput,
    ForeignKeyObject,
    ForeignKeyOperation,
)
from fastedgy.app import FastEdgy
from fastedgy.test.models.folder import Folder
from fastedgy.test.models.product import Product


def test_input_nullable_fk_accepts_id_object_operation_or_null(setup_openapi_app: FastEdgy) -> None:
    # category is nullable: id (link), object (link + update), operation, or null.
    annotation = generate_input_create_model(Product).model_fields["category"].annotation
    args = get_args(annotation)

    assert int in args
    assert ForeignKeyObject in args
    assert ForeignKeyOperation in args
    assert type(None) in args


def test_input_patch_fk_accepts_null_to_unlink(setup_openapi_app: FastEdgy) -> None:
    annotation = generate_input_patch_model(Product).model_fields["category"].annotation
    args = get_args(annotation)

    assert int in args
    assert ForeignKeyObject in args
    assert ForeignKeyOperation in args
    assert type(None) in args


def test_input_required_fk_excludes_null(setup_openapi_app: FastEdgy) -> None:
    # category is a required foreign key: it cannot be unlinked, so null is not allowed.
    annotation = generate_input_create_model(Folder).model_fields["category"].annotation
    args = get_args(annotation)

    assert annotation is ForeignKeyInput or (int in args and type(None) not in args)


def test_a_foreign_key_is_titled_after_its_field(setup_openapi_app: FastEdgy) -> None:
    schemas = setup_openapi_app.openapi()["components"]["schemas"]

    assert schemas["CustomViewFavorite"]["properties"]["view"]["title"] == "View"
