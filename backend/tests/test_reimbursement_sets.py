"""Integration tests for reimbursement sets CRUD, upload duplicate hints, and validated exports."""

from __future__ import annotations

import zipfile
from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any, Optional

import openpyxl
import pypdfium2 as pdfium
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.config as config_module
from app.database import Base, get_db
from app.models.invoice import Invoice, InvoiceStatus
from app.models.reimbursement_set import ReimbursementSet, ReimbursementSetItem  # noqa: F401
from app.rate_limit import limiter
from app.routers import invoices as invoices_router
from app.routers import reimbursement_sets as sets_router
from invoice_core.export.excel import amount_to_chinese_upper
from invoice_core.parsers.pdf_text import render_pdf_pages

NUM_1 = "00000000000000000001"
NUM_2 = "00000000000000000002"
NUM_3 = "00000000000000000003"


class _SyncToAsyncSession:
    """Minimal AsyncSession adapter over in-memory SQLite Session for dependency-free tests."""

    def __init__(self, sync_session: Session) -> None:
        self._sync = sync_session

    def add(self, instance: Any) -> None:
        self._sync.add(instance)

    def get_bind(self):
        return self._sync.get_bind()

    async def execute(self, statement: Any, *args: Any, **kwargs: Any):
        return self._sync.execute(statement, *args, **kwargs)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any):
        return self._sync.scalar(statement, *args, **kwargs)

    async def flush(self) -> None:
        self._sync.flush()

    async def commit(self) -> None:
        self._sync.commit()

    async def rollback(self) -> None:
        self._sync.rollback()

    async def refresh(self, instance: Any) -> None:
        self._sync.refresh(instance)

    async def delete(self, instance: Any) -> None:
        self._sync.delete(instance)

    async def close(self) -> None:
        self._sync.close()


def _make_colored_pdf(color: tuple[int, int, int]) -> bytes:
    doc = pdfium.PdfDocument.new()
    try:
        jbuf = BytesIO()
        Image.new("RGB", (300, 400), color).save(jbuf, format="JPEG", quality=90)
        jbuf.seek(0)
        page = doc.new_page(300, 400)
        try:
            pimg = pdfium.PdfImage.new(doc)
            pimg.load_jpeg(jbuf, inline=True, autoclose=False)
            pimg.set_matrix(pdfium.PdfMatrix(300, 0, 0, 400, 0, 0))
            page.insert_obj(pimg)
            page.gen_content()
        finally:
            page.close()
        out = BytesIO()
        doc.save(out)
        return out.getvalue()
    finally:
        doc.close()


def _make_synthetic_text_pdf(lines: list[str]) -> bytes:
    """Build a valid single-page PDF with an embedded ToUnicode text layer."""
    unique_chars: list[str] = []
    char_to_byte: dict[str, int] = {}
    for line in lines:
        for ch in line:
            if ch not in char_to_byte:
                char_to_byte[ch] = len(unique_chars) + 1
                unique_chars.append(ch)

    bfchar_lines = [f"<{char_to_byte[ch]:02X}> <{ord(ch):04X}>" for ch in unique_chars]
    cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Demo) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Demo-UCS def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n"
        "<01> <FE>\n"
        "endcodespacerange\n"
        f"{len(bfchar_lines)} beginbfchar\n"
        + "\n".join(bfchar_lines)
        + "\nendbfchar\n"
        "endcmap\n"
        "CMapName currentdict /CMap defineresource pop\n"
        "end\n"
        "end\n"
    ).encode("ascii")

    content_ops = ["BT", "/F1 12 Tf"]
    y = 760
    for line in lines:
        hex_str = "".join(f"{char_to_byte[ch]:02X}" for ch in line)
        content_ops.append(f"1 0 0 1 40 {y} Tm <{hex_str}> Tj")
        y -= 18
    content_ops.append("ET")
    content_stream = ("\n".join(content_ops) + "\n").encode("ascii")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 4 0 R >>",
        b"<< /Length " + str(len(cmap)).encode("ascii") + b" >>\nstream\n" + cmap + b"endstream",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents 6 0 R >>",
        b"<< /Length "
        + str(len(content_stream)).encode("ascii")
        + b" >>\nstream\n"
        + content_stream
        + b"endstream",
    ]

    buf = BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{idx} 0 obj\n".encode("ascii"))
        buf.write(obj)
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


def _make_png(color: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 240), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def test_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    async def _override_get_db():
        sync_db = SessionLocal()
        adapter = _SyncToAsyncSession(sync_db)
        try:
            yield adapter
        finally:
            await adapter.close()

    async def _noop_bg(_invoice_id: int, max_retries: int = 3, *, user_id: str | None = None):
        del max_retries, user_id
        return None

    monkeypatch.setattr(invoices_router, "process_invoice_background", _noop_bg)
    monkeypatch.setattr(limiter, "enabled", False)

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(invoices_router.router, prefix="/api/invoices")
    app.include_router(sets_router.router, prefix="/api/reimbursement-sets")
    app.dependency_overrides[get_db] = _override_get_db

    client = TestClient(app)
    yield client, SessionLocal
    Base.metadata.drop_all(engine)
    engine.dispose()


def _seed_invoice(
    session: Session,
    *,
    invoice_number: Optional[str],
    file_name: str,
    file_type: str,
    file_data: bytes,
    issue_date: Optional[date] = date(2026, 5, 10),
    amount: Decimal = Decimal("100.00"),
    tax_amount: Decimal = Decimal("6.00"),
    total_with_tax: Decimal = Decimal("106.00"),
    seller_name: str = "示例卖方服务有限公司",
    seller_tax_id: str = "TESTSELLER00000001",
    item_name: str = "信息技术服务*云主机租用费",
    status: InvoiceStatus = InvoiceStatus.CONFIRMED,
) -> Invoice:
    inv = Invoice(
        file_name=file_name,
        file_type=file_type,
        file_data=file_data,
        invoice_number=invoice_number,
        issue_date=issue_date,
        buyer_name="示例买方科技有限公司",
        buyer_tax_id="TESTBUYER000000001",
        seller_name=seller_name,
        seller_tax_id=seller_tax_id,
        item_name=item_name,
        amount=amount,
        tax_amount=tax_amount,
        total_with_tax=total_with_tax,
        status=status,
    )
    session.add(inv)
    session.commit()
    session.refresh(inv)
    return inv


def test_reimbursement_set_crud_one_set_per_invoice_and_reorder(test_env):
    client, SessionLocal = test_env
    with SessionLocal() as db:
        inv1 = _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="inv_01.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((220, 40, 40)),
            total_with_tax=Decimal("106.00"),
        )
        inv2 = _seed_invoice(
            db,
            invoice_number=NUM_2,
            file_name="inv_02.png",
            file_type="png",
            file_data=_make_png((40, 80, 220)),
            amount=Decimal("200.00"),
            tax_amount=Decimal("12.00"),
            total_with_tax=Decimal("212.00"),
        )

    # Create set A with inv1
    resp_a = client.post(
        "/api/reimbursement-sets",
        json={"name": "2026-05 差旅报销", "description": "初版", "invoice_ids": [inv1.id]},
    )
    assert resp_a.status_code == 201
    set_a = resp_a.json()
    assert set_a["item_count"] == 1
    assert Decimal(str(set_a["total_with_tax"])) == Decimal("106.00")

    # Create empty set B, then attempt to add inv1 -> must return 409
    resp_b = client.post("/api/reimbursement-sets", json={"name": "2026-06 办公报销"})
    assert resp_b.status_code == 201
    set_b_id = resp_b.json()["id"]

    conflict_resp = client.post(
        f"/api/reimbursement-sets/{set_b_id}/items",
        json={"invoice_ids": [inv1.id]},
    )
    assert conflict_resp.status_code == 409
    assert conflict_resp.json()["detail"]["code"] == "INVOICE_ALREADY_ASSIGNED"

    # Add inv2 to set A
    add_resp = client.post(
        f"/api/reimbursement-sets/{set_a['id']}/items",
        json={"invoice_ids": [inv2.id]},
    )
    assert add_resp.status_code == 200
    detail = add_resp.json()
    assert [item["invoice_id"] for item in detail["items"]] == [inv1.id, inv2.id]
    assert [item["position"] for item in detail["items"]] == [1, 2]
    assert Decimal(str(detail["total_with_tax"])) == Decimal("318.00")

    # Reorder [inv2, inv1] without triggering UNIQUE(set_id, position)
    reorder_resp = client.put(
        f"/api/reimbursement-sets/{set_a['id']}/items/order",
        json={"invoice_ids": [inv2.id, inv1.id]},
    )
    assert reorder_resp.status_code == 200
    assert [item["invoice_id"] for item in reorder_resp.json()["items"]] == [inv2.id, inv1.id]
    assert [item["position"] for item in reorder_resp.json()["items"]] == [1, 2]

    # Patch metadata
    patch_resp = client.patch(
        f"/api/reimbursement-sets/{set_a['id']}",
        json={"name": "2026-05 差旅报销（已核对）"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["name"] == "2026-05 差旅报销（已核对）"

    # Remove inv2 and verify compaction
    remove_resp = client.delete(f"/api/reimbursement-sets/{set_a['id']}/items/{inv2.id}")
    assert remove_resp.status_code == 200
    assert [item["invoice_id"] for item in remove_resp.json()["items"]] == [inv1.id]
    assert remove_resp.json()["items"][0]["position"] == 1

    # Delete set A -> invoices still exist
    del_resp = client.delete(f"/api/reimbursement-sets/{set_a['id']}")
    assert del_resp.status_code == 200
    assert client.get(f"/api/invoices/{inv1.id}").status_code == 200


def test_upload_duplicate_warning_is_non_blocking(test_env):
    client, SessionLocal = test_env
    pdf_a = _make_synthetic_text_pdf(
        [
            "电子发票（普通发票）",
            f"发票号码：{NUM_1}",
            "开票日期：2026年05月10日",
            "购买方名称：示例买方科技有限公司",
            "统一社会信用代码：TESTBUYER000000001",
            "销售方名称：示例卖方服务有限公司",
            "统一社会信用代码：TESTSELLER00000001",
            "价税合计（小写）¥106.00",
            "备注：这是一份用于上传查重验证的合成数电票样本数据一。",
        ]
    )
    # Different bytes (different remark), SAME 20-digit invoice number
    pdf_same_num = _make_synthetic_text_pdf(
        [
            "电子发票（普通发票）",
            f"发票号码：{NUM_1}",
            "开票日期：2026年05月10日",
            "购买方名称：示例买方科技有限公司",
            "统一社会信用代码：TESTBUYER000000001",
            "销售方名称：示例卖方服务有限公司",
            "统一社会信用代码：TESTSELLER00000001",
            "价税合计（小写）¥106.00",
            "备注：这是另一份字节不同但票号相同的合成数电票样本数据二。",
        ]
    )
    # Pure PNG image with NO invoice number to exercise SHA-256 duplicate path directly
    png_no_num = _make_png((80, 140, 200))

    with SessionLocal() as db:
        # Store with surrounding spaces to verify trimmed DB matching
        _seed_invoice(
            db,
            invoice_number=f" {NUM_1} ",
            file_name="existing.pdf",
            file_type="pdf",
            file_data=pdf_a,
        )
        existing_img = _seed_invoice(
            db,
            invoice_number=None,
            file_name="existing_scan.png",
            file_type="png",
            file_data=png_no_num,
            status=InvoiceStatus.REVIEWING,
        )

    # 1. Upload different file with same 20-digit number -> succeeds with duplicate_warning
    up_num = client.post(
        "/api/invoices/upload",
        files=[("files", ("dup_num.pdf", pdf_same_num, "application/pdf"))],
    )
    assert up_num.status_code == 200
    body_num = up_num.json()
    assert len(body_num) == 1
    assert body_num[0]["status"] == "success"
    assert body_num[0]["id"] > 0
    assert body_num[0]["duplicate_warning"] is not None
    assert NUM_1 in body_num[0]["duplicate_warning"]

    # 2. Upload identical PNG image (no invoice number) -> genuinely hits SHA-256 branch
    up_sha = client.post(
        "/api/invoices/upload",
        files=[("files", ("dup_scan.png", png_no_num, "image/png"))],
    )
    assert up_sha.status_code == 200
    body_sha = up_sha.json()
    assert body_sha[0]["status"] == "success"
    assert body_sha[0]["duplicate_warning"] is not None
    assert "文件内容" in body_sha[0]["duplicate_warning"]
    new_img_id = body_sha[0]["id"]

    # 3. List and detail endpoints must retain content-only SHA-256 duplicate warnings
    list_items = {item["id"]: item for item in client.get("/api/invoices").json()["items"]}
    assert list_items[existing_img.id]["duplicate_warning"] is not None
    assert list_items[new_img_id]["duplicate_warning"] is not None

    detail_img = client.get(f"/api/invoices/{new_img_id}").json()
    assert detail_img["duplicate_warning"] is not None
    assert "文件内容" in detail_img["duplicate_warning"]


def test_export_excel_pdf_zip_consistency_and_zip_slip_protection(test_env):
    client, SessionLocal = test_env
    red_pdf = _make_colored_pdf((220, 40, 40))
    blue_png = _make_png((40, 80, 220))

    with SessionLocal() as db:
        inv1 = _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="../../unsafe/path/red_first.pdf",
            file_type="pdf",
            file_data=red_pdf,
            issue_date=date(2026, 5, 1),
            amount=Decimal("100.00"),
            tax_amount=Decimal("6.00"),
            total_with_tax=Decimal("106.00"),
            item_name="餐饮服务*工作餐",
        )
        inv2 = _seed_invoice(
            db,
            invoice_number=NUM_2,
            file_name="blue_second.png",
            file_type="png",
            file_data=blue_png,
            issue_date=date(2026, 5, 2),
            amount=Decimal("200.00"),
            tax_amount=Decimal("12.00"),
            total_with_tax=Decimal("212.00"),
            item_name="信息技术服务*云主机租用费",
        )
        # Stray unbundled duplicate in DB must NOT block exporting valid set [inv1, inv2]
        _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="stray_dup.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((120, 120, 120)),
            status=InvoiceStatus.REVIEWING,
        )

    rset = client.post(
        "/api/reimbursement-sets",
        json={"name": "五月报销集", "invoice_ids": [inv1.id, inv2.id]},
    ).json()
    set_id = rset["id"]

    # 1. Excel export (verify ASCII fallback + UTF-8 Content-Disposition)
    excel_resp = client.get(f"/api/reimbursement-sets/{set_id}/export/excel")
    assert excel_resp.status_code == 200
    cd_excel = excel_resp.headers["content-disposition"]
    assert f'filename="reimbursement_set_{set_id}.xlsx"' in cd_excel
    assert "filename*=UTF-8''" in cd_excel
    wb = openpyxl.load_workbook(BytesIO(excel_resp.content), data_only=False)
    assert wb.sheetnames == ["汇总", "明细", "问题清单"]
    ws_detail = wb["明细"]
    assert ws_detail.cell(row=2, column=7).value == NUM_1
    assert ws_detail.cell(row=3, column=7).value == NUM_2
    assert ws_detail.cell(row=4, column=12).value == "=SUM(L2:L3)"
    summary_vals = [
        c.value for row in wb["汇总"].iter_rows() for c in row if c.value is not None
    ]
    assert amount_to_chinese_upper(Decimal("318.00")) in summary_vals

    # 2. PDF export matches exact order (page 1 red, page 2 blue)
    pdf_resp = client.get(f"/api/reimbursement-sets/{set_id}/export/pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.content.startswith(b"%PDF")
    pages = render_pdf_pages(pdf_resp.content, dpi=72)
    assert len(pages) == 2
    p1 = pages[0].getpixel((pages[0].width // 2, pages[0].height // 2))
    p2 = pages[1].getpixel((pages[1].width // 2, pages[1].height // 2))
    assert p1[0] > 180 and p1[2] < 90
    assert p2[2] > 180 and p2[0] < 90

    # 3. ZIP export contains Excel + PDF + ordered sanitized originals without zip-slip
    zip_resp = client.get(f"/api/reimbursement-sets/{set_id}/export/zip")
    assert zip_resp.status_code == 200
    with zipfile.ZipFile(BytesIO(zip_resp.content), "r") as zf:
        names = zf.namelist()
        assert "报销单.xlsx" in names
        assert "合并原件.pdf" in names
        assert all(".." not in n and not n.startswith("/") for n in names)
        originals = sorted(n for n in names if n.startswith("originals/"))
        assert len(originals) == 2
        assert originals[0] == "originals/01_red_first.pdf"
        assert originals[1] == "originals/02_blue_second.png"
        assert zf.read(originals[0]) == red_pdf
        assert zf.read(originals[1]) == blue_png
        zip_pdf_pages = render_pdf_pages(zf.read("合并原件.pdf"), dpi=72)
        assert len(zip_pdf_pages) == 2

    # 4. Existing legacy invoice exports remain backward compatible
    assert client.get("/api/invoices/export/csv").status_code == 200
    assert client.get("/api/invoices/export/excel").status_code == 200


def test_export_blocks_with_409_on_in_set_and_cross_set_duplicates(test_env):
    client, SessionLocal = test_env
    with SessionLocal() as db:
        inv1 = _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="a.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((200, 50, 50)),
        )
        inv2 = _seed_invoice(
            db,
            invoice_number=NUM_1,  # duplicate 20-digit number
            file_name="b.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((50, 200, 50)),
        )
        inv3 = _seed_invoice(
            db,
            invoice_number=NUM_2,
            file_name="c.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((50, 50, 200)),
        )
        inv4 = _seed_invoice(
            db,
            invoice_number=NUM_2,  # duplicates inv3 across sets
            file_name="d.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((200, 200, 50)),
        )

    # Case 1: Same-set duplicate -> 409 across excel, pdf, zip
    dup_set = client.post(
        "/api/reimbursement-sets",
        json={"name": "含重复票报销集", "invoice_ids": [inv1.id, inv2.id]},
    ).json()
    for fmt in ("excel", "pdf", "zip"):
        resp = client.get(f"/api/reimbursement-sets/{dup_set['id']}/export/{fmt}")
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "VALIDATION_BLOCKED"
        assert any(i["code"] == "DUP_NUMBER" and i["level"] == "error" for i in detail["issues"])

    # Case 2: Cross-set duplicate via KnownLedger -> 409
    set_first = client.post(
        "/api/reimbursement-sets",
        json={"name": "第一期报销", "invoice_ids": [inv3.id]},
    ).json()
    set_second = client.post(
        "/api/reimbursement-sets",
        json={"name": "第二期报销", "invoice_ids": [inv4.id]},
    ).json()
    cross_resp = client.get(f"/api/reimbursement-sets/{set_second['id']}/export/excel")
    assert cross_resp.status_code == 409
    cross_detail = cross_resp.json()["detail"]
    assert any(
        i["code"] == "DUP_NUMBER" and set_first["name"] in i["message"]
        for i in cross_detail["issues"]
    )


def test_export_returns_413_on_limit_exceeded_and_422_on_corrupt_source(test_env, monkeypatch):
    client, SessionLocal = test_env
    with SessionLocal() as db:
        inv1 = _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="ok1.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((200, 60, 60)),
        )
        inv2 = _seed_invoice(
            db,
            invoice_number=NUM_2,
            file_name="ok2.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((60, 200, 60)),
        )
        inv_corrupt = _seed_invoice(
            db,
            invoice_number=NUM_3,
            file_name="broken.pdf",
            file_type="pdf",
            file_data=b"corrupted pdf payload",
        )

    set_ok = client.post(
        "/api/reimbursement-sets",
        json={"name": "超限测试集", "invoice_ids": [inv1.id, inv2.id]},
    ).json()

    # Limit exceeded by item count -> 413
    monkeypatch.setenv("REIMBURSEMENT_EXPORT_MAX_ITEMS", "1")
    config_module.clear_settings_cache()
    try:
        resp_count = client.get(f"/api/reimbursement-sets/{set_ok['id']}/export/excel")
        assert resp_count.status_code == 413
        assert resp_count.json()["detail"]["code"] == "EXPORT_LIMIT_EXCEEDED"
    finally:
        monkeypatch.delenv("REIMBURSEMENT_EXPORT_MAX_ITEMS", raising=False)
        config_module.clear_settings_cache()

    # Limit exceeded by total byte size -> 413
    monkeypatch.setenv("REIMBURSEMENT_EXPORT_MAX_BYTES", "10")
    config_module.clear_settings_cache()
    try:
        resp_bytes = client.get(f"/api/reimbursement-sets/{set_ok['id']}/export/pdf")
        assert resp_bytes.status_code == 413
        assert resp_bytes.json()["detail"]["code"] == "EXPORT_SIZE_EXCEEDED"
    finally:
        monkeypatch.delenv("REIMBURSEMENT_EXPORT_MAX_BYTES", raising=False)
        config_module.clear_settings_cache()

    # Corrupt source file -> 422 for pdf and zip
    set_bad = client.post(
        "/api/reimbursement-sets",
        json={"name": "坏原件测试集", "invoice_ids": [inv_corrupt.id]},
    ).json()
    for fmt in ("pdf", "zip"):
        resp_bad = client.get(f"/api/reimbursement-sets/{set_bad['id']}/export/{fmt}")
        assert resp_bad.status_code == 422
        assert resp_bad.json()["detail"]["code"] == "CORRUPT_SOURCE_FILE"


def test_same_number_different_format_pdf_and_png_blocks_export_with_409(test_env):
    """P1-1: PDF + PNG sharing a 20-digit invoice number must block with DUP_NUMBER / HTTP 409."""
    client, SessionLocal = test_env
    with SessionLocal() as db:
        inv_pdf = _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="ticket.pdf",
            file_type="pdf",
            file_data=_make_colored_pdf((200, 80, 80)),
            total_with_tax=Decimal("106.00"),
        )
        inv_png = _seed_invoice(
            db,
            invoice_number=NUM_1,
            file_name="ticket_screenshot.png",
            file_type="png",
            file_data=_make_png((80, 120, 200)),
            total_with_tax=Decimal("106.00"),
        )

    rset = client.post(
        "/api/reimbursement-sets",
        json={"name": "同票号不同格式测试集", "invoice_ids": [inv_pdf.id, inv_png.id]},
    ).json()
    assert rset["error_count"] >= 1
    assert any(i["code"] == "DUP_NUMBER" and i["level"] == "error" for i in rset["issues"])

    for fmt in ("excel", "pdf", "zip"):
        resp = client.get(f"/api/reimbursement-sets/{rset['id']}/export/{fmt}")
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "VALIDATION_BLOCKED"
        assert any(i["code"] == "DUP_NUMBER" and i["level"] == "error" for i in detail["issues"])


def test_export_precheck_blocks_413_before_loading_blobs_and_missing_ocr_flagged(
    test_env, monkeypatch
):
    """P1-2: 413 pre-check rejects before load_set_snapshot is invoked; unparsed images flag MISSING_DATA."""
    client, SessionLocal = test_env
    with SessionLocal() as db:
        inv_unparsed = _seed_invoice(
            db,
            invoice_number=None,
            file_name="scan_unparsed.png",
            file_type="png",
            file_data=_make_png((100, 100, 100)),
            issue_date=None,
            amount=None,
            tax_amount=None,
            total_with_tax=None,
            seller_name=None,
            seller_tax_id=None,
            status=InvoiceStatus.REVIEWING,
        )

    rset = client.post(
        "/api/reimbursement-sets",
        json={"name": "未识别图片集", "invoice_ids": [inv_unparsed.id]},
    ).json()
    missing = [i for i in rset["issues"] if i["code"] == "MISSING_DATA"]
    assert len(missing) == 1
    assert "图片未完成OCR识别" in missing[0]["message"]

    # Ensure load_set_snapshot is NEVER called when SQL precheck rejects with 413
    called = {"snapshot": False}
    orig_loader = sets_router.load_set_snapshot

    async def _spy_loader(*args, **kwargs):
        called["snapshot"] = True
        return await orig_loader(*args, **kwargs)

    monkeypatch.setattr(sets_router, "load_set_snapshot", _spy_loader)
    monkeypatch.setenv("REIMBURSEMENT_EXPORT_MAX_BYTES", "10")
    config_module.clear_settings_cache()
    try:
        resp = client.get(f"/api/reimbursement-sets/{rset['id']}/export/pdf")
        assert resp.status_code == 413
        assert called["snapshot"] is False
    finally:
        monkeypatch.delenv("REIMBURSEMENT_EXPORT_MAX_BYTES", raising=False)
        config_module.clear_settings_cache()
