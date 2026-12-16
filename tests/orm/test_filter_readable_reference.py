# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

"""``is readable``: a row follows the record its generic reference points at."""

from typing import Any

import pytest

from fastedgy import context
from fastedgy.app import FastEdgy
from fastedgy.dependencies import get_service
from fastedgy.orm.access_guard import AccessDeniedError, ModelAccessGuardRegistry, ModelAction
from fastedgy.orm.filter import And, InvalidFilterError, Or, R, get_filter_operators
from fastedgy.test.factories import create_user, create_workspace
from fastedgy.test.models.global_filter import GfArticle, GfDraft, GfLink, GfRemark, GfReply

from .test_filter_relation_confinement import acting_as


async def _remarks() -> tuple[Any, Any, Any]:
    """A remark on an article and a link everyone reads, on an article out of stock and on the draft of Ada."""
    acme = await create_workspace(slug="acme")
    ada = await create_user(email="ada@example.io")
    bob = await create_user(email="bob@example.io")

    for about in (
        await GfArticle(title="article", stock=1, workspace=acme).save(),
        await GfArticle(title="sold out", stock=0, workspace=acme).save(),
        await GfDraft(body="draft", author=ada, workspace=acme).save(),
        await GfLink(label="link", workspace=acme).save(),
    ):
        name = next(getattr(about, field) for field in ("title", "body", "label") if hasattr(about, field))
        remark = await GfRemark(text=name, about=about, workspace=acme).save()
        await GfReply(text=f"reply to {name}", about=remark, workspace=acme).save()

    return acme, ada, bob


async def _texts(query: Any) -> list[str]:
    return sorted([row.text for row in await query.all()])


async def test_a_row_is_read_by_whoever_reads_its_record(setup_db: FastEdgy) -> None:
    acme, ada, bob = await _remarks()

    with acting_as(acme, ada):
        read_by_ada = await _texts(GfRemark.query)

    with acting_as(acme, bob):
        read_by_bob = await _texts(GfRemark.query)
        counted = await GfRemark.query.count()

    assert read_by_ada == ["article", "draft", "link"]
    assert read_by_bob == ["article", "link"]
    assert counted == 2
    assert await GfRemark.global_query.count() == 4


async def test_a_reference_to_a_reference_follows_the_last_record(setup_db: FastEdgy) -> None:
    acme, ada, bob = await _remarks()

    with acting_as(acme, ada):
        read_by_ada = await _texts(GfReply.query)

    with acting_as(acme, bob):
        read_by_bob = await _texts(GfReply.query)

    assert read_by_ada == ["reply to article", "reply to draft", "reply to link"]
    assert read_by_bob == ["reply to article", "reply to link"]


async def test_a_path_back_from_the_record_comes_to_it_again(setup_db: FastEdgy) -> None:
    """The remarks of a draft read the drafts in turn: the table is in the query twice."""
    acme, ada, _bob = await _remarks()

    with acting_as(acme, ada):
        for rule in (R("remarks.text", "=", "draft"), R("remarks", "any", R("text", "=", "draft"))):
            assert [draft.body for draft in await GfDraft.query.filter(rule).all()] == ["draft"]

        assert await GfDraft.query.filter(R("remarks.text", "=", "article")).count() == 0


async def test_a_record_of_another_workspace_is_not_read(setup_db: FastEdgy) -> None:
    acme, ada, _bob = await _remarks()
    other = await create_workspace(slug="other")
    article = await GfArticle(title="elsewhere", stock=1, workspace=other).save()
    await GfRemark(text="elsewhere", about=article, workspace=acme).save()

    with acting_as(acme, ada):
        assert "elsewhere" not in await _texts(GfRemark.query)


async def test_a_model_whose_reads_are_denied_takes_its_rows_along(setup_db: FastEdgy) -> None:
    acme, ada, _bob = await _remarks()

    def deny_reads(model_cls: type, action: ModelAction, instance: object = None) -> None:
        if action == ModelAction.read:
            raise AccessDeniedError("denied")

    registry = get_service(ModelAccessGuardRegistry)
    registry.register(GfArticle, deny_reads)

    try:
        with acting_as(acme, ada):
            read = await _texts(GfRemark.query)
    finally:
        registry._guards.pop(GfArticle, None)
        registry._resolved.clear()

    assert read == ["draft", "link"]


async def test_a_row_without_a_record_is_kept_on_demand(setup_db: FastEdgy) -> None:
    acme, ada, _bob = await _remarks()
    await GfRemark(text="about nothing", workspace=acme).save()

    with acting_as(acme, ada):
        assert "about nothing" not in await _texts(GfRemark.query)

    either = Or(R("about", "is empty"), R("about", "is readable"))

    with acting_as(acme, ada):
        assert "about nothing" in await _texts(GfRemark.global_query.filter(either, allow_excluded=True))


async def test_the_rule_is_one_of_the_system_on_a_generic_reference(setup_db: FastEdgy) -> None:
    with pytest.raises(InvalidFilterError):
        GfRemark.query.filter(R("about", "is readable"))

    with pytest.raises(InvalidFilterError):
        GfRemark.query.filter(R("text", "is readable"), allow_excluded=True)

    assert "is readable" not in get_filter_operators(GfRemark.meta.fields["about"])


async def _models_asked(query: Any) -> set[str]:
    """The target models the rules of which a query asks."""
    sql = str(await query.as_select())

    return {model for model in ("articles", "drafts", "links") if f"FROM test_gf_{model}" in sql}


async def test_only_the_models_a_query_names_are_asked(setup_db: FastEdgy) -> None:
    acme, ada, bob = await _remarks()
    draft = (await GfDraft.global_query.all())[0]

    with acting_as(acme, bob):
        for rule, asked in (
            (R("about.$model", "=", "gf_article"), {"articles"}),
            (R("about.$model", "in", ["gf_article", "gf_link"]), {"articles", "links"}),
            (And(R("text", "is not empty"), And(R("about.$model", "=", "gf_link"))), {"links"}),
            (R("about", "=", ["gf_draft", draft.id]), {"drafts"}),
            (Or(R("about.$model", "=", "gf_link"), R("text", "=", "article")), {"articles", "drafts", "links"}),
            (R("about.$model", "!=", "gf_link"), {"articles", "drafts", "links"}),
        ):
            assert await _models_asked(GfRemark.query.filter(rule)) == asked

        assert await _texts(GfRemark.query.filter(R("about.$model", "=", "gf_article"))) == ["article"]
        assert await _texts(GfRemark.query.filter(R("about", "=", ["gf_draft", draft.id]))) == []

    with acting_as(acme, ada):
        assert await _texts(GfRemark.query.filter(R("about", "=", ["gf_draft", draft.id]))) == ["draft"]


async def test_a_query_answers_for_the_request_it_was_built_in(setup_db: FastEdgy) -> None:
    acme, ada, bob = await _remarks()

    with acting_as(acme, bob):
        of_bob = GfRemark.query.filter(R("text", "is not empty"))
        context.set_user(ada)
        assert await _texts(of_bob) == ["article", "link"]
        assert context.get_user() is ada

    with acting_as(acme, bob):
        of_bob = GfRemark.query.filter(R("text", "is not empty"))

    with acting_as(acme, ada):
        assert await _texts(of_bob) == ["article", "link"]
