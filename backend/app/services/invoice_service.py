"""Invoice processing service."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Dict, Any, Tuple
from sqlalchemy import delete

from app.models.invoice import Invoice, OcrResult, LlmResult, ParsingDiff, InvoiceStatus
from app.services.ocr_service import get_ocr_service, get_field_extractor
from app.services.llm_service import get_llm_service
from app.config import get_settings
from invoice_core.parsers.pdf_text import extract_pdf_field_bboxes, render_pdf_pages
from invoice_core.parsers.structured import Budget, STRUCTURED_FORMATS, iter_invoices
from invoice_core.reconcile import (
    COMPARABLE_FIELDS,
    NUMERIC_FIELDS,
    _compare_and_resolve,
    _normalize_value,
    _values_are_equal,
)

logger = logging.getLogger(__name__)
settings = get_settings()

# Separate thread pools for OCR and LLM to maximize throughput
# OCR is CPU-bound (image processing), LLM is I/O-bound (API calls)
# Using separate pools prevents one from blocking the other
_ocr_workers = 1 if settings.history_enabled else settings.ocr_max_workers
_ocr_executor = ThreadPoolExecutor(max_workers=_ocr_workers)
_llm_executor = ThreadPoolExecutor(max_workers=settings.llm_max_workers)
logger.info(f"Initialized thread pools: OCR={_ocr_workers}, LLM={settings.llm_max_workers}")


def _reset_extracted_fields(invoice: Invoice) -> None:
    """Reset extracted fields to avoid stale values on reprocess."""
    for field_name in COMPARABLE_FIELDS:
        setattr(invoice, field_name, None)


def _run_ocr(file_data: bytes, file_type: str, offline: bool) -> Tuple[str, float, Dict[str, Any]]:
    """Run OCR processing in a separate thread.

    Args:
        file_data: Raw file bytes
        file_type: File type (pdf, jpg, png, etc.)

    Returns:
        Tuple of (raw_text, confidence, extracted_fields)
    """
    if file_type in STRUCTURED_FORMATS:
        budget = Budget(max_file_bytes=settings.max_file_size)
        source = next(iter_invoices(f"invoice.{file_type}", file_data, budget), None)
        return "", 1.0, source.fields if source else {}

    ocr_service = get_ocr_service()
    extractor = get_field_extractor()

    if file_type == 'pdf':
        raw_text, confidence, ocr_lines = ocr_service.process_pdf(file_data, offline=offline)
    else:
        raw_text, confidence, ocr_lines = ocr_service.process_image(file_data, offline=offline)

    ocr_fields = extractor.extract_fields(raw_text, ocr_lines)
    return raw_text, confidence, ocr_fields


def _run_llm_vision(file_data: bytes, file_type: str) -> Dict[str, Any]:
    """Run LLM vision parsing in a separate thread.

    Args:
        file_data: Raw file bytes
        file_type: File type (pdf, jpg, png, etc.)

    Returns:
        Dictionary of extracted fields
    """
    llm_service = get_llm_service()

    if not llm_service.is_available or not llm_service.supports_vision():
        return {}

    # Determine MIME type
    mime_map = {
        'pdf': 'application/pdf',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
    }
    mime_type = mime_map.get(file_type, 'image/png')

    # For PDF, we need to convert first page to image
    if file_type == 'pdf':
        try:
            from io import BytesIO

            # Use higher DPI (300) for better text recognition in PDFs
            # Some PDFs have text rendered as graphics which need higher resolution
            images = render_pdf_pages(file_data, dpi=300, first_page=1, last_page=1)
            if images:
                # Convert PIL Image to bytes with high quality
                buffer = BytesIO()
                images[0].save(buffer, format='PNG', optimize=False)
                file_data = buffer.getvalue()
                mime_type = 'image/png'
                logger.info(f"PDF converted to image: {images[0].size[0]}x{images[0].size[1]} pixels, {len(file_data)} bytes")
            else:
                logger.warning("Failed to convert PDF to image for LLM vision")
                return {}
        except Exception as e:
            logger.error(f"PDF to image conversion failed: {e}")
            return {}

    return llm_service.parse_invoice_from_image(file_data, mime_type)


def _has_meaningful_fields(fields: Dict[str, Any]) -> bool:
    """Check if parsed fields contain any meaningful values."""
    if not fields:
        return False
    for value in fields.values():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return True
    return False


@dataclass
class ParsedInvoice:
    raw_text: str
    ocr: dict
    llm: dict
    fields: dict
    diffs: list
    bboxes: dict


async def parse_original(data, file_type, *, allow_external_llm=False):
    """Compute without an open database transaction. External vision is opt-in."""
    loop = asyncio.get_running_loop()
    ocr = loop.run_in_executor(_ocr_executor, _run_ocr, data, file_type, not allow_external_llm)
    if allow_external_llm and file_type not in STRUCTURED_FORMATS:
        vision = loop.run_in_executor(_llm_executor, _run_llm_vision, data, file_type)
        (raw, _, fields), llm = await asyncio.gather(ocr, vision)
    else:
        (raw, _, fields), llm = await ocr, {}
    if not _has_meaningful_fields(llm):
        llm = {}
    final, diffs = _compare_and_resolve(fields, llm, bool(llm))
    boxes = {}
    if file_type == "pdf" and data:
        boxes = await loop.run_in_executor(_ocr_executor, extract_pdf_field_bboxes, data, final)
    return ParsedInvoice(raw, fields, llm, final, diffs, boxes)


async def store_parsed(db, invoice, parsed):
    """Caller holds the invoice lock and has checked lease and business revision."""
    invoice_id = invoice.id
    for model in (ParsingDiff, LlmResult, OcrResult):
        await db.execute(delete(model).where(model.invoice_id == invoice_id))
    db.add(OcrResult(invoice_id=invoice_id, raw_text=parsed.raw_text,
                     **{key: parsed.ocr.get(key) for key in COMPARABLE_FIELDS}))
    if parsed.llm:
        db.add(LlmResult(invoice_id=invoice_id, **{key: parsed.llm.get(key) for key in COMPARABLE_FIELDS}))
    for diff in parsed.diffs:
        db.add(ParsingDiff(
            invoice_id=invoice_id, field_name=diff["field_name"], ocr_value=diff["ocr_value"],
            llm_value=diff["llm_value"], final_value=diff["final_value"], source=diff["source"],
            resolved=0 if diff["needs_review"] else 1,
        ))
    _reset_extracted_fields(invoice)
    _update_invoice_from_fields(invoice, parsed.fields)
    if parsed.bboxes:
        invoice.field_bboxes = parsed.bboxes
    critical = (
        "invoice_number", "issue_date", "total_with_tax", "buyer_name",
        "buyer_tax_id", "seller_name", "seller_tax_id", "item_name",
    )
    review = any(d["needs_review"] for d in parsed.diffs) or any(not parsed.fields.get(k) for k in critical)
    invoice.status = InvoiceStatus.REVIEWING if review else InvoiceStatus.CONFIRMED
    invoice.revision += 1


def _update_invoice_from_fields(invoice: Invoice, fields: dict) -> None:
    """Update invoice fields from extracted data."""
    from datetime import datetime
    from decimal import Decimal

    if fields.get('invoice_number'):
        invoice.invoice_number = fields['invoice_number']

    if fields.get('issue_date'):
        try:
            invoice.issue_date = datetime.strptime(fields['issue_date'], '%Y-%m-%d').date()
        except ValueError:
            pass

    if fields.get('buyer_name'):
        invoice.buyer_name = fields['buyer_name']

    if fields.get('buyer_tax_id'):
        invoice.buyer_tax_id = fields['buyer_tax_id']

    if fields.get('seller_name'):
        invoice.seller_name = fields['seller_name']

    if fields.get('seller_tax_id'):
        invoice.seller_tax_id = fields['seller_tax_id']

    if fields.get('item_name'):
        invoice.item_name = fields['item_name']

    if fields.get('total_with_tax'):
        try:
            invoice.total_with_tax = Decimal(fields['total_with_tax'])
        except (ValueError, TypeError):
            pass

    if fields.get('amount'):
        try:
            invoice.amount = Decimal(fields['amount'])
        except (ValueError, TypeError):
            pass

    if fields.get('tax_amount'):
        try:
            invoice.tax_amount = Decimal(fields['tax_amount'])
        except (ValueError, TypeError):
            pass

    if fields.get('tax_rate'):
        invoice.tax_rate = fields['tax_rate']


def check_llm_available() -> bool:
    """Check if LLM service is available."""
    return get_llm_service().is_available
