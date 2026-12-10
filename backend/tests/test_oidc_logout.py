"""Step 4 logout and revocation invariants on PostgreSQL."""

from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app import main
from app.config import get_settings
from app.models.user import UserSession
from app.services.oidc_config import ENDPOINTS
from test_auth_postgres import PASSWORD, REQUEST_HEADERS, cookie, env, token_hash  # noqa: F401
from test_oidc_accounts import sign_in
from test_oidc_callback import CALLBACK, FAILURE, SUCCESS, assert_result, flow, signing_keys  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]

INVOICES = "/api/invoices"
LOGOUT = "/api/auth/logout"


async def test_logout_only_revokes_current_session_then_site_suspension_revokes_all(flow):
    first, sessions, calls, _, issue = flow
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url=first.base_url) as second:
        assert_result(await sign_in(first, issue, groups=["/readers"]), SUCCESS)
        assert_result(await sign_in(second, issue, groups=["/readers"]), SUCCESS)
        old_token = first.cookies["im_session"]
        second_token = second.cookies["im_session"]
        assert old_token != second_token
        assert (await first.get(INVOICES)).status_code == 200
        assert (await second.get(INVOICES)).status_code == 200

        before = list(calls)
        assert (await first.post(LOGOUT)).status_code == 403
        assert (await first.post(LOGOUT, headers={
            **REQUEST_HEADERS, "Origin": "https://unrelated.example.test",
        })).status_code == 403
        assert (await first.get(INVOICES)).status_code == 200

        response = await first.post(LOGOUT, headers=REQUEST_HEADERS)
        assert response.status_code == 204
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert "im_session" not in first.cookies
        assert calls == before
        assert (await first.get(INVOICES, headers=cookie(old_token))).status_code == 401
        assert (await second.get(INVOICES)).status_code == 200

        assert_result(await sign_in(first, issue, groups=["/readers"]), SUCCESS)
        fresh_token = first.cookies["im_session"]
        assert fresh_token != second_token
        user_id = (await second.get("/api/auth/state")).json()["user"]["id"]
        target_sessions = select(UserSession.token_hash).where(UserSession.user_id == user_id)
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url=first.base_url,
                               headers=REQUEST_HEADERS) as admin:
            login = await admin.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
            assert login.status_code == 200
            async with sessions() as db:
                active = (await db.scalars(target_sessions)).all()
                assert len(active) == 2
                assert set(active) == {token_hash(fresh_token), token_hash(second_token)}
            assert (await first.get(INVOICES)).status_code == 200
            assert (await second.get(INVOICES)).status_code == 200

            suspension = await admin.patch(f"/api/users/{user_id}", json={"role": "viewer", "is_active": False})
            assert suspension.status_code == 200
            assert suspension.json()["is_active"] is False
            assert (await first.get(INVOICES)).status_code == 401
            assert (await second.get(INVOICES)).status_code == 401
            async with sessions() as db:
                assert (await db.scalars(target_sessions)).all() == []
            assert (await admin.get(INVOICES)).status_code == 200
        assert_result(await sign_in(second, issue, groups=["/readers"]), FAILURE)


async def test_closed_oidc_sessions_stay_revoked_after_reopening(flow, monkeypatch):
    client, sessions, _, _, issue = flow
    login = await client.post("/api/auth/login", headers=REQUEST_HEADERS,
                              json={"username": "admin", "password": PASSWORD})
    assert login.status_code == 200
    local_token = login.cookies["im_session"]
    signed_in = await sign_in(client, issue)
    assert_result(signed_in, SUCCESS)
    external_token = signed_in.cookies["im_session"]
    provider_metadata = main.app.state.oidc_provider.server_metadata
    metadata = {key: provider_metadata[key] for key in ("issuer", *ENDPOINTS)}

    monkeypatch.setenv("OIDC_ENABLED", "false")
    get_settings.cache_clear()
    await main.startup()
    assert (await client.get(INVOICES, headers=cookie(external_token))).status_code == 401
    assert (await client.get(INVOICES, headers=cookie(local_token))).status_code == 200
    async with sessions() as db:
        assert (await db.scalars(select(UserSession.token_hash))).all() == [token_hash(local_token)]

    monkeypatch.setenv("OIDC_ENABLED", "true")
    monkeypatch.setattr(main, "fetch_discovery", AsyncMock(return_value=metadata))
    get_settings.cache_clear()
    await main.startup()
    assert (await client.get(INVOICES, headers=cookie(external_token))).status_code == 401
    assert (await client.get(INVOICES, headers=cookie(local_token))).status_code == 200
    assert_result(await sign_in(client, issue), SUCCESS)
    assert (await client.get(INVOICES)).status_code == 200
    assert (await client.get(INVOICES, headers=cookie(external_token))).status_code == 401


async def test_callback_without_login_attempt_preserves_existing_session(flow):
    client, sessions, calls, _, issue = flow
    signed_in = await sign_in(client, issue)
    assert_result(signed_in, SUCCESS)
    token = signed_in.cookies["im_session"]

    before = list(calls)
    reply = await client.get(CALLBACK, params={"sub": "synthetic-user"})
    assert_result(reply, FAILURE)
    assert calls == before
    assert client.cookies["im_session"] == token
    assert (await client.get(INVOICES)).status_code == 200
    async with sessions() as db:
        assert (await db.scalars(select(UserSession.token_hash))).all() == [token_hash(token)]
