from typing import Dict, Optional, List, Sequence
from io import BytesIO
from datetime import date
import logging
import re
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Query, BackgroundTasks, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy import select, func, or_, text
from decimal import Decimal

from app.services.auth_service import requires
from app.database import get_db
from app.models.invoice import Invoice, OcrResult, LlmResult, ParsingDiff, InvoiceStatus
from app.models.reimbursement_set import ReimbursementSet, ReimbursementSetItem
from app.schemas.invoice import (
    InvoiceResponse, InvoiceListResponse, InvoiceDetailResponse,
    InvoiceUpdate, BatchUpdateRequest, BatchDeleteRequest, StatisticsResponse, UploadResponse,
    ResolveDiffRequest, CategoryBreakdownItem, TaxRateBreakdownItem,
)
from app.config import get_settings
from app.services.audit_service import log_audit_no_commit, get_client_info
from app.services.reimbursement_service import (
    compute_duplicate_warnings_for_invoices,
    count_global_duplicate_invoices,
    detect_upload_duplicate_warning,
    is_postgresql,
)
from app.rate_limit import limiter
from starlette.concurrency import run_in_threadpool
from invoice_core.parsers.structured import Budget, InvalidInput, digital_number, iter_invoices

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter()


def _select_invoice_meta():
    """Select Invoice ORM rows while deferring the heavy binary file_data column."""
    return select(Invoice).options(defer(Invoice.file_data))


def _parse_invoice_ids(invoice_ids: Optional[str]) -> Optional[List[int]]:
    if not invoice_ids:
        return None
    ids: List[int] = []
    for raw_id in invoice_ids.split(","):
        raw_id = raw_id.strip()
        if not raw_id:
            continue
        try:
            ids.append(int(raw_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="发票ID必须为整数") from exc
    if not ids:
        raise HTTPException(status_code=400, detail="发票ID不能为空")
    return ids


def _parse_date_param(value: Optional[str], field_name: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field_name} 日期格式无效，应为 YYYY-MM-DD") from exc


@router.post("/upload", response_model=List[UploadResponse])
@requires("bookkeeper")
@limiter.limit("10/minute")
async def upload_invoices(
    request: Request,
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    db: AsyncSession = Depends(get_db)
):
    """上传发票文件 (支持多文件)，上传后异步触发OCR解析"""
    results = []
    invoice_ids_to_process = []
    client_info = get_client_info(request)
    batch_seen_hashes: dict[str, str] = {}
    batch_seen_numbers: dict[str, str] = {}

    budget = Budget(max_file_bytes=settings.max_file_size)
    allowed = frozenset(settings.allowed_extensions)
    batch_formats: dict[str, dict[str, int]] = {}
    batch_warnings: dict[int, str] = {}

    for file in files:
        name = file.filename or "unknown"
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in allowed:
            results.append(UploadResponse(id=0, file_name=name, status="error",
                                          message=f"不支持的文件类型: {ext}"))
            continue

        content = await file.read(settings.max_file_size + 1)
        if len(content) > settings.max_file_size:
            results.append(UploadResponse(
                id=0, file_name=name, status="error",
                message=f"文件过大，最大支持 {settings.max_file_size // 1024 // 1024}MB",
            ))
            continue

        try:
            # Fully validate the archive before creating any invoice rows from it.
            sources = await run_in_threadpool(lambda: list(iter_invoices(name, content, budget, allowed)))
        except InvalidInput:
            results.append(UploadResponse(id=0, file_name=name, status="error",
                                          message="文件格式无效或超出批次安全限额"))
            continue
        if not sources:
            results.append(UploadResponse(id=0, file_name=name, status="error",
                                          message="未找到支持的发票文件"))
            continue

        ids = []
        for source in sources:
            member_name = source.name[:255]
            number = digital_number(source.fields)
            formats = batch_formats.setdefault(number, {}) if number else {}
            # Persistent storage currently has one original per invoice. Within this
            # request, different formats of the same digital invoice share that row.
            if formats and source.format not in formats:
                existing_id = next(iter(formats.values()))
                formats[source.format] = existing_id
                ids.append(existing_id)
                continue

            duplicate_warning = await detect_upload_duplicate_warning(
                db=db,
                content=source.data,
                candidate_number=number,
                batch_seen_hashes=batch_seen_hashes,
                batch_seen_numbers=batch_seen_numbers,
                current_file_name=member_name,
            )
            invoice = Invoice(
                file_name=member_name, file_type=source.format,
                file_data=source.data, status=InvoiceStatus.UPLOADED,
            )
            db.add(invoice)
            await db.flush()
            ids.append(invoice.id)
            if duplicate_warning:
                batch_warnings[invoice.id] = duplicate_warning
            invoice_ids_to_process.append(invoice.id)
            formats.setdefault(source.format, invoice.id)

            await log_audit_no_commit(
                db=db,
                entity_type="invoice",
                entity_id=invoice.id,
                action="upload",
                new_value={"file_name": member_name, "file_type": source.format, "file_size": len(source.data)},
                **client_info,
            )

        ids = list(dict.fromkeys(ids))
        results.append(UploadResponse(
            id=ids[0], file_name=name, status="success",
            message="上传成功，等待解析",
            duplicate_warning=batch_warnings.get(ids[0]),
            duplicate_warnings={id_: batch_warnings[id_] for id_ in ids if id_ in batch_warnings} if ext == "zip" else None,
            invoice_ids=ids if ext == "zip" else None,
        ))

    await db.commit()

    # Schedule background processing for each uploaded invoice
    for invoice_id in invoice_ids_to_process:
        background_tasks.add_task(process_invoice_background, invoice_id, user_id=client_info["user_id"])

    return results


async def process_invoice_background(invoice_id: int, max_retries: int = 3, *, user_id: str | None = None):
    """Background task to process an invoice with OCR/LLM.

    Implements exponential backoff retry logic for transient failures.
    Total attempts = 1 (initial) + max_retries, with delays of 2, 4, 8 seconds
    between retries.

    Args:
        invoice_id: ID of the invoice to process
        max_retries: Maximum number of retries after the initial attempt (default: 3,
            resulting in up to 4 total attempts)
    """
    from app.services.invoice_service import process_invoice as do_process
    from app.database import async_session_maker
    from app.services.audit_service import log_audit
    import logging
    import asyncio
    logger = logging.getLogger(__name__)

    retry_count = 0
    last_error = None

    while retry_count <= max_retries:
        async with async_session_maker() as db:
            try:
                # Update status to PROCESSING
                query = select(Invoice).where(Invoice.id == invoice_id)
                result = await db.execute(query)
                invoice = result.scalar_one_or_none()

                if not invoice:
                    logger.error(f"Invoice {invoice_id} not found")
                    return

                invoice.status = InvoiceStatus.PROCESSING
                await db.commit()

                logger.info(f"Background processing invoice {invoice_id} (attempt {retry_count + 1}/{max_retries + 1})")
                success = await do_process(invoice_id, db)

                if success:
                    logger.info(f"Invoice {invoice_id} processing completed successfully")
                    # Log successful processing
                    await log_audit(
                        db=db,
                        entity_type="invoice",
                        entity_id=invoice_id,
                        action="process_complete",
                        user_id=user_id,
                        new_value={"status": "success", "attempts": retry_count + 1}
                    )
                    return
                else:
                    last_error = "Processing returned false"
                    logger.warning(f"Invoice {invoice_id} processing returned false")

            except Exception as e:
                last_error = str(e)
                logger.error(f"Failed to process invoice {invoice_id} (attempt {retry_count + 1}): {e}")
                await db.rollback()

        retry_count += 1

        if retry_count <= max_retries:
            # Exponential backoff: 2^retry_count seconds (2, 4, 8 seconds)
            delay = 2 ** retry_count
            logger.info(f"Retrying invoice {invoice_id} in {delay} seconds...")
            await asyncio.sleep(delay)

    # All retries exhausted - mark as failed
    async with async_session_maker() as db:
        try:
            query = select(Invoice).where(Invoice.id == invoice_id)
            result = await db.execute(query)
            invoice = result.scalar_one_or_none()

            if invoice:
                # Set status back to UPLOADED so user can retry manually
                invoice.status = InvoiceStatus.UPLOADED
                await db.commit()

                # Log failed processing
                await log_audit(
                    db=db,
                    entity_type="invoice",
                    entity_id=invoice_id,
                    action="process_failed",
                    user_id=user_id,
                    new_value={"error": last_error, "attempts": max_retries + 1}
                )

            logger.error(f"Invoice {invoice_id} processing failed after {max_retries + 1} attempts: {last_error}")
        except Exception as e:
            logger.error(f"Failed to update invoice {invoice_id} status after retry exhaustion: {e}")


_PENDING_STATUSES = (
    InvoiceStatus.UPLOADED,
    InvoiceStatus.PROCESSING,
    InvoiceStatus.PENDING,
    InvoiceStatus.REVIEWING,
)
_CONFIRMED_STATUSES = (
    InvoiceStatus.CONFIRMED,
    InvoiceStatus.NOT_REIMBURSED,
)
_REIMBURSED_STATUSES = (InvoiceStatus.REIMBURSED,)

_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("云服务", re.compile(r"信息技术|云|软件|算力|存储|服务器|数据库|网络|SaaS|技术服务", re.I)),
    ("住宿", re.compile(r"住宿|酒店|宾馆|旅馆|民宿|客栈", re.I)),
    ("交通", re.compile(r"旅客运输|铁路|客票|火车|高铁|航空|机票|出行|网约车|出租车|打车|通行费|高速|交通", re.I)),
    ("餐饮", re.compile(r"餐饮|餐费|工作餐|咖啡|饮品|餐厅|饭店|酒楼", re.I)),
    ("办公", re.compile(r"办公|文具|耗材|外设|纸品|电子产品|电脑|器材", re.I)),
)

_DEMO_FIXTURE_IDS: tuple[str, ...] = (
    "demo-yunsan-cloud",
    "demo-jincheng-hotel-1",
    "demo-qingsong-db",
    "demo-jincheng-hotel-2",
    "demo-chenguang-office",
)
_DEMO_SEED_LOCK_KEY = 726310001


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def classify_invoice_category(item_name: Optional[str], seller_name: Optional[str] = None) -> str:
    """Classify an invoice into a concise financial expense category."""
    haystack = f"{item_name or ''} {seller_name or ''}".strip()
    if not haystack:
        return "其他"
    for cat, pattern in _CATEGORY_RULES:
        if pattern.search(haystack):
            return cat
    return "其他"


def _apply_invoice_filters(
    query,
    *,
    q: Optional[str] = None,
    status: Optional[InvoiceStatus] = None,
    status_group: Optional[str] = None,
    owner: Optional[str] = None,
    buyer_name: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    if status:
        query = query.where(Invoice.status == status)
    elif status_group:
        grp = status_group.strip().lower()
        if grp in ("pending", "review", "reviewing"):
            query = query.where(Invoice.status.in_(_PENDING_STATUSES))
        elif grp in ("confirmed", "unreimbursed", "to_reimburse"):
            query = query.where(Invoice.status.in_(_CONFIRMED_STATUSES))
        elif grp == "reimbursed":
            query = query.where(Invoice.status.in_(_REIMBURSED_STATUSES))
    if owner:
        query = query.where(Invoice.owner == owner)
    if buyer_name:
        query = query.where(Invoice.buyer_name == buyer_name)
    if q and q.strip():
        kw = f"%{_escape_like(q.strip())}%"
        query = query.where(
            or_(
                Invoice.invoice_number.ilike(kw, escape="\\"),
                Invoice.seller_name.ilike(kw, escape="\\"),
                Invoice.buyer_name.ilike(kw, escape="\\"),
                Invoice.item_name.ilike(kw, escape="\\"),
            )
        )
    if start_date:
        try:
            start_date_obj = date.fromisoformat(start_date)
            query = query.where(Invoice.issue_date >= start_date_obj)
        except ValueError:
            pass
    if end_date:
        try:
            end_date_obj = date.fromisoformat(end_date)
            query = query.where(Invoice.issue_date <= end_date_obj)
        except ValueError:
            pass
    return query


async def _load_invoice_enrichments(
    db: AsyncSession,
    invoices: Sequence[Invoice],
) -> tuple[Dict[int, tuple[int, str]], Dict[int, int]]:
    """Fetch reimbursement set membership and unresolved diff counts in two batched queries."""
    if not invoices:
        return {}, {}
    inv_ids = [inv.id for inv in invoices]
    set_rows = (
        await db.execute(
            select(
                ReimbursementSetItem.invoice_id,
                ReimbursementSet.id,
                ReimbursementSet.name,
            )
            .join(ReimbursementSet, ReimbursementSet.id == ReimbursementSetItem.set_id)
            .where(ReimbursementSetItem.invoice_id.in_(inv_ids))
        )
    ).all()
    set_map: Dict[int, tuple[int, str]] = {
        row.invoice_id: (row.id, row.name) for row in set_rows
    }

    diff_rows = (
        await db.execute(
            select(ParsingDiff.invoice_id, func.count(ParsingDiff.id))
            .where(
                ParsingDiff.invoice_id.in_(inv_ids),
                ParsingDiff.resolved == 0,
            )
            .group_by(ParsingDiff.invoice_id)
        )
    ).all()
    diff_map: Dict[int, int] = {row[0]: int(row[1]) for row in diff_rows}
    return set_map, diff_map


def _build_demo_pdf(
    invoice_number: str,
    issue_date: str,
    seller_name: str,
    buyer_name: str,
    total_with_tax: str,
    amount: str,
    tax_amount: str,
    tax_rate: str,
) -> bytes:
    """Create a crisp, valid single-page synthetic PDF preview with zero external dependencies."""
    import pypdfium2 as pdfium
    from PIL import Image, ImageDraw

    w, h = 1120, 740
    img = Image.new("RGB", (w, h), (255, 254, 250))
    draw = ImageDraw.Draw(img)

    seal_red = (168, 40, 29)
    ink = (56, 44, 38)
    muted = (122, 108, 98)

    # Outer voucher border & double header divider
    draw.rectangle([36, 36, w - 36, h - 36], outline=seal_red, width=3)
    draw.line([(320, 104), (800, 104)], fill=seal_red, width=2)
    draw.line([(320, 110), (800, 110)], fill=seal_red, width=1)

    # Supervision oval stamp (geometric placeholder)
    draw.ellipse([480, 48, 640, 112], outline=seal_red, width=2)
    draw.ellipse([490, 56, 630, 104], outline=seal_red, width=1)

    # QR code geometric placeholder top-left
    draw.rectangle([58, 54, 134, 130], outline=ink, width=2)
    for bx, by in ((66, 62), (108, 62), (66, 104)):
        draw.rectangle([bx, by, bx + 18, by + 18], outline=ink, width=3)
        draw.rectangle([bx + 6, by + 6, bx + 12, by + 12], fill=ink)
    draw.rectangle([94, 88, 126, 120], fill=ink)

    # Header ASCII metadata (always crisp in Pillow default font)
    draw.text((390, 68), "CHINA E-INVOICE (DEMO)", fill=seal_red)
    draw.text((770, 60), f"NO:   {invoice_number}", fill=ink)
    draw.text((770, 84), f"DATE: {issue_date}", fill=ink)

    # Grid lines matching standard Chinese e-invoice proportions
    draw.rectangle([58, 152, w - 58, 668], outline=seal_red, width=2)
    draw.line([(58, 286), (w - 58, 286)], fill=seal_red, width=2)
    draw.line([(560, 152), (560, 286)], fill=seal_red, width=2)
    draw.line([(58, 326), (w - 58, 326)], fill=seal_red, width=1)
    draw.line([(58, 514), (w - 58, 514)], fill=seal_red, width=2)
    draw.line([(58, 578), (w - 58, 578)], fill=seal_red, width=2)

    # Buyer / Seller sections
    draw.text((78, 174), "BUYER / ENTITY", fill=seal_red)
    draw.text((78, 202), f"NAME: Demo Entity ({len(buyer_name)} chars)", fill=ink)
    draw.text((78, 232), "TAX ID: 91310115MA1K4B238X", fill=muted)

    draw.text((580, 174), "SELLER / VENDOR", fill=seal_red)
    draw.text((580, 202), f"VENDOR: Synthetic Vendor ({len(seller_name)} chars)", fill=ink)
    draw.text((580, 232), f"REF: {invoice_number[-8:]}", fill=muted)

    # Items table header & row
    draw.text((78, 298), "ITEM / SERVICE", fill=seal_red)
    draw.text((620, 298), "AMOUNT", fill=seal_red)
    draw.text((790, 298), "RATE", fill=seal_red)
    draw.text((900, 298), "TAX", fill=seal_red)

    draw.text((78, 356), "Synthetic Cloud / Travel / Office Demo Line Item", fill=ink)
    draw.text((620, 356), f"CNY {amount}", fill=ink)
    draw.text((790, 356), f"{tax_rate}", fill=ink)
    draw.text((900, 356), f"CNY {tax_amount}", fill=ink)

    # Total row
    draw.text((78, 536), "TOTAL WITH TAX", fill=seal_red)
    draw.text((620, 536), f"CNY {total_with_tax}", fill=seal_red)
    draw.text((820, 536), f"(EX-TAX {amount} + TAX {tax_amount})", fill=muted)

    # Footer note
    draw.text((78, 608), "SYNTHETIC DEMO VOUCHER - FOR TESTING & SHOWCASE ONLY", fill=muted)

    doc = pdfium.PdfDocument.new()
    try:
        jbuf = BytesIO()
        img.save(jbuf, format="JPEG", quality=92)
        jbuf.seek(0)
        page = doc.new_page(w, h)
        try:
            pimg = pdfium.PdfImage.new(doc)
            pimg.load_jpeg(jbuf, inline=True, autoclose=False)
            pimg.set_matrix(pdfium.PdfMatrix(w, 0, 0, h, 0, 0))
            page.insert_obj(pimg)
            page.gen_content()
        finally:
            page.close()
        out = BytesIO()
        doc.save(out)
        return out.getvalue()
    finally:
        doc.close()


_DEMO_FIELD_BBOXES = {
    "invoice_number": [0.676, 0.068, 0.946, 0.104],
    "issue_date": [0.676, 0.102, 0.900, 0.138],
    "buyer_name": [0.062, 0.256, 0.484, 0.296],
    "buyer_tax_id": [0.062, 0.298, 0.484, 0.340],
    "seller_name": [0.510, 0.256, 0.936, 0.296],
    "seller_tax_id": [0.510, 0.298, 0.936, 0.340],
    "item_name": [0.062, 0.464, 0.520, 0.510],
    "amount": [0.546, 0.464, 0.700, 0.510],
    "tax_amount": [0.796, 0.464, 0.936, 0.510],
    "total_with_tax": [0.546, 0.706, 0.742, 0.752],
}


@router.post("/demo-seed")
@requires("admin")
async def seed_demo_invoices(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Idempotently seed 5 clearly synthetic demo invoices with concurrency-safe provenance IDs."""
    if is_postgresql(db):
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _DEMO_SEED_LOCK_KEY})

    existing = (
        await db.execute(
            _select_invoice_meta()
            .where(Invoice.demo_fixture_id.in_(_DEMO_FIXTURE_IDS))
            .order_by(Invoice.id.asc())
        )
    ).scalars().all()
    if existing:
        return {
            "seeded": False,
            "count": len(existing),
            "invoice_ids": [inv.id for inv in existing],
            "message": f"演示发票已存在（共 {len(existing)} 张）",
        }

    specs = [
        {
            "fixture_id": "demo-yunsan-cloud",
            "file_name": "demo_20261124_yunsan_cloud.pdf",
            "invoice_number": "26310000008800000101",
            "issue_date": date(2026, 11, 24),
            "buyer_name": "星云数科（上海）有限公司",
            "buyer_tax_id": "91310115MA1K4B238X",
            "seller_name": "云杉网络技术（杭州）有限公司",
            "seller_tax_id": "91330106MA2H9C512K",
            "item_name": "*信息技术服务*企业级对象存储与算力资源年包",
            "specification": "标准企业版",
            "unit": "套",
            "quantity": Decimal("1"),
            "unit_price": Decimal("3207.55"),
            "amount": Decimal("3207.55"),
            "tax_rate": "6%",
            "tax_amount": Decimal("192.45"),
            "total_with_tax": Decimal("3400.00"),
            "reimbursable_amount": None,
            "reimbursement_note": None,
            "status": InvoiceStatus.REVIEWING,
            "owner": "周明远",
            "diffs": [
                ("buyer_tax_id", "91310115MA1K4B23SX", "91310115MA1K4B238X"),
                ("tax_amount", "192.40", "192.45"),
            ],
        },
        {
            "fixture_id": "demo-jincheng-hotel-1",
            "file_name": "demo_20261122_jincheng_hotel.pdf",
            "invoice_number": "26310000008800000102",
            "issue_date": date(2026, 11, 22),
            "buyer_name": "星云数科（上海）有限公司",
            "buyer_tax_id": "91310115MA1K4B238X",
            "seller_name": "锦城悦居酒店管理有限公司",
            "seller_tax_id": "91320508MA1N6P884T",
            "item_name": "*住宿服务*商务大床房（2晚）",
            "specification": "11/20-11/22",
            "unit": "间夜",
            "quantity": Decimal("2"),
            "unit_price": Decimal("650.94"),
            "amount": Decimal("1301.89"),
            "tax_rate": "6%",
            "tax_amount": Decimal("78.11"),
            "total_with_tax": Decimal("1380.00"),
            "reimbursable_amount": Decimal("1200.00"),
            "reimbursement_note": "超出二线城市差旅标准，核定实报 ¥1,200.00",
            "status": InvoiceStatus.CONFIRMED,
            "owner": "林澈",
            "diffs": [],
        },
        {
            "fixture_id": "demo-qingsong-db",
            "file_name": "demo_20261120_qingsong_db.pdf",
            "invoice_number": "26310000008800000103",
            "issue_date": date(2026, 11, 20),
            "buyer_name": "星云数科（上海）有限公司",
            "buyer_tax_id": "91310115MA1K4B238X",
            "seller_name": "青松云计算服务有限公司",
            "seller_tax_id": "91440300MA5D2W771E",
            "item_name": "*信息技术服务*高可用数据库实例月租",
            "specification": "4C16G-HA",
            "unit": "月",
            "quantity": Decimal("1"),
            "unit_price": Decimal("886.79"),
            "amount": Decimal("886.79"),
            "tax_rate": "6%",
            "tax_amount": Decimal("53.21"),
            "total_with_tax": Decimal("940.00"),
            "reimbursable_amount": None,
            "reimbursement_note": None,
            "status": InvoiceStatus.CONFIRMED,
            "owner": "周明远",
            "diffs": [],
        },
        {
            "fixture_id": "demo-jincheng-hotel-2",
            "file_name": "demo_20261122_jincheng_hotel_dup.pdf",
            "invoice_number": "26310000008800000102",
            "issue_date": date(2026, 11, 22),
            "buyer_name": "星云数科（上海）有限公司",
            "buyer_tax_id": "91310115MA1K4B238X",
            "seller_name": "锦城悦居酒店管理有限公司",
            "seller_tax_id": "91320508MA1N6P884T",
            "item_name": "*住宿服务*商务大床房（2晚）",
            "specification": "11/20-11/22",
            "unit": "间夜",
            "quantity": Decimal("2"),
            "unit_price": Decimal("650.94"),
            "amount": Decimal("1301.89"),
            "tax_rate": "6%",
            "tax_amount": Decimal("78.11"),
            "total_with_tax": Decimal("1380.00"),
            "reimbursable_amount": None,
            "reimbursement_note": None,
            "status": InvoiceStatus.REVIEWING,
            "owner": "林澈",
            "diffs": [],
        },
        {
            "fixture_id": "demo-chenguang-office",
            "file_name": "demo_20261028_chenguang_office.pdf",
            "invoice_number": "26310000008800000105",
            "issue_date": date(2026, 10, 28),
            "buyer_name": "星云数科（上海）有限公司",
            "buyer_tax_id": "91310115MA1K4B238X",
            "seller_name": "晨光文仪商贸（上海）有限公司",
            "seller_tax_id": "91310112MA1G8K114M",
            "item_name": "*办公用品*人体工学键鼠套装与耗材",
            "specification": "M-Pro",
            "unit": "批",
            "quantity": Decimal("1"),
            "unit_price": Decimal("608.85"),
            "amount": Decimal("608.85"),
            "tax_rate": "13%",
            "tax_amount": Decimal("79.15"),
            "total_with_tax": Decimal("688.00"),
            "reimbursable_amount": None,
            "reimbursement_note": None,
            "status": InvoiceStatus.REIMBURSED,
            "owner": "许嘉宁",
            "diffs": [],
        },
    ]

    created_ids: List[int] = []
    try:
        for spec in specs:
            pdf_bytes = _build_demo_pdf(
                invoice_number=spec["invoice_number"],
                issue_date=spec["issue_date"].isoformat(),
                seller_name=spec["seller_name"],
                buyer_name=spec["buyer_name"],
                total_with_tax=f"{spec['total_with_tax']:.2f}",
                amount=f"{spec['amount']:.2f}",
                tax_amount=f"{spec['tax_amount']:.2f}",
                tax_rate=spec["tax_rate"],
            )
            inv = Invoice(
                file_name=spec["file_name"],
                file_type="pdf",
                file_data=pdf_bytes,
                invoice_number=spec["invoice_number"],
                issue_date=spec["issue_date"],
                buyer_name=spec["buyer_name"],
                buyer_tax_id=spec["buyer_tax_id"],
                seller_name=spec["seller_name"],
                seller_tax_id=spec["seller_tax_id"],
                item_name=spec["item_name"],
                specification=spec["specification"],
                unit=spec["unit"],
                quantity=spec["quantity"],
                unit_price=spec["unit_price"],
                amount=spec["amount"],
                tax_rate=spec["tax_rate"],
                tax_amount=spec["tax_amount"],
                total_with_tax=spec["total_with_tax"],
                reimbursable_amount=spec["reimbursable_amount"],
                reimbursement_note=spec["reimbursement_note"],
                field_bboxes=dict(_DEMO_FIELD_BBOXES),
                demo_fixture_id=spec["fixture_id"],
                status=spec["status"],
                owner=spec["owner"],
            )
            db.add(inv)
            await db.flush()
            created_ids.append(inv.id)

            if spec["diffs"]:
                db.add(
                    OcrResult(
                        invoice_id=inv.id,
                        invoice_number=spec["invoice_number"],
                        buyer_tax_id="91310115MA1K4B23SX",
                        tax_amount="192.40",
                        total_with_tax=f"{spec['total_with_tax']:.2f}",
                    )
                )
                db.add(
                    LlmResult(
                        invoice_id=inv.id,
                        invoice_number=spec["invoice_number"],
                        buyer_tax_id=spec["buyer_tax_id"],
                        tax_amount=f"{spec['tax_amount']:.2f}",
                        total_with_tax=f"{spec['total_with_tax']:.2f}",
                    )
                )
                for fname, ocr_val, llm_val in spec["diffs"]:
                    db.add(
                        ParsingDiff(
                            invoice_id=inv.id,
                            field_name=fname,
                            ocr_value=ocr_val,
                            llm_value=llm_val,
                            final_value=llm_val,
                            source="llm",
                            resolved=0,
                        )
                    )

        for invoice_id in created_ids:
            await log_audit_no_commit(db, "invoice", invoice_id, "demo_seed", **get_client_info(request))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        committed = (
            await db.execute(
                _select_invoice_meta()
                .where(Invoice.demo_fixture_id.in_(_DEMO_FIXTURE_IDS))
                .order_by(Invoice.id.asc())
            )
        ).scalars().all()
        return {
            "seeded": False,
            "count": len(committed),
            "invoice_ids": [inv.id for inv in committed],
            "message": f"演示发票已存在（共 {len(committed)} 张）",
        }

    return {
        "seeded": True,
        "count": len(created_ids),
        "invoice_ids": created_ids,
        "message": f"已载入 {len(created_ids)} 张合成演示发票",
    }


@router.delete("/demo-seed")
@requires("admin")
async def clear_demo_invoices(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Remove only previously seeded synthetic demo invoices identified by demo_fixture_id."""
    existing = (
        await db.execute(
            _select_invoice_meta().where(Invoice.demo_fixture_id.in_(_DEMO_FIXTURE_IDS))
        )
    ).scalars().all()
    client_info = get_client_info(request)
    count = len(existing)
    for inv in existing:
        await log_audit_no_commit(
            db=db,
            entity_type="invoice",
            entity_id=inv.id,
            action="delete",
            old_value={
                "file_name": inv.file_name,
                "invoice_number": inv.invoice_number,
                "demo_fixture_id": inv.demo_fixture_id,
            },
            **client_info,
        )
        await db.delete(inv)
    await db.commit()
    return {"deleted_count": count, "message": f"已清理 {count} 张演示发票"}


@router.get("", response_model=InvoiceListResponse)
@requires("viewer")
async def list_invoices(
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页数量"),
    q: Optional[str] = Query(None, description="关键词模糊搜索（票号/销方/购方/项目名）"),
    status: Optional[InvoiceStatus] = Query(None, description="状态筛选"),
    status_group: Optional[str] = Query(None, description="快捷状态分组: pending/confirmed/reimbursed"),
    owner: Optional[str] = Query(None, description="归属人筛选"),
    buyer_name: Optional[str] = Query(None, description="购买方抬头筛选"),
    category: Optional[str] = Query(None, description="费用科目筛选"),
    duplicate_only: bool = Query(False, description="仅显示疑似重复发票"),
    start_date: Optional[str] = Query(None, description="开始日期"),
    end_date: Optional[str] = Query(None, description="结束日期"),
    date_from: Optional[str] = Query(None, description="开始日期别名"),
    date_to: Optional[str] = Query(None, description="结束日期别名"),
    db: AsyncSession = Depends(get_db)
):
    """获取发票列表"""
    eff_start = start_date or date_from
    eff_end = end_date or date_to

    query = _apply_invoice_filters(
        _select_invoice_meta(),
        q=q,
        status=status,
        status_group=status_group,
        owner=owner,
        buyer_name=buyer_name,
        start_date=eff_start,
        end_date=eff_end,
    )

    if category or duplicate_only:
        all_rows = (await db.execute(query.order_by(Invoice.created_at.desc()))).scalars().all()
        dup_warnings = await compute_duplicate_warnings_for_invoices(db, all_rows)
        filtered = []
        for inv in all_rows:
            if duplicate_only and inv.id not in dup_warnings:
                continue
            if category and classify_invoice_category(inv.item_name, inv.seller_name) != category:
                continue
            filtered.append(inv)
        total = len(filtered)
        start_idx = (page - 1) * page_size
        invoices = filtered[start_idx : start_idx + page_size]
    else:
        count_stmt = _apply_invoice_filters(
            select(func.count(Invoice.id)),
            q=q,
            status=status,
            status_group=status_group,
            owner=owner,
            buyer_name=buyer_name,
            start_date=eff_start,
            end_date=eff_end,
        )
        total = await db.scalar(count_stmt) or 0
        result = await db.execute(
            query.order_by(Invoice.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        invoices = result.scalars().all()
        dup_warnings = await compute_duplicate_warnings_for_invoices(db, invoices)

    set_map, diff_map = await _load_invoice_enrichments(db, invoices)

    items = []
    for inv in invoices:
        resp = InvoiceResponse.model_validate(inv)
        resp.duplicate_warning = dup_warnings.get(inv.id)
        resp.category = classify_invoice_category(inv.item_name, inv.seller_name)
        if inv.id in set_map:
            resp.reimbursement_set_id, resp.reimbursement_set_name = set_map[inv.id]
        resp.unresolved_diff_count = diff_map.get(inv.id, 0)
        items.append(resp)

    return InvoiceListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size
    )


@router.get("/statistics", response_model=StatisticsResponse)
@requires("viewer")
async def get_statistics(
    invoice_ids: Optional[str] = Query(None, description="发票ID列表，逗号分隔"),
    q: Optional[str] = Query(None, description="关键词模糊搜索"),
    status: Optional[InvoiceStatus] = Query(None, description="状态筛选"),
    status_group: Optional[str] = Query(None, description="快捷状态分组"),
    owner: Optional[str] = Query(None, description="归属人筛选"),
    buyer_name: Optional[str] = Query(None, description="购买方抬头筛选"),
    category: Optional[str] = Query(None, description="费用科目筛选"),
    duplicate_only: bool = Query(False, description="仅统计疑似重复发票"),
    start_date: Optional[str] = Query(None, description="开始日期"),
    end_date: Optional[str] = Query(None, description="结束日期"),
    date_from: Optional[str] = Query(None, description="开始日期别名"),
    date_to: Optional[str] = Query(None, description="结束日期别名"),
    db: AsyncSession = Depends(get_db)
):
    """获取筛选条件下的全量发票统计数据"""
    eff_start = start_date or date_from
    eff_end = end_date or date_to

    query = _apply_invoice_filters(
        _select_invoice_meta(),
        q=q,
        status=status,
        status_group=status_group,
        owner=owner,
        buyer_name=buyer_name,
        start_date=eff_start,
        end_date=eff_end,
    )

    ids = _parse_invoice_ids(invoice_ids)
    if ids:
        query = query.where(Invoice.id.in_(ids))

    result = await db.execute(query)
    invoices = result.scalars().all()
    dup_warnings = await compute_duplicate_warnings_for_invoices(db, invoices)

    if category or duplicate_only:
        invoices = [
            inv for inv in invoices
            if (not duplicate_only or inv.id in dup_warnings)
            and (not category or classify_invoice_category(inv.item_name, inv.seller_name) == category)
        ]

    # Global lightweight metadata (buyers, owners, global status tab counts)
    all_meta_rows = (
        await db.execute(select(Invoice.id, Invoice.status, Invoice.buyer_name, Invoice.owner))
    ).all()
    buyer_freq: Dict[str, int] = {}
    owner_set: set[str] = set()
    g_pending = 0
    g_confirmed = 0
    g_reimbursed = 0
    for row in all_meta_rows:
        if row.buyer_name and row.buyer_name.strip():
            b = row.buyer_name.strip()
            buyer_freq[b] = buyer_freq.get(b, 0) + 1
        if row.owner and row.owner.strip():
            owner_set.add(row.owner.strip())
        if row.status in _PENDING_STATUSES:
            g_pending += 1
        elif row.status in _CONFIRMED_STATUSES:
            g_confirmed += 1
        elif row.status in _REIMBURSED_STATUSES:
            g_reimbursed += 1

    buyers_sorted = [b for b, _ in sorted(buyer_freq.items(), key=lambda x: (-x[1], x[0]))]
    owners_sorted = sorted(owner_set)

    # Global duplicate count without loading file_data blobs into Python
    if len(invoices) == len(all_meta_rows):
        global_dup_count = sum(1 for inv in invoices if inv.id in dup_warnings)
    else:
        global_dup_count = await count_global_duplicate_invoices(db)

    count = len(invoices)
    total_amount = Decimal("0.00")
    total_tax = Decimal("0.00")
    total_with_tax = Decimal("0.00")
    total_reimbursable = Decimal("0.00")
    pending_count = 0
    confirmed_count = 0
    reimbursed_count = 0
    duplicate_count = 0
    status_breakdown: Dict[str, int] = {}
    cat_agg: Dict[str, list] = {}
    tax_agg: Dict[str, list] = {}

    for inv in invoices:
        amt = inv.amount or Decimal("0.00")
        tax = inv.tax_amount or Decimal("0.00")
        wt = inv.total_with_tax or Decimal("0.00")
        reimb = inv.reimbursable_amount if inv.reimbursable_amount is not None else wt

        total_amount += amt
        total_tax += tax
        total_with_tax += wt
        total_reimbursable += reimb

        st_val = inv.status.value if inv.status else "未知"
        status_breakdown[st_val] = status_breakdown.get(st_val, 0) + 1
        if inv.status in _PENDING_STATUSES:
            pending_count += 1
        elif inv.status in _CONFIRMED_STATUSES:
            confirmed_count += 1
        elif inv.status in _REIMBURSED_STATUSES:
            reimbursed_count += 1

        if inv.id in dup_warnings:
            duplicate_count += 1

        cat = classify_invoice_category(inv.item_name, inv.seller_name)
        if cat not in cat_agg:
            cat_agg[cat] = [0, Decimal("0.00"), Decimal("0.00")]
        cat_agg[cat][0] += 1
        cat_agg[cat][1] += amt
        cat_agg[cat][2] += wt

        rate_key = (inv.tax_rate or "免税/未知").strip() or "免税/未知"
        if rate_key not in tax_agg:
            tax_agg[rate_key] = [0, Decimal("0.00")]
        tax_agg[rate_key][0] += 1
        tax_agg[rate_key][1] += tax

    category_breakdown = [
        CategoryBreakdownItem(category=k, count=v[0], amount=v[1], total_with_tax=v[2])
        for k, v in sorted(cat_agg.items(), key=lambda x: (-x[1][1], x[0]))
    ]
    tax_rate_breakdown = [
        TaxRateBreakdownItem(tax_rate=k, count=v[0], tax_amount=v[1])
        for k, v in sorted(tax_agg.items(), key=lambda x: (-x[1][1], x[0]))
    ]

    return StatisticsResponse(
        count=count,
        total_count=count,
        pending_count=pending_count,
        confirmed_count=confirmed_count,
        reimbursed_count=reimbursed_count,
        duplicate_count=duplicate_count,
        total_amount=total_amount,
        total_tax=total_tax,
        total_with_tax=total_with_tax,
        total_reimbursable=total_reimbursable,
        status_breakdown=status_breakdown,
        category_breakdown=category_breakdown,
        tax_rate_breakdown=tax_rate_breakdown,
        buyers=buyers_sorted,
        owners=owners_sorted,
        global_counts={
            "all": len(all_meta_rows),
            "pending": g_pending,
            "duplicate": global_dup_count,
            "confirmed": g_confirmed,
            "reimbursed": g_reimbursed,
        },
    )


@router.get("/{invoice_id}", response_model=InvoiceDetailResponse)
@requires("viewer")
async def get_invoice(
    invoice_id: int,
    db: AsyncSession = Depends(get_db)
):
    """获取发票详情"""
    query = _select_invoice_meta().where(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    # Load related data
    ocr_query = select(OcrResult).where(OcrResult.invoice_id == invoice_id)
    ocr_result = await db.execute(ocr_query)
    ocr = ocr_result.scalar_one_or_none()

    llm_query = select(LlmResult).where(LlmResult.invoice_id == invoice_id)
    llm_result = await db.execute(llm_query)
    llm = llm_result.scalar_one_or_none()

    diff_query = select(ParsingDiff).where(ParsingDiff.invoice_id == invoice_id)
    diff_result = await db.execute(diff_query)
    diffs = diff_result.scalars().all()

    dup_warnings = await compute_duplicate_warnings_for_invoices(db, [invoice])
    set_map, diff_map = await _load_invoice_enrichments(db, [invoice])
    set_id, set_name = set_map.get(invoice.id, (None, None))

    # Build response dict from invoice to avoid lazy loading issues
    invoice_dict = {
        "id": invoice.id,
        "file_name": invoice.file_name,
        "file_type": invoice.file_type,
        "status": invoice.status,
        "owner": invoice.owner,
        "duplicate_warning": dup_warnings.get(invoice.id),
        "invoice_number": invoice.invoice_number,
        "issue_date": invoice.issue_date,
        "buyer_name": invoice.buyer_name,
        "buyer_tax_id": invoice.buyer_tax_id,
        "seller_name": invoice.seller_name,
        "seller_tax_id": invoice.seller_tax_id,
        "item_name": invoice.item_name,
        "total_with_tax": invoice.total_with_tax,
        "specification": invoice.specification,
        "unit": invoice.unit,
        "quantity": invoice.quantity,
        "unit_price": invoice.unit_price,
        "amount": invoice.amount,
        "tax_rate": invoice.tax_rate,
        "tax_amount": invoice.tax_amount,
        "reimbursable_amount": invoice.reimbursable_amount,
        "reimbursement_note": invoice.reimbursement_note,
        "field_bboxes": invoice.field_bboxes,
        "category": classify_invoice_category(invoice.item_name, invoice.seller_name),
        "reimbursement_set_id": set_id,
        "reimbursement_set_name": set_name,
        "unresolved_diff_count": diff_map.get(invoice.id, 0),
        "created_at": invoice.created_at,
        "updated_at": invoice.updated_at,
        "ocr_result": ocr,
        "llm_result": llm,
        "parsing_diffs": list(diffs),
    }

    return InvoiceDetailResponse.model_validate(invoice_dict)


@router.get("/{invoice_id}/file")
@requires("viewer")
async def get_invoice_file(
    invoice_id: int,
    inline: bool = Query(False, description="内联预览模式（Content-Disposition: inline）"),
    download: bool = Query(False, description="附件下载模式（Content-Disposition: attachment）"),
    db: AsyncSession = Depends(get_db)
):
    """获取发票原始文件（支持 ?inline=1 内联预览与 ?download=1 附件下载）"""
    from fastapi.responses import Response
    from urllib.parse import quote

    query = select(Invoice).where(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    content_type_map = {
        "pdf": "application/pdf",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png"
    }

    ext = (invoice.file_type or "bin").lower().lstrip(".")
    ascii_fallback = f"invoice_{invoice_id}.{ext}"
    encoded_filename = quote(invoice.file_name or ascii_fallback)
    disposition = "attachment" if download or ext in {"xml", "ofd"} else "inline"

    return Response(
        content=invoice.file_data,
        media_type=content_type_map.get(ext, "application/octet-stream"),
        headers={
            "Content-Disposition": f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_filename}',
            "X-Content-Type-Options": "nosniff",
        }
    )


async def _do_update_invoice(
    invoice_id: int,
    update_data: InvoiceUpdate,
    request: Request,
    db: AsyncSession,
) -> InvoiceResponse:
    query = _select_invoice_meta().where(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    # Capture old values for audit
    update_dict = update_data.model_dump(exclude_unset=True)
    old_values = {key: getattr(invoice, key) for key in update_dict.keys()}
    for key, value in old_values.items():
        if hasattr(value, 'value'):
            old_values[key] = value.value
        elif hasattr(value, 'isoformat'):
            old_values[key] = value.isoformat()
        elif isinstance(value, Decimal):
            old_values[key] = str(value)

    for key, value in update_dict.items():
        setattr(invoice, key, value)

    client_info = get_client_info(request)
    new_values = update_dict.copy()
    for key, value in new_values.items():
        if hasattr(value, 'value'):
            new_values[key] = value.value
        elif hasattr(value, 'isoformat'):
            new_values[key] = value.isoformat()
        elif isinstance(value, Decimal):
            new_values[key] = str(value)

    await log_audit_no_commit(
        db=db,
        entity_type="invoice",
        entity_id=invoice_id,
        action="update",
        old_value=old_values,
        new_value=new_values,
        **client_info,
    )

    await db.commit()
    await db.refresh(invoice)

    dup_warnings: Dict[int, str] = {}
    set_map: Dict[int, tuple[int, str]] = {}
    diff_map: Dict[int, int] = {}
    try:
        dup_warnings = await compute_duplicate_warnings_for_invoices(db, [invoice])
        set_map, diff_map = await _load_invoice_enrichments(db, [invoice])
    except Exception as exc:
        logger.warning("Post-commit invoice enrichment failed for invoice %s: %s", invoice.id, exc)

    resp = InvoiceResponse.model_validate(invoice)
    resp.duplicate_warning = dup_warnings.get(invoice.id)
    resp.category = classify_invoice_category(invoice.item_name, invoice.seller_name)
    if invoice.id in set_map:
        resp.reimbursement_set_id, resp.reimbursement_set_name = set_map[invoice.id]
    resp.unresolved_diff_count = diff_map.get(invoice.id, 0)
    return resp


@router.put("/{invoice_id}", response_model=InvoiceResponse)
@requires("bookkeeper")
async def update_invoice(
    invoice_id: int,
    update_data: InvoiceUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """更新发票信息（PUT）"""
    return await _do_update_invoice(invoice_id, update_data, request, db)


@router.patch("/{invoice_id}", response_model=InvoiceResponse)
@requires("bookkeeper")
async def patch_invoice(
    invoice_id: int,
    update_data: InvoiceUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """局部更新发票信息（PATCH）"""
    return await _do_update_invoice(invoice_id, update_data, request, db)


@router.post("/batch-update")
@requires("bookkeeper")
@limiter.limit("30/minute")
async def batch_update_invoices(
    request: Request,
    batch_request: BatchUpdateRequest,
    db: AsyncSession = Depends(get_db)
):
    """批量更新发票状态/归属人"""
    query = select(Invoice).where(Invoice.id.in_(batch_request.invoice_ids))
    result = await db.execute(query)
    invoices = result.scalars().all()

    client_info = get_client_info(request)
    updated_count = 0
    for invoice in invoices:
        old_values = {}
        new_values = {}
        if batch_request.status is not None:
            old_values["status"] = invoice.status.value if invoice.status else None
            invoice.status = batch_request.status
            new_values["status"] = batch_request.status.value
        if batch_request.owner is not None:
            old_values["owner"] = invoice.owner
            invoice.owner = batch_request.owner
            new_values["owner"] = batch_request.owner
        updated_count += 1

        # Audit log for each invoice
        await log_audit_no_commit(
            db=db,
            entity_type="invoice",
            entity_id=invoice.id,
            action="batch_update",
            old_value=old_values,
            new_value=new_values,
            **client_info,
        )

    await db.commit()

    return {
        "message": f"成功更新 {updated_count} 张发票",
        "updated_count": updated_count
    }


@router.post("/batch-delete")
@requires("bookkeeper")
@limiter.limit("20/minute")
async def batch_delete_invoices(
    request: Request,
    batch_request: BatchDeleteRequest,
    db: AsyncSession = Depends(get_db)
):
    """批量删除发票及其关联数据"""
    if not batch_request.invoice_ids:
        raise HTTPException(status_code=400, detail="请选择要删除的发票")

    # Query invoices to delete
    query = select(Invoice).where(Invoice.id.in_(batch_request.invoice_ids))
    result = await db.execute(query)
    invoices = result.scalars().all()

    if not invoices:
        raise HTTPException(status_code=404, detail="未找到要删除的发票")

    client_info = get_client_info(request)
    deleted_count = 0
    for invoice in invoices:
        # Audit log for each deletion
        await log_audit_no_commit(
            db=db,
            entity_type="invoice",
            entity_id=invoice.id,
            action="delete",
            old_value={"file_name": invoice.file_name, "invoice_number": invoice.invoice_number},
            **client_info,
        )
        await db.delete(invoice)
        deleted_count += 1

    await db.commit()

    return {
        "message": f"成功删除 {deleted_count} 张发票",
        "deleted_count": deleted_count
    }


@router.post("/batch-reprocess")
@requires("bookkeeper")
@limiter.limit("5/minute")
async def batch_reprocess_invoices(
    request: Request,
    background_tasks: BackgroundTasks,
    batch_request: BatchDeleteRequest,  # Reuse for invoice_ids
    db: AsyncSession = Depends(get_db)
):
    """批量重新解析发票（清除旧的OCR/LLM结果，重新处理）"""
    import logging
    logger = logging.getLogger(__name__)

    if not batch_request.invoice_ids:
        raise HTTPException(status_code=400, detail="请选择要重新解析的发票")

    # Query invoices to reprocess
    query = select(Invoice).where(Invoice.id.in_(batch_request.invoice_ids))
    result = await db.execute(query)
    invoices = result.scalars().all()

    if not invoices:
        raise HTTPException(status_code=404, detail="未找到要重新解析的发票")

    client_info = get_client_info(request)
    # Clear old parsing results and reset invoice fields
    for invoice in invoices:
        # Delete old OCR results
        ocr_query = select(OcrResult).where(OcrResult.invoice_id == invoice.id)
        ocr_result = await db.execute(ocr_query)
        for ocr in ocr_result.scalars().all():
            await db.delete(ocr)

        # Delete old LLM results
        llm_query = select(LlmResult).where(LlmResult.invoice_id == invoice.id)
        llm_result = await db.execute(llm_query)
        for llm in llm_result.scalars().all():
            await db.delete(llm)

        # Delete old parsing diffs
        diff_query = select(ParsingDiff).where(ParsingDiff.invoice_id == invoice.id)
        diff_result = await db.execute(diff_query)
        for diff in diff_result.scalars().all():
            await db.delete(diff)

        # Reset invoice fields
        invoice.invoice_number = None
        invoice.issue_date = None
        invoice.buyer_name = None
        invoice.buyer_tax_id = None
        invoice.seller_name = None
        invoice.seller_tax_id = None
        invoice.item_name = None
        invoice.total_with_tax = None
        invoice.amount = None
        invoice.tax_amount = None
        invoice.tax_rate = None
        invoice.status = InvoiceStatus.UPLOADED
        await log_audit_no_commit(db, "invoice", invoice.id, "reprocess", **client_info)

    await db.commit()
    logger.info(f"Cleared old parsing results for {len(invoices)} invoices, scheduling reprocess")

    # Schedule background processing
    for invoice in invoices:
        background_tasks.add_task(process_invoice_background, invoice.id, user_id=client_info["user_id"])

    return {
        "message": f"已清除 {len(invoices)} 张发票的旧解析结果，正在重新解析",
        "count": len(invoices)
    }


@router.post("/{invoice_id}/process")
@requires("bookkeeper")
async def process_invoice(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db)
):
    """处理发票：运行OCR解析"""
    from app.services.invoice_service import process_invoice as do_process

    query = select(Invoice).where(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    success = await do_process(invoice_id, db)

    if success:
        await log_audit_no_commit(db, "invoice", invoice_id, "process", **get_client_info(request))
        await db.commit()
        return {"message": "解析成功", "invoice_id": invoice_id}
    else:
        raise HTTPException(status_code=500, detail="解析失败")


@router.delete("/{invoice_id}")
@requires("bookkeeper")
async def delete_invoice(
    invoice_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """删除发票"""
    query = select(Invoice).where(Invoice.id == invoice_id)
    result = await db.execute(query)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    # Audit log
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db,
        entity_type="invoice",
        entity_id=invoice_id,
        action="delete",
        old_value={"file_name": invoice.file_name, "invoice_number": invoice.invoice_number},
        **client_info,
    )

    await db.delete(invoice)
    await db.commit()

    return {"message": "删除成功"}


@router.post("/{invoice_id}/diffs/{diff_id}/resolve")
@requires("bookkeeper")
async def resolve_diff(
    invoice_id: int,
    diff_id: int,
    resolve_request: ResolveDiffRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """解决解析差异，选择OCR、LLM或自定义值"""
    from datetime import datetime
    from decimal import Decimal as Dec

    # Get the diff
    diff_query = select(ParsingDiff).where(
        ParsingDiff.id == diff_id,
        ParsingDiff.invoice_id == invoice_id
    )
    diff_result = await db.execute(diff_query)
    diff = diff_result.scalar_one_or_none()

    if not diff:
        raise HTTPException(status_code=404, detail="差异记录不存在")

    # Capture old value for audit
    old_diff_value = {
        "field_name": diff.field_name,
        "final_value": diff.final_value,
        "source": diff.source,
        "resolved": diff.resolved,
    }

    # Determine the final value
    if resolve_request.source == 'ocr':
        final_value = diff.ocr_value
    elif resolve_request.source == 'llm':
        final_value = diff.llm_value
    elif resolve_request.source == 'custom':
        final_value = resolve_request.custom_value
    else:
        raise HTTPException(status_code=400, detail="无效的来源类型")

    # Update the diff
    diff.final_value = final_value
    diff.source = resolve_request.source
    diff.resolved = 1

    # Get the invoice and update the corresponding field
    invoice_query = select(Invoice).where(Invoice.id == invoice_id)
    invoice_result = await db.execute(invoice_query)
    invoice = invoice_result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    # Update the invoice field based on field_name
    field_name = diff.field_name
    if final_value is not None:
        if field_name == 'issue_date':
            try:
                invoice.issue_date = datetime.strptime(final_value, '%Y-%m-%d').date()
            except ValueError:
                pass
        elif field_name in ['total_with_tax', 'amount', 'tax_amount', 'quantity', 'unit_price']:
            try:
                setattr(invoice, field_name, Dec(final_value))
            except (ValueError, TypeError):
                pass
        else:
            setattr(invoice, field_name, final_value)

    # Check if all diffs are resolved
    all_diffs_query = select(ParsingDiff).where(ParsingDiff.invoice_id == invoice_id)
    all_diffs_result = await db.execute(all_diffs_query)
    all_diffs = all_diffs_result.scalars().all()

    all_resolved = all(d.resolved == 1 for d in all_diffs)
    if all_resolved:
        invoice.status = InvoiceStatus.CONFIRMED

    # Audit log for diff resolution
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db,
        entity_type="parsing_diff",
        entity_id=diff_id,
        action="resolve",
        old_value=old_diff_value,
        new_value={
            "field_name": field_name,
            "final_value": final_value,
            "source": resolve_request.source,
            "resolved": 1,
            "invoice_id": invoice_id,
        },
        **client_info,
    )

    await db.commit()

    return {
        "message": "差异已解决",
        "field_name": field_name,
        "final_value": final_value,
        "all_resolved": all_resolved
    }


@router.post("/{invoice_id}/confirm")
@requires("bookkeeper")
async def confirm_invoice(
    invoice_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """确认发票，标记所有差异为已解决。"""
    # Get invoice
    invoice_query = _select_invoice_meta().where(Invoice.id == invoice_id)
    invoice_result = await db.execute(invoice_query)
    invoice = invoice_result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(status_code=404, detail="发票不存在")

    if invoice.status == InvoiceStatus.REIMBURSED:
        raise HTTPException(
            status_code=400,
            detail="已报销发票不可再次确认，如需修改请先撤回至待校对状态。",
        )

    critical_fields = [
        "invoice_number",
        "issue_date",
        "total_with_tax",
        "buyer_name",
        "buyer_tax_id",
        "seller_name",
        "seller_tax_id",
        "item_name",
    ]
    missing_fields = [field for field in critical_fields if not getattr(invoice, field)]
    if missing_fields:
        raise HTTPException(
            status_code=400,
            detail="无法确认：必填字段缺失，请补全后再确认。"
        )

    # Check if LLM result exists
    llm_query = select(LlmResult).where(LlmResult.invoice_id == invoice_id)
    llm_result = await db.execute(llm_query)
    llm = llm_result.scalar_one_or_none()
    has_llm = llm is not None

    # Get parsing diffs to verify comparison exists
    diffs_query = select(ParsingDiff).where(ParsingDiff.invoice_id == invoice_id)
    diffs_result = await db.execute(diffs_query)
    diffs = diffs_result.scalars().all()

    if has_llm and not diffs:
        raise HTTPException(
            status_code=400,
            detail="无法确认：缺少OCR和LLM的比对结果。请重新解析发票。"
        )

    # Mark all diffs as resolved
    for diff in diffs:
        if diff.resolved == 0:
            # Use existing final_value or ocr_value as default
            if not diff.final_value:
                diff.final_value = diff.ocr_value or diff.llm_value
            diff.resolved = 1

    # Update invoice status
    old_status = invoice.status.value if invoice.status else None
    invoice.status = InvoiceStatus.CONFIRMED

    # Audit log for confirmation
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db,
        entity_type="invoice",
        entity_id=invoice_id,
        action="confirm",
        old_value={"status": old_status},
        new_value={
            "status": InvoiceStatus.CONFIRMED.value,
            "resolved_diffs": len(diffs),
            "source": "llm" if has_llm else "ocr",
        },
        **client_info,
    )

    await db.commit()

    return {"message": "发票已确认", "resolved_count": len(diffs)}


@router.get("/export/csv")
@requires("viewer")
@limiter.limit("10/minute")
async def export_invoices_csv(
    request: Request,
    invoice_ids: Optional[str] = Query(None, description="发票ID列表，逗号分隔"),
    q: Optional[str] = Query(None, description="关键词筛选"),
    status: Optional[InvoiceStatus] = Query(None, description="状态筛选"),
    owner: Optional[str] = Query(None, description="归属人筛选"),
    buyer_name: Optional[str] = Query(None, description="购买方筛选"),
    start_date: Optional[str] = Query(None, description="开始日期"),
    end_date: Optional[str] = Query(None, description="结束日期"),
    db: AsyncSession = Depends(get_db)
):
    """导出发票为CSV格式"""
    import csv
    from urllib.parse import quote

    query = _apply_invoice_filters(
        _select_invoice_meta(),
        q=q,
        status=status,
        owner=owner,
        buyer_name=buyer_name,
    )

    ids = _parse_invoice_ids(invoice_ids)
    if ids:
        query = query.where(Invoice.id.in_(ids))
    start_date_obj = _parse_date_param(start_date, "start_date")
    if start_date_obj:
        query = query.where(Invoice.issue_date >= start_date_obj)
    end_date_obj = _parse_date_param(end_date, "end_date")
    if end_date_obj:
        query = query.where(Invoice.issue_date <= end_date_obj)

    query = query.order_by(Invoice.created_at.desc())
    result = await db.execute(query)
    invoices = result.scalars().all()

    # Create CSV content
    output = BytesIO()
    # Write BOM for Excel compatibility with Chinese characters
    output.write(b'\xef\xbb\xbf')

    import codecs
    writer = csv.writer(codecs.getwriter('utf-8')(output))

    # Header row
    writer.writerow([
        '发票号码', '开票日期', '购买方名称', '购买方纳税人识别号',
        '销售方名称', '销售方纳税人识别号', '项目名称',
        '金额', '税额', '价税合计', '税率',
        '状态', '归属人', '文件名', '创建时间'
    ])

    # Data rows
    for inv in invoices:
        writer.writerow([
            inv.invoice_number or '',
            str(inv.issue_date) if inv.issue_date else '',
            inv.buyer_name or '',
            inv.buyer_tax_id or '',
            inv.seller_name or '',
            inv.seller_tax_id or '',
            inv.item_name or '',
            str(inv.amount) if inv.amount else '',
            str(inv.tax_amount) if inv.tax_amount else '',
            str(inv.total_with_tax) if inv.total_with_tax else '',
            inv.tax_rate or '',
            inv.status.value if inv.status else '',
            inv.owner or '',
            inv.file_name or '',
            inv.created_at.strftime('%Y-%m-%d %H:%M:%S') if inv.created_at else ''
        ])

    output.seek(0)

    filename = quote('发票导出.csv')
    return StreamingResponse(
        output,
        media_type='text/csv; charset=utf-8',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{filename}"
        }
    )


@router.get("/export/excel")
@requires("viewer")
@limiter.limit("10/minute")
async def export_invoices_excel(
    request: Request,
    invoice_ids: Optional[str] = Query(None, description="发票ID列表，逗号分隔"),
    q: Optional[str] = Query(None, description="关键词筛选"),
    status: Optional[InvoiceStatus] = Query(None, description="状态筛选"),
    owner: Optional[str] = Query(None, description="归属人筛选"),
    buyer_name: Optional[str] = Query(None, description="购买方筛选"),
    start_date: Optional[str] = Query(None, description="开始日期"),
    end_date: Optional[str] = Query(None, description="结束日期"),
    db: AsyncSession = Depends(get_db)
):
    """导出发票为Excel格式"""
    from urllib.parse import quote

    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment, Border, Side
    except ImportError:
        raise HTTPException(status_code=500, detail="Excel导出需要安装openpyxl库")

    query = _apply_invoice_filters(
        _select_invoice_meta(),
        q=q,
        status=status,
        owner=owner,
        buyer_name=buyer_name,
    )

    ids = _parse_invoice_ids(invoice_ids)
    if ids:
        query = query.where(Invoice.id.in_(ids))
    start_date_obj = _parse_date_param(start_date, "start_date")
    if start_date_obj:
        query = query.where(Invoice.issue_date >= start_date_obj)
    end_date_obj = _parse_date_param(end_date, "end_date")
    if end_date_obj:
        query = query.where(Invoice.issue_date <= end_date_obj)

    query = query.order_by(Invoice.created_at.desc())
    result = await db.execute(query)
    invoices = result.scalars().all()

    # Create workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "发票列表"

    # Header row
    headers = [
        '发票号码', '开票日期', '购买方名称', '购买方纳税人识别号',
        '销售方名称', '销售方纳税人识别号', '项目名称',
        '金额', '税额', '价税合计', '税率',
        '状态', '归属人', '文件名', '创建时间'
    ]

    header_font = Font(bold=True)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )

    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.border = thin_border
        cell.alignment = Alignment(horizontal='center')

    # Data rows
    for row, inv in enumerate(invoices, 2):
        data = [
            inv.invoice_number or '',
            str(inv.issue_date) if inv.issue_date else '',
            inv.buyer_name or '',
            inv.buyer_tax_id or '',
            inv.seller_name or '',
            inv.seller_tax_id or '',
            inv.item_name or '',
            float(inv.amount) if inv.amount else '',
            float(inv.tax_amount) if inv.tax_amount else '',
            float(inv.total_with_tax) if inv.total_with_tax else '',
            inv.tax_rate or '',
            inv.status.value if inv.status else '',
            inv.owner or '',
            inv.file_name or '',
            inv.created_at.strftime('%Y-%m-%d %H:%M:%S') if inv.created_at else ''
        ]

        for col, value in enumerate(data, 1):
            cell = ws.cell(row=row, column=col, value=value)
            cell.border = thin_border

    # Auto-adjust column widths
    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = min(max_length + 2, 50)
        ws.column_dimensions[column].width = adjusted_width

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    filename = quote('发票导出.xlsx')
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{filename}"
        }
    )
