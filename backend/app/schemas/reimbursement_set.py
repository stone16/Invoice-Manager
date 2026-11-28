"""Pydantic schemas for reimbursement sets, validation issues, and member operations."""

from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, Field

from app.schemas.invoice import InvoiceStatus


class CheckIssueResponse(BaseModel):
    level: str
    code: str
    seqs: List[int]
    message: str
    suggestion: str = ""


class ReimbursementSetCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200, description="报销集名称")
    description: Optional[str] = Field(None, max_length=2000, description="备注说明")
    invoice_ids: List[int] = Field(default_factory=list, description="初始加入的发票ID列表")


class ReimbursementSetUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200, description="报销集名称")
    description: Optional[str] = Field(None, max_length=2000, description="备注说明")


class ReimbursementSetAddItemsRequest(BaseModel):
    invoice_ids: List[int] = Field(..., min_length=1, description="要加入报销集的发票ID列表")


class ReimbursementSetReorderRequest(BaseModel):
    invoice_ids: List[int] = Field(..., description="按新顺序排列的完整发票ID列表")


class ReimbursementSetSummaryResponse(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    item_count: int = 0
    total_amount: Decimal = Decimal("0.00")
    total_tax: Decimal = Decimal("0.00")
    total_with_tax: Decimal = Decimal("0.00")
    total_reimbursable: Decimal = Decimal("0.00")
    created_at: datetime
    updated_at: datetime


class ReimbursementSetItemResponse(BaseModel):
    position: int
    invoice_id: int
    file_name: str
    file_type: str
    invoice_number: Optional[str] = None
    issue_date: Optional[date] = None
    buyer_name: Optional[str] = None
    buyer_tax_id: Optional[str] = None
    seller_name: Optional[str] = None
    seller_tax_id: Optional[str] = None
    item_name: Optional[str] = None
    amount: Optional[Decimal] = None
    tax_amount: Optional[Decimal] = None
    total_with_tax: Optional[Decimal] = None
    reimbursable_amount: Optional[Decimal] = None
    reimbursement_note: Optional[str] = None
    status: InvoiceStatus


class ReimbursementSetDetailResponse(ReimbursementSetSummaryResponse):
    items: List[ReimbursementSetItemResponse] = Field(default_factory=list)
    issues: List[CheckIssueResponse] = Field(default_factory=list)
    error_count: int = 0
    warning_count: int = 0
