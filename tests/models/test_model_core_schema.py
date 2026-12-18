# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from typing import Any

import pytest
from pydantic import TypeAdapter

from fastedgy.app import FastEdgy
from fastedgy.models import base
from fastedgy.test.models.product import Product


def test_a_model_nested_in_another_schema_is_not_walked_again(
    setup_openapi_app: FastEdgy, monkeypatch: pytest.MonkeyPatch
) -> None:
    walked: list[Any] = []
    walk = base._factoryize_callable_defaults

    def counted(core_schema: Any, seen: set[int]) -> None:
        walked.append(core_schema)
        walk(core_schema, seen)

    monkeypatch.setattr(base, "_factoryize_callable_defaults", counted)

    TypeAdapter(list[Product])

    assert len(walked) == 1
