"""Application OIDC checks with a synthetic provider and project PostgreSQL."""

import asyncio
import base64
import hashlib
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from joserfc import jwt
from joserfc.jwk import RSAKey
from sqlalchemy import func, select, update

from app import main
from app.config import get_settings
from app.models.oidc import OidcLoginAttempt
from app.models.user import User, UserSession
from app.routers import oidc
from app.services.auth_service import public_origin
from test_auth_postgres import PASSWORD, env, init_admin, wait_blocked  # noqa: F401

pytestmark = pytest.mark.asyncio

ORIGIN = "https://localhost:15173"
ISSUER = "https://idp.example.test/realms/demo"
CLIENT_ID = "invoice-manager"
SECRET = "synthetic-client-secret"
CODE = "synthetic-authorization-code"
LOGIN = oidc.PREFIX + "/login"
CALLBACK = oidc.CALLBACK
FAILURE = "/login?error=oidc"
SUCCESS = "/"


@pytest.fixture(scope="module")
def signing_keys():
    return (RSAKey.generate_key(2048, parameters={"kid": "initial"}),
            RSAKey.generate_key(2048, parameters={"kid": "rotated"}))


@pytest_asyncio.fixture
async def flow(env, monkeypatch, request, signing_keys):
    _, sessions, _ = env
    await init_admin(sessions)
    key, wrong_key = signing_keys
    calls = []
    response = {}
    discovery = {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": ISSUER + "/token",
        "jwks_uri": ISSUER + "/jwks",
        "code_challenge_methods_supported": ["plain", "S256"],
        "id_token_signing_alg_values_supported": ["RS256", "HS256", "none"],
    }

    async def provider_request(request):
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        if path == "openid-configuration":
            assert "authorization" not in request.headers
            return httpx.Response(200, json=discovery)
        if path == "jwks":
            assert "authorization" not in request.headers
            jwk = wrong_key if response.get("rotated") else key
            return httpx.Response(200, json=response.get("jwks", {"keys": [jwk.as_dict()]}))
        assert path == "token"
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Basic " + base64.b64encode(
            f"{CLIENT_ID}:{SECRET}".encode()
        ).decode()
        response["form"] = parse_qs(request.content.decode())
        if "token_started" in response:
            response["token_started"].set()
            await response["finish_token"].wait()
        return httpx.Response(
            response.get("status", 200), json=response["body"],
            headers={"Location": "http://localhost:8180/unused"} if response.get("status") == 302 else {},
        )

    transport = httpx.MockTransport(provider_request)
    async_client = httpx.AsyncClient

    def discovery_client(**kwargs):
        assert kwargs.get("verify", True) is True
        assert kwargs.get("follow_redirects", False) is False
        return async_client(**kwargs, transport=transport)

    make_provider = oidc.make_provider

    def provider_with_transport(settings, metadata):
        provider = make_provider(settings, metadata)
        assert provider.client_kwargs.get("verify", True) is True
        assert provider.client_kwargs.get("follow_redirects", False) is False
        provider.client_kwargs["transport"] = transport
        return provider

    for name, value in {
        "PUBLIC_BASE_URL": getattr(request, "param", ORIGIN + "/"),
        "OIDC_ENABLED": "true",
        "OIDC_ISSUER": ISSUER,
        "OIDC_CLIENT_ID": CLIENT_ID,
        "OIDC_CLIENT_SECRET": SECRET,
        "OIDC_ADMIN_GROUPS": "/admins",
        "OIDC_BOOKKEEPER_GROUPS": "/writers",
        "OIDC_VIEWER_GROUPS": "/readers",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    monkeypatch.setattr(oidc, "make_provider", provider_with_transport)
    with monkeypatch.context() as context:
        context.setattr(httpx, "AsyncClient", discovery_client)
        await main.startup()

    def issue(nonce, *, alg="RS256", invalid_signature=False, rotated=False, omit_groups=False, **overrides):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "aud": CLIENT_ID, "sub": "synthetic-user",
            "nonce": nonce, "iat": now, "exp": now + 300, "groups": ["/admins"], **overrides,
        }
        if omit_groups:
            del claims["groups"]
        if alg == "none":
            header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
            id_token = header + ".e30."
        else:
            id_token = jwt.encode(
                {"alg": alg, "kid": "rotated" if rotated else "initial"}, claims,
                wrong_key if invalid_signature or rotated else key,
            )
        response["body"] = {"access_token": "synthetic-access-token", "id_token": id_token}

    async with async_client(transport=httpx.ASGITransport(app=main.app), base_url=public_origin()) as client:
        try:
            yield client, sessions, calls, response, issue
        finally:
            main.app.state.oidc_provider = None


async def start(client):
    response = await client.get(LOGIN, params={"next": "https://example.invalid/leave"})
    assert response.status_code == 302
    target = urlsplit(response.headers["location"])
    assert target._replace(query="").geturl() == ISSUER + "/authorize"
    params = {name: values[0] for name, values in parse_qs(target.query).items()}
    assert params["response_type"] == "code"
    assert params["code_challenge_method"] == "S256"
    assert params["redirect_uri"] == str(client.base_url).removesuffix("/") + CALLBACK
    assert "next" not in params and "code_verifier" not in params
    return response, params


def callback_params(attempt, **params):
    return {"state": attempt["state"], "code": CODE, **params}


async def assert_attempt(sessions, attempt, exists):
    async with sessions() as db:
        row = await db.get(OidcLoginAttempt, hashlib.sha256(attempt["state"].encode()).hexdigest())
        assert (row is not None) == exists
        return row


def assert_result(response, location):
    assert response.status_code == 302
    assert response.headers["location"] == location
    assert ("im_session" in response.cookies) == (location == SUCCESS)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_validated_identity_issues_session_without_logging_credentials(flow, caplog):
    client, sessions, calls, provider, issue = flow
    caplog.set_level(logging.DEBUG, logger="uvicorn.access")
    assert logging.getLogger("authlib").getEffectiveLevel() >= logging.WARNING
    started, attempt = await start(client)
    row = await assert_attempt(sessions, attempt, True)
    cookie_name, browser = next(iter(started.cookies.items()))
    assert cookie_name == "im_oidc_" + row.state_hash
    assert row.browser_hash == hashlib.sha256(browser.encode()).hexdigest()
    assert row.nonce == attempt["nonce"]
    assert timedelta(minutes=9) < row.expires_at - datetime.now(timezone.utc) <= oidc.LIFETIME
    assert attempt["code_challenge"] == base64.urlsafe_b64encode(
        hashlib.sha256(row.code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    cookie = started.headers["set-cookie"]
    for attribute in ("HttpOnly", "SameSite=lax", "Secure", "Path=" + oidc.PREFIX, "Max-Age=600"):
        assert attribute in cookie

    issue(attempt["nonce"])
    response = await client.get(CALLBACK, params=callback_params(
        attempt, iss=ISSUER, redirect_uri="https://example.invalid/overwrite",
    ), headers={"Host": "untrusted.example.invalid", "Cookie": f"{cookie_name}={browser}"})
    assert_result(response, SUCCESS)
    access = logging.getLogger("uvicorn.access")
    access.info('%s - "%s %s HTTP/%s" %d', "browser", "GET", response.request.url.raw_path.decode(), "1.1", 302)
    assert CALLBACK + "?[redacted]" in caplog.text
    for secret in (row.code_verifier, attempt["state"], attempt["nonce"], CODE, SECRET, browser):
        assert secret not in caplog.text
    assert calls == ["openid-configuration", "token", "jwks"]
    assert provider["form"] == {
        "grant_type": ["authorization_code"], "code": [CODE],
        "code_verifier": [row.code_verifier], "redirect_uri": [ORIGIN + CALLBACK],
    }
    await assert_attempt(sessions, attempt, False)
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 2
        assert await db.scalar(select(func.count()).select_from(UserSession)) == 1
    assert (await client.get("/api/invoices")).status_code == 200


async def test_wrong_state_and_wrong_browser_leave_legitimate_attempt_available(flow):
    client, sessions, calls, _, issue = flow
    started, attempt = await start(client)
    cookie_name, browser = next(iter(started.cookies.items()))
    issue(attempt["nonce"])
    assert_result(await client.get(CALLBACK, params={**callback_params(attempt), "state": "wrong-state"}), FAILURE)
    mismatch = await client.get(CALLBACK, params=callback_params(attempt),
                                headers={"Cookie": f"{cookie_name}=other-browser"})
    assert_result(mismatch, FAILURE)
    assert "set-cookie" not in mismatch.headers
    assert calls == ["openid-configuration"]
    await assert_attempt(sessions, attempt, True)
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), SUCCESS)
    assert_result(await client.get(CALLBACK, params=callback_params(attempt),
                                   headers={"Cookie": f"{cookie_name}={browser}"}), FAILURE)
    assert calls.count("token") == 1


async def test_older_callback_does_not_clear_new_attempt_in_same_browser(flow):
    client, sessions, calls, provider, issue = flow
    started, older = await start(client)
    old_cookie = next(iter(started.cookies))
    issue(older["nonce"])
    token_started, finish_token = asyncio.Event(), asyncio.Event()
    provider.update(token_started=token_started, finish_token=finish_token)
    async with asyncio.TaskGroup() as callbacks:
        request = callbacks.create_task(client.get(CALLBACK, params=callback_params(older)))
        try:
            await asyncio.wait_for(token_started.wait(), timeout=5)
            await assert_attempt(sessions, older, False)
            started, newer = await start(client)
            new_cookie = next(iter(started.cookies))
            await assert_attempt(sessions, newer, True)
        finally:
            finish_token.set()
    assert_result(request.result(), SUCCESS)
    assert old_cookie not in client.cookies
    assert new_cookie in client.cookies
    issue(newer["nonce"])
    assert_result(await client.get(CALLBACK, params=callback_params(newer)), SUCCESS)
    assert new_cookie not in client.cookies
    await assert_attempt(sessions, newer, False)
    assert calls == ["openid-configuration", "token", "jwks", "token"]


async def test_expired_attempt_cannot_exchange_and_next_login_prunes_it(flow):
    client, sessions, calls, _, _ = flow
    _, attempt = await start(client)
    async with sessions.begin() as db:
        await db.execute(update(OidcLoginAttempt).values(expires_at=func.now()))
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), FAILURE)
    assert calls == ["openid-configuration"]
    await assert_attempt(sessions, attempt, True)
    await start(client)
    await assert_attempt(sessions, attempt, False)


@pytest.mark.parametrize("_iteration", range(int(os.getenv("OIDC_CALLBACK_RACE_REPEATS", "1"))))
async def test_concurrent_callbacks_only_one_enters_token_endpoint(flow, env, _iteration):
    client, sessions, calls, provider, issue = flow
    _, _, schema = env
    _, attempt = await start(client)
    stored = await assert_attempt(sessions, attempt, True)
    issue(attempt["nonce"])
    state_hash = hashlib.sha256(attempt["state"].encode()).hexdigest()
    async with asyncio.TaskGroup() as callbacks:
        async with sessions.begin() as lock:
            assert await lock.scalar(select(OidcLoginAttempt.state_hash).where(
                OidcLoginAttempt.state_hash == state_hash,
            ).with_for_update()) == state_hash
            requests = [
                callbacks.create_task(client.get(CALLBACK, params=callback_params(attempt)))
                for _ in range(2)
            ]
            async with sessions() as observer:
                await wait_blocked(observer, schema, "DELETE FROM oidc_login_attempts", count=2)
            assert calls == ["openid-configuration"]
    assert calls == ["openid-configuration", "token", "jwks"]
    assert provider["form"]["code_verifier"] == [stored.code_verifier]
    responses = {response.headers["location"]: response for response in (task.result() for task in requests)}
    assert responses.keys() == {SUCCESS, FAILURE}
    assert_result(responses[SUCCESS], SUCCESS)
    assert_result(responses[FAILURE], FAILURE)
    assert "set-cookie" not in responses[FAILURE].headers
    await assert_attempt(sessions, attempt, False)


@pytest.mark.parametrize("flow,origin,secure,valid", [
    ("https://localhost:15173/", "https://localhost:15173", True, True),
    ("HTTPS://LOCALHOST:443/", "https://localhost", True, False),
    ("http://localhost:15173/", "http://localhost:15173", False, True),
], indirect=["flow"])
async def test_normalized_callback_and_binding_cookie(flow, origin, secure, valid):
    client, _, _, provider, issue = flow
    started, attempt = await start(client)
    assert attempt["redirect_uri"] == origin + CALLBACK
    assert ("Secure" in started.headers["set-cookie"]) == secure
    issue(attempt["nonce"] if valid else "wrong-nonce")
    response = await client.get(CALLBACK, params=callback_params(attempt))
    assert_result(response, SUCCESS if valid else FAILURE)
    assert provider["form"]["redirect_uri"] == [origin + CALLBACK]
    cookie = next(header for header in response.headers.get_list("set-cookie") if header.startswith("im_oidc_"))
    for attribute in ("Max-Age=0", "HttpOnly", "SameSite=lax", "Path=" + oidc.PREFIX):
        assert attribute in cookie
    assert ("Secure" in cookie) == secure
    assert next(iter(started.cookies)) not in client.cookies


@pytest.mark.parametrize("invalid_claims", [
    {"nonce": "old-attempt-nonce"},
    {"exp": 1},
    {"iat": 9999999999},
    {"iat": True},
    {"aud": "another-app", "azp": CLIENT_ID},
    {"aud": [CLIENT_ID, "another-app"], "azp": CLIENT_ID},
    {"aud": ["another-app"]},
    {"azp": ""},
    {"iss": ISSUER + "/"},
    {"sub": ""},
    {"sub": 123},
    {"invalid_signature": True},
])
async def test_invalid_signed_id_token_reaches_jwks_and_fails_closed(flow, invalid_claims, monkeypatch):
    client, sessions, calls, _, issue = flow
    provider = main.app.state.oidc_provider
    parse_id_token = AsyncMock(wraps=provider.parse_id_token)
    monkeypatch.setattr(provider, "parse_id_token", parse_id_token)
    _, attempt = await start(client)
    invalid_claims = dict(invalid_claims)
    nonce = invalid_claims.pop("nonce", attempt["nonce"])
    issue(nonce, **invalid_claims)
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), FAILURE)
    await assert_attempt(sessions, attempt, False)
    assert calls == ["openid-configuration", "token", "jwks"]
    assert parse_id_token.await_args.kwargs["claims_options"]["aud"] == {"values": [CLIENT_ID]}


@pytest.mark.parametrize("failure", ["missing_id_token", "unsigned", "hs256", "redirect"])
async def test_tokens_rejected_before_jwks(flow, failure):
    client, sessions, calls, provider, issue = flow
    _, attempt = await start(client)
    issue(attempt["nonce"], alg="none" if failure == "unsigned" else "RS256")
    if failure == "missing_id_token":
        provider["body"].pop("id_token")
    if failure == "hs256":
        provider["body"]["id_token"] = "eyJhbGciOiJIUzI1NiJ9.e30."
    if failure == "redirect":
        provider["status"] = 302
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), FAILURE)
    await assert_attempt(sessions, attempt, False)
    assert calls == ["openid-configuration", "token"]


@pytest.mark.parametrize("invalid", [{"iss": ISSUER + "/"}, {"error": "access_denied"}])
async def test_bound_provider_error_consumes_without_token_request(flow, invalid):
    client, sessions, calls, _, _ = flow
    _, attempt = await start(client)
    assert_result(await client.get(CALLBACK, params=callback_params(attempt, **invalid)), FAILURE)
    await assert_attempt(sessions, attempt, False)
    assert calls == ["openid-configuration"]


async def test_unknown_kid_refreshes_jwks_and_validates_with_rotated_key(flow):
    client, _, calls, provider, issue = flow
    _, attempt = await start(client)
    issue(attempt["nonce"], aud=[CLIENT_ID])
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), SUCCESS)
    _, attempt = await start(client)
    provider["rotated"] = True
    issue(attempt["nonce"], rotated=True)
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), SUCCESS)
    assert calls == ["openid-configuration", "token", "jwks", "token", "jwks"]


@pytest.mark.parametrize("unusable_jwks", [{"keys": []}, {"keys": [{"kty": "RSA"}]}])
async def test_unusable_jwks_does_not_poison_later_attempts(flow, unusable_jwks):
    client, _, calls, provider, issue = flow
    provider["jwks"] = unusable_jwks
    _, attempt = await start(client)
    issue(attempt["nonce"])
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), FAILURE)
    assert calls == ["openid-configuration", "token", "jwks"]

    del provider["jwks"]
    _, attempt = await start(client)
    issue(attempt["nonce"])
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), SUCCESS)
    assert calls[-2:] == ["token", "jwks"]

    # The recovered set still has no public key for this token's kid.
    _, attempt = await start(client)
    issue(attempt["nonce"], rotated=True)
    assert_result(await client.get(CALLBACK, params=callback_params(attempt)), FAILURE)
    assert calls == ["openid-configuration", "token", "jwks", "token", "jwks", "token", "jwks"]


async def test_disable_clears_pending_attempts_and_closes_routes(flow, monkeypatch):
    client, sessions, _, _, _ = flow
    _, attempt = await start(client)
    monkeypatch.setenv("OIDC_ENABLED", "false")
    get_settings.cache_clear()
    await main.startup()
    await assert_attempt(sessions, attempt, False)
    assert (await client.get(LOGIN)).status_code == 404
    assert (await client.get(CALLBACK, params=callback_params(attempt))).status_code == 404


@pytest.mark.parametrize("invalid_metadata", [
    {"issuer": ISSUER + "/"},
    {"token_endpoint": "http://localhost:8180/token"},
])
async def test_bad_discovery_closes_oidc_but_keeps_local_login(flow, invalid_metadata, monkeypatch):
    client, _, _, _, _ = flow
    state = await client.get("/api/auth/state")
    assert state.json() == {"enabled": True, "oidc": True, "user": None}
    assert state.headers["Cache-Control"] == "no-store"

    async def discovery_response(request):
        assert request.url == ISSUER + "/.well-known/openid-configuration"
        return httpx.Response(200, json={
            "issuer": ISSUER,
            "authorization_endpoint": ISSUER + "/authorize",
            "token_endpoint": ISSUER + "/token",
            "jwks_uri": ISSUER + "/jwks",
            "code_challenge_methods_supported": ["S256"],
            **invalid_metadata,
        })

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        **kwargs, transport=httpx.MockTransport(discovery_response),
    ))
    await main.startup()
    assert (await client.get("/api/auth/state")).json()["oidc"] is False
    assert (await client.get(LOGIN)).status_code == 404
    assert (await client.get(CALLBACK)).status_code == 404
    signed_in = await client.post(
        "/api/auth/login", json={"username": "admin", "password": PASSWORD},
        headers={"X-Requested-With": "invoice-manager", "Origin": ORIGIN},
    )
    assert signed_in.status_code == 200
    assert (await client.get("/api/invoices")).status_code == 200
