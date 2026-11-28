"""Reimbursement set business logic, KnownLedger assembly, and validated exports."""

from __future__ import annotations

import hashlib
import re
import zipfile
from dataclasses import asdict, dataclass
from decimal import Decimal
from io import BytesIO
from pathlib import PurePosixPath
from typing import Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.invoice import Invoice, InvoiceStatus, OcrResult
from app.models.reimbursement_set import ReimbursementSet, ReimbursementSetItem
from invoice_core.checks import run_checks
from invoice_core.export.excel import build_reimbursement_excel
from invoice_core.export.pdf import CorruptSourceFileError, MergeSource, merge_sources_to_pdf
from invoice_core.extract import get_field_extractor
from invoice_core.models import CheckContext, CheckIssue, InvoiceRecord, KnownLedger
from invoice_core.parsers.pdf_text import extract_pdf_text_layer

_DIGITAL_20_RE = re.compile(r"^\d{20}$")
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


@dataclass
class SetMemberRow:
    position: int
    seq: int
    invoice: Invoice
    raw_text: Optional[str]
    file_sha256: Optional[str]


@dataclass
class SetSnapshot:
    reimbursement_set: ReimbursementSet
    members: List[SetMemberRow]
    records: List[InvoiceRecord]
    issues: List[CheckIssue]
    total_amount: Decimal
    total_tax: Decimal
    total_with_tax: Decimal
    total_bytes: int


def compute_sha256(data: Optional[bytes]) -> Optional[str]:
    if not data:
        return None
    return hashlib.sha256(data).hexdigest()


def sanitize_zip_filename(file_name: Optional[str], fallback_ext: str = "") -> str:
    """Return a zip-slip-safe flat filename containing no path separators or '..'."""
    raw = (file_name or "invoice").replace("\\", "/")
    base = PurePosixPath(raw).name
    base = base.replace("..", "_")
    base = _UNSAFE_FILENAME_RE.sub("_", base).strip(" ._")
    if not base:
        base = "invoice"

    ext = (fallback_ext or "").strip().lower().lstrip(".")
    if ext and not base.lower().endswith(f".{ext}"):
        stem = base[:72]
        return f"{stem}.{ext}"

    if len(base) > 80:
        if "." in base:
            stem, suffix = base.rsplit(".", 1)
            base = f"{stem[:72]}.{suffix[:7]}"
        else:
            base = base[:80]
    return base


def extract_candidate_digital_number(content: bytes, file_type: str) -> Optional[str]:
    """Best-effort fast text-layer extraction of a 20-digit e-invoice number on upload."""
    if file_type.lower() != "pdf" or not content:
        return None
    try:
        text_layer, has_useful = extract_pdf_text_layer(content)
        if not has_useful or not text_layer:
            return None
        fields = get_field_extractor().extract_fields(text_layer)
        candidate = (fields.get("invoice_number") or "").strip()
        if _DIGITAL_20_RE.match(candidate):
            return candidate
    except Exception:
        return None
    return None


async def detect_upload_duplicate_warning(
    db: AsyncSession,
    content: bytes,
    file_type: str,
    batch_seen_hashes: Dict[str, str],
    batch_seen_numbers: Dict[str, str],
    current_file_name: str,
) -> Optional[str]:
    """Check whether an uploaded file duplicates an existing invoice (non-blocking warning)."""
    file_hash = compute_sha256(content)
    candidate_number = extract_candidate_digital_number(content, file_type)

    # 1. Check same-batch upload duplicates first
    if file_hash and file_hash in batch_seen_hashes:
        prev_name = batch_seen_hashes[file_hash]
        return f"疑似重复：文件内容与本批次已上传文件「{prev_name}」完全相同"

    if candidate_number and candidate_number in batch_seen_numbers:
        prev_name = batch_seen_numbers[candidate_number]
        return f"疑似重复：20位发票号码 {candidate_number} 与本批次已上传文件「{prev_name}」相同"

    # 2. Check existing invoices in DB by 20-digit invoice_number
    if candidate_number:
        existing_num_row = (
            await db.execute(
                select(Invoice.id, Invoice.file_name)
                .where(Invoice.invoice_number == candidate_number)
                .order_by(Invoice.id.asc())
                .limit(1)
            )
        ).first()
        if existing_num_row:
            return (
                f"疑似重复：检测到已有发票 #{existing_num_row.id}（{existing_num_row.file_name}）"
                f"具有相同的20位发票号码 {candidate_number}"
            )

    # 3. Check existing invoices in DB by file SHA-256 (pre-filter by byte length)
    if file_hash:
        content_len = len(content)
        same_size_rows = (
            await db.execute(
                select(Invoice.id, Invoice.file_name, Invoice.file_data).where(
                    func.length(Invoice.file_data) == content_len
                )
            )
        ).all()
        for row in same_size_rows:
            if row.file_data and compute_sha256(row.file_data) == file_hash:
                return f"疑似重复：文件内容与已有发票 #{row.id}（{row.file_name}）完全相同"

    if file_hash:
        batch_seen_hashes[file_hash] = current_file_name
    if candidate_number:
        batch_seen_numbers[candidate_number] = current_file_name
    return None


async def compute_duplicate_warnings_for_invoices(
    db: AsyncSession,
    invoices: Sequence[Invoice],
) -> Dict[int, str]:
    """Return a map of invoice_id -> duplicate_warning for 20-digit numbers appearing multiple times."""
    numbers = {
        inv.invoice_number.strip()
        for inv in invoices
        if inv.invoice_number and _DIGITAL_20_RE.match(inv.invoice_number.strip())
    }
    if not numbers:
        return {}

    rows = (
        await db.execute(
            select(Invoice.id, Invoice.invoice_number, Invoice.file_name)
            .where(Invoice.invoice_number.in_(numbers))
            .order_by(Invoice.id.asc())
        )
    ).all()

    by_number: Dict[str, List[Tuple[int, str]]] = {}
    for inv_id, inv_num, fname in rows:
        if inv_num:
            by_number.setdefault(inv_num.strip(), []).append((inv_id, fname))

    warnings: Dict[int, str] = {}
    for inv in invoices:
        if not inv.invoice_number:
            continue
        num = inv.invoice_number.strip()
        peers = by_number.get(num, [])
        others = [(pid, pfile) for pid, pfile in peers if pid != inv.id]
        if others:
            other_labels = "、".join(f"#{pid}({pfile})" for pid, pfile in others[:3])
            warnings[inv.id] = f"疑似重复：20位发票号码 {num} 与已有发票 {other_labels} 重复"
    return warnings


async def begin_repeatable_read(db: AsyncSession) -> None:
    """Use REPEATABLE READ isolation on PostgreSQL so export reads a single consistent snapshot."""
    bind = db.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name == "postgresql":
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


def _invoice_to_record(member: SetMemberRow) -> InvoiceRecord:
    inv = member.invoice
    return InvoiceRecord(
        seq=member.seq,
        invoice_number=inv.invoice_number,
        invoice_code=None,
        invoice_type="电子发票",
        issue_date=inv.issue_date,
        buyer_name=inv.buyer_name,
        buyer_tax_id=inv.buyer_tax_id,
        seller_name=inv.seller_name,
        seller_tax_id=inv.seller_tax_id,
        item_name=inv.item_name,
        amount=Decimal(inv.amount) if inv.amount is not None else None,
        tax_amount=Decimal(inv.tax_amount) if inv.tax_amount is not None else None,
        tax_rate=inv.tax_rate,
        total_with_tax=Decimal(inv.total_with_tax) if inv.total_with_tax is not None else None,
        reimbursable_amount=Decimal(inv.total_with_tax) if inv.total_with_tax is not None else None,
        file_name=inv.file_name,
        file_format=(inv.file_type or "").upper(),
        file_sha256=member.file_sha256,
        raw_text=member.raw_text,
        invoice_id=inv.id,
        has_ocr_text=True,
    )


async def _build_known_ledger(db: AsyncSession, set_id: int, member_invoice_ids: Sequence[int]) -> KnownLedger:
    """Build KnownLedger from invoices outside this set that are in other sets or already reimbursed."""
    stmt = (
        select(
            Invoice.id,
            Invoice.invoice_number,
            Invoice.seller_tax_id,
            Invoice.file_name,
            Invoice.file_data,
            Invoice.status,
            ReimbursementSet.id.label("other_set_id"),
            ReimbursementSet.name.label("other_set_name"),
        )
        .outerjoin(ReimbursementSetItem, ReimbursementSetItem.invoice_id == Invoice.id)
        .outerjoin(ReimbursementSet, ReimbursementSet.id == ReimbursementSetItem.set_id)
        .where(
            or_(
                and_(
                    ReimbursementSetItem.set_id.is_not(None),
                    ReimbursementSetItem.set_id != set_id,
                ),
                Invoice.status == InvoiceStatus.REIMBURSED,
            )
        )
    )
    if member_invoice_ids:
        stmt = stmt.where(Invoice.id.notin_(member_invoice_ids))

    rows = (await db.execute(stmt)).all()

    numbers: Dict[str, str] = {}
    number_seller: Dict[Tuple[str, str], str] = {}
    sha256_map: Dict[str, str] = {}

    for row in rows:
        if row.other_set_id is not None and row.other_set_id != set_id:
            label = f"报销集「{row.other_set_name}」/ 发票 #{row.id}"
        else:
            label = f"已报销发票 #{row.id}（{row.file_name}）"

        num = (row.invoice_number or "").strip()
        if num:
            if _DIGITAL_20_RE.match(num):
                numbers.setdefault(num, label)
            elif row.seller_tax_id:
                number_seller.setdefault((num, row.seller_tax_id.strip().upper()), label)

        digest = compute_sha256(row.file_data)
        if digest:
            sha256_map.setdefault(digest, label)

    return KnownLedger(
        numbers=numbers,
        number_seller=number_seller,
        sha256=sha256_map,
    )


async def load_set_snapshot(db: AsyncSession, set_id: int) -> SetSnapshot:
    """Unified ordered loader ensuring totals, checks, Excel, PDF, and ZIP stay 100% consistent."""
    reimbursement_set = (
        await db.execute(select(ReimbursementSet).where(ReimbursementSet.id == set_id))
    ).scalar_one_or_none()
    if not reimbursement_set:
        raise HTTPException(status_code=404, detail="报销集不存在")

    rows = (
        await db.execute(
            select(ReimbursementSetItem, Invoice, OcrResult.raw_text)
            .join(Invoice, Invoice.id == ReimbursementSetItem.invoice_id)
            .outerjoin(OcrResult, OcrResult.invoice_id == Invoice.id)
            .where(ReimbursementSetItem.set_id == set_id)
            .order_by(ReimbursementSetItem.position.asc(), ReimbursementSetItem.id.asc())
        )
    ).all()

    members: List[SetMemberRow] = []
    records: List[InvoiceRecord] = []
    total_amount = Decimal("0.00")
    total_tax = Decimal("0.00")
    total_with_tax = Decimal("0.00")
    total_bytes = 0

    for seq_idx, (item, invoice, raw_text) in enumerate(rows, start=1):
        digest = compute_sha256(invoice.file_data)
        member = SetMemberRow(
            position=item.position,
            seq=seq_idx,
            invoice=invoice,
            raw_text=raw_text,
            file_sha256=digest,
        )
        members.append(member)
        records.append(_invoice_to_record(member))
        total_amount += Decimal(invoice.amount) if invoice.amount is not None else Decimal("0.00")
        total_tax += Decimal(invoice.tax_amount) if invoice.tax_amount is not None else Decimal("0.00")
        total_with_tax += (
            Decimal(invoice.total_with_tax) if invoice.total_with_tax is not None else Decimal("0.00")
        )
        total_bytes += len(invoice.file_data) if invoice.file_data else 0

    member_invoice_ids = [m.invoice.id for m in members]
    known = await _build_known_ledger(db, set_id, member_invoice_ids)
    issues = run_checks(records, ctx=CheckContext(), known=known)

    return SetSnapshot(
        reimbursement_set=reimbursement_set,
        members=members,
        records=records,
        issues=issues,
        total_amount=total_amount,
        total_tax=total_tax,
        total_with_tax=total_with_tax,
        total_bytes=total_bytes,
    )


def validate_snapshot_for_export(snapshot: SetSnapshot, settings: Settings) -> None:
    """Enforce empty-set, safety limits (413), and blocking error checks (409)."""
    if not snapshot.members:
        raise HTTPException(
            status_code=400,
            detail={"code": "EMPTY_SET", "message": "报销集为空，请先加入发票后再导出"},
        )

    if len(snapshot.members) > settings.reimbursement_export_max_items:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "EXPORT_LIMIT_EXCEEDED",
                "message": (
                    f"单次导出发票数量（{len(snapshot.members)} 张）超过安全上限"
                    f"（最多 {settings.reimbursement_export_max_items} 张），请分批导出"
                ),
            },
        )

    if snapshot.total_bytes > settings.reimbursement_export_max_bytes:
        max_mb = max(1, settings.reimbursement_export_max_bytes // (1024 * 1024))
        raise HTTPException(
            status_code=413,
            detail={
                "code": "EXPORT_SIZE_EXCEEDED",
                "message": f"报销集原件总大小超过安全上限（{max_mb}MB），请拆分报销集后导出",
            },
        )

    blocking_errors = [issue for issue in snapshot.issues if issue.level == "error"]
    if blocking_errors:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "VALIDATION_BLOCKED",
                "message": f"存在 {len(blocking_errors)} 项阻断性校验错误，请先处理冲突发票后再导出",
                "issues": [asdict(issue) for issue in snapshot.issues],
            },
        )


def build_set_excel_bytes(snapshot: SetSnapshot) -> bytes:
    return build_reimbursement_excel(
        snapshot.records,
        snapshot.issues,
        title="报销单",
        set_name=snapshot.reimbursement_set.name,
    )


def build_set_pdf_bytes(snapshot: SetSnapshot) -> bytes:
    sources = [
        MergeSource(
            data=member.invoice.file_data or b"",
            file_type=member.invoice.file_type or "",
            file_name=member.invoice.file_name or f"invoice_{member.seq}",
        )
        for member in snapshot.members
    ]
    try:
        return merge_sources_to_pdf(sources, dpi=200, jpeg_quality=85)
    except CorruptSourceFileError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CORRUPT_SOURCE_FILE",
                "message": f"原件缺失或损坏，无法生成合并 PDF：{exc}",
            },
        ) from exc


def build_set_zip_bytes(snapshot: SetSnapshot) -> bytes:
    excel_bytes = build_set_excel_bytes(snapshot)
    pdf_bytes = build_set_pdf_bytes(snapshot)

    buf = BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("报销单.xlsx", excel_bytes)
        zf.writestr("合并原件.pdf", pdf_bytes)
        for member in snapshot.members:
            if not member.invoice.file_data:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "CORRUPT_SOURCE_FILE",
                        "message": f"序号 {member.seq} 发票原件缺失：{member.invoice.file_name}",
                    },
                )
            safe_name = sanitize_zip_filename(member.invoice.file_name, member.invoice.file_type)
            zf.writestr(f"originals/{member.seq:02d}_{safe_name}", member.invoice.file_data)

    return buf.getvalue()
