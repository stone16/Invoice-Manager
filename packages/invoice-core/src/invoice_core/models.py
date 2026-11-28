"""Pure-Python domain data models for invoice checking, ledgers, and exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Mapping, Optional


@dataclass
class InvoiceRecord:
    """Normalized invoice representation consumed by check rules and exporters."""

    seq: int = 1
    invoice_number: Optional[str] = None
    invoice_code: Optional[str] = None
    invoice_type: Optional[str] = None
    issue_date: Optional[date] = None
    buyer_name: Optional[str] = None
    buyer_tax_id: Optional[str] = None
    seller_name: Optional[str] = None
    seller_tax_id: Optional[str] = None
    item_name: Optional[str] = None
    category: Optional[str] = None
    amount: Optional[Decimal] = None
    tax_amount: Optional[Decimal] = None
    tax_rate: Optional[str] = None
    total_with_tax: Optional[Decimal] = None
    reimbursable_amount: Optional[Decimal] = None
    file_name: Optional[str] = None
    file_format: Optional[str] = None
    file_sha256: Optional[str] = None
    raw_text: Optional[str] = None
    remarks: Optional[str] = None
    invoice_id: Optional[int] = None
    has_ocr_text: bool = True


@dataclass
class CheckIssue:
    """A single validation or duplicate-detection finding."""

    level: str  # "error" | "warning"
    code: str
    seqs: list[int]
    message: str
    suggestion: str = ""


@dataclass(frozen=True)
class CheckContext:
    """Optional contextual parameters controlling check rules."""

    buyer_name: Optional[str] = None
    buyer_tax_id: Optional[str] = None
    reference_date: Optional[date] = None
    max_age_days: int = 365
    max_amount: Optional[Decimal] = None
    allow_multi_format_same_number: bool = False


@dataclass(frozen=True)
class KnownLedger:
    """Read-only cross-batch ledger used for historical duplicate checks."""

    numbers: Mapping[str, str] = field(default_factory=dict)
    number_seller: Mapping[tuple[str, str], str] = field(default_factory=dict)
    sha256: Mapping[str, str] = field(default_factory=dict)
    number_code: Mapping[tuple[str, str], str] = field(default_factory=dict)
