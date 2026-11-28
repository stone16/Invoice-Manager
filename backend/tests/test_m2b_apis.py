"""Unit & integration tests for M2-B backend APIs:
- Keyword search `q`, buyer/category/duplicate/status_group filtering
- Full filtered statistics (`GET /api/invoices/statistics`)
- Inline vs attachment file preview (`GET /api/invoices/{id}/file?inline=1` / `?download=1`)
- Reimbursable amount & note persistence (`PATCH /api/invoices/{id}`) + reimbursement set Excel linkage
- Normalized PDF field bounding boxes (`extract_pdf_field_bboxes`)
- Idempotent schema migration for legacy DBs
- Synthetic demo-seed endpoint & OCR-only disable endpoint
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, _ensure_invoice_columns_sync, get_db
from app.models.invoice import Invoice, InvoiceStatus
from app.models.reimbursement_set import ReimbursementSet, ReimbursementSetItem  # noqa: F401
from app.rate_limit import limiter
from app.routers import invoices as invoices_router
from app.routers import reimbursement_sets as sets_router
from invoice_core.parsers.pdf_text import extract_pdf_field_bboxes


class _SyncToAsyncSession:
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


def _make_text_pdf_for_bbox() -> bytes:
    """Build a minimal valid single-page PDF with ASCII embedded text positions for pdfplumber."""
    stream = (
        b"BT\n"
        b"/F1 12 Tf\n"
        b"400 720 Td (26310000009999111111) Tj\n"
        b"0 -20 Td (2026-11-24) Tj\n"
        b"-340 -80 Td (91310115MA1K4B238X) Tj\n"
        b"280 0 Td (91330106MA2H9C512K) Tj\n"
        b"-280 -120 Td (3207.55) Tj\n"
        b"200 0 Td (192.45) Tj\n"
        b"-200 -80 Td (3400.00) Tj\n"
        b"ET\n"
    )
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
        ),
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        (
            f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
            + stream
            + b"endstream endobj\n"
        ),
    ]
    out = BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for obj in objects:
        offsets.append(out.tell())
        out.write(obj)
    xref_pos = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode("ascii"))
    out.write(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return out.getvalue()


@pytest.fixture()
def test_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(invoices_router.router, prefix="/api/invoices")
    app.include_router(sets_router.router, prefix="/api/reimbursement-sets")

    async def _override_get_db():
        sync_db = SessionLocal()
        adapter = _SyncToAsyncSession(sync_db)
        try:
            yield adapter
        finally:
            await adapter.close()

    app.dependency_overrides[get_db] = _override_get_db
    client = TestClient(app)
    yield client, SessionLocal
    engine.dispose()


def _seed_sample_invoices(SessionLocal) -> list[int]:
    pdf_bytes = _make_text_pdf_for_bbox()
    with SessionLocal() as db:
        invs = [
            Invoice(
                file_name="中文票据_云杉.pdf",
                file_type="pdf",
                file_data=pdf_bytes,
                invoice_number="26310000009999111111",
                issue_date=date(2026, 11, 24),
                buyer_name="星云数科（上海）有限公司",
                buyer_tax_id="91310115MA1K4B238X",
                seller_name="云杉网络技术（杭州）有限公司",
                seller_tax_id="91330106MA2H9C512K",
                item_name="*信息技术服务*对象存储服务费",
                amount=Decimal("3207.55"),
                tax_rate="6%",
                tax_amount=Decimal("192.45"),
                total_with_tax=Decimal("3400.00"),
                status=InvoiceStatus.REVIEWING,
                owner="周明远",
            ),
            Invoice(
                file_name="hotel_stay.pdf",
                file_type="pdf",
                file_data=pdf_bytes + b"%unique1",
                invoice_number="26310000009999222222",
                issue_date=date(2026, 11, 22),
                buyer_name="星云数科（上海）有限公司",
                buyer_tax_id="91310115MA1K4B238X",
                seller_name="锦城悦居酒店管理有限公司",
                seller_tax_id="91320508MA1N6P884T",
                item_name="*住宿服务*商务大床房",
                amount=Decimal("1301.89"),
                tax_rate="6%",
                tax_amount=Decimal("78.11"),
                total_with_tax=Decimal("1380.00"),
                reimbursable_amount=Decimal("1200.00"),
                reimbursement_note="超标核减 180 元",
                status=InvoiceStatus.CONFIRMED,
                owner="林澈",
            ),
            Invoice(
                file_name="hotel_stay_dup.pdf",
                file_type="pdf",
                file_data=pdf_bytes + b"%unique2",
                invoice_number="26310000009999222222",
                issue_date=date(2026, 11, 22),
                buyer_name="远航科技（北京）有限公司",
                buyer_tax_id="91110108MA01ABCD12",
                seller_name="锦城悦居酒店管理有限公司",
                seller_tax_id="91320508MA1N6P884T",
                item_name="*住宿服务*商务大床房",
                amount=Decimal("1301.89"),
                tax_rate="6%",
                tax_amount=Decimal("78.11"),
                total_with_tax=Decimal("1380.00"),
                status=InvoiceStatus.REIMBURSED,
                owner="许嘉宁",
            ),
        ]
        db.add_all(invs)
        db.commit()
        return [inv.id for inv in invs]


def test_keyword_search_and_filters(test_env):
    client, SessionLocal = test_env
    _seed_sample_invoices(SessionLocal)

    # Search by invoice number substring
    r = client.get("/api/invoices", params={"q": "9999111111"})
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert r.json()["items"][0]["seller_name"] == "云杉网络技术（杭州）有限公司"
    assert r.json()["items"][0]["category"] == "云服务"

    # Search by seller name
    r = client.get("/api/invoices", params={"q": "锦城悦居"})
    assert r.status_code == 200
    assert r.json()["total"] == 2

    # Filter by buyer_name
    r = client.get("/api/invoices", params={"buyer_name": "远航科技（北京）有限公司"})
    assert r.status_code == 200
    assert r.json()["total"] == 1

    # Filter by category
    r = client.get("/api/invoices", params={"category": "住宿"})
    assert r.status_code == 200
    assert r.json()["total"] == 2

    # Filter by duplicate_only
    r = client.get("/api/invoices", params={"duplicate_only": "true"})
    assert r.status_code == 200
    assert r.json()["total"] == 2
    assert all(item["duplicate_warning"] for item in r.json()["items"])


def test_filtered_statistics_and_breakdowns(test_env):
    client, SessionLocal = test_env
    _seed_sample_invoices(SessionLocal)

    r = client.get("/api/invoices/statistics")
    assert r.status_code == 200
    stats = r.json()
    assert stats["count"] == 3
    assert stats["total_count"] == 3
    assert stats["pending_count"] == 1
    assert stats["confirmed_count"] == 1
    assert stats["reimbursed_count"] == 1
    assert stats["duplicate_count"] == 2
    assert Decimal(str(stats["total_with_tax"])) == Decimal("6160.00")
    assert Decimal(str(stats["total_reimbursable"])) == Decimal("5980.00")
    assert stats["buyers"][0] == "星云数科（上海）有限公司"
    assert "远航科技（北京）有限公司" in stats["buyers"]
    assert len(stats["category_breakdown"]) == 2
    assert len(stats["tax_rate_breakdown"]) == 1

    # Filtered statistics via q
    r_q = client.get("/api/invoices/statistics", params={"q": "云杉"})
    assert r_q.status_code == 200
    s_q = r_q.json()
    assert s_q["total_count"] == 1
    assert Decimal(str(s_q["total_with_tax"])) == Decimal("3400.00")
    assert s_q["global_counts"]["all"] == 3


def test_file_inline_vs_download_headers(test_env):
    client, SessionLocal = test_env
    ids = _seed_sample_invoices(SessionLocal)

    r_inline = client.get(f"/api/invoices/{ids[0]}/file?inline=1")
    assert r_inline.status_code == 200
    assert r_inline.headers["content-type"] == "application/pdf"
    cd_inline = r_inline.headers["content-disposition"]
    assert cd_inline.startswith("inline;")
    assert f'filename="invoice_{ids[0]}.pdf"' in cd_inline
    assert "filename*=UTF-8''" in cd_inline

    r_download = client.get(f"/api/invoices/{ids[0]}/file?download=1")
    assert r_download.status_code == 200
    cd_dl = r_download.headers["content-disposition"]
    assert cd_dl.startswith("attachment;")
    assert f'filename="invoice_{ids[0]}.pdf"' in cd_dl
    assert "filename*=UTF-8''" in cd_dl


def test_reimbursable_amount_patch_and_excel_linkage(test_env):
    client, SessionLocal = test_env
    ids = _seed_sample_invoices(SessionLocal)

    # PATCH reimbursable_amount & reimbursement_note
    r_patch = client.patch(
        f"/api/invoices/{ids[0]}",
        json={
            "reimbursable_amount": "3000.00",
            "reimbursement_note": "研发预算封顶 3000 元",
        },
    )
    assert r_patch.status_code == 200
    body = r_patch.json()
    assert Decimal(str(body["reimbursable_amount"])) == Decimal("3000.00")
    assert body["reimbursement_note"] == "研发预算封顶 3000 元"

    # Remove the already-reimbursed duplicate inv[2] so the set passes KnownLedger dedupe checks
    r_del_dup = client.delete(f"/api/invoices/{ids[2]}")
    assert r_del_dup.status_code == 200

    # Create reimbursement set containing invoice 0 & invoice 1 (non-duplicate pair)
    r_set = client.post(
        "/api/reimbursement-sets",
        json={"name": "测试实报核减集", "invoice_ids": [ids[0], ids[1]]},
    )
    assert r_set.status_code == 201
    set_data = r_set.json()
    # total_with_tax = 3400 + 1380 = 4780, total_reimbursable = 3000 + 1200 = 4200
    assert Decimal(str(set_data["total_with_tax"])) == Decimal("4780.00")
    assert Decimal(str(set_data["total_reimbursable"])) == Decimal("4200.00")

    # Export 3-Sheet Excel and verify reimbursable_amount column reflects 3000 & 1200
    r_xlsx = client.get(f"/api/reimbursement-sets/{set_data['id']}/export/excel")
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(r_xlsx.content), data_only=False)
    detail_ws = wb["明细"]
    headers = [detail_ws.cell(row=1, column=c).value for c in range(1, detail_ws.max_column + 1)]
    reimb_col = next(i + 1 for i, h in enumerate(headers) if h and "实报" in str(h))
    vals = [
        detail_ws.cell(row=r_idx, column=reimb_col).value
        for r_idx in range(2, detail_ws.max_row)
    ]
    assert 3000.0 in vals
    assert 1200.0 in vals


def test_extract_pdf_field_bboxes():
    pdf_bytes = _make_text_pdf_for_bbox()
    bboxes = extract_pdf_field_bboxes(
        pdf_bytes,
        {
            "invoice_number": "26310000009999111111",
            "issue_date": "2026-11-24",
            "buyer_tax_id": "91310115MA1K4B238X",
            "seller_tax_id": "91330106MA2H9C512K",
            "amount": "3207.55",
            "tax_amount": "192.45",
            "total_with_tax": "3400.00",
        },
    )
    assert "invoice_number" in bboxes
    assert "total_with_tax" in bboxes
    for key, box in bboxes.items():
        assert len(box) == 4, f"invalid box for {key}"
        x0, y0, x1, y1 = box
        assert 0.0 <= x0 <= x1 <= 1.0
        assert 0.0 <= y0 <= y1 <= 1.0


def test_idempotent_sqlite_column_migration():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE invoices (id INTEGER PRIMARY KEY, file_name VARCHAR(255) NOT NULL)"
            )
        )
        # First pass adds all 3 columns
        _ensure_invoice_columns_sync(conn)
        # Second pass must be a safe no-op
        _ensure_invoice_columns_sync(conn)
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(invoices)")).fetchall()}
    assert {"reimbursable_amount", "reimbursement_note", "field_bboxes"}.issubset(cols)
    engine.dispose()


def test_demo_seed_idempotent_and_cleanup(test_env):
    client, _ = test_env
    r1 = client.post("/api/invoices/demo-seed")
    assert r1.status_code == 200
    assert r1.json()["seeded"] is True
    assert r1.json()["count"] == 5

    # Second call is idempotent
    r2 = client.post("/api/invoices/demo-seed")
    assert r2.status_code == 200
    assert r2.json()["seeded"] is False
    assert r2.json()["count"] == 5

    r_del = client.delete("/api/invoices/demo-seed")
    assert r_del.status_code == 200
    assert r_del.json()["deleted_count"] == 5


def test_disable_llm_switches_to_ocr_only(tmp_path, monkeypatch):
    import app.config as config_module
    from app.routers import settings as settings_router
    from app.services.llm_service import reset_llm_service

    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-fake-key-123456")
    config_module.clear_settings_cache()
    reset_llm_service()

    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/settings")
    c = TestClient(app)

    assert c.get("/api/settings/llm/status").json()["is_configured"] is True

    r_dis = c.post("/api/settings/llm/disable")
    assert r_dis.status_code == 200
    assert r_dis.json()["provider"] == "ocr_only"
    assert c.get("/api/settings/llm/status").json()["is_configured"] is False
    assert "LLM_PROVIDER=ocr_only" in env_file.read_text(encoding="utf-8")

    # Cleanup env
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    config_module.clear_settings_cache()
    reset_llm_service()
