# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import jwt
import pytest
from fastapi import BackgroundTasks

import fastedgy.api.auth as auth_api
from fastedgy import dependencies
from fastedgy.config import BaseSettings
from fastedgy.dependencies import get_service
from fastedgy.depends import security
from fastedgy.depends.security import create_access_token, create_refresh_token, token_claims
from fastedgy.mail import Mail, MockAdapter
from fastedgy.orm import drain_signal_side_effects
from fastedgy.orm.filter import R
from fastedgy.realtime.broadcaster import WebSocketBroadcaster
from fastedgy.realtime.revocation import watch_revocations
from fastedgy.schemas.auth import ChangePasswordRequest, ForgotPasswordRequest
from fastedgy.test.factories import auth_token, create_user, hashed_password, use_request
from fastedgy.test.models.user import User

PASSWORD = "correct-horse"

LEGACY_HASH = "$2b$12$0GnN9bwwrzSImYer4BiNu.izB7eAJnt2uzkCAj5lFelyFM3.LlpKi"


async def _register(
    client: httpx.AsyncClient,
    email: str,
    password: str = PASSWORD,
    name: str = "Jane",
) -> httpx.Response:
    return await client.post("/api/auth/register", json={"name": name, "email": email, "password": password})


async def _login(client: httpx.AsyncClient, username: str, password: str = PASSWORD) -> httpx.Response:
    return await client.post("/api/auth/token", json={"username": username, "password": password})


async def _refresh(client: httpx.AsyncClient, refresh_token: str) -> httpx.Response:
    return await client.post("/api/auth/refresh", json={"refresh_token": refresh_token})


async def _change(client: httpx.AsyncClient, access_token: str, current: str, new: str) -> httpx.Response:
    return await client.post(
        "/api/auth/password/change",
        json={"current_password": current, "new_password": new},
        headers=_auth_headers(access_token),
    )


async def _forgot(client: httpx.AsyncClient, email: str) -> str:
    """The token of the recovery link mailed to `email`."""
    adapter = get_service(Mail).adapter
    assert isinstance(adapter, MockAdapter)
    adapter.clear()
    await client.post("/api/auth/password/forgot", json={"email": email})
    await drain_signal_side_effects()
    message = next(message for message in adapter.sent if message["To"] == email)
    body = message.get_body(("html",))
    assert body is not None

    return body.get_content().split("token=")[1].split('"')[0]


async def _reset(client: httpx.AsyncClient, email: str, password: str) -> httpx.Response:
    token = await _forgot(client, email)

    return await client.post("/api/auth/password/reset", json={"token": token, "password": password})


async def _protected(client: httpx.AsyncClient, access_token: str) -> int:
    return (await client.get("/api/users", params={"limit": 0}, headers=_auth_headers(access_token))).status_code


def _auth_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def _mailbox() -> MockAdapter:
    adapter = get_service(Mail).adapter
    assert isinstance(adapter, MockAdapter)
    adapter.clear()

    return adapter


def _claims(token: str) -> dict[str, Any]:
    settings = get_service(BaseSettings)

    return jwt.decode(token, settings.auth_secret_key, algorithms=[settings.auth_algorithm])


def _legacy_refresh_token(email: str) -> str:
    settings = get_service(BaseSettings)
    claims = {"sub": email, "type": "refresh", "exp": datetime.now(UTC) + timedelta(days=3)}

    return jwt.encode(claims, settings.auth_secret_key, algorithm=settings.auth_algorithm)


def _renaming_while_hashing(monkeypatch: pytest.MonkeyPatch, email: str) -> None:
    hash_password_async = auth_api.hash_password_async

    async def renamed_meanwhile(password: str) -> str:
        await User.global_query.filter(R("email", "=", email)).update(name="Renamed meanwhile")

        return await hash_password_async(password)

    monkeypatch.setattr(auth_api, "hash_password_async", renamed_meanwhile)


async def _name_of(email: str) -> str | None:
    return (await User.global_query.filter(R("email", "=", email)).get()).name


def _rechecks(monkeypatch: pytest.MonkeyPatch) -> list[list[int]]:
    watch_revocations()
    rechecked: list[list[int]] = []

    async def recheck(user_ids: Any) -> None:
        rechecked.append(list(user_ids))

    monkeypatch.setattr(get_service(WebSocketBroadcaster), "recheck_users", recheck)

    return rechecked


async def test_register_then_login_returns_tokens(setup_http: httpx.AsyncClient) -> None:
    assert (await _register(setup_http, "alice@example.io")).status_code == 200

    response = await _login(setup_http, "alice@example.io")

    assert response.status_code == 200

    body = response.json()

    assert body["access_token"]
    assert body["refresh_token"]
    assert body["token_type"] == "bearer"


async def test_register_duplicate_email_is_rejected(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "bob@example.io")

    assert (await _register(setup_http, "bob@example.io")).status_code == 400


async def test_login_with_wrong_password_is_rejected(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "carol@example.io")

    assert (await _login(setup_http, "carol@example.io", "wrong")).status_code == 401


async def test_login_unknown_user_is_rejected(setup_http: httpx.AsyncClient) -> None:
    assert (await _login(setup_http, "ghost@example.io")).status_code == 401


async def test_refresh_token_issues_a_new_access_token(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "dave@example.io")
    tokens = (await _login(setup_http, "dave@example.io")).json()

    response = await _refresh(setup_http, tokens["refresh_token"])

    assert response.status_code == 200
    assert response.json()["access_token"]


async def test_refresh_with_invalid_token_is_rejected(setup_http: httpx.AsyncClient) -> None:
    assert (await _refresh(setup_http, "nope")).status_code == 401


async def test_access_token_grants_access_to_protected_routes(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "erin@example.io")
    access_token = (await _login(setup_http, "erin@example.io")).json()["access_token"]

    assert await _protected(setup_http, access_token) == 200
    assert await _protected(setup_http, "nope") == 401


async def test_change_password(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "frank@example.io")
    access_token = (await _login(setup_http, "frank@example.io")).json()["access_token"]

    response = await _change(setup_http, access_token, PASSWORD, "updated-horse")

    assert response.status_code == 200
    assert (await _login(setup_http, "frank@example.io", "updated-horse")).status_code == 200


async def test_change_password_with_wrong_current_is_rejected(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "grace@example.io")
    access_token = (await _login(setup_http, "grace@example.io")).json()["access_token"]

    assert (await _change(setup_http, access_token, "wrong", "updated-horse")).status_code == 400


async def test_forgot_password_sends_a_recovery_email(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "heidi@example.io")
    mailbox = _mailbox()

    response = await setup_http.post("/api/auth/password/forgot", json={"email": "heidi@example.io"})

    assert response.status_code == 200
    assert mailbox.was_sent_to("heidi@example.io")


async def test_forgot_password_answers_an_unknown_email_like_a_known_one(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "heidi@example.io")
    mailbox = _mailbox()

    known = await setup_http.post("/api/auth/password/forgot", json={"email": "heidi@example.io"})
    unknown = await setup_http.post("/api/auth/password/forgot", json={"email": "ghost@example.io"})

    assert unknown.status_code == known.status_code == 200
    assert unknown.json() == known.json()
    assert mailbox.was_sent_to("heidi@example.io")
    assert not mailbox.was_sent_to("ghost@example.io")


async def test_forgot_password_does_not_tell_a_mail_that_failed(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(setup_http, "heidi@example.io")

    async def failing(*args, **kwargs) -> None:
        raise ConnectionError("SMTP is down")

    monkeypatch.setattr(get_service(Mail), "send_template", failing)

    response = await setup_http.post("/api/auth/password/forgot", json={"email": "heidi@example.io"})

    assert response.status_code == 200


async def test_a_recovery_link_lasts_an_hour_across_the_autumn_clock_change(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent_at = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return sent_at.astimezone(tz) if tz else sent_at.replace(tzinfo=None)

    await _register(setup_http, "judy@example.io")
    monkeypatch.setattr(auth_api.context, "get_timezone", lambda: ZoneInfo("Europe/Paris"))
    monkeypatch.setattr(auth_api, "datetime", Frozen)

    await setup_http.post("/api/auth/password/forgot", json={"email": "judy@example.io"})

    user = await User.query.filter(email="judy@example.io").first()
    assert user is not None
    assert user.reset_pwd_expires_at == sent_at + timedelta(hours=1)


async def test_password_reset_flow(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "ivan@example.io")
    token = await _forgot(setup_http, "ivan@example.io")
    user = await User.query.filter(email="ivan@example.io").first()
    assert user is not None
    assert user.reset_pwd_token not in (None, token)
    assert (
        await setup_http.post("/api/auth/password/validate", json={"token": user.reset_pwd_token})
    ).status_code == 400

    validate = await setup_http.post("/api/auth/password/validate", json={"token": token})
    assert validate.status_code == 200
    assert validate.json()["valid"] is True

    reset = await setup_http.post("/api/auth/password/reset", json={"token": token, "password": "rotated-horse"})
    assert reset.status_code == 200

    assert (await _login(setup_http, "ivan@example.io", "rotated-horse")).status_code == 200


async def _requiring_a_new_password(email: str) -> None:
    user = await User.query.filter(R("email", "=", email)).get()
    user.apply_readonly_values({"change_password_required": True})
    await user.save()


async def _requires(email: str) -> bool:
    return (await User.query.filter(R("email", "=", email)).get()).change_password_required


async def test_a_password_reset_clears_the_change_required(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "liam@example.io")
    await _requiring_a_new_password("liam@example.io")
    assert await _requires("liam@example.io") is True

    assert (await _reset(setup_http, "liam@example.io", "rotated-horse")).status_code == 200
    assert await _requires("liam@example.io") is False


async def test_a_password_change_clears_the_change_required(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "mona@example.io")
    await _requiring_a_new_password("mona@example.io")
    access_token = (await _login(setup_http, "mona@example.io")).json()["access_token"]

    assert (await _change(setup_http, access_token, PASSWORD, "updated-horse")).status_code == 200
    assert await _requires("mona@example.io") is False


async def test_a_password_shorter_than_the_minimum_is_refused_everywhere(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_password_min_length=8)

    assert (await _register(setup_http, "judy@example.io", "1234567")).status_code == 422
    assert (await _register(setup_http, "judy@example.io", "12345678")).status_code == 200

    access_token = (await _login(setup_http, "judy@example.io", "12345678")).json()["access_token"]

    assert (await _change(setup_http, access_token, "12345678", "")).status_code == 422
    assert (await _reset(setup_http, "judy@example.io", "1")).status_code == 422
    assert (await _login(setup_http, "judy@example.io", "12345678")).status_code == 200

    override_settings(auth_password_min_length=4)

    assert (await _register(setup_http, "kim@example.io", "1234")).status_code == 200


async def test_by_default_a_password_takes_eight_characters(setup_http: httpx.AsyncClient) -> None:
    assert (await _register(setup_http, "vera@example.io", "1234567")).status_code == 422
    assert (await _register(setup_http, "vera@example.io", "12345678")).status_code == 200

    access_token = (await _login(setup_http, "vera@example.io", "12345678")).json()["access_token"]

    assert (await _change(setup_http, access_token, "12345678", "7654321")).status_code == 422
    assert (await _change(setup_http, access_token, "12345678", "87654321")).status_code == 200
    assert (await _reset(setup_http, "vera@example.io", "abcdefgh")).status_code == 200


def test_a_password_checked_outside_an_application_reads_no_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_settings(key: Any) -> Any:
        raise AssertionError(f"{key} read")

    monkeypatch.setattr(dependencies, "has_service", lambda key: False)
    monkeypatch.setattr(dependencies, "get_service", no_settings)

    assert ChangePasswordRequest(current_password="old", new_password="1").new_password == "1"


async def test_changing_the_password_revokes_the_tokens_issued_before(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "liam@example.io")
    before = (await _login(setup_http, "liam@example.io")).json()

    changed = await _change(setup_http, before["access_token"], PASSWORD, "updated-horse")

    assert changed.status_code == 200
    assert await _protected(setup_http, before["access_token"]) == 401
    assert (await _refresh(setup_http, before["refresh_token"])).status_code == 401
    assert await _protected(setup_http, changed.json()["access_token"]) == 200
    assert (await _refresh(setup_http, changed.json()["refresh_token"])).status_code == 200


async def test_resetting_the_password_revokes_the_tokens_issued_before(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "mia@example.io")
    before = (await _login(setup_http, "mia@example.io")).json()

    assert (await _reset(setup_http, "mia@example.io", "rotated-horse")).status_code == 200
    assert await _protected(setup_http, before["access_token"]) == 401
    assert (await _refresh(setup_http, before["refresh_token"])).status_code == 401


async def test_a_token_issued_before_the_fingerprint_stays_valid_until_it_expires(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "noah@example.io")
    current = (await _login(setup_http, "noah@example.io")).json()
    legacy_access = create_access_token({"sub": "noah@example.io"})
    legacy_refresh = _legacy_refresh_token("noah@example.io")

    assert (await _change(setup_http, current["access_token"], PASSWORD, "updated-horse")).status_code == 200
    assert await _protected(setup_http, legacy_access) == 200

    refreshed = await _refresh(setup_http, legacy_refresh)

    assert refreshed.status_code == 200
    assert await _protected(setup_http, refreshed.json()["access_token"]) == 200


async def test_refreshing_a_token_issued_before_the_fingerprint_never_extends_it(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "nina@example.io")
    current = (await _login(setup_http, "nina@example.io")).json()
    stolen = _legacy_refresh_token("nina@example.io")

    assert (await _change(setup_http, current["access_token"], PASSWORD, "updated-horse")).status_code == 200

    pair = (await _refresh(setup_http, stolen)).json()

    for token in (pair["access_token"], pair["refresh_token"]):
        assert "pwf" not in _claims(token)

    assert _claims(pair["refresh_token"])["exp"] == _claims(stolen)["exp"]

    rotated = (await _refresh(setup_http, pair["refresh_token"])).json()

    assert _claims(rotated["refresh_token"])["exp"] == _claims(stolen)["exp"]


async def test_by_default_a_password_change_ends_no_session(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "olga@example.io")
    before = (await _login(setup_http, "olga@example.io")).json()

    assert "pwf" not in _claims(before["access_token"])
    assert (await _change(setup_http, before["access_token"], PASSWORD, "updated-horse")).status_code == 200
    assert await _protected(setup_http, before["access_token"]) == 200
    assert await _protected(setup_http, create_access_token({"sub": "olga@example.io", "pwf": "stale"})) == 200
    assert (await _refresh(setup_http, before["refresh_token"])).status_code == 200

    legacy_refresh = _legacy_refresh_token("olga@example.io")
    renewed = (await _refresh(setup_http, legacy_refresh)).json()

    assert "pwf" not in _claims(renewed["access_token"])
    assert _claims(renewed["refresh_token"])["exp"] > _claims(legacy_refresh)["exp"]


async def test_by_default_a_password_change_has_no_socket_checked_again(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(setup_http, "vic@example.io")
    access_token = (await _login(setup_http, "vic@example.io")).json()["access_token"]
    rechecked = _rechecks(monkeypatch)

    await _change(setup_http, access_token, PASSWORD, "updated-horse")
    await drain_signal_side_effects()

    assert rechecked == []


async def test_with_the_fingerprint_issued_alone_a_password_change_ends_no_session(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_password_fingerprint_tokens=True)
    await _register(setup_http, "pia@example.io")
    before = (await _login(setup_http, "pia@example.io")).json()
    rechecked = _rechecks(monkeypatch)

    for token in (before["access_token"], before["refresh_token"]):
        assert "pwf" in _claims(token)

    changed = await _change(setup_http, before["access_token"], PASSWORD, "updated-horse")
    await drain_signal_side_effects()
    renewed = await _refresh(setup_http, before["refresh_token"])

    assert await _protected(setup_http, before["access_token"]) == 200
    assert renewed.status_code == 200
    assert _claims(renewed.json()["refresh_token"])["pwf"] == _claims(changed.json()["refresh_token"])["pwf"]
    assert rechecked == []


async def test_with_the_fingerprint_issued_alone_a_session_without_one_gets_it_for_a_full_lifetime(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_password_fingerprint_tokens=True)
    await _register(setup_http, "rex@example.io")
    legacy_refresh = _legacy_refresh_token("rex@example.io")

    renewed = (await _refresh(setup_http, legacy_refresh)).json()

    for token in (renewed["access_token"], renewed["refresh_token"]):
        assert "pwf" in _claims(token)

    assert _claims(renewed["refresh_token"])["exp"] > _claims(legacy_refresh)["exp"]


@pytest.mark.parametrize(
    "values",
    [
        {"auth_password_fingerprint_tokens": True},
        {"auth_password_fingerprint_tokens": True, "auth_revoke_tokens_on_password_change": True},
    ],
)
async def test_a_fingerprinted_session_slides_for_a_full_lifetime(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None], values: dict[str, bool]
) -> None:
    override_settings(**values)
    await _register(setup_http, "una@example.io")
    user = await User.query.filter(email="una@example.io").first()
    assert user is not None
    short = create_refresh_token(token_claims(user), expires_delta=timedelta(days=3))

    renewed = (await _refresh(setup_http, short)).json()

    assert _claims(renewed["refresh_token"])["exp"] > _claims(short)["exp"]


async def test_a_session_fingerprinted_before_the_revocation_is_ended_by_the_next_password_change(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_password_fingerprint_tokens=True)
    await _register(setup_http, "rita@example.io")
    logged_in = (await _login(setup_http, "rita@example.io")).json()
    renewed = (await _refresh(setup_http, _legacy_refresh_token("rita@example.io"))).json()

    override_settings(auth_revoke_tokens_on_password_change=True)

    for pair in (logged_in, renewed):
        assert await _protected(setup_http, pair["access_token"]) == 200
        assert (await _refresh(setup_http, pair["refresh_token"])).status_code == 200

    assert (await _change(setup_http, logged_in["access_token"], PASSWORD, "updated-horse")).status_code == 200

    for pair in (logged_in, renewed):
        assert await _protected(setup_http, pair["access_token"]) == 401
        assert (await _refresh(setup_http, pair["refresh_token"])).status_code == 401


async def test_with_both_settings_on_tokens_are_revoked_as_with_the_revocation_alone(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_password_fingerprint_tokens=True, auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "sara@example.io")
    before = (await _login(setup_http, "sara@example.io")).json()
    legacy_refresh = _legacy_refresh_token("sara@example.io")
    renewed = (await _refresh(setup_http, legacy_refresh)).json()

    assert "pwf" not in _claims(renewed["refresh_token"])
    assert _claims(renewed["refresh_token"])["exp"] == _claims(legacy_refresh)["exp"]
    assert (await _change(setup_http, before["access_token"], PASSWORD, "updated-horse")).status_code == 200
    assert await _protected(setup_http, before["access_token"]) == 401
    assert (await _refresh(setup_http, before["refresh_token"])).status_code == 401


async def test_a_login_that_upgrades_a_bcrypt_hash_hands_out_working_tokens(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    user = await create_user(email="legacy@example.io", password=LEGACY_HASH)
    legacy_access = create_access_token({"sub": "legacy@example.io"})
    refreshed_on_bcrypt = create_refresh_token(token_claims(user))

    tokens = (await _login(setup_http, "legacy@example.io", "secret")).json()
    upgraded = await User.query.filter(email="legacy@example.io").first()

    assert upgraded is not None and upgraded.password and upgraded.password.startswith("$argon2id$")
    assert await _protected(setup_http, tokens["access_token"]) == 200
    assert (await _refresh(setup_http, tokens["refresh_token"])).status_code == 200
    assert await _protected(setup_http, legacy_access) == 200
    assert (await _refresh(setup_http, refreshed_on_bcrypt)).status_code == 401


async def test_emails_are_matched_regardless_of_case(setup_http: httpx.AsyncClient) -> None:
    assert (await _register(setup_http, "Jean.Dupont@Example.io")).status_code == 200
    assert (await _register(setup_http, "jean.dupont@example.io")).status_code == 400
    assert (await _login(setup_http, "JEAN.DUPONT@example.io")).status_code == 200

    mailbox = _mailbox()

    assert (await setup_http.post("/api/auth/password/forgot", json={"email": "jean.dupont@example.io"})).is_success
    assert mailbox.was_sent_to("Jean.Dupont@example.io")


async def test_two_accounts_differing_only_by_case_are_told_apart_by_exact_match(
    setup_http: httpx.AsyncClient,
) -> None:
    await create_user(email="Jean@example.io", password=PASSWORD)
    await create_user(email="jean@example.io", password="other-horse")
    mailbox = _mailbox()

    assert (await _login(setup_http, "Jean@example.io")).status_code == 200
    assert (await _login(setup_http, "jean@example.io", "other-horse")).status_code == 200
    assert (await _login(setup_http, "JEAN@example.io")).status_code == 401
    assert (await setup_http.post("/api/auth/password/forgot", json={"email": "JEAN@example.io"})).is_success
    assert mailbox.sent == []


async def test_a_short_password_is_refused_with_a_plain_message(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_password_min_length=8)
    response = await _register(setup_http, "sam@example.io", "short")
    error = response.json()["detail"][0]

    assert response.status_code == 422
    assert error["type"] == "password_too_short"
    assert error["msg"] == "Password must be at least 8 characters"


async def test_a_login_naming_no_account_checks_a_password_all_the_same(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(setup_http, "rose@example.io")
    checked: list[str | None] = []
    verify_password = security.verify_password

    def counting(password: str | None, candidate: str | None) -> bool:
        checked.append(candidate)

        return verify_password(password, candidate)

    monkeypatch.setattr(security, "verify_password", counting)

    assert (await _login(setup_http, "rose@example.io", "wrong-horse")).status_code == 401
    assert (await _login(setup_http, "ghost@example.io", "wrong-horse")).status_code == 401
    assert checked == ["wrong-horse", "wrong-horse"]


async def test_forgot_password_looks_nothing_up_before_it_answers(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up: list[str] = []

    async def find(identifier: str) -> None:
        looked_up.append(identifier)

    monkeypatch.setattr(auth_api, "find_user", find)
    tasks = BackgroundTasks()

    with use_request(locale="en"):
        answer = await auth_api.password_forgot(
            ForgotPasswordRequest(email="ghost@example.io"), tasks, get_service(BaseSettings), get_service(Mail)
        )

    assert answer.message == "Password reset email sent"
    assert looked_up == []

    await tasks()

    assert looked_up == ["ghost@example.io"]


async def test_a_forgot_that_read_the_account_before_a_password_change_keeps_the_new_password(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "paul@example.io")
    victim = (await _login(setup_http, "paul@example.io")).json()
    thief = (await _login(setup_http, "paul@example.io")).json()
    stale = await User.global_query.filter(R("email", "=", "paul@example.io")).get()

    async def read_before_the_change(identifier: str) -> User:
        return stale

    changed = await _change(setup_http, victim["access_token"], PASSWORD, "updated-horse")
    monkeypatch.setattr(auth_api, "find_user", read_before_the_change)
    await setup_http.post("/api/auth/password/forgot", json={"email": "paul@example.io"})

    assert (await _login(setup_http, "paul@example.io")).status_code == 401
    assert (await _login(setup_http, "paul@example.io", "updated-horse")).status_code == 200
    assert await _protected(setup_http, thief["access_token"]) == 401
    assert await _protected(setup_http, changed.json()["access_token"]) == 200


async def test_changing_a_password_leaves_the_other_columns_as_the_row_holds_them(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(setup_http, "quinn@example.io")
    access_token = (await _login(setup_http, "quinn@example.io")).json()["access_token"]
    _renaming_while_hashing(monkeypatch, "quinn@example.io")

    assert (await _change(setup_http, access_token, PASSWORD, "updated-horse")).status_code == 200
    assert await _name_of("quinn@example.io") == "Renamed meanwhile"


async def test_resetting_a_password_leaves_the_other_columns_as_the_row_holds_them(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(setup_http, "ruth@example.io")
    token = await _forgot(setup_http, "ruth@example.io")
    _renaming_while_hashing(monkeypatch, "ruth@example.io")

    reset = {"token": token, "password": "rotated-horse"}

    assert (await setup_http.post("/api/auth/password/reset", json=reset)).status_code == 200
    assert await _name_of("ruth@example.io") == "Renamed meanwhile"
    assert (await _login(setup_http, "ruth@example.io", "rotated-horse")).status_code == 200
    assert (await setup_http.post("/api/auth/password/reset", json=reset)).status_code == 400


async def test_a_forgot_request_has_no_socket_checked_again(
    setup_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    await _register(setup_http, "uma@example.io")
    access_token = (await _login(setup_http, "uma@example.io")).json()["access_token"]
    rechecked = _rechecks(monkeypatch)

    await setup_http.post("/api/auth/password/forgot", json={"email": "uma@example.io"})
    await drain_signal_side_effects()

    assert rechecked == []

    await _change(setup_http, access_token, PASSWORD, "updated-horse")
    await drain_signal_side_effects()

    assert len(rechecked) == 1


async def test_the_test_kit_token_is_revoked_by_a_password_change(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    override_settings(auth_revoke_tokens_on_password_change=True)
    user = await create_user(email="tess@example.io", password=PASSWORD)
    token = auth_token(user)

    assert await _protected(setup_http, token) == 200

    await user.save(values={"password": hashed_password("updated-horse")})

    assert await _protected(setup_http, token) == 401


def _legacy_access_token(email: str) -> str:
    settings = get_service(BaseSettings)
    claims = {"sub": email, "type": "access", "exp": datetime.now(UTC) + timedelta(minutes=5)}

    return jwt.encode(claims, settings.auth_secret_key, algorithm=settings.auth_algorithm)


async def test_a_session_follows_its_account_through_an_email_change(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "carol@example.io")
    tokens = (await _login(setup_http, "carol@example.io")).json()
    await User.global_query.filter(R("email", "=", "carol@example.io")).update(email="carol.renamed@example.io")

    assert await _protected(setup_http, tokens["access_token"]) == 200
    assert (await _refresh(setup_http, tokens["refresh_token"])).status_code == 200


async def test_a_session_token_names_its_account_by_id(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "dan@example.io")
    tokens = (await _login(setup_http, "dan@example.io")).json()
    user = await User.global_query.filter(R("email", "=", "dan@example.io")).get()

    assert _claims(tokens["access_token"])["uid"] == user.id
    assert _claims(tokens["refresh_token"])["uid"] == user.id


async def test_a_token_issued_before_the_id_claim_still_opens_its_account(setup_http: httpx.AsyncClient) -> None:
    await _register(setup_http, "erin@example.io")

    assert await _protected(setup_http, _legacy_access_token("erin@example.io")) == 200
    assert (await _refresh(setup_http, _legacy_refresh_token("erin@example.io"))).status_code == 200


async def test_a_sign_in_after_too_many_failures_waits_and_a_success_clears_them(
    setup_http: httpx.AsyncClient, override_settings: Callable[..., None]
) -> None:
    from fastedgy.test.models.login_throttle import LoginThrottle

    override_settings(auth_login_free_attempts=2, auth_login_max_delay=60)
    await create_user(email="throttled@example.io", password=PASSWORD)

    first = await _login(setup_http, "throttled@example.io", "wrong")
    second = await _login(setup_http, "Throttled@example.io", "wrong")
    waited = await _login(setup_http, "throttled@example.io")

    assert (first.status_code, second.status_code) == (401, 401)
    assert waited.status_code == 429
    assert 1 <= int(waited.headers["Retry-After"]) <= 2

    row = await LoginThrottle.global_query.filter(R("identity", "=", "throttled@example.io")).first()
    assert row is not None and row.failures == 2
    row.last_failure_at = datetime.now(UTC) - timedelta(minutes=5)
    await row.save()

    signed_in = await _login(setup_http, "throttled@example.io")

    assert signed_in.status_code == 200
    assert await LoginThrottle.global_query.filter(R("identity", "=", "throttled@example.io")).count() == 0


async def test_an_issued_reset_token_sets_the_password_and_stores_its_digest_only(
    setup_http: httpx.AsyncClient,
) -> None:
    from fastedgy.api.auth import issue_password_reset_token

    user = await create_user(email="invited@example.io", password=PASSWORD)
    token = await issue_password_reset_token(user, datetime.now(UTC) + timedelta(days=7))
    stored = await User.global_query.filter(R("id", "=", user.id)).get()

    assert stored.reset_pwd_token not in (None, token)

    reset = await setup_http.post("/api/auth/password/reset", json={"token": token, "password": "a-new-password"})

    assert reset.status_code == 200, reset.text
    assert (await _login(setup_http, "invited@example.io", "a-new-password")).status_code == 200
