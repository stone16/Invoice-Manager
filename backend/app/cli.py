"""Account recovery commands for deployment operators."""

import argparse
import asyncio
import getpass
import warnings

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_maker
from app.models.user import AuthState, User
from app.services.audit_service import log_audit_no_commit
from app.services.auth_service import (
    auth_enabled, governance_tx, hash_password, normalize_username, public_origin, revoke_sessions,
)


async def bootstrap_admin(db: AsyncSession, username: str, password_hash: str) -> None:
    public_origin()
    if await auth_enabled(db):
        raise HTTPException(409, "登录已开启，请使用 reset-admin")
    db.add(AuthState(id=1))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "登录已开启，请使用 reset-admin") from None
    user = User(username=username, password_hash=password_hash, role="admin")
    db.add(user)
    await db.flush()
    await log_audit_no_commit(db, "user", user.id, "bootstrap_admin", user_id="cli")
    await db.commit()


async def reset_admin(db: AsyncSession, username: str, password_hash: str) -> None:
    async with governance_tx(db):
        user = await db.scalar(select(User).where(
            User.username == username, User.oidc_issuer.is_(None),
        ).with_for_update())
        if user is None:
            if await db.scalar(select(User.id).where(
                User.oidc_issuer.is_not(None), func.lower(User.display_name) == username,
            ).limit(1)):
                raise HTTPException(409, "单点登录账号不能通过 reset-admin 恢复")
            user = User(username=username, role="admin", password_hash=password_hash)
            db.add(user)
            await db.flush()
        else:
            user.role = "admin"
            user.is_active = True
            user.password_hash = password_hash
            await revoke_sessions(db, user.id)
        await log_audit_no_commit(db, "user", user.id, "reset_admin", user_id="cli")


async def run(command: str, username: str) -> None:
    username = normalize_username(username)
    if command == "bootstrap-admin":
        public_origin()
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("密码: ")
        if getpass.getpass("确认密码: ") != password:
            raise ValueError("两次密码不一致")
    encoded = await hash_password(password)
    async with async_session_maker() as db:
        if command == "bootstrap-admin":
            await bootstrap_admin(db, username, encoded)
            print("已启用登录。保持代理入口关闭，重启应用并验证访问边界后再恢复代理。")
        else:
            await reset_admin(db, username, encoded)
            print("已恢复管理员，原会话已吊销。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("bootstrap-admin", "reset-admin"))
    parser.add_argument("username")
    args = parser.parse_args()
    try:
        asyncio.run(run(args.command, args.username))
    except (HTTPException, ValueError, EOFError, getpass.GetPassWarning) as exc:
        message = exc.detail if isinstance(exc, HTTPException) else str(exc) or "需要交互式终端"
        parser.exit(1, f"{message}\n")


if __name__ == "__main__":
    main()
