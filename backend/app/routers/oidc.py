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
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database import get_db
from app.models.oidc import OidcLoginAttempt
from app.services.auth_service import public_origin, requires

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


def available_provider(request: Request):
    provider = request.app.state.oidc_provider
    if provider is None or not request.state.auth_enabled:
        raise HTTPException(status_code=404)
    return provider


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def redirect(location: str) -> RedirectResponse:
    return RedirectResponse(location, status_code=302, headers={"Referrer-Policy": "no-referrer"})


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
    async with db.begin():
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

    async with db.begin():
        attempt = (await db.execute(
            delete(OidcLoginAttempt).where(
                OidcLoginAttempt.state_hash == state_hash,
                OidcLoginAttempt.browser_hash == digest(browser),
                OidcLoginAttempt.expires_at > func.now(),
            ).returning(OidcLoginAttempt.nonce, OidcLoginAttempt.code_verifier)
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
            or claims.get("aud") not in (provider.client_id, [provider.client_id])
            or ("azp" in claims and claims["azp"] != provider.client_id)
            or not isinstance(claims.get("sub"), str) or not claims["sub"]
            or any(type(claims[name]) not in (int, float) or not -math.inf < claims[name] < math.inf
                   for name in ("exp", "iat"))
        ):
            return failure
    except (httpx.HTTPError, AuthlibBaseError, JoseError, ValueError, TypeError, KeyError):
        # Provider errors and malformed responses can contain secrets.
        return failure

    failure.headers["Location"] = "/login?error=oidc_not_ready"
    return failure
