from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

settings = get_settings()

engine = create_async_engine(settings.database_url, echo=settings.debug)

async_session_maker = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


_INVOICE_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("reimbursable_amount", "NUMERIC(12, 2)", "NUMERIC(12, 2)"),
    ("reimbursement_note", "TEXT", "TEXT"),
    ("field_bboxes", "JSON", "JSON"),
)


def _ensure_invoice_columns_sync(sync_conn) -> None:
    """Idempotently add backward-compatible nullable columns to existing invoices tables."""
    dialect = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        for col_name, pg_type, _sqlite_type in _INVOICE_MIGRATION_COLUMNS:
            sync_conn.execute(
                text(f"ALTER TABLE invoices ADD COLUMN IF NOT EXISTS {col_name} {pg_type}")
            )
    elif dialect == "sqlite":
        rows = sync_conn.execute(text("PRAGMA table_info(invoices)")).fetchall()
        existing = {row[1] for row in rows}
        for col_name, _pg_type, sqlite_type in _INVOICE_MIGRATION_COLUMNS:
            if col_name not in existing:
                sync_conn.execute(
                    text(f"ALTER TABLE invoices ADD COLUMN {col_name} {sqlite_type}")
                )


async def init_db(target_engine=None) -> None:
    """Create missing tables and idempotently migrate new nullable columns."""
    from app.models import invoice as _invoice  # noqa: F401
    from app.models import reimbursement_set as _reimbursement_set  # noqa: F401

    eng = target_engine or engine
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_invoice_columns_sync)


async def get_db():
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()
