"""Admin history imports through HTTP and a separate durable consumer."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from app.config import get_settings
from app.models.ingestion import HistoryLine, IngestionCandidate, IngestionItem, ParseJob
from app.models.invoice import Invoice, InvoiceStatus
from app.models.user import User
from app.services import invoice_service, worker
from test_auth_postgres import cookie, env, seed_session  # noqa: F401
from test_ingestion_postgres import NUMBER, XML, archive, enable

pytestmark = pytest.mark.asyncio
ROOT = "/api/ingestion"
ZIP = archive([("folder/test.xml", XML)])
SUPPLEMENT = dict(invoice_number="01234567", issue_date="2026-01-01", total_with_tax="10.00",
                  buyer_name="Buyer", buyer_tax_id="B", seller_name="Seller", seller_tax_id="S", item_name="Test")


async def admin_session(env, monkeypatch):
    client, sessions, _ = env
    await enable(sessions)
    async with sessions() as db:
        _, token = await seed_session(db, "first", "admin")
    client.headers.update(cookie(token))
    monkeypatch.setattr(get_settings(), "history_enabled", True)
    monkeypatch.setattr(get_settings(), "history_db_volume", "/")
    return client, sessions


async def preview(client, data=ZIP, status="reimbursed", directory=None):
    params = {"status": status}
    if directory:
        params["directory"] = directory
    response = await client.post(ROOT, params=params, content=data)
    assert response.is_success, response.text
    return response.json()


async def confirm(client, plan, data=ZIP):
    return await client.post(f"{ROOT}/{plan['id']}/confirm", content=data)


async def test_private_even_without_login_and_validation_never_echoes(env, monkeypatch):
    client, _, _ = env
    assert (await client.get(ROOT)).status_code == 401
    assert (await client.post(ROOT, content=ZIP)).status_code == 401
    client, _ = await admin_session(env, monkeypatch)
    monkeypatch.setattr(get_settings(), "history_enabled", False)
    assert (await client.get(ROOT)).status_code == 404
    monkeypatch.setattr(get_settings(), "history_enabled", True)
    for path in ("?status=PRIVATE", "/1?page=PRIVATE"):
        response = await client.request("POST" if path.startswith("?") else "GET", ROOT + path)
        assert response.status_code == 422 and "PRIVATE" not in response.text
    assert (await client.post(ROOT, headers={"Origin": "https://other.test"})).status_code == 403


async def test_confirm_replay_and_receipt_do_not_change_reimbursed_ledger(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    plan = await preview(client)
    assert plan["count"] == 1
    async with sessions() as db:
        assert not await db.scalar(select(ParseJob.id))
    assert (await confirm(client, plan, ZIP + b"x")).status_code == 409
    assert all(r.is_success for r in await asyncio.gather(confirm(client, plan), confirm(client, plan)))
    assert await worker.run_once(sessions)
    assert not await worker.run_once(sessions)
    receipt = (await client.get(f"{ROOT}/{plan['id']}")).json()
    assert receipt["counts"] == {"posted": 1} and receipt["amount"] == "10.00"
    assert receipt["items"][0]["status"] == "已报销"
    assert (await client.get("/api/invoices?status_group=confirmed")).json()["total"] == 0
    assert (await client.post("/api/invoices/1/process")).is_success
    other = await preview(client, status="confirmed")
    assert other["duplicates"] == 1 and (await confirm(client, other)).is_success
    async with sessions() as db:
        invoice = (await db.scalars(select(Invoice))).one()
        assert invoice.status == InvoiceStatus.REIMBURSED and invoice.local_only
        assert "test.xml" not in invoice.file_name
        await db.delete(invoice)
        await db.commit()
    assert (await confirm(client, plan)).is_success
    assert not await worker.run_once(sessions)
    receipt = (await client.get(f"{ROOT}/{plan['id']}")).json()
    assert receipt["amount"] == "10.00" and receipt["items"][0]["invoice_id"] is None


async def test_legacy_numbers_are_not_global_keys_and_missing_fields_still_need_review(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    old = XML.replace(NUMBER.encode(), b"01234567")
    partial = old.replace(b"<BuyerTaxId>B</BuyerTaxId>", b"")
    data = archive([("first.xml", old), ("second.xml", partial), ("copy.xml", old)])
    plan = await preview(client, data, status="confirmed")
    assert plan["same_number"] == 0 and plan["duplicates"] == 1
    assert (await confirm(client, plan, data)).is_success
    assert await worker.run_once(sessions) and await worker.run_once(sessions)
    assert not await worker.run_once(sessions)
    receipt = (await client.get(f"{ROOT}/{plan['id']}")).json()
    assert receipt["counts"] == {"posted": 2, "duplicate": 1} and receipt["amount"] == "20.00"
    assert [line["status"] for line in receipt["items"]] == ["已确认", "待审核", None]
    async with sessions() as db:
        assert (await db.scalars(select(Invoice.invoice_number))).all() == ["01234567"] * 2


@pytest.mark.parametrize("outcome", ["posted", "cancelled", "expired"])
async def test_concurrent_identical_batches_wait_for_one_original_or_require_reimport(env, monkeypatch, outcome):
    from app.main import app
    client, sessions = await admin_session(env, monkeypatch)
    monkeypatch.setattr(app.state, "history_slot", asyncio.Semaphore(2))
    data = archive([("first.xml", XML), ("copy.xml", XML)])
    plans = [await preview(client, data) for _ in range(2)]
    results = await asyncio.gather(*(confirm(client, plan, data) for plan in plans))
    assert all(r.is_success for r in results)
    owner, other = sorted((r.json() for r in results), key=lambda r: -r["bytes"])
    assert owner["bytes"] == len(XML) and other["bytes"] == 0
    url, second = (f"{ROOT}/{b['id']}" for b in (owner, other))
    assert (await client.get(url)).json()["counts"] == {"queued": 1, "waiting": 1}
    waiting = (await client.get(second)).json()
    assert waiting["counts"] == {"waiting": 2} and waiting["amount"] == "0.00"
    assert (await client.get(second + f"/items/{waiting['items'][0]['id']}")).status_code == 404
    if outcome == "posted":
        assert await worker.run_once(sessions)
        assert (await client.get(url)).json()["counts"] == {"posted": 1, "duplicate": 1}
        receipt = (await client.get(second)).json()
        assert receipt["counts"] == {"duplicate": 2} and receipt["amount"] == "0.00"
        assert all(line["invoice_id"] == 1 for line in receipt["items"])
    else:
        if outcome == "cancelled":
            assert (await client.post(url + "/control?action=cancel")).is_success
        else:
            assert await worker.fail(sessions, await worker.claim(sessions), reason="exhausted")
            assert (await client.get(second)).json()["counts"] == {"waiting": 2}
            async with sessions.begin() as db:
                await db.execute(update(HistoryLine).where(HistoryLine.candidate_id.is_not(None)).values(
                    expires_at=func.now() - timedelta(days=1)))
        await worker.cleanup(sessions)
        assert (await client.get(url)).json()["counts"] == {outcome: 1, "reimport": 1}
        assert (await client.get(second)).json()["counts"] == {"reimport": 2}
        async with sessions() as db:
            assert not await db.scalar(select(Invoice.id))
            assert not await db.scalar(select(IngestionCandidate.file_data))
            assert await db.scalar(select(func.count(IngestionItem.id)).filter_by(state="rejected")) == 3
        assert (await confirm(client, other, data)).is_success
        assert not await worker.run_once(sessions)
        assert (await confirm(client, await preview(client, data), data)).is_success
        assert await worker.run_once(sessions)
    async with sessions() as db:
        assert await db.scalar(select(func.count(Invoice.id))) == 1
        assert not await db.scalar(select(IngestionCandidate.id).where(IngestionCandidate.file_data.is_not(None)))
    assert not await worker.run_once(sessions)


async def test_cancelled_candidate_dependents_can_link_a_manual_original(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    monkeypatch.setattr("app.database.async_session_maker", sessions)
    owner, other = await preview(client), await preview(client)
    assert (await confirm(client, owner)).is_success and (await confirm(client, other)).is_success
    assert (await client.post("/api/invoices/upload", files={"files": ("manual.xml", XML)})).is_success
    assert (await client.post(f"{ROOT}/{owner['id']}/control?action=cancel")).is_success
    await worker.cleanup(sessions)
    receipt = (await client.get(f"{ROOT}/{other['id']}")).json()
    assert receipt["counts"] == {"duplicate": 1} and receipt["items"][0]["invoice_id"] == 1
    async with sessions() as db:
        assert (await db.scalars(select(Invoice.status))).all() == [InvoiceStatus.CONFIRMED]


async def test_hidden_and_metadata_entries_are_excluded_before_budget_and_fingerprinting(env, monkeypatch, tmp_path):
    client, sessions = await admin_session(env, monkeypatch)
    monkeypatch.setattr(get_settings(), "history_root", str(tmp_path))
    folder = tmp_path / "first" / "sub"
    folder.mkdir(parents=True)
    (folder / "invoice.xml").write_bytes(XML)
    for base in (tmp_path, folder):
        for name in (".hidden", "@eaDir", "#recycle", "#snapshot"):
            (base / name).mkdir()
            (base / name / "copy.xml").write_bytes(XML.replace(b"10.00", b"20.00"))
    for index in range(501):
        (folder / f"._{index}.xml").touch()
    directories = (await client.get(ROOT)).json()["directories"]
    [key] = directories
    assert directories[key] == "first"
    plan = await preview(client, b"", directory=key)
    assert plan["count"] == 1 and plan["rejected"] == 0
    (folder / ".DS_Store").touch()
    response = await confirm(client, plan, b"")
    assert response.is_success and response.json()["bytes"] == len(XML)
    assert await worker.run_once(sessions) and not await worker.run_once(sessions)
    receipt = (await client.get(f"{ROOT}/{plan['id']}")).json()
    assert receipt["counts"] == {"posted": 1} and receipt["amount"] == "10.00"


async def test_directory_snapshot_denies_links_and_detects_replacement(env, monkeypatch, tmp_path):
    client, sessions = await admin_session(env, monkeypatch)
    monkeypatch.setattr(get_settings(), "history_root", str(tmp_path))
    nested = tmp_path / "first" / "sub"
    nested.mkdir(parents=True)
    file = nested / "one.xml"
    file.write_bytes(XML)
    (nested / "link.xml").symlink_to(file)
    (nested / "bad.zip").write_bytes(archive([("one.xml", XML), ("two.xml", b"<")]))
    directories = (await client.get(ROOT)).json()["directories"]
    [key] = directories
    assert directories[key] == "first"
    plan = await preview(client, b"", directory=key)
    assert plan["count"] == 3 and plan["rejected"] == 2
    file.write_bytes(XML.replace(b"10.00", b"20.00"))
    assert (await confirm(client, plan, b"")).status_code == 409
    assert not await worker.claim(sessions)
    plan = await preview(client, b"", directory=key)
    assert (await confirm(client, plan, b"")).is_success
    assert await worker.run_once(sessions)
    assert not await worker.run_once(sessions)
    receipt = (await client.get(f"{ROOT}/{plan['id']}?download=true")).json()
    assert receipt["counts"] == {"rejected": 2, "posted": 1}
    assert receipt["amount"] == "20.00" and str(tmp_path) not in str(receipt)


async def test_quota_reserves_once_and_releases_staging_only(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    settings = get_settings()
    from app.main import app
    # Simulate two independently admitted scans on separate API instances.
    monkeypatch.setattr(app.state, "history_slot", asyncio.Semaphore(2))
    monkeypatch.setattr(settings, "history_staging_bytes", len(XML))
    data = [ZIP, archive([("two.xml", XML.replace(NUMBER.encode(), b"2" * 20))])]
    plans = [await preview(client, d) for d in data]
    results = await asyncio.gather(*(confirm(client, p, d) for p, d in zip(plans, data)))
    assert sorted(r.status_code for r in results) == [200, 409]
    blocked = next(i for i, r in enumerate(results) if r.status_code == 409)
    assert await worker.run_once(sessions)
    space = (await client.get(ROOT)).json()["capacity"]
    assert space["daily"] == len(XML) and space["staged"] == 0
    monkeypatch.setattr(settings, "history_daily_bytes", len(XML))
    assert (await confirm(client, plans[blocked], data[blocked])).status_code == 409
    monkeypatch.setattr(settings, "history_daily_bytes", len(XML) * 2)
    assert (await confirm(client, plans[blocked], data[blocked])).is_success
    assert await worker.run_once(sessions)


async def test_actor_loss_pause_and_cancel_fence_publication_without_spending_retries(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    plan = await preview(client)
    assert (await confirm(client, plan)).is_success
    url = f"{ROOT}/{plan['id']}/control?action="
    parsed = await invoice_service.parse_original(XML, "xml")
    first = await worker.claim(sessions)
    async with sessions.begin() as db:
        await db.execute(update(User).values(role="viewer"))
    assert not await worker.finish(sessions, first, parsed)
    assert not await worker.claim(sessions)
    assert (await client.get(ROOT)).status_code == 403
    async with sessions.begin() as db:
        await db.execute(update(User).values(role="admin"))
    second = await worker.claim(sessions)
    assert (await client.post(url + "pause")).is_success
    assert not await worker.finish(sessions, second, parsed)
    assert not await worker.claim(sessions)
    assert (await client.post(url + "resume")).is_success
    third = await worker.claim(sessions)
    assert (await client.post(url + "cancel")).is_success
    assert not await worker.finish(sessions, third, parsed)
    assert not await worker.claim(sessions)
    await worker.cleanup(sessions)
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))
        assert await db.scalar(select(ParseJob.failures)) == 0
        assert not await db.scalar(select(IngestionCandidate.file_data))


@pytest.mark.parametrize("action", ["merge", "release"])
async def test_same_number_decision_locks_live_target_preserves_business_and_is_idempotent(env, monkeypatch, action):
    client, sessions = await admin_session(env, monkeypatch)
    other = XML.replace(b"10.00", b"20.00")
    data = archive([("first.xml", XML), ("second.xml", other)])
    plan = await preview(client, data)
    assert plan["same_number"] == 1 and (await confirm(client, plan, data)).is_success
    assert await worker.run_once(sessions) and await worker.run_once(sessions)
    url = f"{ROOT}/{plan['id']}"
    receipt = (await client.get(url)).json()
    assert receipt["counts"] == {"posted": 1, "conflict": 1}
    path = url + "/items/2"
    assert (await client.get(path)).content == other
    copy = archive([("copy.xml", other)])
    again = await preview(client, copy)
    assert (await confirm(client, again, copy)).is_success
    copy_url = f"{ROOT}/{again['id']}"
    [waiting] = (await client.get(copy_url)).json()["items"]
    assert waiting["result"] == "waiting" and not waiting["stored"] and not waiting["target"]
    assert (await client.patch("/api/invoices/1", json={"invoice_number": "3" * 20})).is_success
    params = {"action": action, "target": 1}
    assert (await client.post(path, params=params)).status_code == 409
    assert (await client.patch("/api/invoices/1", json={"invoice_number": NUMBER})).is_success
    results = await asyncio.gather(*(client.post(path, params=params) for _ in range(2)))
    assert all(r.is_success for r in results)
    async with sessions() as db:
        rows = (await db.scalars(select(Invoice).order_by(Invoice.id))).all()
        assert len(rows) == (1 if action == "merge" else 2)
        assert rows[0].file_data == XML and rows[0].total_with_tax == 10
        assert all(row.status == InvoiceStatus.REIMBURSED for row in rows)
    receipt = (await client.get(url)).json()
    assert receipt["amount"] == ("10.00" if action == "merge" else "30.00")
    [linked] = (await client.get(copy_url)).json()["items"]
    assert linked["result"] == "duplicate" and linked["invoice_id"] == (1 if action == "merge" else 2)


async def test_failed_supplement_retry_and_expiry(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    data = archive([("bad.xml", b"<Einvoice/>"), ("other.xml", b"<Einvoice />")])
    plan = await preview(client, data)
    assert (await confirm(client, plan, data)).is_success
    assert await worker.run_once(sessions) and await worker.run_once(sessions)
    url = f"{ROOT}/{plan['id']}"
    assert (await client.get(url)).json()["counts"] == {"failed": 2}
    assert (await client.post(url + "/items/1?action=retry")).is_success
    assert await worker.run_once(sessions)
    path = url + "/items/1?action=supplement"
    assert (await client.post(path, json={**SUPPLEMENT, "invoice_number": "1234567"})).status_code == 422
    response = await client.post(path, json={**SUPPLEMENT, "owner": "PRIVATE"})
    assert response.status_code == 422 and "PRIVATE" not in response.text
    assert (await client.post(path, json=SUPPLEMENT)).is_success
    assert (await client.post(path, json=SUPPLEMENT)).status_code == 409
    async with sessions.begin() as db:
        await db.execute(update(HistoryLine).where(HistoryLine.item_id == 2).values(
            expires_at=func.now() - timedelta(days=1)))
    assert (await client.get(url)).json()["counts"] == {"posted": 1, "expired": 1}
    assert (await client.post(url + "/items/2?action=retry")).status_code == 409
    await worker.cleanup(sessions)
    assert (await client.get(url)).json()["counts"] == {"posted": 1, "expired": 1}


async def test_manifest_and_original_limits_and_no_partial_archive(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    assert (await client.post(ROOT, params={"status": "review"}, content=bytes(10 * 1024**2 + 1))).status_code == 413
    for bad in (archive([("ok.xml", XML), ("../bad.xml", XML)]),
                archive([("ok.xml", XML), ("invalid.xml", b"<")])):
        plan = await preview(client, bad)
        assert plan["rejected"] == 1
        assert (await confirm(client, plan, bad)).is_success
    assert not await worker.claim(sessions)
    async with sessions() as db:
        assert not await db.scalar(select(IngestionCandidate.id))


async def test_volume_unavailable_pauses_before_reservation_and_before_publication(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    plan = await preview(client)
    monkeypatch.setattr(get_settings(), "history_db_volume", "")
    assert (await confirm(client, plan)).status_code == 409
    assert not await worker.claim(sessions)
    monkeypatch.setattr(get_settings(), "history_db_volume", "/")
    assert (await confirm(client, plan)).is_success
    ticket = await worker.claim(sessions)
    monkeypatch.setattr(get_settings(), "history_db_volume", "")
    assert not await worker.finish(sessions, ticket, await invoice_service.parse_original(XML, "xml"))
    assert not await worker.claim(sessions)
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))
        assert await db.scalar(select(ParseJob.failures)) == 0
    monkeypatch.setattr(get_settings(), "history_db_volume", "/")
    assert await worker.run_once(sessions)


async def test_local_only_raster_refusal_allows_supplement_without_egress_or_backoff(env, monkeypatch):
    import httpx
    from test_reimbursement_sets import _make_png

    client, sessions = await admin_session(env, monkeypatch)
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "test-only")
    monkeypatch.setattr(settings, "llm_supports_vision", True)
    calls = []
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: calls.append("network"))
    monkeypatch.setattr(invoice_service, "_run_llm_vision", lambda *a: calls.append("vision"))
    attempts = []
    original = invoice_service._run_ocr

    def observe(data, kind, local_only):
        attempts.append(local_only)
        return original(data, kind, local_only)

    monkeypatch.setattr(invoice_service, "_run_ocr", observe)
    data = archive([("one.png", _make_png((1, 2, 3)))])
    plan = await preview(client, data)
    assert (await confirm(client, plan, data)).is_success
    url = ROOT + "/" + plan["id"]
    action = url + "/items/1?action="
    for removed in ("grant", "revoke"):
        assert (await client.post(action + removed)).status_code == 422
    assert await worker.run_once(sessions)
    row = (await client.get(url)).json()["items"][0]
    assert row["reason"] == "ocr_disabled" and row["expires"] and row["failures"] == 0
    assert (await client.post(action + "retry")).status_code == 409
    assert (await client.post(action + "supplement", json=SUPPLEMENT)).is_success
    monkeypatch.setattr("app.database.async_session_maker", sessions)
    response = await client.post("/api/invoices/1/process")
    assert response.status_code == 409 and "人工核对" in response.text
    assert (await client.post("/api/invoices/batch-reprocess", json={"invoice_ids": [1]})).is_success
    async with sessions() as db:
        invoice = await db.get(Invoice, 1)
        assert invoice.status == InvoiceStatus.REIMBURSED and invoice.invoice_number == "01234567"
        assert (await db.scalars(select(ParseJob.state).where(ParseJob.invoice_id == 1))).all() == ["failed"] * 2
    assert attempts == [True, True, True]
    assert not calls


async def test_mixed_formats_merge_is_private_and_replaying_attachment_finds_primary(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    ofd = archive([
        ("OFD.xml", b"<OFD><DocBody><DocRoot>Document.xml</DocRoot></DocBody></OFD>"),
        ("Document.xml", b"<Document><Attachments>Files.xml</Attachments></Document>"),
        ("Files.xml", b"<Attachments><FileLoc>data.xml</FileLoc></Attachments>"),
        ("data.xml", XML),
    ])
    data = archive([("first.xml", XML), ("second.ofd", ofd), ("copy.xml", XML)])
    plan = await preview(client, data)
    assert plan["duplicates"] == 1 and (await confirm(client, plan, data)).is_success
    assert await worker.run_once(sessions) and await worker.run_once(sessions)
    path = f"{ROOT}/{plan['id']}/items/2"
    assert (await client.post(path + "?action=merge&target=1")).is_success
    assert (await client.get(path)).content == ofd
    assert (await client.get(ROOT)).json()["capacity"]["staged"] == len(ofd)
    again = archive([("copy.ofd", ofd)])
    other = await preview(client, again)
    assert (await confirm(client, other, again)).is_success
    receipt = (await client.get(f"{ROOT}/{other['id']}")).json()
    assert receipt["bytes"] == 0 and receipt["items"][0]["invoice_id"] == 1
    assert (await client.get("/api/invoices?hide_history=true")).json()["total"] == 0
    assert (await client.get("/api/invoices/statistics?hide_history=true")).json()["global_counts"]["all"] == 0
    assert not await worker.claim(sessions)
    async with sessions() as db:
        _, token = await seed_session(db, "viewer", "viewer")
    client.headers.update(cookie(token))
    assert (await client.get(path)).status_code == 403
    assert (await client.get("/api/invoices?hide_history=true")).status_code == 403
    assert (await client.get("/api/invoices/1/file")).content == XML
    async with sessions() as db:
        _, token = await seed_session(db, "another", "admin")
    client.headers.update(cookie(token))
    assert (await client.delete("/api/invoices/1")).is_success
    assert (await client.get(ROOT)).json()["capacity"]["staged"] == len(ofd)
    monkeypatch.setattr(get_settings(), "history_staging_bytes", len(ofd))
    assert (await confirm(client, await preview(client))).status_code == 409


async def test_legacy_set_untouched_and_deleted_target_requires_fresh_decision(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    monkeypatch.setattr("app.database.async_session_maker", sessions)
    assert (await client.post("/api/invoices/upload", files={"files": ("manual.xml", XML)})).is_success
    sets = "/api/reimbursement-sets"
    set_id = (await client.post(sets, json={"name": "Existing"})).json()["id"]
    assert (await client.post(f"{sets}/{set_id}/items", json={"invoice_ids": [1]})).is_success
    data = archive([("duplicate.xml", XML), ("new.xml", XML.replace(b"10.00", b"20.00"))])
    plan = await preview(client, data)
    assert (await confirm(client, plan, data)).is_success and await worker.run_once(sessions)
    path = f"{ROOT}/{plan['id']}/items/2"
    async with sessions() as db:
        from app.models.reimbursement_set import ReimbursementSetItem
        assert (await db.scalars(select(Invoice.status))).all() == [InvoiceStatus.CONFIRMED]
        assert (await db.scalars(select(ReimbursementSetItem.invoice_id))).all() == [1]
    assert (await client.delete("/api/invoices/1")).is_success
    assert (await client.post(path + "?action=merge&target=1")).status_code == 409
    assert (await client.post(path + "?action=release&target=1")).status_code == 409
    assert (await client.post(path + "?action=recheck")).is_success
    assert (await client.post(path + "?action=release")).is_success
    async with sessions() as db:
        assert (await db.scalars(select(Invoice.status))).all() == [InvoiceStatus.REIMBURSED]


async def test_current_digest_wins_over_stale_independent_release(env, monkeypatch):
    client, sessions = await admin_session(env, monkeypatch)
    monkeypatch.setattr("app.database.async_session_maker", sessions)
    other = XML.replace(b"10.00", b"20.00")
    data = archive([("first.xml", XML), ("second.xml", other)])
    plan = await preview(client, data)
    assert (await confirm(client, plan, data)).is_success
    assert await worker.run_once(sessions) and await worker.run_once(sessions)
    assert (await client.post("/api/invoices/upload", files={"files": ("manual.xml", other)})).is_success
    path = f"{ROOT}/{plan['id']}/items/2"
    assert (await client.post(path + "?action=release&target=1")).status_code == 409
    assert (await client.post(path + "?action=recheck")).is_success
    async with sessions() as db:
        assert await db.scalar(select(func.count(Invoice.id))) == 2
        assert (await db.get(IngestionCandidate, 2)).invoice_id == 2


async def test_lost_heartbeat_drains_executor_before_next_claim(env, monkeypatch):
    import threading

    client, sessions = await admin_session(env, monkeypatch)
    plan = await preview(client)
    assert (await confirm(client, plan)).is_success
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    lost = asyncio.Event()

    def slow(*args):
        started.set()
        release.wait(5)
        finished.set()
        return "", 1, {}

    async def lose(*args):
        lost.set()
        return False

    monkeypatch.setattr(worker, "LEASE", timedelta(milliseconds=300))
    monkeypatch.setattr(worker, "heartbeat", lose)
    monkeypatch.setattr(invoice_service, "_run_ocr", slow)
    task = asyncio.create_task(worker.run_once(sessions))
    try:
        await asyncio.wait_for(lost.wait(), 3)
        assert started.is_set()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.1)
        assert not task.done() and not finished.is_set()
    finally:
        release.set()
    assert not await asyncio.wait_for(task, 3)
    assert finished.is_set()
    async with sessions() as db:
        assert not await db.scalar(select(Invoice.id))
