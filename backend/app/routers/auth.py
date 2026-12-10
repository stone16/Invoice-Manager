import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User, UserSession
from app.rate_limit import limiter
from app.routers.oidc import active_provider
from app.services.audit_service import log_audit_no_commit
from app.services.auth_service import (
    COOKIE_NAME, Role, hash_password, issue_session, locked_actor, public_origin,
    require_local_actor, requires, revoke_sessions, session_hash, verify_password,
)

router = APIRouter()
logger = logging.getLogger(__name__)


class UserIdentity(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str | None
    role: Role


class AuthStatus(BaseModel):
    enabled: bool
    oidc: bool
    user: UserIdentity | None


class LoginRequest(BaseModel):
    username: str
    password: SecretStr


class ChangePasswordRequest(BaseModel):
    current_password: SecretStr
    new_password: SecretStr


@router.get("/state", response_model=AuthStatus)
@requires("anonymous")
async def get_auth_state(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {
        "enabled": request.state.auth_enabled,
        "oidc": active_provider(request) is not None,
        "user": request.state.actor,
    }


@router.post("/login", response_model=UserIdentity)
@requires("anonymous")
@limiter.limit("5/minute")
async def login(
    request: Request, response: Response, data: LoginRequest, db: AsyncSession = Depends(get_db)
):
    if not request.state.auth_enabled:
        raise HTTPException(409, "尚未开启登录")
    user = await db.scalar(select(User).where(
        User.username == data.username.lower(), User.oidc_issuer.is_(None),
    ).with_for_update())
    encoded = user.password_hash if user and user.is_active else None
    if not await verify_password(data.password.get_secret_value(), encoded):
        logger.info("Local login rejected")
        raise HTTPException(401, "用户名或密码错误")
    await log_audit_no_commit(db, "user", user.id, "login", user_id=str(user.id))
    await issue_session(db, user, request, response)
    return user


@router.post("/logout", status_code=204)
@requires("viewer")
async def logout(request: Request, db: AsyncSession = Depends(get_db)):
    response = Response(status_code=204)
    if request.state.auth_enabled:
        actor = request.state.actor
        await db.execute(delete(UserSession).where(UserSession.token_hash == session_hash(request)))
        await log_audit_no_commit(db, "user", actor.id, "logout", user_id=str(actor.id))
        await db.commit()
        response.delete_cookie(
            COOKIE_NAME, secure=public_origin().startswith("https://"), httponly=True, samesite="lax"
        )
    return response


@router.post("/password", status_code=204)
@requires("viewer")
async def change_password(request: Request, data: ChangePasswordRequest, db: AsyncSession = Depends(get_db)):
    if not request.state.auth_enabled:
        raise HTTPException(409, "尚未开启登录")
    actor = await locked_actor(db, request)
    require_local_actor(actor)
    encoded = await hash_password(data.new_password.get_secret_value())
    user = await db.get(User, actor.id)
    if not await verify_password(data.current_password.get_secret_value(), user.password_hash):
        raise HTTPException(403, "当前密码错误")
    user.password_hash = encoded
    await revoke_sessions(db, actor.id, keep_hash=session_hash(request))
    await log_audit_no_commit(db, "user", actor.id, "change_password", user_id=str(actor.id))
    await db.commit()
    return Response(status_code=204)
