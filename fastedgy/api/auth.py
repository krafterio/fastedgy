# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import jwt
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, status
from jwt import PyJWTError

from fastedgy import context
from fastedgy.bus import BaseEvent, Bus
from fastedgy.config import BaseSettings
from fastedgy.dependencies import Inject
from fastedgy.depends.security import (
    PASSWORD_FINGERPRINT_CLAIM,
    authenticate_user,
    create_access_token,
    create_email_verification_token,
    create_refresh_token,
    find_user,
    get_current_user,
    hash_password_async,
    is_email_verifiable,
    resolve_token_account,
    token_claims,
    token_matches_password,
    verify_email_token,
    verify_password_async,
)
from fastedgy.http import Request
from fastedgy.i18n import _t
from fastedgy.mail import Mail
from fastedgy.models.login_throttle import clear_login_failures, login_retry_after, record_login_failure
from fastedgy.orm import Registry
from fastedgy.schemas.auth import (
    ChangePasswordRequest,
    EmailVerifyRequest,
    ForgotPasswordRequest,
    ForgotPasswordValidate,
    ForgotPasswordValidateRequest,
    LoginRequest,
    PasswordChanged,
    ResetPasswordRequest,
    Token,
    TokenRefresh,
)
from fastedgy.schemas.base import SimpleMessage

if TYPE_CHECKING:
    from fastedgy.models.user import BaseUser as User


logger = logging.getLogger("fastedgy.auth")


class AuthEvent(BaseEvent):
    """Base class for authentication events"""

    def __init__(self, user: "User", access_token: str, refresh_token: str):
        self.user = user
        self.access_token = access_token
        self.refresh_token = refresh_token


class OnAuthLoginEvent(AuthEvent):
    """Event dispatched when a user successfully logs in"""


class OnAuthRefreshTokenEvent(AuthEvent):
    """Event dispatched when a refresh token is used to generate new tokens"""


class OnEmailVerifiedEvent(BaseEvent):
    def __init__(self, user: "User"):
        self.user = user


router = APIRouter(prefix="/auth", tags=["auth"])
public_router = APIRouter(prefix="/auth", tags=["auth"])


@public_router.post("/token")
async def login_for_access_token(
    request: Request,
    form_data: LoginRequest = Body(),
    settings: BaseSettings = Inject(BaseSettings),
    bus: Bus = Inject(Bus),
) -> Token:
    address = request.client.host if request.client else None
    wait = await login_retry_after(form_data.username, address)

    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=_t("Too many attempts, try again in {seconds} seconds", seconds=wait),
            headers={"Retry-After": str(wait)},
        )

    user = await authenticate_user(form_data.username, form_data.password)

    if not user:
        await record_login_failure(form_data.username, address)

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_t("Incorrect email or password"),
            headers={"WWW-Authenticate": "Bearer"},
        )

    await clear_login_failures(form_data.username, address)

    claims = token_claims(user)
    access_token_expires = timedelta(minutes=settings.auth_access_token_expire_minutes)
    access_token = create_access_token(data=claims, expires_delta=access_token_expires)
    refresh_token = create_refresh_token(data=claims)

    await bus.dispatch(OnAuthLoginEvent(user=user, access_token=access_token, refresh_token=refresh_token))

    return Token(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
    )


@public_router.post("/refresh")
async def refresh_access_token(
    token_data: TokenRefresh,
    settings: BaseSettings = Inject(BaseSettings),
    registry: Registry = Inject(Registry),
    bus: Bus = Inject(Bus),
) -> Token:
    User = cast(type["User"], registry.get_model("User"))

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_t("Could not validate refresh token"),
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = jwt.decode(
            token_data.refresh_token,
            settings.auth_secret_key,
            algorithms=[settings.auth_algorithm],
        )
        if payload.get("type") != "refresh":
            raise credentials_exception
    except PyJWTError:
        raise credentials_exception

    user = await resolve_token_account(payload, User.query)

    if user is None or not token_matches_password(payload, user):
        raise credentials_exception

    claims, refresh_token_expires = _renewed_session(payload, user, settings)
    access_token_expires = timedelta(minutes=settings.auth_access_token_expire_minutes)
    new_access_token = create_access_token(data=claims, expires_delta=access_token_expires)
    new_refresh_token = (
        create_refresh_token(data=claims)
        if refresh_token_expires is None
        else create_refresh_token(data=claims, expires_delta=refresh_token_expires)
    )

    await bus.dispatch(
        OnAuthRefreshTokenEvent(user=user, access_token=new_access_token, refresh_token=new_refresh_token)
    )

    return Token(
        access_token=new_access_token,
        refresh_token=new_refresh_token,
        token_type="bearer",
    )


def _renewed_session(
    payload: dict[str, Any], user: "User", settings: BaseSettings
) -> tuple[dict[str, Any], timedelta | None]:
    """The claims a refresh hands out, and the lifetime left to its refresh token when it is not a full one.

    While the fingerprint is only issued, a session opened without one is renewed with it and for a full
    lifetime, so that every session carries one by the time it is checked. Once it is checked, a session opened
    without one is renewed without one, and only until the token it was opened with expires: bound to the
    password the account holds now, a stolen token would outlive a change of that password, rotation after
    rotation."""
    claims = token_claims(user)

    if not settings.auth_revoke_tokens_on_password_change or PASSWORD_FINGERPRINT_CLAIM in payload:
        return claims, None

    del claims[PASSWORD_FINGERPRINT_CLAIM]

    return claims, datetime.fromtimestamp(payload.get("exp", 0), UTC) - datetime.now(UTC)


def _reset_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_password_reset_token(user: "User", expires_at: datetime) -> str:
    """A token that sets the password of `user` through `/auth/password/reset` until
    `expires_at`, for a link the application mails itself (an account it created
    for someone). Only its digest is stored, and only the token columns are written."""
    token = str(uuid4())
    await user.save(values={"reset_pwd_token": _reset_token_digest(token), "reset_pwd_expires_at": expires_at})

    return token


@public_router.post("/password/reset")
async def password_reset(
    data: ResetPasswordRequest, registry: Registry = Inject(Registry), bus: Bus = Inject(Bus)
) -> SimpleMessage:
    from fastedgy.models.user import BaseUser

    User = cast(type[BaseUser], registry.get_model("User"))

    user = await User.query.filter(
        User.columns.reset_pwd_token == _reset_token_digest(data.token),
        User.columns.reset_pwd_expires_at >= datetime.now(context.get_timezone()),
    ).first()

    if not user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_t("Token invalid or expired"))

    password = await hash_password_async(data.password)
    values: dict[str, Any] = {"password": password, "reset_pwd_token": None, "reset_pwd_expires_at": None}

    proves_email = is_email_verifiable(User) and getattr(user, "email_verified_at", None) is None
    readonly: dict[str, Any] = {"change_password_required": False}

    if proves_email:
        readonly["email_verified_at"] = datetime.now(UTC)

    user.apply_readonly_values(readonly)
    await user.save(values=values)

    if proves_email:
        await bus.dispatch(OnEmailVerifiedEvent(user))

    return SimpleMessage(message=_t("Password updated"))


async def send_email_verification(user: "User", mail: Mail, base_url_app: str, locale: str | None = None) -> None:
    if not user.email:
        return

    locale = locale or context.get_locale()
    token = create_email_verification_token(user)

    try:
        await mail.send_template(
            f"emails/{locale}/email_verification.html",
            {
                "locale": locale,
                "email": user.email,
                "verification_url": f"{base_url_app}/email/verify?token={token}",
                "base_url_app": base_url_app,
            },
            {"To": user.email},
        )
    except Exception:
        logger.exception("Could not send the email verification")


@public_router.post("/email/verify")
async def email_verify(data: EmailVerifyRequest, bus: Bus = Inject(Bus)) -> SimpleMessage:
    verified = await verify_email_token(data.token)

    if verified is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_t("Token invalid or expired"))

    user, newly_verified = verified

    if newly_verified:
        await bus.dispatch(OnEmailVerifiedEvent(user))

    return SimpleMessage(message=_t("Email verified"))


@public_router.post("/password/forgot")
async def password_forgot(
    data: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    settings: BaseSettings = Inject(BaseSettings),
    mail: Mail = Inject(Mail),
) -> SimpleMessage:
    background_tasks.add_task(
        _send_recovery_email,
        mail,
        data.email,
        context.get_locale(),
        settings.base_url_app,
        datetime.now(UTC) + timedelta(hours=1),
    )

    return SimpleMessage(message=_t("Password reset email sent"))


async def _send_recovery_email(mail: Mail, email: str, locale: str, base_url_app: str, expires_at: datetime) -> None:
    """Look the account up and mail it a recovery link once the response is out: neither whether there is an
    account nor how long the database and the mail server take shows in the answer.

    Only the token columns are written: a full save of the account read here would put back a password
    changed meanwhile."""
    try:
        user = await find_user(email)

        if user is None or not user.email:
            return

        token = await issue_password_reset_token(user, expires_at)
        await mail.send_template(
            f"emails/{locale}/password_recovery.html",
            {
                "locale": locale,
                "email": user.email,
                "recovery_url": f"{base_url_app}/password/reset?token={token}",
                "base_url_app": base_url_app,
            },
            {"To": user.email},
        )
    except Exception:
        logger.exception("Could not send the password recovery email")


@public_router.post("/password/validate")
async def password_validate(
    data: ForgotPasswordValidateRequest,
    registry: Registry = Inject(Registry),
) -> ForgotPasswordValidate:
    from fastedgy.models.user import BaseUser

    User = cast(type[BaseUser], registry.get_model("User"))

    user = await User.query.filter(
        User.columns.reset_pwd_token == _reset_token_digest(data.token),
        User.columns.reset_pwd_expires_at >= datetime.now(context.get_timezone()),
    ).first()

    if not user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_t("Token invalid or expired"))

    return ForgotPasswordValidate(email=user.email, valid=True)


@router.post("/password/change")
async def change_password(
    data: ChangePasswordRequest,
    current_user: "User" = Depends(get_current_user),
) -> PasswordChanged:
    if not await verify_password_async(current_user.password, data.current_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_t("Current password is incorrect"),
        )

    password = await hash_password_async(data.new_password)
    current_user.apply_readonly_values({"change_password_required": False})
    await current_user.save(values={"password": password})
    claims = token_claims(current_user)

    return PasswordChanged(
        message=_t("Password changed successfully"),
        access_token=create_access_token(data=claims),
        refresh_token=create_refresh_token(data=claims),
        token_type="bearer",
    )


__all__ = [
    "OnEmailVerifiedEvent",
    "issue_password_reset_token",
    "public_router",
    "router",
    "send_email_verification",
]
