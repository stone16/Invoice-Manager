"""One durable parse at a time. Only an explicit caller can run this worker."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from random import uniform

from sqlalchemy import func, or_, select, update

from app.models.ingestion import IngestionCandidate, IngestionItem, ParseJob
from app.models.invoice import Invoice, InvoiceStatus
from app.services import ingestion, invoice_service
from app.services.audit_service import log_audit_no_commit
from invoice_core.parsers.structured import Source, digital_number


LEASE = timedelta(minutes=2)
MANUAL_TIMEOUT = timedelta(minutes=15)
BACKOFF = (30, 120, 600, 1800)


@dataclass(frozen=True)
class Claim:
    job_id: int
    generation: int
    invoice_id: int | None
    data: bytes
    file_type: str


async def enqueue_reprocess(db, invoice_id):
    """Explicit local reparse request. Never enqueue this for a duplicate delivery."""
    if not await ingestion.enabled(db):
        return None
    invoice = await db.scalar(select(Invoice).filter_by(id=invoice_id).with_for_update())
    if not invoice or await busy(db, [invoice_id]) or await db.scalar(
        select(ParseJob.id).filter_by(invoice_id=invoice_id, revision=invoice.revision, state="queued")
    ):
        return None
    job = ParseJob(invoice_id=invoice_id, revision=invoice.revision)
    db.add(job)
    await db.flush()
    await log_audit_no_commit(db, "parse_job", job.id, "queued")
    return job.id


async def retry_failed(db, job_id):
    """Retry an exhausted delivery once requested. Never change its business snapshot."""
    if not await ingestion.enabled(db):
        return False
    job = await db.scalar(select(ParseJob).filter_by(id=job_id, state="failed").with_for_update())
    if not job or not job.candidate_id:
        return False
    job.state = "queued"
    job.available_at = func.now()
    job.failures = 0
    await log_audit_no_commit(db, "parse_job", job.id, "retry")
    return True


async def busy(db, ids, *, excluding=None):
    """Called with target invoices locked, in ascending order for batches."""
    return await db.scalar(select(ParseJob.id).where(
        ParseJob.id != excluding, ParseJob.invoice_id.in_(ids), ParseJob.state.in_(("leased", "manual")),
        ParseJob.lease_until > func.now(),
    ).limit(1))


async def reserve_manual(db, invoice):
    """Reserve before returning an upload or batch response. Fence older queued work."""
    invoice.revision += 1
    job = ParseJob(
        invoice_id=invoice.id, revision=invoice.revision, state="manual",
        lease_until=await db.scalar(select(func.now())) + MANUAL_TIMEOUT,
    )
    db.add(job)
    await db.flush()
    return job.id


async def process_manual(db, job_id, *, max_retries=0, user_id=None):
    """Manual uploads retain configured vision. Imported rows always stay local."""
    for attempt in range(max_retries + 1):
        job = await db.scalar(select(ParseJob).filter_by(id=job_id).execution_options(populate_existing=True))
        if not job or job.state != "manual":
            return False
        invoice = await db.scalar(select(Invoice).filter_by(id=job.invoice_id)
                                  .execution_options(populate_existing=True).with_for_update(key_share=True))
        if not invoice or invoice.revision != job.revision:
            await _supersede(db, job)
            await db.commit()
            return False
        # A batch can wait behind earlier files. Start its timeout at dispatch.
        if await busy(db, [invoice.id], excluding=job.id):
            await _supersede(db, job)
            await db.commit()
            return False
        job.lease_until = await db.scalar(select(func.clock_timestamp())) + MANUAL_TIMEOUT
        if invoice.status == InvoiceStatus.UPLOADED:
            invoice.status = InvoiceStatus.PROCESSING
        data, file_type, local_only = invoice.file_data, invoice.file_type, invoice.local_only
        await db.commit()
        try:
            parsed = await invoice_service.parse_original(data, file_type, allow_external_llm=not local_only)
        except Exception:
            if attempt < max_retries:
                await asyncio.sleep(2 ** (attempt + 1))
                continue
            parsed = None
        invoice = await db.scalar(select(Invoice).filter_by(id=job.invoice_id)
                                  .execution_options(populate_existing=True).with_for_update(key_share=True))
        job = await db.scalar(select(ParseJob).filter_by(id=job_id)
                              .execution_options(populate_existing=True).with_for_update(key_share=True))
        if (not invoice or invoice.revision != job.revision or job.state != "manual"
                or job.lease_until <= await db.scalar(select(func.clock_timestamp()))):
            if job.state == "manual":
                await _supersede(db, job)
            await db.commit()
            return False
        if parsed:
            number = digital_number(parsed.fields)
            if number:
                await ingestion.lock_key(db, number)
            try:
                async with db.begin_nested():
                    await invoice_service.store_parsed(db, invoice, parsed)
                    await db.flush()
                    if job.lease_until <= await db.scalar(select(func.clock_timestamp())):
                        raise TimeoutError
                job.state = "done"
            except Exception:
                # Keep the previous result if a provider returned unstoreable fields.
                await db.refresh(invoice)
                parsed = None
        if not parsed:
            if invoice.status == InvoiceStatus.PROCESSING:
                invoice.status = InvoiceStatus.UPLOADED
            job.state = "failed"
        await log_audit_no_commit(
            db, "invoice", invoice.id, "process_complete" if parsed else "process_failed",
            user_id=user_id, new_value={"attempts": attempt + 1},
        )
        await db.commit()
        return bool(parsed)


async def _supersede(db, job):
    job.state = "superseded"
    await log_audit_no_commit(db, "parse_job", job.id, job.state)


async def claim(sessions):
    async with sessions.begin() as db:
        if not await ingestion.enabled(db):
            return None
        due = or_(
            (ParseJob.state == "queued") & (ParseJob.available_at <= func.now()),
            (ParseJob.state == "leased") & (ParseJob.lease_until <= func.now()),
        )
        available = select(ParseJob).where(due).order_by(ParseJob.available_at, ParseJob.id)
        while job := await db.scalar(
            available
            .limit(1).with_for_update(skip_locked=True)
        ):
            if job.candidate_id:
                original = await db.get(IngestionCandidate, job.candidate_id)
            else:
                # Deletion locks the invoice before nulling the job FK. Never wait
                # on a locked invoice while holding its job in the reverse order.
                original = await db.scalar(
                    select(Invoice).filter_by(id=job.invoice_id).with_for_update(skip_locked=True)
                )
                if not original and job.invoice_id is not None:
                    available = available.where(ParseJob.id != job.id)
                    continue
                if not original or original.revision != job.revision or await busy(db, [original.id]):
                    await _supersede(db, job)
                    continue
            if job.state == "leased":
                await log_audit_no_commit(db, "parse_job", job.id, "recovered")
            job.state = "leased"
            job.generation += 1
            job.lease_until = await db.scalar(select(func.clock_timestamp())) + LEASE
            return Claim(job.id, job.generation, job.invoice_id, original.file_data, original.file_type)


async def _owned(db, ticket):
    if not await ingestion.enabled(db):
        return None
    job = await db.scalar(select(ParseJob).where(
        ParseJob.id == ticket.job_id, ParseJob.generation == ticket.generation,
        ParseJob.state == "leased",
    ).with_for_update())
    if job and job.lease_until > await db.scalar(select(func.clock_timestamp())):
        return job
    return None


async def heartbeat(sessions, ticket):
    async with sessions.begin() as db:
        job = await _owned(db, ticket)
        if not job:
            return False
        job.lease_until = await db.scalar(select(func.clock_timestamp())) + LEASE
        return True


async def fail(sessions, ticket):
    async with sessions.begin() as db:
        job = await _owned(db, ticket)
        if not job:
            return False
        if job.failures < len(BACKOFF):
            delay = BACKOFF[job.failures] * uniform(0.9, 1.1)
            job.available_at = await db.scalar(select(func.clock_timestamp())) + timedelta(seconds=delay)
            job.state = "queued"
        else:
            job.state = "failed"
        job.failures += 1
        await log_audit_no_commit(db, "parse_job", job.id, job.state)
        return True


async def _conflict(db, number, exclude_id=None):
    if not number:
        return None
    await ingestion.lock_key(db, number)
    return await db.scalar(
        select(Invoice.id).where(func.trim(Invoice.invoice_number) == number, Invoice.id != exclude_id)
        .order_by(Invoice.id).limit(1).with_for_update(read=True, key_share=True)
    )


async def _publish(db, job, parsed):
    candidate = await db.get(IngestionCandidate, job.candidate_id, with_for_update={"key_share": True})
    digest = candidate.file_sha256
    await ingestion.lock_key(db, digest)
    invoice_id = await ingestion.matching_invoice(db, digest)
    number = digital_number(parsed.fields)
    if invoice_id:
        state = "duplicate"
    else:
        invoice_id = await _conflict(db, number)
        if invoice_id or (number and await db.scalar(select(IngestionCandidate.id).filter_by(
            number=number, state="conflict",
        ).limit(1))):
            state = "conflict"
        else:
            source = Source(candidate.file_name, candidate.file_type, candidate.file_data, parsed.fields)
            invoice = ingestion.new_invoice(source, digest, local_only=True)
            db.add(invoice)
            await db.flush()
            await invoice_service.store_parsed(db, invoice, parsed)
            invoice_id = invoice.id
            state = "posted"
    candidate.state = state
    candidate.number = number
    candidate.invoice_id = invoice_id
    if state != "conflict":
        candidate.file_data = None
        await db.execute(update(IngestionItem).where(
            IngestionItem.candidate_id == candidate.id,
        ).values(invoice_id=invoice_id))
    await db.execute(update(IngestionItem).where(
        IngestionItem.candidate_id == candidate.id, IngestionItem.state == "queued",
    ).values(state=state))
    await log_audit_no_commit(db, "ingestion_candidate", candidate.id, state)


async def finish(sessions, ticket, parsed):
    async with sessions.begin() as db:
        invoice = None
        if ticket.invoice_id is not None:
            invoice = await db.scalar(
                select(Invoice).filter_by(id=ticket.invoice_id).with_for_update(key_share=True)
            )
        job = await _owned(db, ticket)
        if not job:
            return False
        if job.candidate_id:
            await _publish(db, job, parsed)
        else:
            if not invoice or invoice.id != job.invoice_id or invoice.revision != job.revision or await _conflict(
                db, digital_number(parsed.fields), invoice.id,
            ):
                await _supersede(db, job)
                return False
            if job.lease_until <= await db.scalar(select(func.clock_timestamp())):
                return False
            await invoice_service.store_parsed(db, invoice, parsed)
        await db.flush()
        # Locks, including a conflicting manual edit, can outlast the lease.
        if job.lease_until <= await db.scalar(select(func.clock_timestamp())):
            await db.rollback()
            return False
        job.state = "done"
        await log_audit_no_commit(db, "parse_job", job.id, job.state)
        return True


async def run_once(sessions):
    """Run one delivery. A persisted retry also counts as work. No transaction spans OCR."""
    ticket = await claim(sessions)
    if not ticket:
        return False
    task = asyncio.create_task(invoice_service.parse_original(ticket.data, ticket.file_type, allow_external_llm=False))
    try:
        while not task.done():
            await asyncio.wait([task], timeout=LEASE.total_seconds() / 3)
            if not task.done() and not await heartbeat(sessions, ticket):
                return False
        return await finish(sessions, ticket, task.result())
    except Exception:
        return await fail(sessions, ticket)
    finally:
        task.cancel()
