"""One durable parse at a time. Only an explicit caller can run this worker."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from random import uniform

from sqlalchemy import func, or_, select, update

from app.models.ingestion import IngestionCandidate, IngestionItem, ParseJob
from app.models.invoice import Invoice, InvoiceStatus
from app.services import ingestion, invoice_service
from app.services.audit_service import log_audit_no_commit
from app.services.reimbursement_service import is_postgresql
from invoice_core.parsers.structured import Source, digital_number


logger = logging.getLogger(__name__)
LEASE = timedelta(minutes=2)
MANUAL_TIMEOUT = timedelta(minutes=15)
BACKOFF = (30, 120, 600, 1800)


@dataclass(frozen=True)
class Claim:
    job_id: int
    generation: int
    data: bytes
    file_type: str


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


def _clock(db):
    return func.clock_timestamp() if is_postgresql(db) else func.now()


async def busy(db, ids):
    """Called with target invoices locked, in ascending order for batches."""
    return await db.scalar(select(ParseJob.id).where(
        ParseJob.invoice_id.in_(ids), ParseJob.state == "manual",
        ParseJob.lease_until > _clock(db),
    ).limit(1))


async def reserve_manual(db, invoice):
    """Reserve before returning an upload or batch response. Fence older queued work."""
    invoice.revision += 1
    job = ParseJob(
        invoice_id=invoice.id, revision=invoice.revision, state="manual",
        lease_until=await db.scalar(select(_clock(db))) + MANUAL_TIMEOUT,
    )
    db.add(job)
    await db.flush()
    return job.id


async def mark_fields_edited(db, invoice):
    """Release the current parse's placeholder before a field edit fences it."""
    if invoice.status == InvoiceStatus.PROCESSING and await db.scalar(select(ParseJob.id).filter_by(
        invoice_id=invoice.id, revision=invoice.revision, state="manual",
    )):
        invoice.status = InvoiceStatus.UPLOADED
    invoice.revision += 1


async def _manual_target(db, job_id, *, expired=False):
    # Follow the routes' lock order. Re-read both rows after each commit or retry.
    invoice = await db.scalar(select(Invoice).join(ParseJob).where(ParseJob.id == job_id)
                              .execution_options(populate_existing=True).with_for_update(of=Invoice, key_share=True))
    job = await db.scalar(select(ParseJob).filter_by(id=job_id)
                          .execution_options(populate_existing=True).with_for_update(key_share=True))
    if not job or job.state != "manual":
        return None
    if invoice and invoice.revision == job.revision:
        if not expired and job.lease_until > await db.scalar(select(_clock(db))):
            return invoice, job
        if invoice.status == InvoiceStatus.PROCESSING:
            invoice.status = InvoiceStatus.UPLOADED
    job.state = "superseded"
    await log_audit_no_commit(db, "parse_job", job.id, job.state)
    await db.commit()
    return None


async def process_manual(db, job_id, *, max_retries=0, user_id=None):
    """Return True on success, False on failure, None if superseded."""
    parsed = None
    expired = False
    for attempt in range(max_retries + 1):
        try:
            if parsed is None:
                target = await _manual_target(db, job_id)
                if not target:
                    return None
                invoice, job = target
                job.lease_until = await db.scalar(select(_clock(db))) + MANUAL_TIMEOUT
                if invoice.status == InvoiceStatus.UPLOADED:
                    invoice.status = InvoiceStatus.PROCESSING
                data, file_type, local_only = invoice.file_data, invoice.file_type, invoice.local_only
                await db.commit()
                parsed = await invoice_service.parse_original(data, file_type, allow_external_llm=not local_only)

            # Retry storage from the parsed result without another provider call.
            target = await _manual_target(db, job_id)
            if not target:
                return None
            invoice, job = target
            number = digital_number(parsed.fields)
            if number:
                await ingestion.lock_key(db, number)
            await invoice_service.store_parsed(db, invoice, parsed)
            await db.flush()
            if job.lease_until <= await db.scalar(select(_clock(db))):
                expired = True
                await db.rollback()
                break
            job.state = "done"
            await log_audit_no_commit(db, "invoice", invoice.id, "process_complete",
                                      user_id=user_id, new_value={"attempts": attempt + 1})
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            if attempt < max_retries:
                await asyncio.sleep(2 ** (attempt + 1))

    target = await _manual_target(db, job_id, expired=expired)
    if not target:
        return None
    invoice, job = target
    if invoice.status == InvoiceStatus.PROCESSING:
        invoice.status = InvoiceStatus.UPLOADED
    job.state = "failed"
    await log_audit_no_commit(db, "invoice", invoice.id, "process_failed",
                              user_id=user_id, new_value={"attempts": attempt + 1})
    await db.commit()
    return False


async def keep_waiting(sessions, pending):
    """Renew only undispatched reservations while the sequential batch is alive."""
    while pending:
        await asyncio.sleep(MANUAL_TIMEOUT.total_seconds() / 3)
        if not pending:
            return
        try:
            async with sessions.begin() as db:
                now = await db.scalar(select(_clock(db)))
                await db.execute(update(ParseJob).where(
                    ParseJob.id.in_(list(pending)), ParseJob.state == "manual",
                    ParseJob.lease_until > _clock(db), ParseJob.lease_until < now + MANUAL_TIMEOUT,
                ).values(lease_until=now + MANUAL_TIMEOUT))
        except Exception:
            logger.warning("Unable to renew waiting parse reservations")


async def claim(sessions):
    async with sessions.begin() as db:
        if not await ingestion.enabled(db):
            return None
        due = or_(
            (ParseJob.state == "queued") & (ParseJob.available_at <= func.now()),
            (ParseJob.state == "leased") & (ParseJob.lease_until <= func.now()),
        )
        available = (
            select(ParseJob).where(ParseJob.candidate_id.is_not(None), due)
            .order_by(ParseJob.available_at, ParseJob.id).limit(1).with_for_update(skip_locked=True)
        )
        while job := await db.scalar(available):
            if job.state == "leased":
                await log_audit_no_commit(db, "parse_job", job.id, "expired")
                await _record_failure(db, job)
                continue
            original = await db.get(IngestionCandidate, job.candidate_id)
            job.state = "leased"
            job.generation += 1
            job.lease_until = await db.scalar(select(func.clock_timestamp())) + LEASE
            return Claim(job.id, job.generation, original.file_data, original.file_type)


async def _owned(db, ticket):
    if not await ingestion.enabled(db):
        return None
    job = await db.scalar(select(ParseJob).where(
        ParseJob.id == ticket.job_id, ParseJob.generation == ticket.generation,
        ParseJob.candidate_id.is_not(None), ParseJob.state == "leased",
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
        await _record_failure(db, job)
        return True


async def _record_failure(db, job):
    job.lease_until = None
    if job.failures < len(BACKOFF):
        delay = BACKOFF[job.failures] * uniform(0.9, 1.1)
        job.available_at = await db.scalar(select(func.clock_timestamp())) + timedelta(seconds=delay)
        job.state = "queued"
    else:
        job.state = "failed"
    job.failures += 1
    await log_audit_no_commit(db, "parse_job", job.id, job.state)


async def _conflict(db, number):
    if not number:
        return None
    await ingestion.lock_key(db, number)
    return await db.scalar(
        select(Invoice.id).where(func.trim(Invoice.invoice_number) == number)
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
        job = await _owned(db, ticket)
        if not job:
            return False
        await _publish(db, job, parsed)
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
