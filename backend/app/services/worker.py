"""One durable parse at a time. Only an explicit caller can run this worker."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from random import uniform

from sqlalchemy import func, or_, select, update

from app.models.ingestion import HistoryBatch, HistoryLine, IngestionCandidate, IngestionItem, ParseJob
from app.config import get_settings
from app.models.invoice import normalized_number, Invoice, InvoiceStatus
from app.services import history, ingestion, invoice_service
from app.services.audit_service import log_audit_no_commit
from app.services.reimbursement_service import is_postgresql
from app.services.ocr_service import RasterDisabled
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
    """Return True, False or None (superseded). Surface permanent raster refusals separately."""
    parsed = None
    expired = False
    raster_disabled = False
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
            number = digital_number(parsed.fields)
            if number:
                await ingestion.lock_key(db, number)
            target = await _manual_target(db, job_id)
            if not target:
                return None
            invoice, job = target
            paid = invoice.local_only and invoice.status == InvoiceStatus.REIMBURSED
            if paid and not history.valid_fields(parsed.fields):
                break
            await invoice_service.store_parsed(db, invoice, parsed)
            if paid:
                invoice.status = InvoiceStatus.REIMBURSED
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
        except RasterDisabled:
            raster_disabled = True
            break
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
    if raster_disabled:
        raise RasterDisabled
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
        # The enabled consumer may only claim jobs linked to an authorized batch.
        eligible = ((HistoryBatch.state == "running") & HistoryBatch.actor_id.in_(history.admin_ids())
                    if get_settings().history_enabled else HistoryLine.item_id.is_(None))
        available = (
            select(ParseJob)
            .outerjoin(HistoryLine, HistoryLine.candidate_id == ParseJob.candidate_id)
            .outerjoin(IngestionItem, IngestionItem.id == HistoryLine.item_id)
            .outerjoin(HistoryBatch, HistoryBatch.token == IngestionItem.source_id)
            .where(ParseJob.candidate_id.is_not(None), due, eligible)
            .order_by(ParseJob.available_at, ParseJob.id).limit(1)
            .with_for_update(skip_locked=True, of=ParseJob)
        )
        while job := await db.scalar(available):
            context = await history.context(db, job.candidate_id)
            if context and not await history.runnable(db, context[0]):
                await pause(db, job)
                return None
            if job.state == "leased":
                await log_audit_no_commit(db, "parse_job", job.id, "expired")
                await _record_failure(db, job)
                continue
            original = await db.get(IngestionCandidate, job.candidate_id)
            job.state = "leased"
            job.generation += 1
            job.lease_until = await db.scalar(select(func.clock_timestamp())) + LEASE
            return Claim(job.id, job.generation, original.file_data, original.file_type)


async def pause(db, job):
    if job.state == "leased":
        job.state = "queued"
        job.lease_until = None
        job.generation += 1
        await log_audit_no_commit(db, "parse_job", job.id, "paused")


async def _owned(db, ticket):
    enabled = await ingestion.enabled(db)
    job = await db.scalar(select(ParseJob).where(
        ParseJob.id == ticket.job_id, ParseJob.generation == ticket.generation,
        ParseJob.candidate_id.is_not(None), ParseJob.state == "leased",
    ).with_for_update())
    if job:
        context = await history.context(db, job.candidate_id)
        if not enabled or (context and not await history.runnable(db, context[0])):
            await pause(db, job)
        elif job.lease_until > await db.scalar(select(func.clock_timestamp())):
            return job
    return None


async def heartbeat(sessions, ticket):
    async with sessions.begin() as db:
        job = await _owned(db, ticket)
        if not job:
            return False
        job.lease_until = await db.scalar(select(func.clock_timestamp())) + LEASE
        return True


async def fail(sessions, ticket, *, reason=None):
    async with sessions.begin() as db:
        job = await _owned(db, ticket)
        if not job:
            return False
        if reason:
            await _failed(db, job, reason)
        else:
            await _record_failure(db, job)
        return True


async def _failed(db, job, reason):
    job.state = "failed"
    job.lease_until = None
    await db.execute(update(HistoryLine).filter_by(candidate_id=job.candidate_id).values(
        reason=reason, expires_at=func.clock_timestamp() + timedelta(days=7),
    ))
    await log_audit_no_commit(db, "parse_job", job.id, reason)


async def _record_failure(db, job):
    job.lease_until = None
    if job.failures < len(BACKOFF):
        delay = BACKOFF[job.failures] * uniform(0.9, 1.1)
        job.available_at = await db.scalar(select(func.clock_timestamp())) + timedelta(seconds=delay)
        job.state = "queued"
    else:
        await _failed(db, job, "exhausted")
    job.failures += 1
    await log_audit_no_commit(db, "parse_job", job.id, job.state)


async def _conflict(db, number):
    if not number:
        return None
    return await db.scalar(
        select(Invoice.id).where(normalized_number() == number)
        .order_by(Invoice.id).limit(1).with_for_update(read=True, key_share=True)
    )


class ChangedCandidate(Exception):
    """A previous decision or a changed ledger invalidated this action."""


async def publish(db, job, parsed, *, decision=None, target=None):
    # The job lock fences all writers. Take advisory locks before invoice rows
    # and update the candidate last (deletion clears its FK in that order).
    context = await history.context(db, job.candidate_id)
    candidate = await db.get(IngestionCandidate, job.candidate_id)
    digest = candidate.file_sha256
    if not candidate.file_data or sha256(candidate.file_data).hexdigest() != digest:
        raise ChangedCandidate
    number = digital_number(parsed.fields)
    await ingestion.lock_key(db, digest)
    if number:
        await ingestion.lock_key(db, number)
    invoice_id = await ingestion.matching_invoice(db, digest)
    retain = False
    if decision and (candidate.state != "conflict" or not number or number != candidate.number):
        raise ChangedCandidate
    if decision == "recheck" and not invoice_id:
        candidate.invoice_id = await _conflict(db, number)
        return
    if decision in ("merge", "release"):
        if invoice_id or candidate.invoice_id != target:
            raise ChangedCandidate
        if target:
            invoice_id = await db.scalar(select(Invoice.id).where(
                Invoice.id == target, normalized_number() == number,
            ).with_for_update(read=True))
            if not invoice_id:
                raise ChangedCandidate
        elif decision != "release" or await _conflict(db, number):
            raise ChangedCandidate
        retain = decision == "merge"
        if not retain:
            invoice_id = None
    if invoice_id:
        state = "duplicate"
    else:
        if not decision:
            invoice_id = await _conflict(db, number)
        if not decision and (invoice_id or (number and await db.scalar(select(IngestionCandidate.id).filter_by(
            number=number, state="conflict",
        ).limit(1)))):
            state = "conflict"
        else:
            source = Source(candidate.file_name, candidate.file_type, candidate.file_data, parsed.fields)
            invoice = ingestion.new_invoice(source, digest, local_only=True)
            db.add(invoice)
            await db.flush()
            await invoice_service.store_parsed(db, invoice, parsed)
            invoice_id = invoice.id
            state = "posted"
            if context:
                batch, line = context
                if batch.status == "reimbursed":
                    invoice.status = InvoiceStatus.REIMBURSED
                elif batch.status == "review":
                    invoice.status = InvoiceStatus.REVIEWING
                line.status = invoice.status.value
                line.amount = invoice.total_with_tax
    if context:
        line = context[1]
        line.reason = decision
        line.expires_at = None
        line.fields = parsed.fields if state == "conflict" else None
    candidate.state = state
    candidate.number = number
    candidate.invoice_id = invoice_id
    if state != "conflict":
        if not retain:
            candidate.file_data = None
        await db.execute(update(IngestionItem).where(
            IngestionItem.candidate_id == candidate.id,
        ).values(invoice_id=invoice_id))
    await db.execute(update(IngestionItem).where(
        IngestionItem.candidate_id == candidate.id, IngestionItem.state.in_(("queued", "conflict")),
    ).values(state=state))
    await log_audit_no_commit(db, "ingestion_candidate", candidate.id, decision or state)


async def finish(sessions, ticket, parsed):
    async with sessions.begin() as db:
        job = await _owned(db, ticket)
        if not job:
            return False
        context = await history.context(db, job.candidate_id)
        if context and not history.valid_fields(parsed.fields):
            await _failed(db, job, "incomplete")
            return True
        await publish(db, job, parsed)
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
                # The lease is gone, so never publish this result. Wait for the
                # parser (including any executor thread) to drain before the
                # consumer cleans up or claims another job.
                try:
                    await task
                except Exception:
                    pass
                return False
        return await finish(sessions, ticket, task.result())
    except RasterDisabled:
        return await fail(sessions, ticket, reason="ocr_disabled")
    except Exception:
        return await fail(sessions, ticket)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def cleanup(sessions):
    """Drop only unposted cancelled payloads and expired failures. Keep receipts."""
    async with sessions.begin() as db:
        if not await ingestion.enabled(db):
            return
        jobs = (await db.execute(
            select(ParseJob, IngestionCandidate.file_sha256)
            .join(IngestionCandidate, IngestionCandidate.id == ParseJob.candidate_id)
            .join(HistoryLine, HistoryLine.candidate_id == ParseJob.candidate_id)
            .join(IngestionItem, IngestionItem.id == HistoryLine.item_id)
            .join(HistoryBatch, HistoryBatch.token == IngestionItem.source_id)
            .where(ParseJob.state != "superseded", IngestionItem.state.in_(("queued", "conflict")),
                   or_(HistoryBatch.state == "cancelled", HistoryLine.expires_at <= func.clock_timestamp()))
            .order_by(ParseJob.id).limit(32).with_for_update(skip_locked=True, of=ParseJob)
        )).all()
        if not jobs:
            return
        # Match confirmation order. A manual upload may have posted the bytes in the meantime.
        await ingestion.lock_key(db, "multi-original")
        digests = sorted({digest for _, digest in jobs})
        for digest in digests:
            await ingestion.lock_key(db, digest)
        existing = {}
        for digest, invoice_id in await db.execute(select(Invoice.file_sha256, Invoice.id).where(
            Invoice.file_sha256.in_(digests)
        ).order_by(Invoice.id).with_for_update(read=True, key_share=True)):
            existing.setdefault(digest, invoice_id)
        for job, digest in jobs:
            batch, line = await history.context(db, job.candidate_id)
            line.reason = "cancelled" if batch.state == "cancelled" else "expired"
            line.fields = line.expires_at = None
            job.state = "superseded"
            await db.execute(update(IngestionCandidate).filter_by(id=job.candidate_id).values(
                file_data=None, number=None, invoice_id=None,
            ))
            invoice_id = existing.get(digest)
            await db.execute(update(IngestionItem).filter_by(
                candidate_id=job.candidate_id, state="duplicate", invoice_id=None,
            ).values(state="duplicate" if invoice_id else "rejected", invoice_id=invoice_id))
            await log_audit_no_commit(db, "parse_job", job.id, line.reason)


async def consume():
    import logging
    from app.database import async_session_maker as sessions, engine

    if not get_settings().history_enabled or engine.dialect.name != "postgresql":
        raise SystemExit("History imports require explicit enablement and PostgreSQL")
    loop = asyncio.get_running_loop()
    next_cleanup = 0
    while True:
        try:
            async with sessions() as db:
                enabled = await ingestion.enabled(db)
            if enabled:
                if loop.time() >= next_cleanup:
                    await cleanup(sessions)
                    next_cleanup = loop.time() + 60
                if await ingestion.backfill(sessions) or await run_once(sessions):
                    continue
        except Exception:
            logging.getLogger(__name__).warning("history_worker unavailable")
        await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(consume())
