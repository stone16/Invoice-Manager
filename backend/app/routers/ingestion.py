"""Administrative history imports. No source path or archive name enters the shared ledger."""

import asyncio
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
from secrets import token_hex
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import func, or_, select
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.database import get_db
from app.models.ingestion import HistoryBatch, HistoryLine, IngestionCandidate, IngestionItem, ParseJob
from app.models.invoice import normalized_number, Invoice
from app.models.user import User
from app.services import history, ingestion, invoice_service, worker
from app.services.audit_service import log_audit_no_commit
from app.services.auth_service import forbidden, requires, session_hash, session_query, session_required
from app.services.reimbursement_service import is_postgresql
from invoice_core.parsers.structured import InvalidInput, MAX_FILE_BYTES, digital_number


async def guard(request: Request, db=Depends(get_db)):
    if not request.state.actor or not await ingestion.enabled(db):
        raise session_required()
    if not await history.active_admin(db, request.state.actor.id):
        raise forbidden()
    if not await db.scalar(session_query(db, session_hash(request)).where(User.id == request.state.actor.id)):
        raise session_required()
    if not get_settings().history_enabled or not is_postgresql(db):
        raise HTTPException(404, "历史导入未启用")


router = APIRouter(dependencies=[Depends(guard)])


async def audit(db, request, batch, action, item_id=None):
    detail = {"item_id": item_id} if item_id else {}
    await log_audit_no_commit(db, "history_batch", batch.id, action,
                              user_id=str(request.state.actor.id), new_value=detail or None)
    await db.commit()


async def get_batch(db, token, *, lock=False):
    query = select(HistoryBatch).filter_by(token=token)
    batch = await db.scalar(query.with_for_update() if lock else query)
    if not batch:
        raise HTTPException(404, "批次不存在")
    return batch


def summary(batch):
    return {"id": batch.token, "number": batch.id, "state": batch.state, "status": batch.status,
            "directory": batch.directory, "created": batch.created_at, "bytes": batch.reserved_bytes}


@router.get("")
@requires("admin")
async def index(request: Request, page: int = Query(1, ge=1, le=1000000), db=Depends(get_db)):
    batches = (await db.scalars(select(HistoryBatch).order_by(HistoryBatch.id.desc())
                                .offset((page - 1) * 25).limit(25))).all()
    result = {"batches": [summary(b) for b in batches], "capacity": await history.capacity(db),
              "backfill": bool(await db.scalar(select(Invoice.id).filter_by(file_sha256=None).limit(1)))}
    await db.rollback()
    try:
        result["directories"] = await run_in_threadpool(history.directories)
    except (InvalidInput, OSError, UnicodeError):
        result["directories"] = None
    await guard(request, db)
    return result


BODY_READ_TIMEOUT = 30


async def bounded_body(request, limit):
    data = bytearray()
    async def consume():
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise HTTPException(413, "请求超限，ZIP 请拆包或使用已解包目录")
            data.extend(chunk)
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(task, BODY_READ_TIMEOUT)
    except asyncio.TimeoutError:
        task.cancel()
        raise HTTPException(408, "请求体读取超时，请重试") from None
    return bytes(data)


async def scan(request, db, directory, *, confirming=False):
    await db.rollback()
    data = await bounded_body(request, MAX_FILE_BYTES)
    try:
        result = await run_in_threadpool(history.snapshot, directory, data)
    except (InvalidInput, OSError, UnicodeError):
        raise HTTPException(409 if confirming else 422, "来源不可用或超限，请重新预检") from None
    await guard(request, db)
    return result


@router.post("")
@requires("admin")
async def preview(request: Request, status: Literal["reimbursed", "confirmed", "review"],
                  directory: str | None = Query(None, pattern="^[0-9a-f]{64}$"), db=Depends(get_db)):
    await db.rollback()
    async with request.app.state.history_slot:
        fingerprint, lines = await scan(request, db, directory)
        digests = [sha256(s.data).hexdigest() for _, s in lines if s]
        numbers = [n for _, s in lines if s and (n := digital_number(s.fields))]
        known = set(await db.scalars(select(Invoice.file_sha256).where(Invoice.file_sha256.in_(digests))))
        known.update(await db.scalars(select(IngestionCandidate.file_sha256).where(
            IngestionCandidate.file_sha256.in_(digests), ingestion.retained())))
        existing = set(await db.scalars(select(normalized_number()).where(
            normalized_number().in_(numbers))))
        batch = HistoryBatch(token=token_hex(16), actor_id=request.state.actor.id, directory=directory,
                             fingerprint=fingerprint, status=status)
        db.add(batch)
        await db.flush()
        result = {**summary(batch), "count": len(lines), "rejected": len(lines) - len(digests),
                  "duplicates": len(digests) - len(set(digests) - known),
                  "same_number": len(numbers) - len(set(numbers) - existing)}
        await audit(db, request, batch, "preview")
        return result


@router.post("/{token}/confirm")
@requires("admin")
async def confirm(token: str, request: Request, db=Depends(get_db)):
    await db.rollback()
    async with request.app.state.history_slot:
        await guard(request, db)
        batch = await get_batch(db, token)
        if batch.confirmed_at:
            return summary(batch)
        if request.state.actor.id != batch.actor_id:
            raise forbidden()
        fingerprint, lines = await scan(request, db, batch.directory, confirming=True)
        batch = await get_batch(db, token, lock=True)
        if batch.confirmed_at:
            return summary(batch)
        if batch.state == "cancelled" or fingerprint != batch.fingerprint:
            raise HTTPException(409, "来源或批次已变更，请重新预检")
        await ingestion.lock_key(db, "multi-original")
        if await db.scalar(select(Invoice.id).filter_by(file_sha256=None).limit(1)):
            raise HTTPException(409, "等待原件摘要回填")
        originals = {sha256(s.data).hexdigest(): len(s.data) for _, s in lines if s}
        for digest in sorted(originals):
            await ingestion.lock_key(db, digest)
        # Reserve in the same transaction. Lock existing references in deletion order.
        attachments = select(IngestionCandidate.invoice_id).filter_by(state="duplicate").where(
            IngestionCandidate.file_sha256.in_(originals), ingestion.retained())
        present = set(await db.scalars(select(Invoice.file_sha256).where(
            Invoice.file_sha256.in_(originals) | Invoice.id.in_(attachments)
        ).order_by(Invoice.id).with_for_update(read=True, key_share=True)))
        present.update(await db.scalars(select(IngestionCandidate.file_sha256).where(
            IngestionCandidate.file_sha256.in_(originals), ingestion.retained())))
        charge = sum(size for digest, size in originals.items() if digest not in present)
        reason = history.pause_reason(await history.capacity(db), charge)
        if reason:
            batch.state = reason
            await audit(db, request, batch, reason)
            raise HTTPException(409, "空间或额度不足，已暂停，可稍后重新确认")
        for index, (path, source) in enumerate(lines):
            key = sha256(f"{index}:{fingerprint}".encode()).hexdigest()
            if source:
                source.name = f"invoice.{source.format}"
            item = await ingestion.record(db, token, key, source)
            db.add(HistoryLine(item_id=item.id, name=path,
                               candidate_id=item.candidate_id if item.state == "queued" else None,
                               reason="invalid" if not source else None))
        batch.state = "running"
        batch.confirmed_at = func.clock_timestamp()
        batch.reserved_bytes = charge
        await audit(db, request, batch, "confirm")
        return summary(batch)


@router.get("/{token}")
@requires("admin")
async def receipt(token: str, request: Request, page: int = Query(1, ge=1, le=500),
                  state: str = "", download: bool = False, db=Depends(get_db)):
    batch = await get_batch(db, token)
    rows = await db.execute(
        select(IngestionItem, HistoryLine, ParseJob.state, ParseJob.failures, ParseJob.available_at,
               IngestionCandidate.number, IngestionCandidate.invoice_id, IngestionCandidate.file_type,
               IngestionCandidate.file_data.is_not(None), IngestionCandidate.state)
        .join(HistoryLine, HistoryLine.item_id == IngestionItem.id)
        .outerjoin(IngestionCandidate, IngestionCandidate.id == IngestionItem.candidate_id)
        .outerjoin(ParseJob, ParseJob.candidate_id == HistoryLine.candidate_id)
        .where(IngestionItem.source_id == token).order_by(IngestionItem.id)
    )
    counts = Counter()
    total = Decimal("0.00")
    items = []
    now = await db.scalar(select(func.clock_timestamp()))
    for item, line, job, failures, available, number, target, fmt, stored, candidate_state in rows:
        result = job if item.state == "queued" else item.state
        if item.candidate_id and not line.candidate_id:
            # A byte match alone cannot promise an invoice or grant control of its original.
            if not item.invoice_id:
                result = "waiting" if stored and candidate_state in ("pending", "conflict") else "reimport"
            stored, number, target, fmt = False, None, None, None
        if line.reason in ("merge", "expired", "cancelled"):
            result = line.reason
        elif batch.state == "cancelled" and result in ("queued", "leased", "failed", "conflict"):
            result = "cancelled"
        elif result == "failed" and line.expires_at and line.expires_at <= now:
            result = "expired"
        counts[result] += 1
        if result == "posted":
            total += line.amount or 0
        if state and result != state:
            continue
        stored = stored and result != "cancelled" and (not line.expires_at or line.expires_at > now)
        items.append({"id": item.id, "name": line.name, "result": result, "reason": line.reason,
                      "status": line.status, "amount": str(line.amount) if line.amount is not None else None,
                      "invoice_id": item.invoice_id, "target": target, "number": number, "format": fmt,
                      "stored": stored, "failures": failures, "next": available if job == "queued" else None,
                      "expires": line.expires_at})
    result = {**summary(batch), "counts": counts, "amount": str(total), "total": len(items),
              "volume_paused": (history.volume_free() or 0) < 1024**3,
              "admin_active": bool(await history.active_admin(db, batch.actor_id)),
              "items": items if download else items[(page - 1) * 25:page * 25]}
    if download:
        await audit(db, request, batch, "receipt")
        return JSONResponse(jsonable_encoder(result), headers={
            "Content-Disposition": 'attachment; filename="receipt.json"',
        })
    return result


@router.post("/{token}/control")
@requires("admin")
async def control(token: str, action: Literal["pause", "resume", "cancel"], request: Request, db=Depends(get_db)):
    if action != "resume":
        # Match worker.claim/_owned lock order: ParseJob first, then HistoryBatch.
        # Lock queued rows too, so a concurrent claim cannot admit a ticket while
        # the pause transition is being fenced.
        jobs = await db.scalars(
            select(ParseJob).join(HistoryLine, HistoryLine.candidate_id == ParseJob.candidate_id)
            .join(IngestionItem, HistoryLine.item_id == IngestionItem.id)
            .where(IngestionItem.source_id == token, ParseJob.state.in_(("leased", "queued")))
            .order_by(ParseJob.id).with_for_update(of=ParseJob))
    else:
        jobs = ()
    batch = await get_batch(db, token, lock=True)
    for job in jobs:
        if job.state == "leased":
            await worker.pause(db, job)
    if batch.state == "cancelled" or (action != "cancel" and batch.state not in ("running", "paused")):
        raise HTTPException(409, "当前批次无法执行此操作")
    batch.state = {"pause": "paused", "resume": "running", "cancel": "cancelled"}[action]
    await audit(db, request, batch, action)
    return summary(batch)


@router.get("/{token}/items/{item_id}")
@requires("admin")
async def original(token: str, item_id: int, request: Request, db=Depends(get_db)):
    batch = await get_batch(db, token)
    data = await db.scalar(select(IngestionCandidate.file_data).join(
        HistoryLine, HistoryLine.candidate_id == IngestionCandidate.id
    ).join(IngestionItem, HistoryLine.item_id == IngestionItem.id).filter(
        IngestionItem.id == item_id, IngestionItem.source_id == token,
        or_(HistoryLine.expires_at.is_(None), HistoryLine.expires_at > func.clock_timestamp()),
        or_(HistoryLine.reason == "merge", batch.state != "cancelled"),
    ))
    if not data:
        raise HTTPException(404, "无暂存原件")
    await audit(db, request, batch, "download", item_id)
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": 'attachment; filename="original.bin"', "X-Content-Type-Options": "nosniff",
    })


class Supplement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1, str_max_length=255)
    invoice_number: str = Field(pattern=history.NUMBER_PATTERN)
    issue_date: date
    total_with_tax: Decimal = Field(max_digits=12, decimal_places=2)
    buyer_name: str
    buyer_tax_id: str = Field(max_length=50)
    seller_name: str
    seller_tax_id: str = Field(max_length=50)
    item_name: str

    @field_validator("*", mode="before")
    @classmethod
    def reject_controls(cls, value):
        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
            raise ValueError("Invalid text")
        return value


@router.post("/{token}/items/{item_id}")
@requires("admin")
async def resolve(token: str, item_id: int, request: Request,
                  action: Literal["retry", "merge", "release", "recheck", "supplement"],
                  target: int | None = Query(None, gt=0, le=2147483647),
                  db=Depends(get_db)):
    fields = None
    if action == "supplement":
        await db.rollback()
        body = await bounded_body(request, 16384)
        await guard(request, db)
        try:
            fields = Supplement.model_validate_json(body).model_dump(mode="json")
        except ValidationError:
            raise HTTPException(422, "补录字段无效") from None
    job = await db.scalar(select(ParseJob).join(HistoryLine, HistoryLine.candidate_id == ParseJob.candidate_id)
                          .join(IngestionItem, HistoryLine.item_id == IngestionItem.id)
                          .where(IngestionItem.id == item_id, IngestionItem.source_id == token)
                          .with_for_update(of=ParseJob))
    if not job:
        raise HTTPException(404, "未找到可操作的任务")
    batch, line = await history.context(db, job.candidate_id)
    if not await history.runnable(db, batch):
        raise HTTPException(409, "任务已暂停或过期")
    expires_at = line.expires_at
    now = await db.scalar(select(func.clock_timestamp()))
    if expires_at and now >= expires_at:
        raise HTTPException(409, "任务已暂停或过期")
    if action == "retry":
        if line.reason == "ocr_disabled":
            raise HTTPException(409, "栅格 OCR 未启用，请按原件补录")
        if not await worker.retry_failed(db, job.id):
            raise HTTPException(409, "仅可重试失败的任务")
        line.reason = line.expires_at = None
    else:
        if action == "supplement":
            if job.state != "failed":
                raise HTTPException(409, "仅可补录失败的任务")
        elif job.state == "done" and line.fields:
            fields = line.fields
        elif job.state == "done" and line.reason == action and action != "recheck":
            return {"result": action}
        else:
            raise HTTPException(409, "任务已变更")
        parsed = invoice_service.ParsedInvoice("", {}, {}, fields, [], {})
        try:
            await worker.publish(db, job, parsed, decision=None if action == "supplement" else action, target=target)
        except worker.ChangedCandidate:
            raise HTTPException(409, "同号票据或原件已变更，请重新核对") from None
        if expires_at and (await db.scalar(select(func.clock_timestamp()))) >= expires_at:
            await db.rollback()
            raise HTTPException(409, "任务已暂停或过期")
        job.state = "done"
    await audit(db, request, batch, action, item_id)
    return {"result": action}
