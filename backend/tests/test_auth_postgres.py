"""Integration tests against the project's PostgreSQL runtime.

Set AUTH_TEST_DATABASE_URL to an isolated test database. Each case creates its
own schema and uses independent connections, including for blocked requests.
"""

import asyncio
import hashlib
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cli import bootstrap_admin, reset_admin
from app.config import get_settings
from app.database import get_db, init_db
from app.main import app, startup
from app.models.audit_log import AuditLog
from app.models.user import AuthState, User, UserSession
from app.rate_limit import limiter
from app.services.auth_service import hash_password, requires

pytestmark = pytest.mark.asyncio

ORIGIN = "https://invoice.test"
REQUEST_HEADERS = {"X-Requested-With": "invoice-manager"}
PASSWORD = "test-password-one"
UPDATED_PASSWORD = "test-password-two"


@pytest_asyncio.fixture
async def env(monkeypatch):
    url = os.getenv("AUTH_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set AUTH_TEST_DATABASE_URL for PostgreSQL integration tests")
    schema = f"auth_test_{uuid4().hex}"
    control = create_async_engine(url)
    async with control.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        url,
        isolation_level="READ COMMITTED",
        connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override_db():
        async with sessions() as db:
            yield db

    async def initialize():
        await init_db(engine)

    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    get_settings.cache_clear()
    monkeypatch.setattr("app.main.init_db", initialize)
    monkeypatch.setattr("app.main.async_session_maker", sessions)
    monkeypatch.setattr(app.state, "login_on_startup", False)
    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setattr(limiter, "enabled", False)
    await startup()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN, headers=REQUEST_HEADERS
        ) as client:
            yield client, sessions, schema
    finally:
        get_settings.cache_clear()
        await engine.dispose()
        async with control.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await control.dispose()


async def init_admin(sessions):
    async with sessions() as db:
        await bootstrap_admin(db, "admin", await hash_password(PASSWORD))


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


async def seed_session(db, username, role, *, expires_at=None):
    user = User(username=username, role=role, password_hash=await hash_password(PASSWORD))
    db.add(user)
    await db.flush()
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    db.add(UserSession(
        user_id=user.id, token_hash=token_hash(token), created_at=now,
        expires_at=expires_at or now + timedelta(days=7),
    ))
    await db.commit()
    return user.id, token


def cookie(token):
    return {"Cookie": f"im_session={token}"} if token else {}


async def wait_blocked(db, schema, query_fragment, *, count=1):
    for _ in range(200):
        rows = await db.scalars(text("""
            SELECT pid FROM pg_stat_activity
            WHERE application_name = :schema AND query LIKE :pattern
            AND cardinality(pg_blocking_pids(pid)) > 0
        """), {"schema": schema, "pattern": f"%{query_fragment}%"})
        blocked = rows.all()
        # pg_stat_activity information is cached for a transaction.
        await db.execute(text("SELECT pg_stat_clear_snapshot()"))
        if len(blocked) >= count:
            return
        await asyncio.sleep(0.025)
    pytest.fail(f"Expected {count} PostgreSQL lock waits on {query_fragment}")


async def test_activation_compatibility_and_sessions(env, monkeypatch):
    client, sessions, _ = env
    preflight = {"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"}
    assert (await client.get("/api/invoices")).status_code == 200
    assert (await client.options("/api/invoices", headers=preflight)).headers["access-control-allow-credentials"] == "true"
    login_body = {"username": "ADMIN", "password": PASSWORD}
    assert (await client.post("/api/auth/login", json=login_body)).status_code == 409
    assert (await client.post("/api/users", json={**login_body, "role": "admin"})).status_code == 409
    async with sessions() as db:
        assert await db.scalar(select(func.count(User.id))) == 0
        assert await db.scalar(select(func.count(AuthState.id))) == 0
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://invoice.test")
    get_settings.cache_clear()
    async with sessions() as db:
        with pytest.raises(ValueError, match="PUBLIC_BASE_URL"):
            await bootstrap_admin(db, "admin", await hash_password(PASSWORD))
    monkeypatch.setenv("PUBLIC_BASE_URL", ORIGIN)
    get_settings.cache_clear()
    await init_admin(sessions)
    await startup()
    assert "access-control-allow-credentials" not in (await client.options("/api/invoices", headers=preflight)).headers
    assert (await client.get("/api/health")).status_code == 200
    assert (await client.get("/docs")).status_code == 200
    response = await client.get("/api/invoices")
    assert response.status_code == 401 and response.headers["x-auth-required"] == "session"
    for headers in (
        {"X-Requested-With": ""},
        {"Origin": ORIGIN + ":444"},
        {"Origin": "https://another.test"},
    ):
        assert (await client.post("/api/auth/login", json=login_body, headers=headers)).status_code == 403
    wrong = await client.post("/api/auth/login", json={**login_body, "password": "incorrect"})
    unknown = await client.post("/api/auth/login", json={**login_body, "username": "unknown"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert "x-auth-required" not in wrong.headers
    response = await client.post("/api/auth/login", json=login_body, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    assert response.json() == {"id": response.json()["id"], "username": "admin", "role": "admin"}
    cookie_header = response.headers["set-cookie"]
    assert all(attr in cookie_header for attr in ("Secure", "HttpOnly", "SameSite=lax", "Path=/", "Max-Age=604800"))
    token = client.cookies["im_session"]
    invalid = await client.post("/api/auth/password", json={"current_password": {"unsafe": PASSWORD}})
    assert invalid.status_code == 422 and PASSWORD not in invalid.text
    async with sessions() as db:
        assert (await db.scalars(select(UserSession.token_hash))).all() == [token_hash(token)]
        await db.execute(update(UserSession).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await db.commit()
    response = await client.get("/api/invoices")
    assert response.status_code == 401 and response.headers["x-auth-required"] == "session"
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://invoice.test")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="PUBLIC_BASE_URL"):
        await startup()


READ = {
    "/api/invoices", "/api/invoices/statistics", "/api/invoices/{invoice_id}",
    "/api/invoices/{invoice_id}/file", "/api/invoices/export/csv", "/api/invoices/export/excel",
    "/api/reimbursement-sets", "/api/reimbursement-sets/{set_id}",
    "/api/reimbursement-sets/{set_id}/export/excel", "/api/reimbursement-sets/{set_id}/export/pdf",
    "/api/reimbursement-sets/{set_id}/export/zip", "/api/settings/llm/status", "/api/settings/models",
}
ADMIN = {
    ("GET", "/api/ingestion"), ("POST", "/api/ingestion"),
    ("GET", "/api/ingestion/{token}"), ("POST", "/api/ingestion/{token}/confirm"),
    ("POST", "/api/ingestion/{token}/control"),
    ("GET", "/api/ingestion/{token}/items/{item_id}"), ("POST", "/api/ingestion/{token}/items/{item_id}"),
    ("POST", "/api/invoices/demo-seed"), ("DELETE", "/api/invoices/demo-seed"),
    ("POST", "/api/settings/llm/configure"), ("POST", "/api/settings/llm/disable"),
    ("POST", "/api/settings/llm/test"), ("POST", "/api/settings/llm/test-config"),
    ("GET", "/api/users"), ("POST", "/api/users"), ("PATCH", "/api/users/{user_id}"),
    ("POST", "/api/users/{user_id}/password"),
}
WRITE = {
    ("POST", "/api/invoices/upload"), ("PUT", "/api/invoices/{invoice_id}"),
    ("PATCH", "/api/invoices/{invoice_id}"), ("DELETE", "/api/invoices/{invoice_id}"),
    ("POST", "/api/invoices/batch-update"), ("POST", "/api/invoices/batch-delete"),
    ("POST", "/api/invoices/batch-reprocess"), ("POST", "/api/invoices/{invoice_id}/process"),
    ("POST", "/api/invoices/{invoice_id}/diffs/{diff_id}/resolve"),
    ("POST", "/api/invoices/{invoice_id}/confirm"),
    ("POST", "/api/reimbursement-sets"), ("PATCH", "/api/reimbursement-sets/{set_id}"),
    ("DELETE", "/api/reimbursement-sets/{set_id}"), ("POST", "/api/reimbursement-sets/{set_id}/items"),
    ("DELETE", "/api/reimbursement-sets/{set_id}/items/{invoice_id}"),
    ("PUT", "/api/reimbursement-sets/{set_id}/items/order"),
}
PUBLIC = {
    ("GET", "/api/health"), ("GET", "/api/auth/state"), ("POST", "/api/auth/login"),
    ("GET", "/api/auth/oidc/login"), ("GET", "/api/auth/oidc/callback"),
}
SELF = {("POST", "/api/auth/logout"), ("POST", "/api/auth/password")}


async def test_route_inventory_and_authorization_matrix(env, monkeypatch):
    client, sessions, _ = env
    monkeypatch.setattr(get_settings(), "history_enabled", True)
    routes = {
        (method, route.path): route for route in app.routes if isinstance(route, APIRoute)
        and route.path.startswith("/api/") for method in route.methods
    }
    assert set(routes) == {("GET", path) for path in READ} | ADMIN | WRITE | PUBLIC | SELF
    for route in app.routes:
        if route not in routes.values():
            assert route.path in {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/", "/assets", "/{full_path:path}"}
    async with sessions() as db:
        db.add(AuthState(id=1))
        users = {"anonymous": None}
        for role in ("viewer", "bookkeeper", "admin"):
            _, users[role] = await seed_session(db, role, role)

    # Keep routing and real dependencies. Stop at the authorization boundary,
    # where payload and response validation would otherwise obscure allowed cases.
    for key, route in routes.items():
        assert hasattr(route.endpoint, "auth_policy")
        if key not in PUBLIC:
            monkeypatch.setattr(route.dependant, "body_params", [])
            monkeypatch.setattr(
                route.dependant, "call", authorization_reached,
            )
    # Set login payload so the anonymous allowed case can be distinguished from validation.
    public_status = {
        ("GET", "/api/health"): 200,
        ("GET", "/api/auth/state"): 200,
        ("POST", "/api/auth/login"): 401,  # invalid credentials, no session-required marker
        ("GET", "/api/auth/oidc/login"): 404,
        ("GET", "/api/auth/oidc/callback"): 404,
    }
    for key in routes:
        method, path = key
        for role, token in users.items():
            if key in PUBLIC:
                expected = public_status[key]
            elif role == "anonymous":
                expected = 401
            elif key in ADMIN and role != "admin" or key in WRITE and role == "viewer":
                expected = 403
            else:
                expected = 418
            actual = await client.request(
                method, re.sub(r"\{\w+\}", "1", path), headers=cookie(token),
                params={"status": "review", "action": "pause" if path.endswith("control") else "retry"}
                if path.startswith("/api/ingestion") else None,
                json={"username": "missing", "password": PASSWORD} if path.endswith("/login") else None,
            )
            assert actual.status_code == expected, (key, role, actual.text)
            assert ("x-auth-required" in actual.headers) == (expected == 401 and key not in PUBLIC)

    endpoint = routes[("GET", "/api/invoices")].endpoint
    monkeypatch.delattr(endpoint, "auth_policy")
    assert (await client.get("/api/invoices", headers=cookie(users["admin"]))).status_code == 403


async def authorization_reached(**kwargs):
    raise HTTPException(418, "Reached authorized endpoint")


async def test_governance_checks_session_after_actor_lock(env, monkeypatch):
    client, sessions, schema = env
    async with sessions() as db:
        db.add(AuthState(id=1))
        actor_id, old_token = await seed_session(db, "admin", "admin")
        _, current_token = await seed_session(db, "current", "viewer")
        target_id, _ = await seed_session(db, "target", "viewer")
        await db.execute(update(UserSession).where(UserSession.token_hash == token_hash(current_token)).values(user_id=actor_id))
        await db.commit()

    from app.routers import auth

    ready, release = asyncio.Event(), asyncio.Event()
    actual_revoke = auth.revoke_sessions

    async def pause_change_password(*args, **kwargs):
        await actual_revoke(*args, **kwargs)
        ready.set()
        await release.wait()

    async def patch():
        return await client.patch(
            f"/api/users/{target_id}", json={"role": "admin", "is_active": True}, headers=cookie(old_token)
        )

    # Pause the real self-password change after it deletes the session, before commit.
    monkeypatch.setattr(auth, "revoke_sessions", pause_change_password)
    change = asyncio.create_task(client.post("/api/auth/password", headers=cookie(current_token), json={
        "current_password": PASSWORD, "new_password": UPDATED_PASSWORD,
    }))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        pending = asyncio.create_task(patch())
        try:
            async with sessions() as observer:
                await wait_blocked(observer, schema, "WHERE users.id =")
                with pytest.raises(DBAPIError, match="could not obtain lock"):
                    await observer.execute(text("SELECT id FROM auth_state FOR UPDATE NOWAIT"))
        finally:
            release.set()
            changed, rejected = await asyncio.wait_for(asyncio.gather(change, pending), 5)
    finally:
        release.set()
    assert changed.status_code == 204
    assert rejected.status_code == 401 and rejected.headers["x-auth-required"] == "session"
    async with sessions() as db:
        assert (await db.get(User, target_id)).role == "viewer"
        assert await db.scalar(select(UserSession.id).where(UserSession.token_hash == token_hash(current_token)))


async def test_governance_checks_expiry_after_actor_lock(env):
    client, sessions, schema = env
    async with sessions() as db:
        db.add(AuthState(id=1))
        actor_id, token = await seed_session(db, "admin", "admin")
        target_id, _ = await seed_session(db, "target", "viewer")
        expires = datetime.now(timezone.utc) + timedelta(seconds=2)
        await db.execute(update(UserSession).where(UserSession.token_hash == token_hash(token)).values(expires_at=expires))
        await db.commit()

    async with sessions() as blocker:
        await blocker.execute(select(User.id).where(User.id == actor_id).with_for_update())
        pending = asyncio.create_task(client.patch(
            f"/api/users/{target_id}", json={"role": "admin", "is_active": True}, headers=cookie(token)
        ))
        try:
            async with sessions() as observer:
                await wait_blocked(observer, schema, "WHERE users.id =")
                still_valid = await observer.scalar(select(func.clock_timestamp() < expires))
                assert still_valid
                with pytest.raises(DBAPIError, match="could not obtain lock"):
                    await observer.execute(text("SELECT id FROM auth_state FOR UPDATE NOWAIT"))
            delay = (expires - datetime.now(timezone.utc)).total_seconds()
            await asyncio.sleep(max(0, delay) + 0.1)
        finally:
            await blocker.rollback()
            rejected = await asyncio.wait_for(pending, 5)
    assert rejected.status_code == 401 and rejected.headers["x-auth-required"] == "session"
    async with sessions() as db:
        assert (await db.get(User, target_id)).role == "viewer"


async def test_bootstrap_and_competing_admins(env):
    client, sessions, _ = env
    encoded = await hash_password(PASSWORD)

    async def bootstrap(username):
        async with sessions() as db:
            return await bootstrap_admin(db, username, encoded)

    outcomes = await asyncio.gather(bootstrap("first"), bootstrap("second"), return_exceptions=True)
    assert sum(result is None for result in outcomes) == 1
    assert [result.status_code for result in outcomes if isinstance(result, HTTPException)] == [409]
    async with sessions() as db:
        assert await db.scalar(select(func.count(User.id))) == 1
        first = await db.scalar(select(User.username))
        await reset_admin(db, "other", encoded)
        other_id = await db.scalar(select(User.id).where(User.username == "other"))

    async def sign_in(username):
        response = await client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert response.status_code == 200
        token = response.cookies["im_session"]
        client.cookies.clear()
        return response.json()["id"], token

    first_id, first_token = await sign_in(first)
    _, other_token = await sign_in("other")
    outcomes = await asyncio.gather(
        client.patch(f"/api/users/{other_id}", headers=cookie(first_token), json={"role": "viewer", "is_active": True}),
        client.patch(f"/api/users/{first_id}", headers=cookie(other_token), json={"role": "viewer", "is_active": True}),
    )
    assert sorted(result.status_code for result in outcomes) == [200, 403]
    async with sessions() as db:
        assert await db.scalar(select(func.count(User.id)).where(User.role == "admin", User.is_active)) == 1
        admin = await db.scalar(select(User.id).where(User.role == "admin"))
        actor = str(admin)
        assert (await db.scalars(select(AuditLog.user_id).where(
            AuditLog.entity_type == "user", AuditLog.action == "update"
        ))).all() == [actor]
    admin_token = first_token if admin == first_id else other_token
    assert (await client.patch(f"/api/users/{admin}", headers=cookie(admin_token),
        json={"role": "viewer", "is_active": False})).status_code == 409

async def test_engine_status_and_token_compatibility(env, monkeypatch, tmp_path):
    client, sessions, _ = env
    from app.routers import settings as settings_router

    synthetic_url = "https://login:synthetic-url-secret@engine.test/v1?key=synthetic-query-secret"
    legacy_token = "synthetic-config-token"
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", synthetic_url)
    monkeypatch.setenv("OPENAI_COMPATIBLE_MODEL", "synthetic-model")
    monkeypatch.setenv("LLM_SUPPORTS_VISION", "")
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_CONFIG_TOKEN", legacy_token)
    monkeypatch.setenv("INVOICE_ENV_FILE", str(tmp_path / "llm.env"))
    get_settings.cache_clear()
    monkeypatch.setattr(settings_router, "get_llm_service", lambda: FakeEngine())

    legacy = await client.get("/api/settings/llm/status")
    assert legacy.json()["active_base_url"] == synthetic_url
    paths = ("configure", "disable", "test-config")
    for endpoint in paths:
        denied = await client.post(f"/api/settings/llm/{endpoint}", json={"provider": "no-such-provider"})
        assert denied.status_code == 401 and "x-auth-required" not in denied.headers
    assert (await client.post("/api/settings/llm/test")).status_code == 400

    async with sessions() as db:
        db.add(AuthState(id=1))
        admin_id, admin = await seed_session(db, "admin", "admin")
        _, viewer = await seed_session(db, "viewer", "viewer")
        _, bookkeeper = await seed_session(db, "bookkeeper", "bookkeeper")
    for token in (viewer, bookkeeper):
        status = await client.get("/api/settings/llm/status", headers=cookie(token))
        assert status.status_code == 200
        assert status.json()["active_model"] == legacy.json()["active_model"]
        assert status.json()["active_provider"] == "openai_compatible"
        assert "active_base_url" not in status.json()
        assert all("base_url" not in provider for provider in status.json()["available_providers"])
        assert all("base_url" not in preset for preset in status.json()["presets"])
        assert "synthetic-url-secret" not in status.text and "synthetic-query-secret" not in status.text
    assert (await client.get("/api/settings/llm/status", headers=cookie(admin))).json() == legacy.json()
    for endpoint in paths:
        url = f"/api/settings/llm/{endpoint}"
        assert (await client.post(url, headers={"X-LLM-Config-Token": legacy_token},
            json={"provider": "no-such-provider"})).headers["x-auth-required"] == "session"
        denied = await client.post(url, headers=cookie(admin), json={"provider": "no-such-provider"})
        assert denied.status_code == 401 and "x-auth-required" not in denied.headers
    assert (await client.post("/api/settings/llm/test", headers=cookie(admin))).status_code == 400
    token_headers = {**cookie(admin), "X-LLM-Config-Token": legacy_token}
    assert (await client.post("/api/settings/llm/configure", headers=token_headers, json={
        "provider": "openai_compatible", "api_key": "new-synthetic-api-key",
        "base_url": synthetic_url, "model": "synthetic-model",
    })).status_code == 200
    assert (await client.post("/api/settings/llm/disable", headers=token_headers)).status_code == 200
    async with sessions() as db:
        entries = (await db.scalars(select(AuditLog).where(AuditLog.entity_type == "llm_config"))).all()
        assert {entry.action for entry in entries} == {"configure", "disable"}
        assert all(entry.user_id == str(admin_id) for entry in entries)
        assert entries[0].new_value["base_url_host"] == "engine.test"
        assert "secret" not in str(entries[0].new_value)


class FakeEngine:
    is_available = False

    def get_configured_providers(self):
        return ["openai_compatible"]

    def supports_vision(self):
        return True


@pytest.mark.parametrize("login_first", [True, False])
async def test_disable_serializes_with_login(env, monkeypatch, login_first):
    client, sessions, schema = env
    from app.routers import auth, users

    async with sessions() as db:
        db.add(AuthState(id=1))
        _, admin_token = await seed_session(db, "admin", "admin")
        target, previous_token = await seed_session(db, "viewer", "viewer")

    ready, release = asyncio.Event(), asyncio.Event()
    module = auth if login_first else users
    name = "issue_session" if login_first else "revoke_sessions"
    actual = getattr(module, name)

    async def pause(*args, **kwargs):
        ready.set()
        await release.wait()
        return await actual(*args, **kwargs)

    monkeypatch.setattr(module, name, pause)

    async def sign_in():
        return await client.post("/api/auth/login", json={"username": "viewer", "password": PASSWORD})

    async def disable():
        return await client.patch(f"/api/users/{target}", headers=cookie(admin_token),
                                  json={"role": "viewer", "is_active": False})

    winner = asyncio.create_task(sign_in() if login_first else disable())
    try:
        await asyncio.wait_for(ready.wait(), 5)
        waiter = asyncio.create_task(disable() if login_first else sign_in())
        async with sessions() as observer:
            await wait_blocked(observer, schema, "FOR UPDATE")
    finally:
        release.set()
        first_result = await asyncio.wait_for(winner, 5)
    second_result = await asyncio.wait_for(waiter, 5)
    assert first_result.status_code == 200
    assert second_result.status_code == (200 if login_first else 401)
    async with sessions() as db:
        assert await db.scalar(select(func.count(UserSession.id)).where(UserSession.user_id == target)) == 0
    assert (await client.patch(f"/api/users/{target}", headers=cookie(admin_token),
                               json={"role": "viewer", "is_active": True})).status_code == 200
    assert (await client.get("/api/invoices", headers=cookie(previous_token))).status_code == 401
    if login_first:
        assert (await client.get("/api/invoices", headers=cookie(first_result.cookies["im_session"]))).status_code == 401


async def test_admin_reset_revokes_old_session_and_login_limit(env, monkeypatch):
    client, sessions, _ = env
    async with sessions() as db:
        db.add(AuthState(id=1))
        _, admin_token = await seed_session(db, "admin", "admin")
        actor_id, old_token = await seed_session(db, "otheradmin", "admin")
    assert (await client.post(f"/api/users/{actor_id}/password", headers=cookie(admin_token),
                              json={"password": UPDATED_PASSWORD})).status_code == 204
    assert (await client.post("/api/users", headers=cookie(old_token),
        json={"username": "blocked", "password": PASSWORD, "role": "viewer"})).status_code == 401
    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    try:
        for _ in range(5):
            assert (await client.post("/api/auth/login", json={
                "username": "otheradmin", "password": PASSWORD,
            })).status_code == 401
        assert (await client.post("/api/auth/login", json={
            "username": "otheradmin", "password": UPDATED_PASSWORD,
        })).status_code == 429
    finally:
        limiter.reset()

async def test_governance_finishes_before_waiting_self_password_change(env, monkeypatch):
    client, sessions, schema = env
    from app.routers import users

    async with sessions() as db:
        db.add(AuthState(id=1))
        _, admin_token = await seed_session(db, "admin", "admin")
        target_id, _ = await seed_session(db, "target", "viewer")

    ready, release = asyncio.Event(), asyncio.Event()
    load = users.load_user

    async def pause(*args):
        ready.set()
        await release.wait()
        return await load(*args)

    monkeypatch.setattr(users, "load_user", pause)
    governance = asyncio.create_task(client.patch(f"/api/users/{target_id}", headers=cookie(admin_token),
        json={"role": "bookkeeper", "is_active": True}))
    await asyncio.wait_for(ready.wait(), 5)
    password = asyncio.create_task(client.post("/api/auth/password", headers=cookie(admin_token),
        json={"current_password": PASSWORD, "new_password": UPDATED_PASSWORD}))
    try:
        async with sessions() as observer:
            await wait_blocked(observer, schema, "WHERE users.id =")
    finally:
        release.set()
        governed, changed = await asyncio.wait_for(asyncio.gather(governance, password), 5)
    assert governed.status_code == 200 and changed.status_code == 204
    async with sessions() as db:
        assert (await db.get(User, target_id)).role == "bookkeeper"
        events = (await db.scalars(select(AuditLog.action).order_by(AuditLog.id))).all()
        assert events == ["update", "change_password"]


async def test_waiting_governance_rejects_session_revoked_by_other_admin(env, monkeypatch):
    client, sessions, schema = env
    from app.routers import users

    async with sessions() as db:
        db.add(AuthState(id=1))
        _, first = await seed_session(db, "first", "admin")
        second_id, second = await seed_session(db, "second", "admin")
        target_id, _ = await seed_session(db, "target", "viewer")

    ready, release = asyncio.Event(), asyncio.Event()
    revoke = users.revoke_sessions

    async def pause(*args):
        await revoke(*args)
        ready.set()
        await release.wait()

    monkeypatch.setattr(users, "revoke_sessions", pause)
    recovery = asyncio.create_task(client.post(f"/api/users/{second_id}/password",
        headers=cookie(first), json={"password": UPDATED_PASSWORD}))
    await asyncio.wait_for(ready.wait(), 5)
    pending = asyncio.create_task(client.patch(f"/api/users/{target_id}", headers=cookie(second),
        json={"role": "bookkeeper", "is_active": True}))
    try:
        async with sessions() as observer:
            await wait_blocked(observer, schema, "FROM auth_state")
    finally:
        release.set()
        recovered, rejected = await asyncio.wait_for(asyncio.gather(recovery, pending), 5)
    assert recovered.status_code == 204
    assert rejected.status_code == 401 and rejected.headers["x-auth-required"] == "session"
    async with sessions() as db:
        assert (await db.get(User, target_id)).role == "viewer"


async def test_governance_entry_points_share_one_lock(env, monkeypatch):
    from contextlib import asynccontextmanager

    from app import cli
    from app.routers import users

    client, sessions, _ = env
    async with sessions() as db:
        db.add(AuthState(id=1))
        _, admin_token = await seed_session(db, "admin", "admin")

    calls = []
    governance = users.governance_tx

    @asynccontextmanager
    async def track(*args, **kwargs):
        calls.append("entered")
        async with governance(*args, **kwargs) as actor:
            yield actor

    monkeypatch.setattr(users, "governance_tx", track)
    monkeypatch.setattr(cli, "governance_tx", track)
    created = await client.post("/api/users", headers=cookie(admin_token),
        json={"username": "test-user", "role": "viewer", "password": PASSWORD})
    assert created.status_code == 201 and len(calls) == 1
    user_id = created.json()["id"]
    changed = await client.patch(f"/api/users/{user_id}", headers=cookie(admin_token),
        json={"role": "bookkeeper", "is_active": True})
    assert changed.status_code == 200 and len(calls) == 2
    reset = await client.post(f"/api/users/{user_id}/password", headers=cookie(admin_token),
        json={"password": UPDATED_PASSWORD})
    assert reset.status_code == 204 and len(calls) == 3
    async with sessions() as db:
        await cli.reset_admin(db, "recovered", await hash_password(PASSWORD))
    assert len(calls) == 4

@pytest.mark.parametrize("enabled", [False, True])
async def test_reimbursement_exports_start_with_their_own_snapshot(env, enabled):
    client, sessions, _ = env
    from app.models.invoice import Invoice

    # Seed against the normal application and exercise the committed exporter SQL
    # with both the legacy anonymous path and an authenticated read-only session.
    seeded = await client.post("/api/invoices/demo-seed")
    assert seeded.status_code == 200
    async with sessions() as db:
        invoice_id = await db.scalar(select(Invoice.id).where(Invoice.demo_fixture_id == "demo-yunsan-cloud"))
        assert invoice_id
    created = await client.post("/api/reimbursement-sets", json={"name": "Synthetic export", "invoice_ids": [invoice_id]})
    assert created.status_code == 201
    set_id = created.json()["id"]
    token = None
    if enabled:
        async with sessions() as db:
            db.add(AuthState(id=1))
            await seed_session(db, "admin", "admin")
            _, token = await seed_session(db, "viewer", "viewer")

    for format, signature in (("excel", b"PK"), ("pdf", b"%PDF-"), ("zip", b"PK")):
        response = await client.get(f"/api/reimbursement-sets/{set_id}/export/{format}", headers=cookie(token))
        assert response.status_code == 200
        assert response.content.startswith(signature)
