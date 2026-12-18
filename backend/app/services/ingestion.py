"""Internal delivery boundary. No poller, public route or automatic startup."""

from hashlib import sha256
from io import BytesIO
from math import ceil

import pypdfium2 as pdfium
from PIL import Image

from sqlalchemy import func, or_, select, update
from starlette.concurrency import iterate_in_threadpool

from app.config import get_settings
from app.models.ingestion import IngestionCandidate, IngestionItem, ParseJob
from app.models.invoice import Invoice, InvoiceStatus
from app.models.user import AuthState
from app.services.audit_service import log_audit_no_commit
from app.services.reimbursement_service import is_postgresql
from invoice_core.export.pdf import MAX_RENDER_PIXELS
from invoice_core.parsers.pdf_text import _PDFIUM_LOCK, extract_pdf_text_layer
from invoice_core.parsers.structured import Budget, InvalidInput, filename_extension, iter_invoices


async def backfill(sessions, limit=32):
    """Commit one bounded batch. The indexed NULL set is the durable remaining work."""
    if limit < 1:
        raise ValueError("Invalid batch size")
    async with sessions.begin() as db:
        ids = (await db.scalars(
            select(Invoice.id).where(Invoice.file_sha256.is_(None))
            .order_by(Invoice.id).limit(limit).with_for_update()
        )).all()
        if ids:
            await db.execute(update(Invoice).where(Invoice.id.in_(ids)).values(
                file_sha256=func.encode(func.sha256(Invoice.file_data), "hex"),
                updated_at=Invoice.updated_at,
            ))
        return len(ids)


async def enabled(db):
    # Hold a shared lock through commit so a concurrent disable cannot slip past the check.
    return await db.scalar(select(AuthState.id).where(AuthState.id == 1).with_for_update(read=True))


async def lock_key(db, key):
    if is_postgresql(db):
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def lock_original(db, data):
    digest = sha256(data).hexdigest()
    await lock_key(db, digest)
    return digest


def new_invoice(source, digest, *, local_only):
    return Invoice(
        file_data=source.data, file_type=source.format, file_name=source.name[:255],
        file_sha256=digest, local_only=local_only, status=InvoiceStatus.UPLOADED,
    )


def _check_media(source):
    # The OCR renderer materializes all pages together at 300 DPI. Bound their
    # combined raster before submitting any untrusted background work.
    try:
        if source.format == "pdf":
            with _PDFIUM_LOCK, pdfium.PdfDocument(source.data) as pdf:
                if not 1 <= len(pdf) <= 100:
                    raise InvalidInput("Invalid page count")
                pixels = 0
                for page in pdf:
                    try:
                        media = page.get_mediabox(fallback_ok=False)
                        if media and media[2] > media[0] and media[3] > media[1]:
                            page.set_cropbox(*media)
                        width, height = page.get_size()
                        if width <= 0 or height <= 0:
                            raise InvalidInput("Invalid page size")
                        pixels += ceil(width * 300 / 72) * ceil(height * 300 / 72)
                    finally:
                        page.close()
            if pixels > MAX_RENDER_PIXELS and not extract_pdf_text_layer(source.data)[1]:
                raise InvalidInput("Render limit exceeded")
        elif source.format in {"jpg", "jpeg", "png"}:
            with Image.open(BytesIO(source.data), formats=["JPEG", "PNG"]) as image:
                if image.width * image.height > MAX_RENDER_PIXELS:
                    raise InvalidInput("Image limit exceeded")
                image.verify()
    except (OSError, SyntaxError, ValueError, OverflowError, Image.DecompressionBombError, pdfium.PdfiumError) as exc:
        raise InvalidInput("Invalid media") from exc


def sources(name, data, budget, *, background=False):
    settings = get_settings()
    allowed = frozenset(settings.allowed_extensions)
    if filename_extension(name) not in allowed or len(data) > settings.max_file_size:
        raise InvalidInput("Invalid input type or size")
    for source in iter_invoices(name, data, budget, allowed, extract_pdf=not background):
        if (background and not source.data) or "\x00" in source.name:
            raise InvalidInput("Invalid original")
        if background:
            _check_media(source)
        yield source


async def matching_invoice(db, digest):
    return await db.scalar(
        select(Invoice.id).where(Invoice.file_sha256 == digest)
        .order_by(Invoice.id).limit(1).with_for_update(read=True, key_share=True)
    )


def retained():
    return IngestionCandidate.file_data.is_not(None) & or_(
        IngestionCandidate.state != "duplicate", IngestionCandidate.invoice_id.is_not(None),
    )


async def record(db, source_id, key, source):
    item = await db.scalar(select(IngestionItem).filter_by(source_id=source_id, item_key=key))
    if item:
        return item
    item = IngestionItem(source_id=source_id, item_key=key, state="rejected")
    if source:
        digest = await lock_original(db, source.data)
        item.invoice_id = await matching_invoice(db, digest)
        if item.invoice_id:
            item.state = "duplicate"
        else:
            pending = (await db.execute(
                select(IngestionCandidate.id, IngestionCandidate.state, IngestionCandidate.invoice_id)
                .filter_by(file_sha256=digest).where(retained())
            )).first()
            if pending:
                item.candidate_id = pending.id
                if pending.state == "duplicate":
                    item.invoice_id = pending.invoice_id
                item.state = "duplicate"
            else:
                candidate = IngestionCandidate(
                    file_name=source.name[:255], file_type=source.format,
                    file_data=source.data, file_sha256=digest,
                )
                db.add(candidate)
                await db.flush()
                db.add(ParseJob(candidate_id=candidate.id))
                item.state = "queued"
                item.candidate_id = candidate.id
    db.add(item)
    await db.flush()
    await log_audit_no_commit(db, "ingestion_item", item.id, item.state)
    return item


async def receive(sessions, source_id, item_key, name, data, *, budget=None):
    """Accept one immutable delivery. None means paused, never advance its cursor."""
    if budget is None:
        budget = Budget(max_file_bytes=get_settings().max_file_size)
    key = sha256(item_key.encode()).hexdigest()
    async with sessions.begin() as db:
        if not await enabled(db) or await db.scalar(
            select(Invoice.id).where(Invoice.file_sha256.is_(None)).limit(1)
        ):
            return None
        # Like a history batch, one immutable delivery groups all member receipts.
        delivery = sha256(f"{source_id}:{key}".encode()).hexdigest()
        await lock_key(db, f"item:{delivery}")
        previous = (await db.scalars(select(IngestionItem).filter_by(
            source_id=delivery,
        ).order_by(IngestionItem.id))).all()
        if previous:
            return previous
        # Serialize multi-digest writers to avoid opposite lock orders across archives.
        if filename_extension(name) == "zip":
            await lock_key(db, "multi-original")
        try:
            # Stream bounded members. A bad tail rolls back every member, including jobs and audits.
            async with db.begin_nested():
                items = []
                async for source in iterate_in_threadpool(sources(name, data, budget, background=True)):
                    member_key = key
                    if source.member_path:
                        identity = "\0".join((key, *source.member_path, sha256(source.data).hexdigest()))
                        member_key = sha256(identity.encode()).hexdigest()
                    items.append(await record(db, delivery, member_key, source))
                if items:
                    return items
        except InvalidInput:
            pass
        return [await record(db, delivery, key, None)]
