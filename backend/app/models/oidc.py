from sqlalchemy import Column, DateTime, String

from app.database import Base


class OidcLoginAttempt(Base):
    __tablename__ = "oidc_login_attempts"

    state_hash = Column(String(64), primary_key=True)
    browser_hash = Column(String(64), nullable=False)
    nonce = Column(String(43), nullable=False)
    code_verifier = Column(String(64), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
