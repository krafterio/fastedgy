# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from zoneinfo import ZoneInfo

from fastedgy import context
from fastedgy.app import FastEdgy
from fastedgy.test.factories import create_user, make_request, use_request


def test_request_context_is_set_and_reset() -> None:
    token = context.set_request(make_request())

    assert context.get_request() is not None

    context.reset_request(token)

    assert context.get_request() is None


async def test_user_context(setup_db: FastEdgy) -> None:
    user = await create_user(email="ctx@example.io")

    with use_request(user=user):
        assert context.get_user() is user


def test_locale_and_timezone_context() -> None:
    with use_request(locale="fr", timezone="Europe/Paris"):
        assert context.get_locale() == "fr"
        assert context.get_timezone() == ZoneInfo("Europe/Paris")


def test_a_locale_block_wins_over_the_request_and_ends_with_it() -> None:
    with use_request(locale="fr"):
        with context.locale("de"):
            assert context.get_locale() == "de"

        assert context.get_locale() == "fr"


async def test_a_locale_set_outside_a_request_holds_for_the_context(setup_app: FastEdgy) -> None:
    context.set_locale("fr")

    assert context.get_locale() == "fr"

    context.set_locale(None)

    assert context.get_locale() == context.get_fallback_locale()


async def test_a_locale_set_outside_a_request_yields_to_a_request_made_in_its_context(setup_app: FastEdgy) -> None:
    """A test sets the locale of the services it calls, and calls the app in process: each request keeps its own."""
    context.set_locale("locale-of-the-context")

    with use_request(locale="locale-of-the-request"):
        assert context.get_locale() == "locale-of-the-request"

    assert context.get_locale() == "locale-of-the-context"

    context.set_locale(None)
