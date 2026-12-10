import base64
import hashlib
import json
import logging
import math
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import get_db
from app.models.oidc import OidcLoginAttempt
from app.models.user import User
from app.services.audit_service import log_audit_no_commit
from app.services.auth_service import (
    OIDC_SESSION_LIFETIME, Role, governance_tx, public_origin, requires, revoke_sessions,
    set_session_cookie, stage_session,
)

router = APIRouter()
PREFIX = "/api/auth/oidc"
CALLBACK = PREFIX + "/callback"
COOKIE_PREFIX = "im_oidc_"
LIFETIME = timedelta(minutes=10)


def callback_log_filter(record: logging.LogRecord) -> bool:
    if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
        client, method, target, version, status = record.args
        path, has_query, _ = target.partition("?")
        if path.rstrip("/") == CALLBACK and has_query:
            record.args = (client, method, path + "?[redacted]", version, status)
    return True


def require_success(response: httpx.Response) -> httpx.Response:
    # Authlib can parse a JSON object even when the token response is a redirect.
    return response.raise_for_status()


def make_provider(settings: Settings, metadata: dict[str, str]):
    jwks_url = httpx.URL(metadata["jwks_uri"])

    async def validate_jwks(response: httpx.Response) -> None:
        if response.request.method != "GET" or response.request.url != jwks_url:
            return
        response.raise_for_status()
        await response.aread()
        # Authlib 1.9.11 caches the response before trying to import its keys.
        jwks = response.json()
        keys = jwks.get("keys") if isinstance(jwks, dict) else None
        if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
            raise ValueError("Invalid JWKS response")
        KeySet.import_key_set(jwks)

    provider = OAuth().register(
        "oidc",
        client_id=settings.oidc_client_id,
        client_secret=os.environ["OIDC_CLIENT_SECRET"],
        client_kwargs={
            "scope": settings.oidc_scopes,
            "code_challenge_method": "S256",
            "token_endpoint_auth_method": "client_secret_basic",
            "trust_env": False,
            "event_hooks": {"response": [validate_jwks]},
        },
        compliance_fix=lambda client: client.register_compliance_hook("access_token_response", require_success),
        id_token_signing_alg_values_supported=[alg.strip() for alg in settings.oidc_id_token_algs.split(",")],
        **metadata,
    )
    provider.redirect_uri = public_origin() + CALLBACK
    return provider


def active_provider(request: Request):
    if request.state.auth_enabled and get_settings().oidc_enabled:
        return request.app.state.oidc_provider
    return None


def available_provider(request: Request):
    provider = active_provider(request)
    if provider is None:
        raise HTTPException(status_code=404)
    return provider


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def redirect(location: str) -> RedirectResponse:
    return RedirectResponse(location, status_code=302, headers={"Referrer-Policy": "no-referrer"})


def map_role(groups: object, settings: Settings) -> Role | None:
    if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
        return None
    for role, configured in (
        ("admin", settings.oidc_admin_groups),
        ("bookkeeper", settings.oidc_bookkeeper_groups),
        ("viewer", settings.oidc_viewer_groups),
    ):
        if set(groups).intersection(value.strip() for value in configured.split(",") if value.strip()):
            return role
    return None


def profile_text(value: object) -> str | None:
    if isinstance(value, str) and value and "\x00" not in value:
        # Optional profile values should remain usable as PostgreSQL UTF-8 text.
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return None
        return value
    return None


async def admit_verified_identity(db: AsyncSession, request: Request, provider, claims) -> str | None:
    async with governance_tx(db):
        settings = get_settings()
        if not settings.oidc_enabled or request.app.state.oidc_provider is not provider:
            return None
        identity = select(User).where(User.oidc_issuer == claims["iss"], User.oidc_subject == claims["sub"])
        user = await db.scalar(identity.with_for_update())
        role = map_role(claims.get(settings.oidc_groups_claim), settings)
        if role is None:
            if user is not None:
                await revoke_sessions(db, user.id)
            return None

        if user is None:
            insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            user = await db.scalar(
                insert(User).values(oidc_issuer=claims["iss"], oidc_subject=claims["sub"], role=role)
                .on_conflict_do_nothing(index_elements=[User.oidc_issuer, User.oidc_subject])
                .returning(User)
            )
            if user is None:
                user = (await db.scalars(identity.with_for_update())).one()
        user.role = role
        user.display_name = profile_text(claims.get("preferred_username")) or profile_text(claims.get("name"))
        user.email_ref = profile_text(claims.get("email")) if claims.get("email_verified") is True else None
        if not user.is_active:
            return None
        await log_audit_no_commit(db, "user", user.id, "login", user_id=str(user.id))
        return await stage_session(db, user, OIDC_SESSION_LIFETIME)


@router.get("/login", include_in_schema=False)
@requires("anonymous")
async def login(request: Request, db: AsyncSession = Depends(get_db)):
    provider = available_provider(request)
    state = secrets.token_urlsafe(32)
    state_hash = digest(state)
    browser = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    authorization = await provider.create_authorization_url(
        redirect_uri=provider.redirect_uri, state=state, nonce=nonce, code_verifier=verifier,
        response_type="code",
    )
    async with governance_tx(db):
        if available_provider(request) is not provider:
            raise HTTPException(status_code=404)
        await db.execute(delete(OidcLoginAttempt).where(OidcLoginAttempt.expires_at <= func.now()))
        db.add(OidcLoginAttempt(
            state_hash=state_hash, browser_hash=digest(browser), nonce=nonce,
            code_verifier=verifier, expires_at=datetime.now(timezone.utc) + LIFETIME,
        ))

    response = redirect(authorization["url"])
    response.set_cookie(
        COOKIE_PREFIX + state_hash, browser, max_age=int(LIFETIME.total_seconds()), path=PREFIX,
        httponly=True, samesite="lax", secure=urlsplit(provider.redirect_uri).scheme == "https",
    )
    return response


@router.get("/callback", include_in_schema=False)
@requires("anonymous")
async def callback(request: Request, db: AsyncSession = Depends(get_db)):
    provider = available_provider(request)
    failure = redirect("/login?error=oidc")
    params = request.query_params
    states = params.getlist("state")
    if len(states) != 1 or not states[0]:
        return failure
    state_hash = digest(states[0])
    cookie_name = COOKIE_PREFIX + state_hash
    browser = request.cookies.get(cookie_name)
    if not browser:
        return failure

    # Return the two secret columns directly, without ORM primary-key bookkeeping.
    attempts = OidcLoginAttempt.__table__
    async with db.begin():
        attempt = (await db.execute(
            delete(attempts).where(
                attempts.c.state_hash == state_hash,
                attempts.c.browser_hash == digest(browser),
                attempts.c.expires_at > func.now(),
            ).returning(attempts.c.nonce, attempts.c.code_verifier)
        )).one_or_none()

    if attempt is None:
        return failure
    # Only the request that consumed the attempt may clear its browser binding.
    failure.delete_cookie(
        cookie_name, path=PREFIX, httponly=True, samesite="lax",
        secure=urlsplit(provider.redirect_uri).scheme == "https",
    )
    codes = params.getlist("code")
    issuer = provider.server_metadata["issuer"]
    if (
        not attempt.nonce or "error" in params
        or len(codes) != 1 or not codes[0]
        or params.getlist("iss") not in ([], [issuer])
    ):
        return failure

    try:
        token = await provider.fetch_access_token(
            grant_type="authorization_code", code=codes[0],
            redirect_uri=provider.redirect_uri, code_verifier=attempt.code_verifier,
        )
        id_token = token.get("id_token")
        if not isinstance(id_token, str):
            return failure
        segment = id_token.partition(".")[0]
        header = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        if (
            not isinstance(header, dict)
            or header.get("alg") not in provider.server_metadata["id_token_signing_alg_values_supported"]
        ):
            return failure
        claims = await provider.parse_id_token(
            token, nonce=attempt.nonce,
            claims_options={
                "iss": {"values": [issuer]},
                "aud": {"values": [provider.client_id]},
                "sub": {"essential": True},
            },
        )
        if (
            claims is None
            or claims.get("iss") != issuer
            or claims.get("aud") not in (provider.client_id, [provider.client_id])
            or ("azp" in claims and claims["azp"] != provider.client_id)
            or not isinstance(claims.get("sub"), str) or not 1 <= len(claims["sub"]) <= 255
            or not claims["sub"].isascii() or "\x00" in claims["sub"]
            or any(type(claims[name]) not in (int, float) or not -math.inf < claims[name] < math.inf
                   for name in ("exp", "iat"))
        ):
            return failure
    except (httpx.HTTPError, AuthlibBaseError, JoseError, ValueError, TypeError, KeyError):
        # Provider errors and malformed responses can contain secrets.
        return failure

    try:
        session_token = await admit_verified_identity(db, request, provider, claims)
    except HTTPException:
        return failure
    if session_token is not None:
        failure.headers["Location"] = "/"
        set_session_cookie(failure, session_token, OIDC_SESSION_LIFETIME)
    return failure
