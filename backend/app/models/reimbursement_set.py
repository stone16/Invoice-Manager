"""SQLAlchemy models for reimbursement sets and ordered invoice membership."""

from datetime import datetime
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from app.database import Base


class ReimbursementSet(Base):
    __tablename__ = "reimbursement_sets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    items = relationship(
        "ReimbursementSetItem",
        back_populates="reimbursement_set",
        cascade="all, delete-orphan",
        order_by="ReimbursementSetItem.position",
    )


class ReimbursementSetItem(Base):
    __tablename__ = "reimbursement_set_items"
    __table_args__ = (
        UniqueConstraint("set_id", "position", name="uq_reimbursement_set_items_set_position"),
    )

    id = Column(Integer, primary_key=True, index=True)
    set_id = Column(
        Integer,
        ForeignKey("reimbursement_sets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invoice_id = Column(
        Integer,
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    position = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    reimbursement_set = relationship("ReimbursementSet", back_populates="items")
    invoice = relationship("Invoice")
