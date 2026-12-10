from datetime import datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.routers.auth import UserIdentity
from app.services.audit_service import get_client_info, log_audit_no_commit
from app.services.auth_service import (
    Role, governance_tx, hash_password, normalize_username, require_local_actor, requires, revoke_sessions,
)

router = APIRouter()


class UserSummary(UserIdentity):
    display_name: str | None
    is_active: bool
    last_login_at: datetime | None
    issuer_host: str | None
    subject_suffix: str | None

    @classmethod
    def from_user(cls, user: User) -> "UserSummary":
        return cls(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            role=user.role,
            is_active=user.is_active,
            last_login_at=user.last_login_at,
            issuer_host=urlsplit(user.oidc_issuer).hostname if user.oidc_issuer else None,
            subject_suffix=user.oidc_subject[-6:] if user.oidc_subject else None,
        )


class NewUser(BaseModel):
    username: str
    password: SecretStr
    role: Role


class UserUpdate(BaseModel):
    role: Role
    is_active: bool


class PasswordReset(BaseModel):
    password: SecretStr


async def load_user(db: AsyncSession, user_id: int) -> User:
    user = await db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise HTTPException(404, "账号不存在")
    return user


@router.get("", response_model=list[UserSummary])
@requires("admin")
async def list_users(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.state.auth_enabled:
        raise HTTPException(409, "尚未开启登录")
    users = await db.scalars(select(User).order_by(User.username, User.id))
    return [UserSummary.from_user(user) for user in users]


@router.post("", response_model=UserSummary, status_code=201)
@requires("admin")
async def create_user(request: Request, data: NewUser, db: AsyncSession = Depends(get_db)):
    if not request.state.auth_enabled:
        raise HTTPException(409, "尚未开启登录")
    async with governance_tx(db, request) as actor:
        require_local_actor(actor)
        username = normalize_username(data.username)
        encoded = await hash_password(data.password.get_secret_value())
        if await db.scalar(select(User.id).where(User.username == username)):
            raise HTTPException(409, "用户名已存在")
        user = User(username=username, password_hash=encoded, role=data.role)
        db.add(user)
        await db.flush()
        await log_audit_no_commit(
            db, "user", user.id, "create", new_value={"username": username, "role": data.role},
            **get_client_info(request),
        )
    return UserSummary.from_user(user)


@router.patch("/{user_id}", response_model=UserSummary)
@requires("admin")
async def update_user(request: Request, user_id: int, data: UserUpdate, db: AsyncSession = Depends(get_db)):
    async with governance_tx(db, request) as actor:
        user = await load_user(db, user_id)
        old = {"role": user.role, "is_active": user.is_active}
        if user.oidc_issuer is None:
            require_local_actor(actor)
            user.role = data.role
        elif user.role != data.role:
            raise HTTPException(409, "角色由公司 IdP 的组决定")
        user.is_active = data.is_active
        if not data.is_active:
            await revoke_sessions(db, user.id)
        await log_audit_no_commit(
            db, "user", user.id, "update", old_value=old, new_value=data.model_dump(),
            **get_client_info(request),
        )
    return UserSummary.from_user(user)


@router.post("/{user_id}/password", status_code=204)
@requires("admin")
async def reset_password(
    request: Request, user_id: int, data: PasswordReset, db: AsyncSession = Depends(get_db)
):
    if not request.state.auth_enabled:
        raise HTTPException(409, "尚未开启登录")
    async with governance_tx(db, request) as actor:
        require_local_actor(actor)
        user = await load_user(db, user_id)
        if user.oidc_issuer is not None:
            raise HTTPException(409, "单点登录账号没有本地密码")
        encoded = await hash_password(data.password.get_secret_value())
        user.password_hash = encoded
        await revoke_sessions(db, user.id)
        await log_audit_no_commit(db, "user", user.id, "reset_password", **get_client_info(request))
    return Response(status_code=204)
