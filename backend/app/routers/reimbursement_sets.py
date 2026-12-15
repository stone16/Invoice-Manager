"""API routes for reimbursement sets CRUD, ordered membership, and validated bundle exports."""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from typing import Dict, List, Sequence
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.auth_service import requires
from app.config import get_settings
from app.database import get_db
from app.models.invoice import Invoice
from app.models.reimbursement_set import ReimbursementSet, ReimbursementSetItem
from app.schemas.reimbursement_set import (
    CheckIssueResponse,
    ReimbursementSetAddItemsRequest,
    ReimbursementSetCreate,
    ReimbursementSetDetailResponse,
    ReimbursementSetItemResponse,
    ReimbursementSetReorderRequest,
    ReimbursementSetSummaryResponse,
    ReimbursementSetUpdate,
)
from app.services.audit_service import get_client_info, log_audit_no_commit
from app.services.reimbursement_service import (
    SetSnapshot,
    begin_repeatable_read,
    build_set_excel_bytes,
    build_set_pdf_bytes,
    build_set_zip_bytes,
    is_postgresql,
    load_set_snapshot,
    precheck_export_limits,
    validate_snapshot_for_export,
)

router = APIRouter()


def _content_disposition(ascii_fallback: str, utf8_filename: str) -> str:
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quote(utf8_filename)}'


def _integrity_error_to_http_409(exc: IntegrityError) -> HTTPException:
    raw = f"{exc} {getattr(exc, 'orig', '')}".lower()
    if "uq_reimbursement_set_items_set_position" in raw or (
        "position" in raw and "invoice_id" not in raw
    ):
        return HTTPException(
            status_code=409,
            detail={
                "code": "CONCURRENT_POSITION_CONFLICT",
                "message": "报销集成员顺序正在被并发修改，请刷新后重试",
            },
        )
    return HTTPException(
        status_code=409,
        detail={
            "code": "INVOICE_ALREADY_ASSIGNED",
            "message": "所选发票已归属其他报销集，每张发票只能加入一个报销集",
        },
    )


def _dedupe_preserve_order(values: Sequence[int]) -> List[int]:
    seen: set[int] = set()
    ordered: List[int] = []
    for val in values:
        if val not in seen:
            seen.add(val)
            ordered.append(val)
    return ordered


def _snapshot_to_detail_response(snapshot: SetSnapshot) -> ReimbursementSetDetailResponse:
    rset = snapshot.reimbursement_set
    items = [
        ReimbursementSetItemResponse(
            position=member.position,
            invoice_id=member.invoice.id,
            file_name=member.invoice.file_name,
            file_type=member.invoice.file_type,
            invoice_number=member.invoice.invoice_number,
            issue_date=member.invoice.issue_date,
            buyer_name=member.invoice.buyer_name,
            buyer_tax_id=member.invoice.buyer_tax_id,
            seller_name=member.invoice.seller_name,
            seller_tax_id=member.invoice.seller_tax_id,
            item_name=member.invoice.item_name,
            amount=member.invoice.amount,
            tax_amount=member.invoice.tax_amount,
            total_with_tax=member.invoice.total_with_tax,
            reimbursable_amount=member.invoice.reimbursable_amount,
            reimbursement_note=member.invoice.reimbursement_note,
            status=member.invoice.status,
        )
        for member in snapshot.members
    ]
    issues = [
        CheckIssueResponse(
            level=issue.level,
            code=issue.code,
            seqs=list(issue.seqs),
            message=issue.message,
            suggestion=issue.suggestion,
        )
        for issue in snapshot.issues
    ]
    error_count = sum(1 for i in issues if i.level == "error")
    warning_count = sum(1 for i in issues if i.level == "warning")

    return ReimbursementSetDetailResponse(
        id=rset.id,
        name=rset.name,
        description=rset.description,
        item_count=len(items),
        total_amount=snapshot.total_amount,
        total_tax=snapshot.total_tax,
        total_with_tax=snapshot.total_with_tax,
        total_reimbursable=snapshot.total_reimbursable,
        created_at=rset.created_at,
        updated_at=rset.updated_at,
        items=items,
        issues=issues,
        error_count=error_count,
        warning_count=warning_count,
    )


async def _attach_invoices_to_set(
    db: AsyncSession,
    reimbursement_set: ReimbursementSet,
    invoice_ids: Sequence[int],
) -> None:
    """Validate and append invoices to a reimbursement set enforcing UNIQUE(invoice_id)."""
    unique_ids = _dedupe_preserve_order(invoice_ids)
    if not unique_ids:
        return

    # 1. Verify every requested invoice exists
    ids = select(Invoice.id).where(Invoice.id.in_(unique_ids)).order_by(Invoice.id).with_for_update()
    existing_ids = set((await db.execute(ids)).scalars().all())
    missing_ids = [inv_id for inv_id in unique_ids if inv_id not in existing_ids]
    if missing_ids:
        raise HTTPException(
            status_code=404,
            detail={"code": "INVOICE_NOT_FOUND", "message": f"发票不存在：{missing_ids}"},
        )

    # 2. Check existing memberships (one invoice -> at most one reimbursement set)
    existing_links = (
        await db.execute(
            select(
                ReimbursementSetItem.invoice_id,
                ReimbursementSetItem.set_id,
                ReimbursementSet.name,
            )
            .join(ReimbursementSet, ReimbursementSet.id == ReimbursementSetItem.set_id)
            .where(ReimbursementSetItem.invoice_id.in_(unique_ids))
        )
    ).all()

    conflicts = [
        {"invoice_id": row.invoice_id, "set_id": row.set_id, "set_name": row.name}
        for row in existing_links
        if row.set_id != reimbursement_set.id
    ]
    if conflicts:
        conflict_desc = "、".join(
            f"发票 #{c['invoice_id']}（已归属「{c['set_name']}」）" for c in conflicts
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "INVOICE_ALREADY_ASSIGNED",
                "message": f"以下发票已归属其他报销集，每张发票只能加入一个报销集：{conflict_desc}",
                "conflicts": conflicts,
            },
        )

    already_in_this_set = {row.invoice_id for row in existing_links if row.set_id == reimbursement_set.id}
    to_add = [inv_id for inv_id in unique_ids if inv_id not in already_in_this_set]
    if not to_add:
        return

    max_pos = (
        await db.scalar(
            select(func.coalesce(func.max(ReimbursementSetItem.position), 0)).where(
                ReimbursementSetItem.set_id == reimbursement_set.id
            )
        )
    ) or 0

    await db.execute(update(Invoice).where(Invoice.id.in_(to_add)).values(revision=Invoice.revision + 1))
    for offset, inv_id in enumerate(to_add, start=1):
        db.add(
            ReimbursementSetItem(
                set_id=reimbursement_set.id,
                invoice_id=inv_id,
                position=max_pos + offset,
            )
        )
    reimbursement_set.updated_at = datetime.utcnow()


async def _compact_positions(db: AsyncSession, set_id: int) -> None:
    """Re-number remaining positions 1..N without transient UNIQUE(set_id, position) collisions."""
    items = (
        await db.execute(
            select(ReimbursementSetItem)
            .where(ReimbursementSetItem.set_id == set_id)
            .order_by(ReimbursementSetItem.position.asc(), ReimbursementSetItem.id.asc())
        )
    ).scalars().all()
    if not items:
        return
    # Two-phase update avoids unique constraint collisions on PostgreSQL
    for idx, item in enumerate(items, start=1):
        item.position = -idx
    await db.flush()
    for idx, item in enumerate(items, start=1):
        item.position = idx
    await db.flush()


@router.get("", response_model=List[ReimbursementSetSummaryResponse])
@requires("viewer")
async def list_reimbursement_sets(db: AsyncSession = Depends(get_db)):
    """获取所有报销集列表（含张数与金额汇总）"""
    sets = (
        await db.execute(select(ReimbursementSet).order_by(ReimbursementSet.created_at.desc()))
    ).scalars().all()
    if not sets:
        return []

    agg_rows = (
        await db.execute(
            select(
                ReimbursementSetItem.set_id,
                func.count(ReimbursementSetItem.id).label("item_count"),
                func.coalesce(func.sum(Invoice.amount), 0).label("total_amount"),
                func.coalesce(func.sum(Invoice.tax_amount), 0).label("total_tax"),
                func.coalesce(func.sum(Invoice.total_with_tax), 0).label("total_with_tax"),
                func.coalesce(
                    func.sum(func.coalesce(Invoice.reimbursable_amount, Invoice.total_with_tax)),
                    0,
                ).label("total_reimbursable"),
            )
            .join(Invoice, Invoice.id == ReimbursementSetItem.invoice_id)
            .group_by(ReimbursementSetItem.set_id)
        )
    ).all()
    stats_map: Dict[int, tuple[int, Decimal, Decimal, Decimal, Decimal]] = {
        row.set_id: (
            int(row.item_count or 0),
            Decimal(str(row.total_amount or 0)),
            Decimal(str(row.total_tax or 0)),
            Decimal(str(row.total_with_tax or 0)),
            Decimal(str(row.total_reimbursable or 0)),
        )
        for row in agg_rows
    }

    results: List[ReimbursementSetSummaryResponse] = []
    for rset in sets:
        cnt, total_amt, total_tax, total_wt, total_reimb = stats_map.get(
            rset.id, (0, Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"))
        )
        results.append(
            ReimbursementSetSummaryResponse(
                id=rset.id,
                name=rset.name,
                description=rset.description,
                item_count=cnt,
                total_amount=total_amt,
                total_tax=total_tax,
                total_with_tax=total_wt,
                total_reimbursable=total_reimb,
                created_at=rset.created_at,
                updated_at=rset.updated_at,
            )
        )
    return results


@router.post("", response_model=ReimbursementSetDetailResponse, status_code=status.HTTP_201_CREATED)
@requires("bookkeeper")
async def create_reimbursement_set(
    payload: ReimbursementSetCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """创建报销集（支持空集或直接带 invoice_ids 创建）"""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="报销集名称不能为空")

    rset = ReimbursementSet(name=name, description=payload.description)
    db.add(rset)
    await db.flush()

    try:
        if payload.invoice_ids:
            await _attach_invoices_to_set(db, rset, payload.invoice_ids)

        client_info = get_client_info(request)
        await log_audit_no_commit(
            db=db,
            entity_type="reimbursement_set",
            entity_id=rset.id,
            action="create",
            new_value={"name": rset.name, "invoice_ids": payload.invoice_ids},
            **client_info,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _integrity_error_to_http_409(exc) from exc
    except HTTPException:
        await db.rollback()
        raise

    snapshot = await load_set_snapshot(db, rset.id, include_blobs=False)
    return _snapshot_to_detail_response(snapshot)


@router.get("/{set_id}", response_model=ReimbursementSetDetailResponse)
@requires("viewer")
async def get_reimbursement_set(set_id: int, db: AsyncSession = Depends(get_db)):
    """获取报销集详情、有序成员列表、金额汇总及实时校验结果"""
    snapshot = await load_set_snapshot(db, set_id, include_blobs=False)
    return _snapshot_to_detail_response(snapshot)


@router.patch("/{set_id}", response_model=ReimbursementSetSummaryResponse)
@requires("bookkeeper")
async def update_reimbursement_set(
    set_id: int,
    payload: ReimbursementSetUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """更新报销集名称或说明"""
    rset = (
        await db.execute(select(ReimbursementSet).where(ReimbursementSet.id == set_id))
    ).scalar_one_or_none()
    if not rset:
        raise HTTPException(status_code=404, detail="报销集不存在")

    old_value = {"name": rset.name, "description": rset.description}
    data = payload.model_dump(exclude_unset=True)
    if "name" in data:
        cleaned_name = (data["name"] or "").strip()
        if not cleaned_name:
            raise HTTPException(status_code=400, detail="报销集名称不能为空")
        rset.name = cleaned_name
    if "description" in data:
        rset.description = data["description"]
    rset.updated_at = datetime.utcnow()

    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db,
        entity_type="reimbursement_set",
        entity_id=set_id,
        action="update",
        old_value=old_value,
        new_value={"name": rset.name, "description": rset.description},
        **client_info,
    )
    await db.commit()

    snapshot = await load_set_snapshot(db, set_id)
    return ReimbursementSetSummaryResponse(
        id=rset.id,
        name=rset.name,
        description=rset.description,
        item_count=len(snapshot.members),
        total_amount=snapshot.total_amount,
        total_tax=snapshot.total_tax,
        total_with_tax=snapshot.total_with_tax,
        total_reimbursable=snapshot.total_reimbursable,
        created_at=rset.created_at,
        updated_at=rset.updated_at,
    )


@router.delete("/{set_id}")
@requires("bookkeeper")
async def delete_reimbursement_set(
    set_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """删除报销集（仅解除关联，不删除发票本身）"""
    rset = (
        await db.execute(select(ReimbursementSet).where(ReimbursementSet.id == set_id).with_for_update())
    ).scalar_one_or_none()
    if not rset:
        raise HTTPException(status_code=404, detail="报销集不存在")

    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db,
        entity_type="reimbursement_set",
        entity_id=set_id,
        action="delete",
        old_value={"name": rset.name},
        **client_info,
    )
    members = select(ReimbursementSetItem.invoice_id).where(ReimbursementSetItem.set_id == set_id)
    await db.execute(update(Invoice).where(Invoice.id.in_(members)).values(revision=Invoice.revision + 1))
    await db.delete(rset)
    await db.commit()
    return {"message": "报销集已删除"}


@router.post("/{set_id}/items", response_model=ReimbursementSetDetailResponse)
@requires("bookkeeper")
async def add_items_to_reimbursement_set(
    request: Request,
    set_id: int,
    payload: ReimbursementSetAddItemsRequest,
    db: AsyncSession = Depends(get_db),
):
    """批量向报销集加入发票（一票一集，冲突返回 409）"""
    stmt = select(ReimbursementSet).where(ReimbursementSet.id == set_id)
    if is_postgresql(db):
        stmt = stmt.with_for_update()
    rset = (await db.execute(stmt)).scalar_one_or_none()
    if not rset:
        raise HTTPException(status_code=404, detail="报销集不存在")

    try:
        await _attach_invoices_to_set(db, rset, payload.invoice_ids)
        await log_audit_no_commit(
            db, "reimbursement_set", set_id, "add_items",
            new_value={"invoice_ids": payload.invoice_ids}, **get_client_info(request),
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _integrity_error_to_http_409(exc) from exc
    except HTTPException:
        await db.rollback()
        raise

    snapshot = await load_set_snapshot(db, set_id, include_blobs=False)
    return _snapshot_to_detail_response(snapshot)


@router.delete("/{set_id}/items/{invoice_id}", response_model=ReimbursementSetDetailResponse)
@requires("bookkeeper")
async def remove_item_from_reimbursement_set(
    request: Request,
    set_id: int,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
):
    """从报销集中移出单张发票"""
    stmt = select(ReimbursementSet).where(ReimbursementSet.id == set_id)
    if is_postgresql(db):
        stmt = stmt.with_for_update()
    rset = (await db.execute(stmt)).scalar_one_or_none()
    if not rset:
        raise HTTPException(status_code=404, detail="报销集不存在")

    item = (
        await db.execute(
            select(ReimbursementSetItem).where(
                ReimbursementSetItem.set_id == set_id,
                ReimbursementSetItem.invoice_id == invoice_id,
            )
        )
    ).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="该发票不在此报销集中")

    await db.execute(update(Invoice).where(Invoice.id == invoice_id).values(revision=Invoice.revision + 1))
    await db.delete(item)
    await db.flush()
    await _compact_positions(db, set_id)
    rset.updated_at = datetime.utcnow()
    await log_audit_no_commit(
        db, "reimbursement_set", set_id, "remove_item",
        new_value={"invoice_id": invoice_id}, **get_client_info(request),
    )
    await db.commit()

    snapshot = await load_set_snapshot(db, set_id, include_blobs=False)
    return _snapshot_to_detail_response(snapshot)


@router.put("/{set_id}/items/order", response_model=ReimbursementSetDetailResponse)
@requires("bookkeeper")
async def reorder_reimbursement_set_items(
    request: Request,
    set_id: int,
    payload: ReimbursementSetReorderRequest,
    db: AsyncSession = Depends(get_db),
):
    """调整报销集内发票顺序"""
    stmt = select(ReimbursementSet).where(ReimbursementSet.id == set_id)
    if is_postgresql(db):
        stmt = stmt.with_for_update()
    rset = (await db.execute(stmt)).scalar_one_or_none()
    if not rset:
        raise HTTPException(status_code=404, detail="报销集不存在")

    items = (
        await db.execute(
            select(ReimbursementSetItem).where(ReimbursementSetItem.set_id == set_id)
        )
    ).scalars().all()
    by_invoice_id = {item.invoice_id: item for item in items}

    requested = payload.invoice_ids
    if len(requested) != len(set(requested)) or set(requested) != set(by_invoice_id.keys()):
        raise HTTPException(
            status_code=400,
            detail="排序列表必须与当前报销集的全部发票ID完全一致且不可重复",
        )

    # Two-phase position update prevents transient UNIQUE(set_id, position) conflicts
    for idx, inv_id in enumerate(requested, start=1):
        by_invoice_id[inv_id].position = -idx
    await db.flush()
    for idx, inv_id in enumerate(requested, start=1):
        by_invoice_id[inv_id].position = idx
    rset.updated_at = datetime.utcnow()
    await log_audit_no_commit(
        db, "reimbursement_set", set_id, "reorder_items",
        new_value={"invoice_ids": requested}, **get_client_info(request),
    )
    await db.commit()

    snapshot = await load_set_snapshot(db, set_id, include_blobs=False)
    return _snapshot_to_detail_response(snapshot)


@router.get("/{set_id}/export/excel")
@requires("viewer")
async def export_reimbursement_set_excel(set_id: int, db: AsyncSession = Depends(get_db)):
    """导出报销集 3-Sheet 报销单 Excel（导出前在 REPEATABLE READ 快照内校验）"""
    settings = get_settings()
    await begin_repeatable_read(db)
    await precheck_export_limits(db, set_id, settings)
    snapshot = await load_set_snapshot(db, set_id, include_blobs=False)
    validate_snapshot_for_export(snapshot, settings)

    xlsx_bytes = await asyncio.to_thread(build_set_excel_bytes, snapshot)
    utf8_name = f"{snapshot.reimbursement_set.name}_报销单.xlsx"
    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": _content_disposition(
                f"reimbursement_set_{set_id}.xlsx", utf8_name
            )
        },
    )


@router.get("/{set_id}/export/pdf")
@requires("viewer")
async def export_reimbursement_set_pdf(set_id: int, db: AsyncSession = Depends(get_db)):
    """导出报销集合并 PDF（导出前在 REPEATABLE READ 快照内 SQL 预检并校验）"""
    settings = get_settings()
    await begin_repeatable_read(db)
    await precheck_export_limits(db, set_id, settings)
    snapshot = await load_set_snapshot(db, set_id, include_blobs=True)
    validate_snapshot_for_export(snapshot, settings)

    pdf_bytes = await asyncio.to_thread(build_set_pdf_bytes, snapshot)
    utf8_name = f"{snapshot.reimbursement_set.name}_合并原件.pdf"
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": _content_disposition(
                f"reimbursement_set_{set_id}.pdf", utf8_name
            )
        },
    )


@router.get("/{set_id}/export/zip")
@requires("viewer")
async def export_reimbursement_set_zip(set_id: int, db: AsyncSession = Depends(get_db)):
    """导出报销集 ZIP 打包（含按序命名原件 + 3-Sheet Excel + 合并 PDF）"""
    settings = get_settings()
    await begin_repeatable_read(db)
    await precheck_export_limits(db, set_id, settings)
    snapshot = await load_set_snapshot(db, set_id, include_blobs=True)
    validate_snapshot_for_export(snapshot, settings)

    zip_bytes = await asyncio.to_thread(build_set_zip_bytes, snapshot)
    utf8_name = f"{snapshot.reimbursement_set.name}_报销资料包.zip"
    return StreamingResponse(
        BytesIO(zip_bytes),
        media_type="application/zip",
        headers={
            "Content-Disposition": _content_disposition(
                f"reimbursement_set_{set_id}.zip", utf8_name
            )
        },
    )
