from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.database import Base


USER_IDENTITY_CHECK = (
    "(username IS NOT NULL AND password_hash IS NOT NULL "
    "AND oidc_issuer IS NULL AND oidc_subject IS NULL AND display_name IS NULL AND email_ref IS NULL) "
    "OR (username IS NULL AND password_hash IS NULL "
    "AND oidc_issuer IS NOT NULL AND oidc_issuer <> '' AND oidc_subject IS NOT NULL AND oidc_subject <> '')"
)


class AuthState(Base):
    __tablename__ = "auth_state"
    __table_args__ = (CheckConstraint("id = 1", name="auth_state_singleton"),)

    id = Column(Integer, primary_key=True, autoincrement=False)
    enabled_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('admin', 'bookkeeper', 'viewer')", name="user_role"),
        CheckConstraint(USER_IDENTITY_CHECK, name="user_identity"),
        Index("ix_users_oidc_identity", "oidc_issuer", "oidc_subject", unique=True),
    )

    id = Column(Integer, primary_key=True)
    username = Column(String(64), unique=True)
    password_hash = Column(String(255))
    oidc_issuer = Column(Text)
    oidc_subject = Column(Text)
    display_name = Column(Text)
    email_ref = Column(Text)
    role = Column(String(10), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    last_login_at = Column(DateTime(timezone=True))


class UserSession(Base):
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
