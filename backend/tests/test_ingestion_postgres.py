"""Synthetic deliveries against the same isolated PG16 fixture as authorization."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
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
from app.models.reimbursement_set import ReimbursementSetItem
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
    async with sessions() as db:
        assert await db.scalar(select(ParseJob.failures)) == 0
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


@asynccontextmanager
async def during_parse(monkeypatch, request, *, resume=None):
    """Stop the first parse after dispatch while other HTTP requests use separate connections."""
    started = asyncio.Event()
    resume = resume or asyncio.Event()
    parse = invoice_service.parse_original

    async def pause(*args, **kwargs):
        if not started.is_set():
            started.set()
            await resume.wait()
        return await parse(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(invoice_service, "parse_original", pause)
        task = asyncio.create_task(request)
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            yield task
        finally:
            resume.set()
            await asyncio.wait_for(task, timeout=5)


@pytest.mark.parametrize("preset", ["owner", "batch_owner", "set", "both"])
async def test_web_upload_presets_keep_running_and_waiting_parses(env, monkeypatch, preset):
    client, sessions = await sign_in(env, monkeypatch)
    sets = "/api/reimbursement-sets"
    set_id = (await client.post(sets, json={"name": "Test"})).json()["id"]
    second = XML.replace(NUMBER.encode(), b"00000000000000000002")
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", second))]
    async with during_parse(monkeypatch, client.post("/api/invoices/upload", files=files)) as upload:
        async with sessions() as db:
            assert (await db.scalars(select(Invoice.status).order_by(Invoice.id))).all() == [
                InvoiceStatus.PROCESSING, InvoiceStatus.UPLOADED,
            ]
        if preset in ("owner", "both"):
            for i in (1, 2):
                assert (await client.patch(f"/api/invoices/{i}", json={"owner": "Staff"})).is_success
        if preset == "batch_owner":
            payload = {"invoice_ids": [1, 2], "owner": "Staff"}
            assert (await client.post("/api/invoices/batch-update", json=payload)).is_success
        if preset in ("set", "both"):
            assert (await client.post(f"{sets}/{set_id}/items", json={"invoice_ids": [1, 2]})).is_success

    assert [item["id"] for item in upload.result().json()] == [1, 2]
    async with sessions() as db:
        rows = (await db.scalars(select(Invoice).order_by(Invoice.id))).all()
        assert all(row.status == InvoiceStatus.CONFIRMED and row.item_name == "Test" for row in rows)
        assert [row.owner for row in rows] == [None if preset == "set" else "Staff"] * 2
        members = await db.scalars(select(ReimbursementSetItem.invoice_id).filter_by(set_id=set_id))
        assert set(members) == ({1, 2} if preset in ("set", "both") else set())
        assert await db.scalar(select(func.count(OcrResult.id))) == 2
        assert await db.scalar(select(func.count(ParseJob.id)).filter_by(state="done")) == 2


async def test_batch_reparse_survives_removal_and_deletion_of_reimbursement_set(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", XML))]
    assert (await client.post("/api/invoices/upload", files=files)).is_success
    payload = {"invoice_ids": [1, 2]}
    sets = "/api/reimbursement-sets"
    created = await client.post(sets, json={"name": "Test", **payload})
    path = f"{sets}/{created.json()['id']}"
    request = client.post("/api/invoices/batch-reprocess", json=payload)
    async with during_parse(monkeypatch, request) as batch:
        assert (await client.delete(path + "/items/1")).is_success
        assert (await client.delete(path)).is_success
    assert batch.result().json()["count"] == 2
    async with sessions() as db:
        assert not await db.scalar(select(ReimbursementSetItem.id))
        assert await db.scalar(select(func.count(ParseJob.id)).filter_by(state="done")) == 4
        assert (await db.scalars(select(Invoice.status))).all() == [InvoiceStatus.CONFIRMED] * 2


async def test_field_edits_cancel_upload_without_stranding_processing(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", XML))]
    async with during_parse(monkeypatch, client.post("/api/invoices/upload", files=files)):
        for i in (1, 2):
            result = await client.patch(f"/api/invoices/{i}", json={"owner": "Staff", "item_name": "Manual"})
            assert result.is_success
    async with sessions() as db:
        rows = (await db.scalars(select(Invoice))).all()
        assert len(rows) == 2 and all(row.status == InvoiceStatus.UPLOADED and row.item_name == "Manual" for row in rows)
        assert not await db.scalar(select(OcrResult.id))
        assert await db.scalar(select(func.count(ParseJob.id)).filter_by(state="superseded")) == 2


@pytest.mark.parametrize("action", ["edit", "confirm", "resolve", "batch_status", "delete"])
async def test_human_change_wins_during_http_reprocess(env, monkeypatch, action):
    client, sessions = await sign_in(env, monkeypatch)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", b"<Einvoice/>"))]
    assert (await client.post("/api/invoices/upload", files=files)).is_success
    path = "/api/invoices/1"
    async with sessions.begin() as db:
        old_ocr = await db.scalar(select(OcrResult.id).filter_by(invoice_id=1))
        diff = ParsingDiff(invoice_id=1, field_name="item_name", ocr_value="Test", resolved=1)
        db.add(diff)
    async with during_parse(monkeypatch, client.post(path + "/process")) as reparse:
        assert not await worker.claim(sessions)
        assert (await client.post(path + "/process")).status_code == 409
        batch = await client.post("/api/invoices/batch-reprocess", json={"invoice_ids": [2, 1]})
        assert batch.status_code == 409
        if action == "edit":
            response = await client.patch(path, json={"item_name": "Manual"})
        elif action == "confirm":
            response = await client.post(path + "/confirm")
        elif action == "resolve":
            response = await client.post(path + f"/diffs/{diff.id}/resolve",
                                         json={"source": "custom", "custom_value": "Manual"})
        elif action == "batch_status":
            response = await client.post("/api/invoices/batch-update",
                                         json={"invoice_ids": [1], "status": InvoiceStatus.REIMBURSED.value})
        else:
            response = await client.delete(path)
        assert response.is_success
    assert reparse.result().status_code == 409
    async with sessions() as db:
        assert (await db.get(Invoice, 2)).status == InvoiceStatus.REVIEWING
        assert await db.scalar(select(func.count(ParseJob.id)).filter_by(invoice_id=2)) == 1
        assert await db.scalar(select(func.count(ParseJob.id)).filter_by(state="superseded")) == 1
        current = await db.get(Invoice, 1)
        if action == "delete":
            assert not current
            return
        assert current.status == (InvoiceStatus.REIMBURSED if action == "batch_status" else InvoiceStatus.CONFIRMED)
        assert current.item_name == ("Manual" if action in ("edit", "resolve") else "Test")
        assert await db.get(OcrResult, old_ocr)
        assert await db.get(ParsingDiff, diff.id)


@pytest.mark.parametrize("old_first", [True, False])
async def test_old_upload_cannot_reset_newer_manual_parse(env, monkeypatch, old_first):
    client, sessions = await sign_in(env, monkeypatch)
    request = client.post("/api/invoices/upload", files={"files": ("one.xml", XML)})
    resume = asyncio.Event()
    async with during_parse(monkeypatch, request, resume=resume) as upload:
        await expire(sessions)
        assert not await worker.claim(sessions)
        async with during_parse(monkeypatch, client.post("/api/invoices/1/process")) as reparse:
            if old_first:
                resume.set()
                await asyncio.wait_for(upload, timeout=5)
                async with sessions() as db:
                    assert (await db.get(Invoice, 1)).status == InvoiceStatus.PROCESSING
        assert reparse.result().is_success
    assert upload.result().is_success
    async with sessions() as db:
        assert (await db.get(Invoice, 1)).status == InvoiceStatus.CONFIRMED
        assert (await db.scalars(select(ParseJob.state).order_by(ParseJob.id))).all() == ["superseded", "done"]
        assert await db.scalar(select(func.count(OcrResult.id))) == 1


async def test_candidate_conflict_does_not_wait_behind_batch_edit(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", XML))]
    assert (await client.post("/api/invoices/upload", files=files)).is_success
    await deliver(sessions, "candidate", XML.replace(b"10.00", b"11.00"))
    ticket = await worker.claim(sessions)
    parsed = await invoice_service.parse_original(ticket.data, ticket.file_type)
    # Hold the higher ID while the batch locks the lower one. Conflict detection
    # needs only a stable reference to the first invoice, not its mutable fields.
    async with sessions() as db:
        await db.scalar(select(Invoice.id).filter_by(id=2).with_for_update(key_share=True))
        batch = asyncio.create_task(client.post("/api/invoices/batch-update", json={
            "invoice_ids": [2, 1], "status": InvoiceStatus.REIMBURSED.value,
        }))
        try:
            await wait_blocked(db, env[2], "FROM invoices")
            assert await asyncio.wait_for(worker.finish(sessions, ticket, parsed), timeout=3)
        finally:
            await db.rollback()
            await batch
    assert batch.result().is_success
    async with sessions() as db:
        candidate = (await db.scalars(select(IngestionCandidate))).one()
        assert candidate.state == "conflict" and candidate.invoice_id == 1
        assert (await db.scalars(select(Invoice.status))).all() == [InvoiceStatus.REIMBURSED] * 2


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
    entered = False

    async def expire_in_store(db, invoice, result):
        nonlocal entered
        await store(db, invoice, result)
        entered = True
        job = await db.get(ParseJob, ticket.job_id)
        job.lease_until = await db.scalar(select(func.clock_timestamp()))

    monkeypatch.setattr(invoice_service, "store_parsed", expire_in_store)
    assert not await worker.finish(sessions, ticket, parsed)
    assert entered
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))
        assert await db.scalar(select(IngestionCandidate.file_data)) == XML
    # The forced deadline was rolled back with the publication.
    await expire(sessions)
    assert not await worker.claim(sessions)
    async with sessions() as db:
        assert (await db.get(ParseJob, ticket.job_id)).failures == 1


async def test_expired_leases_yield_to_healthy_work_and_exhaust_shared_budget(env):
    _, sessions, _ = env
    await enable(sessions)
    await deliver(sessions, "crash")
    broken = await worker.claim(sessions)
    await deliver(sessions, "healthy", b"<Einvoice/>")
    parsed = await invoice_service.parse_original(XML, "xml")
    for attempt, seconds in enumerate([30, 120, 600, 1800, None], 1):
        if attempt == 3:
            assert await worker.fail(sessions, broken)
        else:
            await expire(sessions)
        next_job = await worker.claim(sessions)
        if attempt == 1:
            assert next_job and next_job.data == b"<Einvoice/>"
            assert await worker.finish(sessions, next_job, await invoice_service.parse_original(next_job.data, "xml"))
        else:
            assert not next_job
        assert not await worker.finish(sessions, broken, parsed)
        assert not await worker.heartbeat(sessions, broken)
        assert not await worker.fail(sessions, broken)
        async with sessions.begin() as db:
            job = await db.get(ParseJob, broken.job_id)
            assert job.failures == job.generation == attempt
            assert await db.scalar(select(func.count(Invoice.id))) == 1
            assert (await db.get(IngestionCandidate, job.candidate_id)).file_data == XML
            if seconds:
                remaining = (job.available_at - await db.scalar(select(func.now()))).total_seconds()
                assert job.state == "queued" and seconds * 0.9 - 2 <= remaining <= seconds * 1.1
                job.available_at = func.now()
            else:
                assert job.state == "failed"
        broken = await worker.claim(sessions)
    assert not broken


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


@pytest.mark.parametrize("failures,expected", [(1, "done"), (4, "failed"), (5, "manual")])
async def test_upload_dispatch_failure_does_not_drop_remaining_files(env, monkeypatch, failures, expected):
    client, sessions = await sign_in(env, monkeypatch)
    commit = sessions.class_.commit
    attempts = 0
    sleep = asyncio.sleep
    delays = []

    async def skip_backoff(seconds):
        if seconds in (2, 4, 8):
            delays.append(seconds)
        else:
            await sleep(seconds)

    async def interrupt_dispatch(db):
        nonlocal attempts
        for row in db.dirty:
            if isinstance(row, ParseJob) and row.invoice_id == 1 and row.state in ("manual", "failed"):
                attempts += 1
                if attempts <= failures:
                    raise RuntimeError("dispatch interrupted")
        await commit(db)

    monkeypatch.setattr(sessions.class_, "commit", interrupt_dispatch)
    monkeypatch.setattr(worker.asyncio, "sleep", skip_backoff)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", XML))]
    response = await client.post("/api/invoices/upload", files=files)
    assert response.is_success and attempts == min(failures + 1, 5)
    assert delays == [2, 4, 8][:failures]
    async with sessions() as db:
        assert (await db.scalars(select(ParseJob.state).order_by(ParseJob.id))).all() == [expected, "done"]
        assert (await db.get(Invoice, 2)).status == InvoiceStatus.CONFIRMED
        assert bool(await worker.busy(db, [1, 2])) == (expected == "manual")
    if expected == "manual":
        # Even failure recording was interrupted. A lost callback cannot block recovery forever.
        await expire(sessions)
        assert (await client.post("/api/invoices/1/process")).is_success


@pytest.mark.parametrize("outcome", ["retry", "edit", "exhaust"])
async def test_batch_write_retry_rechecks_ownership_without_repeating_parse(env, monkeypatch, outcome):
    client, sessions = await sign_in(env, monkeypatch)
    assert (await client.post("/api/invoices/upload", files={"files": ("one.xml", XML)})).is_success
    async with sessions() as db:
        original = await db.scalar(select(OcrResult.id))
    store = invoice_service.store_parsed
    parse = invoice_service.parse_original
    parses = writes = 0

    async def count_parse(*args, **kwargs):
        nonlocal parses
        parses += 1
        return await parse(*args, **kwargs)

    async def interrupt_write(db, invoice, parsed):
        nonlocal writes
        writes += 1
        await store(db, invoice, parsed)
        await db.flush()
        if writes == 1 or outcome == "exhaust":
            await db.execute(text("SELECT 1 / 0"))

    async def backoff(seconds):
        if outcome == "edit" and seconds == 2:
            response = await client.patch("/api/invoices/1", json={"item_name": "Manual"})
            assert response.is_success

    monkeypatch.setattr(invoice_service, "store_parsed", interrupt_write)
    monkeypatch.setattr(invoice_service, "parse_original", count_parse)
    monkeypatch.setattr(worker.asyncio, "sleep", backoff)
    assert (await client.post("/api/invoices/batch-reprocess", json={"invoice_ids": [1]})).is_success
    assert parses == 1 and writes == {"retry": 2, "edit": 1, "exhaust": 4}[outcome]
    async with sessions() as db:
        job = await db.get(ParseJob, 2)
        assert job.state == {"retry": "done", "edit": "superseded", "exhaust": "failed"}[outcome]
        assert (await db.get(Invoice, 1)).item_name == ("Manual" if outcome == "edit" else "Test")
        assert (await db.scalar(select(OcrResult.id)) == original) == (outcome != "retry")
        assert await db.scalar(select(func.count(OcrResult.id))) == 1


@pytest.mark.parametrize("running_upload", [True, False])
async def test_explicit_processing_status_survives_superseded_parse(env, monkeypatch, running_upload):
    client, sessions = await sign_in(env, monkeypatch)
    files = {"files": ("one.xml", XML)}
    request = client.post("/api/invoices/upload", files=files)
    if not running_upload:
        assert (await request).is_success
        request = client.post("/api/invoices/1/process")
    async with during_parse(monkeypatch, request) as task:
        status = InvoiceStatus.PROCESSING.value
        if running_upload:
            result = await client.patch("/api/invoices/1", json={"status": status})
        else:
            result = await client.post("/api/invoices/batch-update", json={"invoice_ids": [1], "status": status})
        assert result.is_success
    assert task.result().status_code == (200 if running_upload else 409)
    async with sessions() as db:
        assert (await db.get(Invoice, 1)).status == InvoiceStatus.PROCESSING
        assert await db.scalar(select(func.count(ParseJob.id)).filter_by(state="superseded")) == 1


async def test_manual_expiry_inside_store_returns_conflict_and_preserves_result(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    assert (await client.post("/api/invoices/upload", files={"files": ("one.xml", XML)})).is_success
    async with sessions() as db:
        original = await db.scalar(select(OcrResult.id))
    store = invoice_service.store_parsed
    entered = False

    async def expire_in_store(db, invoice, parsed):
        nonlocal entered
        await store(db, invoice, parsed)
        entered = True
        job = await db.scalar(select(ParseJob).filter_by(state="manual"))
        job.lease_until = await db.scalar(select(func.clock_timestamp()))

    monkeypatch.setattr(invoice_service, "store_parsed", expire_in_store)
    response = await client.post("/api/invoices/1/process")
    assert entered and response.status_code == 409
    async with sessions() as db:
        assert await db.get(OcrResult, original)
        assert (await db.get(ParseJob, 2)).state == "superseded"


async def test_manual_busy_check_uses_time_after_lock_wait(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    assert (await client.post("/api/invoices/upload", files={"files": ("one.xml", XML)})).is_success
    async with sessions.begin() as db:
        await worker.reserve_manual(db, await db.get(Invoice, 1))
    async with sessions() as db:
        await db.scalar(select(Invoice.id).with_for_update())
        request = asyncio.create_task(client.post("/api/invoices/1/process"))
        try:
            await wait_blocked(db, env[2], "FROM invoices")
            await db.execute(update(ParseJob).where(ParseJob.state == "manual").values(lease_until=func.clock_timestamp()))
            await db.commit()
        finally:
            await db.rollback()
            await request
    assert request.result().is_success


async def test_waiting_upload_stays_reserved_while_first_file_runs(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", XML))]
    monkeypatch.setattr(worker, "MANUAL_TIMEOUT", timedelta(seconds=1))
    async with during_parse(monkeypatch, client.post("/api/invoices/upload", files=files)):
        async with sessions() as db:
            deadline = await db.scalar(select(ParseJob.lease_until).filter_by(id=2))
            await db.execute(text("SELECT pg_sleep(1.1)"))
            assert await db.scalar(select(func.clock_timestamp())) > deadline
        assert (await client.post("/api/invoices/2/process")).status_code == 409
    async with sessions() as db:
        assert (await db.get(ParseJob, 1)).state == "superseded"
        assert (await db.get(ParseJob, 2)).state == "done"
        assert (await db.get(Invoice, 2)).status == InvoiceStatus.CONFIRMED


async def test_number_edit_does_not_pin_high_row_while_publish_and_delete_need_low_row(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    files = [("files", ("one.xml", XML)), ("files", ("two.xml", XML.replace(NUMBER.encode(), b"2")))]
    assert (await client.post("/api/invoices/upload", files=files)).is_success
    await deliver(sessions, "candidate", XML.replace(b"10.00", b"11.00"))
    ticket = await worker.claim(sessions)
    parsed = await invoice_service.parse_original(ticket.data, ticket.file_type)
    locked, release = asyncio.Event(), asyncio.Event()
    lock = ingestion.lock_key

    async def pause_publish(db, key):
        await lock(db, key)
        if key == NUMBER and not locked.is_set():
            locked.set()
            await release.wait()

    monkeypatch.setattr(ingestion, "lock_key", pause_publish)
    publish = asyncio.create_task(worker.finish(sessions, ticket, parsed))
    await asyncio.wait_for(locked.wait(), 5)
    edit = asyncio.create_task(client.patch("/api/invoices/2", json={"invoice_number": NUMBER}))
    async with sessions() as db:
        await wait_blocked(db, env[2], "pg_advisory_xact_lock")
    batch = asyncio.create_task(client.post("/api/invoices/batch-delete", json={"invoice_ids": [1, 2]}))
    # With row-before-number locking this blocks on invoice 2 and closes a cycle.
    done, _ = await asyncio.wait([batch], timeout=2)
    release.set()
    results = await asyncio.gather(publish, edit, batch, return_exceptions=True)
    assert done and results[0] is True and results[1].status_code == 404 and results[2].is_success
    async with sessions() as db:
        assert (await db.scalars(select(Invoice.invoice_number))).all() == [NUMBER]
        assert (await db.scalar(select(IngestionItem))).state == "posted"


async def test_multipage_text_needs_no_raster_budget(env):
    import pypdfium2 as pdfium

    _, sessions, _ = env
    await enable(sessions)
    for useful in (True, False):
        source = _make_synthetic_text_pdf(["发票号码：" + NUMBER, "备注：" + "x" * 110] if useful else ["x"])
        output = BytesIO()
        with pdfium.PdfDocument(source) as page, pdfium.PdfDocument.new() as doc:
            for _ in range(6):
                doc.import_pages(page)
            doc.save(output)
        [item] = await deliver(sessions, str(useful), output.getvalue(), "multi.pdf")
        assert item.state == ("queued" if useful else "rejected")
    assert await worker.run_once(sessions)
    async with sessions() as db:
        assert (await db.scalars(select(Invoice.invoice_number))).all() == [NUMBER]


@pytest.mark.parametrize("reject_first", [False, True])
async def test_archive_replay_uses_committed_result_even_if_remaining_budget_changes(env, reject_first):
    _, sessions, _ = env
    await enable(sessions)
    data = archive([("one.xml", XML), ("two.xml", XML)])
    first, replay = [], []
    for reject, result in [(reject_first, first), (not reject_first, replay)]:
        items = await deliver(sessions, "archive", data, "input.zip", budget=Budget(max_files=1 if reject else 4))
        result.extend((item.id, item.state) for item in items)
    assert first == replay
    async with sessions() as db:
        assert await db.scalar(select(func.count(IngestionItem.id))) == (1 if reject_first else 2)
        assert await db.scalar(select(func.count(ParseJob.id))) == (0 if reject_first else 1)


async def test_legacy_whitespace_matches_both_manual_warning_and_candidate(env, monkeypatch):
    client, sessions = await sign_in(env, monkeypatch)
    upload = "/api/invoices/upload"
    assert (await client.post(upload, files={"files": ("one.xml", XML)})).is_success
    assert (await client.patch("/api/invoices/1", json={"invoice_number": "\t" + NUMBER + "\u3000"})).is_success
    again = await client.post(upload, files={"files": ("two.xml", XML.replace(b"10.00", b"30.00"))})
    assert again.is_success
    assert (await client.delete("/api/invoices/2")).is_success
    await deliver(sessions, "other", XML.replace(b"10.00", b"20.00"))
    assert await worker.run_once(sessions)
    async with sessions() as db:
        state = await db.scalar(select(IngestionCandidate.state))
    assert (state, bool(again.json()[0]["duplicate_warning"])) == ("conflict", True)
