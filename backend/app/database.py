from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

settings = get_settings()

engine = create_async_engine(
    settings.database_url, echo=settings.debug, hide_parameters=True,
    **({"isolation_level": "READ COMMITTED"} if settings.database_url.startswith("postgresql") else {}),
)

async_session_maker = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


_INVOICE_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("reimbursable_amount", "NUMERIC(12, 2)", "NUMERIC(12, 2)"),
    ("reimbursement_note", "TEXT", "TEXT"),
    ("field_bboxes", "JSON", "JSON"),
    ("file_sha256", "VARCHAR(64)", "VARCHAR(64)"),
    ("revision", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
    ("local_only", "BOOLEAN NOT NULL DEFAULT FALSE", "BOOLEAN NOT NULL DEFAULT 0"),
    ("demo_fixture_id", "VARCHAR(64)", "VARCHAR(64)"),
)


def _ensure_invoice_columns_sync(sync_conn) -> None:
    """Idempotently add backward-compatible columns and indexes to existing invoices tables."""
    dialect = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        if get_settings().history_enabled:
            from app.models.invoice import NUMBER_PADDING
            sync_conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS ix_invoices_number_trim ON invoices (trim(invoice_number, '{NUMBER_PADDING}'), id)"
            ))
        for col_name, pg_type, _sqlite_type in _INVOICE_MIGRATION_COLUMNS:
            sync_conn.execute(
                text(f"ALTER TABLE invoices ADD COLUMN IF NOT EXISTS {col_name} {pg_type}")
            )
        sync_conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_invoices_demo_fixture_id "
                "ON invoices (demo_fixture_id)"
            )
        )
    elif dialect == "sqlite":
        rows = sync_conn.execute(text("PRAGMA table_info(invoices)")).fetchall()
        existing = {row[1] for row in rows}
        for col_name, _pg_type, sqlite_type in _INVOICE_MIGRATION_COLUMNS:
            if col_name not in existing:
                sync_conn.execute(
                    text(f"ALTER TABLE invoices ADD COLUMN {col_name} {sqlite_type}")
                )
        sync_conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_invoices_demo_fixture_id "
                "ON invoices (demo_fixture_id)"
            )
        )
    if dialect in {"postgresql", "sqlite"}:
        sync_conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_invoices_file_sha256 ON invoices (file_sha256)"
        ))


def _ensure_users_oidc_sync(sync_conn) -> None:
    from app.models.user import USER_IDENTITY_CHECK

    # PostgreSQL is the deployed database. SQLite tests create the current schema via metadata.
    if sync_conn.dialect.name != "postgresql":
        return
    for column in ("oidc_issuer", "oidc_subject", "display_name", "email_ref"):
        sync_conn.execute(text(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {column} TEXT"))
    sync_conn.execute(text(
        "ALTER TABLE users ALTER COLUMN username DROP NOT NULL, ALTER COLUMN password_hash DROP NOT NULL"
    ))
    if not sync_conn.scalar(text(
        "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'users'::regclass AND conname = 'user_identity')"
    )):
        sync_conn.execute(text(f"ALTER TABLE users ADD CONSTRAINT user_identity CHECK ({USER_IDENTITY_CHECK})"))
    sync_conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_oidc_identity ON users (oidc_issuer, oidc_subject)"
    ))


async def init_db(target_engine=None) -> None:
    """Create missing tables and apply idempotent startup migrations."""
    from app.models import ingestion as _ingestion  # noqa: F401
    from app.models import invoice as _invoice  # noqa: F401
    from app.models import oidc as _oidc  # noqa: F401
    from app.models import reimbursement_set as _reimbursement_set  # noqa: F401

    from app.models import user as _user  # noqa: F401

    eng = target_engine or engine
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "postgresql":
            await conn.execute(text("ALTER TABLE ingestion_items ADD COLUMN IF NOT EXISTS delivery_key VARCHAR(64)"))
        await conn.run_sync(_ensure_invoice_columns_sync)
        await conn.run_sync(_ensure_users_oidc_sync)


async def get_db():
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()
