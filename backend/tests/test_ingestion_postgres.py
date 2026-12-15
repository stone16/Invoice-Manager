"""Synthetic deliveries against the same isolated PG16 fixture as authorization."""

import asyncio
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest
from sqlalchemy import delete, func, select, text, update

from app.config import get_settings
from app.database import init_db
from app.models.ingestion import IngestionCandidate, IngestionItem, ParseJob
from app.models.invoice import Invoice, InvoiceStatus, OcrResult, ParsingDiff
from app.models.user import AuthState
from app.services import ingestion, invoice_service, worker
from invoice_core.parsers.structured import Budget, MAX_FILE_BYTES
from test_auth_postgres import cookie, env, seed_session, wait_blocked  # noqa: F401
from test_reimbursement_sets import _make_png, _make_synthetic_text_pdf

pytestmark = pytest.mark.asyncio
NUMBER = "00000000000000000001"
XML = f"""<Einvoice><InvoiceNumber>{NUMBER}</InvoiceNumber>
<IssueDate>2026-01-01</IssueDate><BuyerName>Buyer</BuyerName><BuyerTaxId>B</BuyerTaxId>
<SellerName>Seller</SellerName><SellerTaxId>S</SellerTaxId>
<ItemName>Test</ItemName><TotalWithTax>10.00</TotalWithTax></Einvoice>""".encode()


def archive(entries):
    output = BytesIO()
    with ZipFile(output, "w") as zipped:
        for name, data in entries:
            zipped.writestr(name, data)
    return output.getvalue()


async def enable(sessions):
    async with sessions.begin() as db:
        db.add(AuthState(id=1))


async def deliver(sessions, key, data=XML, name="invoice.xml", **kwargs):
    return await ingestion.receive(sessions, "source", key, name, data, **kwargs)


async def test_upgrade_resumes_without_touching_business_state(env):
    _, sessions, _ = env
    async with sessions.begin() as db:
        for i in range(3):
            db.add(Invoice(file_name=str(i), file_type="xml", file_data=XML, status=InvoiceStatus.CONFIRMED))
        await db.flush()
        dates = (await db.scalars(select(Invoice.updated_at).order_by(Invoice.id))).all()
        await db.execute(text("ALTER TABLE invoices DROP COLUMN file_sha256, DROP COLUMN revision, DROP COLUMN local_only"))
    await init_db(sessions.kw["bind"])
    await enable(sessions)
    assert await ingestion.backfill(sessions, limit=2) == 2
    await init_db(sessions.kw["bind"])
    assert await deliver(sessions, "a") is None
    assert await ingestion.backfill(sessions, limit=2) == 1
    assert await ingestion.backfill(sessions, limit=2) == 0
    [receipt] = await deliver(sessions, "a")
    assert receipt.invoice_id == 1 and receipt.state == "duplicate"
    async with sessions() as db:
        rows = (await db.scalars(select(Invoice).order_by(Invoice.id))).all()
        assert [row.updated_at for row in rows] == dates
        assert len(rows) == 3 and all(row.file_data == XML and row.status == InvoiceStatus.CONFIRMED
                                      and row.file_sha256 == sha256(XML).hexdigest() for row in rows)
        assert not await db.scalar(select(ParseJob.id))


async def test_concurrent_replay_conflict_and_deletion(env):
    _, sessions, _ = env
    await enable(sessions)
    await asyncio.gather(*(deliver(sessions, key) for key in ("a", "a", "b", "c")))
    async with sessions() as db:
        assert await db.scalar(select(func.count(IngestionItem.id))) == 3
        assert await db.scalar(select(func.count(ParseJob.id))) == 1
    await deliver(sessions, "d", XML.replace(b"10.00", b"11.00"))
    await asyncio.gather(worker.run_once(sessions), worker.run_once(sessions))
    async with sessions.begin() as db:
        invoice = (await db.scalars(select(Invoice))).one()
        assert invoice.status == InvoiceStatus.CONFIRMED
        candidate = (await db.scalars(select(IngestionCandidate).where(IngestionCandidate.state == "conflict"))).one()
        assert candidate.invoice_id == invoice.id and candidate.file_data != invoice.file_data
        assert candidate.number == NUMBER
        assert await db.scalar(select(func.count(OcrResult.id))) == 1
        await db.delete(invoice)
    [original] = await deliver(sessions, "a")
    assert original.invoice_id is None
    assert not await worker.run_once(sessions)
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))


async def expire(sessions):
    async with sessions.begin() as db:
        await db.execute(update(ParseJob).values(lease_until=func.clock_timestamp()))


async def test_disabled_auth_recovery_and_stale_generation(env):
    _, sessions, _ = env
    assert await deliver(sessions, "x") is None
    await enable(sessions)
    await deliver(sessions, "x")
    first = await worker.claim(sessions)
    assert await worker.heartbeat(sessions, first)
    assert not await worker.claim(sessions)
    parsed = await invoice_service.parse_original(XML, "xml")
    async with sessions.begin() as db:
        await db.execute(delete(AuthState))
    assert not await worker.finish(sessions, first, parsed)
    assert not await worker.heartbeat(sessions, first)
    await expire(sessions)
    assert not await worker.claim(sessions)
    await enable(sessions)
    second = await worker.claim(sessions)
    assert second.generation > first.generation
    assert not await worker.finish(sessions, first, parsed)
    assert not await worker.fail(sessions, first)
    assert await worker.finish(sessions, second, parsed)
    assert not await worker.finish(sessions, second, parsed)


async def test_whole_archive_limits_and_rejection(env):
    _, sessions, _ = env
    await enable(sessions)
    good = archive([("a/invoice.xml", XML), ("b/invoice.xml", XML)])
    exact = archive([("invoice.xml", XML), ("padding", b"")])
    exact = archive([("invoice.xml", XML), ("padding", bytes(MAX_FILE_BYTES - len(exact)))])
    for index, data in enumerate((
        b"bad", exact + b"x", archive([("bad.pdf", b"broken")]), archive([("bad.png", b"broken")]),
        archive([("ok.xml", XML), ("bad.xml", b"<")]),
        archive([("ok.xml", XML), ("../bad.xml", XML)]),
    )):
        [receipt] = await deliver(sessions, str(index), data, "test.zip")
        assert receipt.state == "rejected"
    [limited] = await deliver(sessions, "limited", good, "test.zip", budget=Budget(max_files=2))
    assert limited.state == "rejected"
    async with sessions() as db:
        assert not await db.scalar(select(ParseJob.id))
    assert len(await deliver(sessions, "exact", exact, "test.zip")) == 1
    assert len(await deliver(sessions, "nested", good, "test.zip")) == 2
    assert await worker.run_once(sessions)
    assert not await worker.run_once(sessions)


async def sign_in(env, monkeypatch):
    client, sessions, _ = env
    monkeypatch.setattr("app.database.async_session_maker", sessions)
    await enable(sessions)
    async with sessions() as db:
        _, token = await seed_session(db, "book", "bookkeeper")
    client.headers.update(cookie(token))
    return client, sessions


@pytest.mark.parametrize("action", ["edit", "confirm", "resolve", "attach", "detach", "delete_set", "delete"])
async def test_human_change_wins_before_any_ocr_or_diff_is_removed(env, monkeypatch, action):
    client, sessions = await sign_in(env, monkeypatch)
    await deliver(sessions, "one")
    assert await worker.run_once(sessions)
    await deliver(sessions, "two", b"<Einvoice/>")
    assert await worker.run_once(sessions)
    async with sessions.begin() as db:
        invoice = await db.scalar(select(Invoice).where(Invoice.invoice_number == NUMBER))
        path = f"/api/invoices/{invoice.id}"
        old_ocr = await db.scalar(select(OcrResult.id).filter_by(invoice_id=invoice.id))
        diff = ParsingDiff(invoice_id=invoice.id, field_name="item_name", ocr_value="Test", resolved=1)
        db.add(diff)
    sets = "/api/reimbursement-sets"
    payload = {"name": "Test set", "invoice_ids": [invoice.id]}
    if action in ("detach", "delete_set"):
        created = await client.post(sets, json=payload)
        set_url = f"{sets}/{created.json()['id']}"
    async with sessions.begin() as db:
        job_id = await worker.enqueue_reprocess(db, invoice.id)
    ticket = await worker.claim(sessions)
    assert ticket.job_id == job_id
    assert (await client.post(path + "/process")).status_code == 409
    assert (await client.post("/api/invoices/batch-reprocess", json={"invoice_ids": [2, 1]})).status_code == 409
    async with sessions() as db:
        assert (await db.get(Invoice, 2)).status == InvoiceStatus.REVIEWING
        assert await db.scalar(select(OcrResult.id).filter_by(invoice_id=2))
    if action == "edit":
        response = await client.patch(path, json={"item_name": "Manual"})
    elif action == "confirm":
        response = await client.post(path + "/confirm")
    elif action == "resolve":
        response = await client.post(path + f"/diffs/{diff.id}/resolve", json={"source": "custom", "custom_value": "Manual"})
    elif action == "attach":
        response = await client.post(sets, json=payload)
    elif action == "detach":
        response = await client.delete(set_url + f"/items/{invoice.id}")
    elif action == "delete_set":
        response = await client.delete(set_url)
    else:
        response = await client.delete(path)
    assert response.is_success
    parsed = await invoice_service.parse_original(b"<Einvoice/>", "xml")
    assert not await worker.finish(sessions, ticket, parsed)
    async with sessions() as db:
        assert (await db.get(ParseJob, job_id)).state == "superseded"
        current = await db.get(Invoice, invoice.id)
        if action == "delete":
            assert not current
            return
        assert current.status == InvoiceStatus.CONFIRMED
        assert current.item_name == ("Manual" if action in ("edit", "resolve") else "Test")
        assert await db.get(OcrResult, old_ocr)
        assert await db.get(ParsingDiff, diff.id)


async def test_default_offline_even_on_reprocess_but_manual_still_uses_vision(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "test-only")
    monkeypatch.setattr(settings, "llm_supports_vision", True)
    calls = []

    def intercept(*args, **kwargs):
        calls.append(True)
        raise OSError("Network disabled")

    monkeypatch.setattr(httpx.Client, "send", intercept)
    monkeypatch.setattr(invoice_service, "_run_ocr", lambda *args: ("", 1, {}))
    png = _make_png((10, 20, 30))
    await deliver(sessions, "image", png, "scan.png")
    assert await worker.run_once(sessions)
    assert (await client.post("/api/invoices/1/process")).is_success
    assert (await client.post("/api/invoices/batch-reprocess", json={"invoice_ids": [1]})).is_success
    assert not calls
    result = await client.post("/api/invoices/upload", files={"files": ("scan.png", png)})
    assert result.json()[0]["duplicate_warning"]
    assert len(calls) == 1
    async with sessions() as db:
        assert (await db.get(Invoice, 1)).local_only
        assert not (await db.get(Invoice, 2)).local_only


async def test_manual_commit_during_parse_suppresses_second_publication(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    await deliver(sessions, "first")
    ticket = await worker.claim(sessions)
    response = await client.post("/api/invoices/upload", files={"files": ("manual.xml", XML)})
    assert response.is_success
    assert await worker.finish(sessions, ticket, await invoice_service.parse_original(XML, "xml"))
    async with sessions() as db:
        item = (await db.scalars(select(IngestionItem))).one()
        assert item.state == "duplicate" and item.invoice_id == response.json()[0]["id"]
        assert await db.scalar(select(func.count(Invoice.id))) == 1
        assert not await db.scalar(select(IngestionCandidate.file_data))


async def test_retry_budget_and_pending_payload_survive_failures(env, monkeypatch, caplog):
    _, sessions, _ = env
    await enable(sessions)
    await deliver(sessions, "retry")

    async def broken(*args, **kwargs):
        raise RuntimeError("SYNTHETIC-PRIVATE-MARKER")

    monkeypatch.setattr(invoice_service, "parse_original", broken)
    for attempt, seconds in enumerate([30, 120, 600, 1800, None], 1):
        await worker.run_once(sessions)
        assert not await worker.claim(sessions)
        async with sessions.begin() as db:
            job = (await db.scalars(select(ParseJob))).one()
            assert job.failures == attempt
            assert await db.scalar(select(IngestionCandidate.file_data)) == XML
            assert not await db.scalar(select(Invoice.id))
            if seconds:
                remaining = (job.available_at - await db.scalar(select(func.now()))).total_seconds()
                assert seconds * 0.9 - 2 <= remaining <= seconds * 1.1
                job.available_at = func.now()
            else:
                assert job.state == "failed"
    assert "SYNTHETIC-PRIVATE-MARKER" not in caplog.text
    async with sessions.begin() as db:
        assert await worker.retry_failed(db, job.id)
        assert not await worker.retry_failed(db, job.id)
    assert (await worker.claim(sessions)).generation == 6


async def test_transaction_failure_before_commit_leaves_no_receipt_or_job(env, monkeypatch):
    _, sessions, _ = env
    await enable(sessions)
    with monkeypatch.context() as patch:
        async def abort(*args, **kwargs):
            raise RuntimeError("abort")

        patch.setattr(ingestion, "log_audit_no_commit", abort)
        with pytest.raises(RuntimeError):
            await deliver(sessions, "retry")
    async with sessions() as db:
        for model in (IngestionCandidate, IngestionItem, ParseJob):
            assert not await db.scalar(select(model.id))
    await deliver(sessions, "retry")
    assert await worker.run_once(sessions)


async def test_real_structured_pdf_and_ofd_with_nested_paths_and_no_content_logs(env, caplog):
    _, sessions, _ = env
    await enable(sessions)
    marker = "SYNTHETIC-PRIVATE-MARKER"
    pdf = _make_synthetic_text_pdf([
        "发票号码：00000000000000000002", "开票日期：2026年01月01日", "价税合计（小写）¥10.00",
        "备注：" + marker * 4,
    ])
    ofd = archive([
        ("OFD.xml", b"<OFD><DocBody><DocRoot>Document.xml</DocRoot></DocBody></OFD>"),
        ("Document.xml", b"<Document><Attachments>Files.xml</Attachments></Document>"),
        ("Files.xml", b"<Attachments><FileLoc>data.xml</FileLoc></Attachments>"),
        ("data.xml", XML),
    ])
    data = archive([("dir/one.zip", archive([(marker + ".pdf", pdf)])), ("second.ofd", ofd)])
    with caplog.at_level("INFO"):
        receipts = await deliver(sessions, "bundle", data, "bundle.zip")
        assert [r.state for r in receipts] == ["queued", "queued"]
        assert await worker.run_once(sessions)
        assert await worker.run_once(sessions)
    assert marker not in caplog.text
    async with sessions() as db:
        rows = (await db.scalars(select(Invoice).order_by(Invoice.id))).all()
        assert [r.file_data for r in rows] == [pdf, ofd]
        assert [r.status for r in rows] == [InvoiceStatus.REVIEWING, InvoiceStatus.CONFIRMED]
        assert await db.scalar(select(func.count(OcrResult.id))) == 2


async def test_ocr_only_number_is_isolated_and_absent_weights_never_download(env, monkeypatch, tmp_path):
    _, sessions, _ = env
    await enable(sessions)
    await deliver(sessions, "registered")
    assert await worker.run_once(sessions)
    png = _make_png((40, 20, 10))
    await deliver(sessions, "scan", png, "scan.png")
    monkeypatch.setenv("HOME", str(tmp_path))
    service = invoice_service.get_ocr_service()
    monkeypatch.setattr(service, "_ocr", None)
    with pytest.raises(RuntimeError, match="Local OCR weights"):
        await invoice_service.parse_original(png, "png")
    monkeypatch.setattr(invoice_service, "_run_ocr", lambda *args: ("", 1, {"invoice_number": NUMBER}))
    assert await worker.run_once(sessions)
    async with sessions() as db:
        assert await db.scalar(select(func.count(Invoice.id))) == 1
        assert (await db.scalar(select(IngestionCandidate).filter_by(state="conflict"))).file_data == png


async def test_expiry_during_write_rolls_back_publication(env, monkeypatch):
    _, sessions, _ = env
    await enable(sessions)
    await deliver(sessions, "delayed")
    ticket = await worker.claim(sessions)
    parsed = await invoice_service.parse_original(XML, "xml")
    store = invoice_service.store_parsed

    async def delay(db, invoice, result):
        await store(db, invoice, result)
        await db.execute(text("SELECT pg_sleep(0.15)"))

    monkeypatch.setattr(invoice_service, "store_parsed", delay)
    async with sessions.begin() as db:
        await db.execute(text("UPDATE parse_jobs SET lease_until = clock_timestamp() + interval '100 ms'"))
    assert not await worker.finish(sessions, ticket, parsed)
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))
        assert await db.scalar(select(IngestionCandidate.file_data)) == XML
    assert (await worker.claim(sessions)).generation == 2


async def test_delete_can_commit_while_reparse_is_waiting_for_invoice(env):
    _, sessions, schema = env
    await enable(sessions)
    await deliver(sessions, "first")
    assert await worker.run_once(sessions)
    async with sessions.begin() as db:
        await worker.enqueue_reprocess(db, 1)
    async with sessions.begin() as db:
        await db.scalar(select(Invoice.id).filter_by(id=1).with_for_update())
        assert not await asyncio.wait_for(worker.claim(sessions), timeout=2)
    ticket = await worker.claim(sessions)
    parsed = await invoice_service.parse_original(XML, "xml")
    async with sessions.begin() as db:
        row = await db.scalar(select(Invoice).filter_by(id=1).with_for_update())
        pending = asyncio.create_task(worker.finish(sessions, ticket, parsed))
        await wait_blocked(db, schema, "FROM invoices")
        await db.delete(row)
    assert not await pending
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))
        assert (await db.get(ParseJob, ticket.job_id)).state == "superseded"


async def test_manual_reparse_keeps_previous_result_when_write_fails(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    await deliver(sessions, "first")
    assert await worker.run_once(sessions)
    async with sessions() as db:
        old = await db.scalar(select(OcrResult.id))
    parsed = await invoice_service.parse_original(XML, "xml")
    parsed.ocr["invoice_number"] = "1" * 51

    async def invalid(*args, **kwargs):
        return parsed

    monkeypatch.setattr(invoice_service, "parse_original", invalid)
    assert (await client.post("/api/invoices/1/process")).status_code == 500
    async with sessions() as db:
        assert await db.get(OcrResult, old)
        assert (await db.get(Invoice, 1)).status == InvoiceStatus.CONFIRMED
        assert not await worker.busy(db, [1])
