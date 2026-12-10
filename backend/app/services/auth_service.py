import hashlib
import hmac
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.database import get_db
from app.models.user import AuthState, User, UserSession

Role = Literal["viewer", "bookkeeper", "admin"]
Policy = Literal["anonymous", "viewer", "bookkeeper", "admin"]
ROLE_LEVEL = {"viewer": 1, "bookkeeper": 2, "admin": 3}
COOKIE_NAME = "im_session"
SESSION_LIFETIME = timedelta(days=7)
OIDC_SESSION_LIFETIME = timedelta(hours=12)
SCRYPT_PARAMS = {"n": 2**14, "r": 8, "p": 5}


def public_origin() -> str:
    raw = get_settings().public_base_url
    try:
        if any(char.isspace() or ord(char) < 32 for char in raw):
            raise ValueError
        url = urlsplit(raw)
        host, port = url.hostname, url.port
        if (
            not host or not re.fullmatch(r"[a-z0-9.:-]+", host)
            or url.username is not None or url.path not in ("", "/")
            or "?" in raw or "#" in raw or "\\" in raw or port == 0
            or not (
                url.scheme == "https"
                or (url.scheme == "http" and host in ("localhost", "127.0.0.1", "::1") and port)
            )
        ):
            raise ValueError
    except ValueError:
        raise ValueError("PUBLIC_BASE_URL 必须是 HTTPS 源地址，或带端口的 HTTP 回环地址") from None
    default_port = 443 if url.scheme == "https" else 80
    origin_host = f"[{host}]" if ":" in host else host
    return f"{url.scheme}://{origin_host}" + (f":{port}" if port and port != default_port else "")


def normalize_username(username: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9._-]{3,64}", username):
        raise HTTPException(422, "用户名须为 3–64 位英文字母、数字、点、下划线或短横线")
    return username.lower()


async def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 128:
        raise HTTPException(422, "密码长度须为 12–128 个字符")
    salt = secrets.token_bytes(16)
    digest = await run_in_threadpool(hashlib.scrypt, password.encode(), salt=salt, **SCRYPT_PARAMS)
    return f"scrypt${SCRYPT_PARAMS['n']}${SCRYPT_PARAMS['r']}${SCRYPT_PARAMS['p']}${salt.hex()}${digest.hex()}"


async def verify_password(password: str, encoded: str | None) -> bool:
    if len(password) > 128:
        return False
    if encoded:
        _, n, r, p, salt, expected = encoded.split("$")
        params = {"n": int(n), "r": int(r), "p": int(p)}
    else:
        params, salt, expected = SCRYPT_PARAMS, "00" * 16, "00" * 64
    actual = await run_in_threadpool(hashlib.scrypt, password.encode(), salt=bytes.fromhex(salt), **params)
    return hmac.compare_digest(actual, bytes.fromhex(expected)) and encoded is not None


async def auth_enabled(db: AsyncSession) -> bool:
    return await db.scalar(select(AuthState.id).where(AuthState.id == 1)) is not None


def session_hash(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME, "")
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return hashlib.sha256(token.encode()).hexdigest()
    return None


def session_required() -> HTTPException:
    return HTTPException(401, "登录已开启，请刷新页面后登录", headers={"X-Auth-Required": "session"})


def forbidden() -> HTTPException:
    return HTTPException(403, "当前账号没有执行此操作的权限")


def require_local_actor(actor) -> None:
    if actor.oidc_issuer is not None:
        raise forbidden()


def session_query(db: AsyncSession, token_hash: str):
    # PostgreSQL's now() is fixed at transaction start, including time spent waiting for row locks.
    now = func.clock_timestamp() if db.get_bind().dialect.name == "postgresql" else datetime.now(timezone.utc)
    query = (
        select(User.id, User.username, User.role, User.is_active, User.oidc_issuer)
        .join(UserSession, UserSession.user_id == User.id)
        .where(UserSession.token_hash == token_hash, UserSession.expires_at > now)
    )
    return query if get_settings().oidc_enabled else query.where(User.oidc_issuer.is_(None))


async def lock_user(db: AsyncSession, user_id: int) -> int | None:
    return await db.scalar(select(User.id).where(User.id == user_id).with_for_update())


async def locked_actor(db: AsyncSession, request: Request):
    actor = request.state.actor
    if not await lock_user(db, actor.id):
        raise session_required()
    # Issue a second READ COMMITTED statement after acquiring the user lock.
    current = (
        await db.execute(session_query(db, session_hash(request)).where(User.id == actor.id))
    ).one_or_none()
    if current is None:
        raise session_required()
    if not current.is_active:
        raise forbidden()
    return current


@asynccontextmanager
async def governance_tx(db: AsyncSession, request: Request | None = None):
    try:
        if not await db.scalar(select(AuthState.id).where(AuthState.id == 1).with_for_update()):
            raise HTTPException(409, "尚未开启登录")
        actor = await locked_actor(db, request) if request is not None else None
        if actor is not None and actor.role != "admin":
            raise forbidden()
        yield actor
        await db.flush()
        if not await db.scalar(
            select(User.id).where(User.role == "admin", User.is_active, User.oidc_issuer.is_(None)).limit(1)
        ):
            raise HTTPException(409, "必须保留至少一名启用的管理员")
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


async def revoke_sessions(db: AsyncSession, user_id: int, keep_hash: str | None = None) -> None:
    query = delete(UserSession).where(UserSession.user_id == user_id)
    if keep_hash is not None:
        query = query.where(UserSession.token_hash != keep_hash)
    await db.execute(query)


async def stage_session(
    db: AsyncSession, user: User, lifetime: timedelta, *, previous: str | None = None
) -> str:
    now = datetime.now(timezone.utc)
    token = secrets.token_urlsafe(32)
    await db.execute(delete(UserSession).where(UserSession.expires_at <= now))
    if previous:
        await db.execute(delete(UserSession).where(UserSession.token_hash == previous))
    db.add(UserSession(
        user_id=user.id, token_hash=hashlib.sha256(token.encode()).hexdigest(),
        created_at=now, expires_at=now + lifetime,
    ))
    user.last_login_at = now
    return token


def set_session_cookie(response: Response, token: str, lifetime: timedelta) -> None:
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax", secure=public_origin().startswith("https://"),
        max_age=int(lifetime.total_seconds()),
    )


async def issue_session(db: AsyncSession, user: User, request: Request, response: Response) -> None:
    # A local login replaces any session presented by this browser.
    token = await stage_session(db, user, SESSION_LIFETIME, previous=session_hash(request))
    await db.commit()
    set_session_cookie(response, token, SESSION_LIFETIME)


def requires(policy: Policy):
    def decorate(endpoint):
        endpoint.auth_policy = policy
        return endpoint
    return decorate


async def enforce_policy(request: Request, db: AsyncSession = Depends(get_db)) -> None:
    policy = getattr(request.scope.get("endpoint"), "auth_policy", None)
    route_path = request.scope["route"].path
    # Leave health independent and keep the SPA shell and public assets available.
    if policy == "anonymous" and route_path in ("/api/health", "/", "/{full_path:path}"):
        return
    request.state.policy_db = db
    request.state.actor = None
    # End the authorization read before handlers open their own transactions.
    # In particular, reimbursement exports set REPEATABLE READ before their first query.
    async with db.begin():
        enabled = await auth_enabled(db)
        request.state.auth_enabled = enabled
        if not enabled:
            return
        if policy not in ("anonymous", *ROLE_LEVEL):
            raise forbidden()
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if (
                request.headers.getlist("X-Requested-With") != ["invoice-manager"]
                or (origin is not None and request.headers.getlist("Origin") != [public_origin()])
            ):
                raise HTTPException(403, "请求来源未通过验证")
        token_hash = session_hash(request)
        if token_hash and (policy != "anonymous" or route_path == "/api/auth/state"):
            actor = (await db.execute(session_query(db, token_hash))).one_or_none()
            if actor is not None and actor.is_active:
                request.state.actor = actor
        if policy != "anonymous":
            actor = request.state.actor
            if actor is None:
                raise session_required()
            if ROLE_LEVEL[actor.role] < ROLE_LEVEL[policy]:
                raise forbidden()
