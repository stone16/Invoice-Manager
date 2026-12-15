"""Restricted originals, durable delivery receipts and fenced parse work."""

from sqlalchemy import (
    CheckConstraint, Column, DateTime, ForeignKey, Integer, LargeBinary, Numeric, String, JSON,
    UniqueConstraint, func,
)

from app.database import Base


class IngestionCandidate(Base):
    __tablename__ = "ingestion_candidates"
    __table_args__ = (CheckConstraint("state IN ('pending', 'conflict', 'posted', 'duplicate')"),)

    id = Column(Integer, primary_key=True)
    file_sha256 = Column(String(64), nullable=False, index=True)
    file_name = Column(String(255), nullable=False)
    file_type = Column(String(20), nullable=False)
    file_data = Column(LargeBinary)
    number = Column(String(20), index=True)
    state = Column(String(16), nullable=False, default="pending")
    invoice_id = Column(ForeignKey("invoices.id", ondelete="SET NULL"), index=True)


class IngestionItem(Base):
    __tablename__ = "ingestion_items"
    __table_args__ = (
        UniqueConstraint("source_id", "item_key"),
        CheckConstraint("state IN ('queued', 'posted', 'duplicate', 'conflict', 'rejected')"),
    )

    id = Column(Integer, primary_key=True)
    source_id = Column(String(64), nullable=False)
    delivery_key = Column(String(64))
    item_key = Column(String(64), nullable=False)
    state = Column(String(16), nullable=False)
    candidate_id = Column(ForeignKey("ingestion_candidates.id"), index=True)
    invoice_id = Column(ForeignKey("invoices.id", ondelete="SET NULL"), index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ParseJob(Base):
    __tablename__ = "parse_jobs"
    __table_args__ = (
        CheckConstraint("state IN ('queued', 'leased', 'manual', 'done', 'failed', 'superseded')"),
        CheckConstraint("(candidate_id IS NULL) = (revision IS NOT NULL)"),
    )

    id = Column(Integer, primary_key=True)
    candidate_id = Column(ForeignKey("ingestion_candidates.id"), unique=True)
    invoice_id = Column(ForeignKey("invoices.id", ondelete="SET NULL"), index=True)
    revision = Column(Integer)
    state = Column(String(16), nullable=False, default="queued", index=True)
    generation = Column(Integer, nullable=False, default=0)
    failures = Column(Integer, nullable=False, default=0)
    available_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    lease_until = Column(DateTime(timezone=True))


class HistoryBatch(Base):
    __tablename__ = "history_batches"

    id = Column(Integer, primary_key=True)
    token = Column(String(32), nullable=False, unique=True)
    actor_id = Column(Integer, nullable=False)
    directory = Column(String(64))
    fingerprint = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False)
    state = Column(String(20), nullable=False, default="preview")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    confirmed_at = Column(DateTime(timezone=True), index=True)
    reserved_bytes = Column(Integer, nullable=False, default=0)


class HistoryLine(Base):
    __tablename__ = "history_lines"

    item_id = Column(ForeignKey("ingestion_items.id"), primary_key=True)
    # Only the receipt that created the candidate controls its job.
    candidate_id = Column(ForeignKey("ingestion_candidates.id"), unique=True)
    name = Column(String(1024), nullable=False)
    reason = Column(String(32))
    amount = Column(Numeric(12, 2))
    status = Column(String(16))
    fields = Column(JSON)
    expires_at = Column(DateTime(timezone=True), index=True)
    destination = Column(String(64))
    consent_until = Column(DateTime(timezone=True))
