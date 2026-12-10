"""Step 3 account, session, and upgrade invariants on PostgreSQL."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app import cli, main
from app.config import get_settings
from app.database import init_db
from app.models.user import AuthState, User, UserSession
from app.routers import oidc, users
from app.services import auth_service
from test_auth_postgres import PASSWORD, REQUEST_HEADERS, cookie, env, seed_session, token_hash, wait_blocked
from test_oidc_callback import (
    CALLBACK, FAILURE, ISSUER, SUCCESS, assert_attempt, assert_result, callback_params, flow, signing_keys, start,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]


async def sign_in(client, issue, **claims):
    _, attempt = await start(client)
    issue(attempt["nonce"], **claims)
    return await client.get(CALLBACK, params=callback_params(attempt))


async def local_account(sessions, username="alice", role="viewer"):
    async with sessions() as db:
        return await seed_session(db, username, role)


@pytest.mark.parametrize("email_verified", [False, "true", None, True])
async def test_collision_preserves_local_credentials_role_and_session(flow, email_verified):
    client, sessions, _, _, issue = flow
    async with sessions() as db:
        admin = await db.scalar(select(User).where(User.username == "admin"))
        local_id = admin.id
        original = admin.password_hash
    response = await client.post("/api/auth/login", headers=REQUEST_HEADERS,
                                 json={"username": "admin", "password": PASSWORD})
    local_token = response.cookies["im_session"]
    claims = {"preferred_username": "admin", "email": "admin@example.test", "groups": ["/readers"]}
    if email_verified is not None:
        claims["email_verified"] = email_verified
    reply = await sign_in(client, issue, **claims)
    assert_result(reply, SUCCESS)
    assert (await client.get("/api/auth/state")).json()["user"]["role"] == "viewer"
    assert (await client.get("/api/users", headers=cookie(local_token))).status_code == 200

    async with sessions() as db:
        external = await db.scalar(select(User).where(User.oidc_issuer == ISSUER))
        assert (external.username, external.password_hash, external.display_name) == (None, None, "admin")
        assert external.email_ref == ("admin@example.test" if email_verified is True else None)
        assert (external.oidc_subject, external.role) == ("synthetic-user", "viewer")
        local = await db.get(User, local_id)
        assert (local.username, local.password_hash, local.role, local.oidc_issuer) == ("admin", original, "admin", None)
        assert await db.scalar(select(UserSession.user_id).where(
            UserSession.token_hash == token_hash(local_token),
        )) == local_id


async def test_existing_identity_refreshes_profile_without_binding_another_issuer(flow):
    client, sessions, _, _, issue = flow
    async with sessions.begin() as db:
        db.add(User(oidc_issuer="https://old-idp.test", oidc_subject="synthetic-user", role="admin"))
    first = await sign_in(client, issue, email_verified=True, email="previous@example.test", name="First")
    second = await sign_in(client, issue, email_verified=False, email="ignored@example.test", name="Updated")
    assert_result(first, SUCCESS)
    assert_result(second, SUCCESS)
    async with sessions() as db:
        rows = (await db.scalars(select(User).where(User.oidc_subject == "synthetic-user"))).all()
        by_issuer = {user.oidc_issuer: user for user in rows}
        assert len(rows) == 2
        assert by_issuer[ISSUER].display_name == "Updated"
        assert by_issuer[ISSUER].email_ref is None
        assert by_issuer["https://old-idp.test"].display_name is None
        assert set((await db.scalars(select(UserSession.user_id))).all()) == {by_issuer[ISSUER].id}


@pytest.mark.parametrize("groups", [None, "/admins", ["/admins", 1], {"group": "/admins"}, ["/admins "], ["/Admins"]])
async def test_verified_group_loss_revokes_only_the_bound_identity(flow, groups):
    client, sessions, _, _, issue = flow
    first = await sign_in(client, issue, groups=["/readers", "/writers", "/admins"])
    assert_result(first, SUCCESS)
    original = first.cookies["im_session"]
    unrelated = await sign_in(client, issue, sub="other", groups=["/writers"])
    assert_result(unrelated, SUCCESS)
    _, denied_attempt = await start(client)
    issue(denied_attempt["nonce"], sub="not-admitted", groups=groups)
    assert_result(await client.get(CALLBACK, params=callback_params(denied_attempt)), FAILURE)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url=client.base_url,
                           headers=REQUEST_HEADERS) as old_client:
        assert (await old_client.get("/api/users", headers=cookie(original))).status_code == 200
        demoted = await sign_in(client, issue, groups=["/readers"])
        assert_result(demoted, SUCCESS)
        assert (await old_client.post("/api/invoices/upload", headers=cookie(original))).status_code == 403
        assert (await old_client.get("/api/invoices", headers=cookie(original))).status_code == 200
        forged = await sign_in(client, issue, invalid_signature=True, groups=groups)
        assert_result(forged, FAILURE)
        assert (await old_client.get("/api/invoices", headers=cookie(original))).status_code == 200
        _, attempt = await start(client)
        # Removing the fixture default simulates a token with no groups claim.
        issue(attempt["nonce"], **({"omit_groups": True} if groups is None else {"groups": groups}))
        assert_result(await client.get(CALLBACK, params=callback_params(attempt)), FAILURE)
        for response in (first, demoted):
            assert (await old_client.get("/api/invoices", headers=cookie(response.cookies["im_session"]))).status_code == 401
        assert (await old_client.get("/api/invoices", headers=cookie(unrelated.cookies["im_session"]))).status_code == 200
        assert (await old_client.get("/api/auth/state", headers=cookie(
            unrelated.cookies["im_session"],
        ))).json()["user"]["role"] == "bookkeeper"
    async with sessions() as db:
        assert await db.scalar(select(User.id).where(User.oidc_subject == "not-admitted")) is None
        bound = await db.scalar(select(User).where(User.oidc_subject == "synthetic-user"))
        assert bound.is_active and bound.role == "viewer"


async def test_session_absolute_expiry_and_unchanged_deadline(flow, monkeypatch):
    client, sessions, _, _, issue = flow
    issued_at = datetime.now(timezone.utc)
    clock = issued_at

    class Clock:
        @staticmethod
        def now(tz):
            return clock

    monkeypatch.setattr(auth_service, "datetime", Clock)
    monkeypatch.setattr(auth_service, "func", SimpleNamespace(clock_timestamp=lambda: clock))
    response = await sign_in(client, issue, groups=["/readers"])
    assert_result(response, SUCCESS)
    assert "Max-Age=43200" in response.headers["set-cookie"]
    expected = issued_at + timedelta(hours=12)
    for clock in (issued_at, expected - timedelta(hours=1), expected - timedelta(microseconds=1)):
        assert (await client.get("/api/invoices")).status_code == 200
        denied = await client.post("/api/invoices/upload", headers=REQUEST_HEADERS)
        assert denied.status_code == 403
        async with sessions() as db:
            assert await db.scalar(select(UserSession.expires_at)) == expected
    clock = expected
    assert (await client.get("/api/invoices")).status_code == 401


async def test_disable_rejects_on_request_and_purges_only_oidc_on_startup(flow, monkeypatch):
    client, sessions, _, _, issue = flow
    _, local_token = await local_account(sessions)
    response = await sign_in(client, issue)
    external_token = response.cookies["im_session"]
    _, attempt = await start(client)
    monkeypatch.setenv("OIDC_ENABLED", "false")
    get_settings.cache_clear()
    assert (await client.get("/api/invoices", headers=cookie(external_token))).status_code == 401
    assert (await client.get("/api/invoices", headers=cookie(local_token))).status_code == 200
    async with sessions() as db:
        assert await db.scalar(select(func.count(UserSession.id))) == 2
    await main.startup()
    await assert_attempt(sessions, attempt, False)
    async with sessions() as db:
        assert (await db.scalars(select(UserSession.token_hash))).all() == [token_hash(local_token)]
    assert (await client.get("/api/invoices", headers=cookie(local_token))).status_code == 200


async def test_callback_in_flight_when_disabled_cannot_issue(flow, monkeypatch):
    client, sessions, _, provider, issue = flow
    _, attempt = await start(client)
    issue(attempt["nonce"])
    provider.update(token_started=asyncio.Event(), finish_token=asyncio.Event())
    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(client.get(CALLBACK, params=callback_params(attempt)))
        try:
            await asyncio.wait_for(provider["token_started"].wait(), timeout=5)
            monkeypatch.setenv("OIDC_ENABLED", "false")
            get_settings.cache_clear()
            await main.startup()
        finally:
            provider["finish_token"].set()
    assert_result(pending.result(), FAILURE)
    async with sessions() as db:
        assert await db.scalar(select(User.id).where(User.oidc_issuer.is_not(None))) is None
        assert await db.scalar(select(func.count(UserSession.id))) == 0


async def test_local_governance_and_emergency_recovery_boundaries(flow, monkeypatch):
    client, sessions, _, _, issue = flow
    local_id, local_token = await local_account(sessions, "alice")
    admin_id, local_admin_token = await local_account(sessions, "maintainer", "admin")
    signed = await sign_in(client, issue, preferred_username="external-admin")
    external_token = signed.cookies["im_session"]
    external_user = select(User.__table__).where(User.oidc_issuer == ISSUER)
    external_sessions = select(UserSession.__table__).where(UserSession.token_hash == token_hash(external_token))
    async with sessions() as db:
        external_before = (await db.execute(external_user)).one()
        external_id = external_before.id
        session_before = (await db.execute(external_sessions)).one()
        local_hash = (await db.get(User, local_id)).password_hash
    listed = await client.get("/api/users", headers=cookie(external_token))
    assert listed.status_code == 200
    account = next(user for user in listed.json() if user["id"] == external_id)
    assert account == {
        "id": external_id, "username": None, "display_name": "external-admin",
        "issuer_host": urlsplit(ISSUER).hostname, "subject_suffix": external_before.oidc_subject[-6:],
        "role": "admin", "is_active": True, "last_login_at": account["last_login_at"],
    }
    for method, path, payload in (
        ("POST", "/api/users", {"username": "backdoor", "role": "admin", "password": PASSWORD}),
        ("POST", "/api/users", {"username": "backdoor", "role": "viewer", "password": PASSWORD}),
        ("PATCH", f"/api/users/{local_id}", {"role": "admin", "is_active": True}),
        ("PATCH", f"/api/users/{local_id}", {"role": "viewer", "is_active": False}),
        ("PATCH", f"/api/users/{admin_id}", {"role": "viewer", "is_active": False}),
        ("POST", f"/api/users/{local_id}/password", {"password": "another-password"}),
        ("POST", f"/api/users/{external_id}/password", {"password": PASSWORD}),
        ("POST", "/api/auth/password", {"current_password": PASSWORD, "new_password": "another-password"}),
    ):
        response = await client.request(method, path, headers={**REQUEST_HEADERS, **cookie(external_token)}, json=payload)
        assert response.status_code == 403, (path, response.status_code)
    for token in (external_token, local_admin_token):
        response = await client.patch(f"/api/users/{external_id}", headers={**REQUEST_HEADERS, **cookie(token)},
                                      json={"role": "viewer", "is_active": False})
        assert response.status_code == 409
    monkeypatch.setattr(cli, "async_session_maker", sessions)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "another-password")
    local_admin_headers = {**REQUEST_HEADERS, **cookie(local_admin_token)}
    rejected = await client.post(f"/api/users/{external_id}/password", headers=local_admin_headers,
                                 json={"password": "another-password"})
    assert rejected.status_code == 409
    async with sessions() as db:
        local = await db.get(User, local_id)
        assert (local.password_hash, local.role, local.is_active) == (local_hash, "viewer", True)
        assert (await db.execute(external_user)).one() == external_before
        assert (await db.execute(external_sessions)).one() == session_before
        assert set((await db.scalars(select(UserSession.token_hash))).all()) == {
            token_hash(local_token), token_hash(local_admin_token), token_hash(external_token),
        }
        assert await db.scalar(select(User.id).where(User.username == "backdoor")) is None
    assert (await client.post(f"/api/users/{local_id}/password", headers=local_admin_headers,
                              json={"password": "another-password"})).status_code == 204
    assert (await client.patch(f"/api/users/{local_id}", headers=local_admin_headers,
                               json={"role": "bookkeeper", "is_active": True})).status_code == 200
    await cli.run("reset-admin", "alice")
    async with sessions() as db:
        local = await db.get(User, local_id)
        assert local.role == "admin" and await auth_service.verify_password("another-password", local.password_hash)
        assert await db.scalar(select(UserSession.id).where(UserSession.user_id == local_id)) is None


@pytest.mark.parametrize("existing_local", [False, True], ids=["create", "recover"])
async def test_reset_admin_uses_only_the_local_username_namespace(flow, monkeypatch, existing_local):
    client, sessions, _, _, issue = flow
    username = "ops-breakglass"
    password = "new-breakglass-password"
    if existing_local:
        local_id, local_token = await local_account(sessions, username)
        async with sessions.begin() as db:
            (await db.get(User, local_id)).is_active = False
    _, unrelated_token = await local_account(sessions, "unrelated")
    external_login = await sign_in(client, issue, preferred_username=username)
    assert_result(external_login, SUCCESS)
    external_token = external_login.cookies["im_session"]
    external_user = select(User.__table__).where(User.oidc_issuer == ISSUER)
    external_sessions = select(UserSession.__table__).where(UserSession.token_hash == token_hash(external_token))
    async with sessions() as db:
        external_before = (await db.execute(external_user)).one()
        session_before = (await db.execute(external_sessions)).one()

    monkeypatch.setattr(cli, "async_session_maker", sessions)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: password)
    await cli.run("reset-admin", username.upper())

    async with sessions() as db:
        local = (await db.scalars(select(User).where(User.username == username))).one()
        assert local.id != external_before.id
        assert local.oidc_issuer is None and local.oidc_subject is None
        assert (local.role, local.is_active) == ("admin", True)
        assert await auth_service.verify_password(password, local.password_hash)
        assert not await auth_service.verify_password(PASSWORD, local.password_hash)
        assert (await db.execute(external_user)).one() == external_before
        assert (await db.execute(external_sessions)).one() == session_before
        assert await db.scalar(select(UserSession.id).where(UserSession.user_id == local.id)) is None
        if existing_local:
            assert local.id == local_id
    if existing_local:
        assert (await client.get("/api/invoices", headers=cookie(local_token))).status_code == 401
    assert (await client.get("/api/invoices", headers=cookie(unrelated_token))).status_code == 200
    assert (await client.get("/api/users", headers=cookie(external_token))).status_code == 200


async def test_external_admin_does_not_satisfy_the_local_admin_invariant(flow):
    client, sessions, _, _, issue = flow
    assert_result(await sign_in(client, issue), SUCCESS)
    async with sessions() as db:
        local_id = await db.scalar(select(User.id).where(User.username == "admin"))
    assert (await client.post("/api/auth/login", headers=REQUEST_HEADERS,
                              json={"username": "admin", "password": PASSWORD})).status_code == 200
    reply = await client.patch(f"/api/users/{local_id}", headers=REQUEST_HEADERS,
                               json={"role": "viewer", "is_active": True})
    assert reply.status_code == 409
    assert (await client.get("/api/users")).status_code == 200
    async with sessions() as db:
        assert (await db.get(User, local_id)).role == "admin"


@pytest.mark.parametrize("stop_first", [True, False])
async def test_disable_and_callback_serialize_on_the_governance_lock(flow, env, monkeypatch, stop_first):
    client, sessions, _, _, issue = flow
    _, _, schema = env
    _, admin_token = await local_account(sessions, "maintainer", "admin")
    assert_result(await sign_in(client, issue), SUCCESS)
    async with sessions() as db:
        user_id = await db.scalar(select(User.id).where(User.oidc_issuer == ISSUER))
    _, attempt = await start(client)
    issue(attempt["nonce"])
    pending_entered, release = asyncio.Event(), asyncio.Event()

    async def pause(original, *args, **kwargs):
        result = await original(*args, **kwargs)
        pending_entered.set()
        await release.wait()
        return result

    async def stop():
        return await client.patch(f"/api/users/{user_id}", headers={**REQUEST_HEADERS, **cookie(admin_token)},
                                  json={"role": "admin", "is_active": False})

    async def complete():
        return await client.get(CALLBACK, params=callback_params(attempt))

    if stop_first:
        original = users.revoke_sessions
        monkeypatch.setattr(users, "revoke_sessions", lambda *args: pause(original, *args))
    else:
        original = oidc.stage_session
        monkeypatch.setattr(oidc, "stage_session", lambda *args: pause(original, *args))
    first, second = (stop, complete) if stop_first else (complete, stop)
    async with asyncio.TaskGroup() as tasks:
        first_task = tasks.create_task(first())
        try:
            await asyncio.wait_for(pending_entered.wait(), timeout=5)
            second_task = tasks.create_task(second())
            async with sessions() as db:
                await wait_blocked(db, schema, "FROM auth_state")
        finally:
            release.set()
    stopped, completed = ((first_task, second_task) if stop_first else (second_task, first_task))
    assert stopped.result().status_code == 200
    assert_result(completed.result(), FAILURE if stop_first else SUCCESS)
    async with sessions() as db:
        assert not (await db.get(User, user_id)).is_active
        assert await db.scalar(select(UserSession.id).where(UserSession.user_id == user_id)) is None


async def test_concurrent_first_logins_share_one_identity(flow, env, monkeypatch):
    client, sessions, _, _, issue = flow
    _, _, schema = env
    _, first = await start(client)
    _, second = await start(client)
    entered, release = asyncio.Event(), asyncio.Event()
    stage = oidc.stage_session

    async def pause_first(*args):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await stage(*args)

    monkeypatch.setattr(oidc, "stage_session", pause_first)
    async with asyncio.TaskGroup() as tasks:
        issue(first["nonce"])
        first_task = tasks.create_task(client.get(CALLBACK, params=callback_params(first)))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            issue(second["nonce"])
            second_task = tasks.create_task(client.get(CALLBACK, params=callback_params(second)))
            async with sessions() as db:
                await wait_blocked(db, schema, "FROM auth_state")
        finally:
            release.set()
    assert_result(first_task.result(), SUCCESS)
    assert_result(second_task.result(), SUCCESS)
    async with sessions() as db:
        ids = (await db.scalars(select(User.id).where(User.oidc_issuer == ISSUER))).all()
        assert len(ids) == 1
        assert (await db.scalars(select(UserSession.user_id))).all() == [ids[0], ids[0]]


async def restore_phase_one_schema(sessions):
    # Revert only the Step 3 DDL on the test schema to exercise the real startup upgrade.
    async with sessions.begin() as db:
        await db.execute(text("""
            ALTER TABLE users DROP CONSTRAINT user_identity, DROP COLUMN oidc_issuer,
                DROP COLUMN oidc_subject, DROP COLUMN display_name, DROP COLUMN email_ref,
                ALTER COLUMN username SET NOT NULL, ALTER COLUMN password_hash SET NOT NULL
        """))


async def test_postgres_in_place_upgrade_twice_preserves_local_rows_and_enforces_identity(env):
    client, sessions, _ = env
    async with sessions() as db:
        db.add(AuthState(id=1))
        user_id, token = await seed_session(db, "admin", "admin")
    await restore_phase_one_schema(sessions)
    await main.startup()
    await main.startup()
    response = await client.get("/api/auth/state", headers=cookie(token))
    assert response.json()["user"] == {"id": user_id, "username": "admin", "role": "admin"}
    async with sessions.begin() as db:
        db.add_all([
            User(oidc_issuer=ISSUER, oidc_subject="same", role="viewer"),
            User(oidc_issuer="https://other.example.test", oidc_subject="same", role="viewer"),
        ])
    for invalid in (
        User(role="admin"),
        User(role="admin", username="incomplete"),
        User(role="admin", oidc_issuer=ISSUER),
        User(role="admin", oidc_issuer=ISSUER, oidc_subject="mixed", username="mixed", password_hash="bad"),
        User(role="admin", oidc_issuer=ISSUER, oidc_subject="same"),
        User(role="admin", username="admin", password_hash="duplicate"),
    ):
        with pytest.raises(IntegrityError):
            async with sessions.begin() as db:
                db.add(invalid)


async def test_failed_upgrade_rolls_back_the_other_columns_and_nullability(env):
    _, sessions, schema = env
    await local_account(sessions)
    await restore_phase_one_schema(sessions)
    async with sessions.begin() as db:
        await db.execute(text("ALTER TABLE users ADD COLUMN oidc_issuer TEXT"))
        await db.execute(text("UPDATE users SET oidc_issuer = 'invalid partial identity'"))
    with pytest.raises(IntegrityError, match="user_identity"):
        await init_db(sessions.kw["bind"])
    async with sessions() as db:
        fields = dict((await db.execute(text("""
            SELECT column_name, is_nullable FROM information_schema.columns
            WHERE table_schema = :schema AND table_name = 'users'
        """), {"schema": schema})).all())
        assert fields["username"] == fields["password_hash"] == "NO"
        assert "oidc_issuer" in fields and "oidc_subject" not in fields and "email_ref" not in fields
        assert await db.scalar(text("SELECT oidc_issuer FROM users")) == "invalid partial identity"
