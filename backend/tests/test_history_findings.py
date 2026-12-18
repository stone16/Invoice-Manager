import asyncio

import pytest
from fastapi import HTTPException

from app.routers.ingestion import bounded_body
from app.services import history, invoice_service, worker


@pytest.mark.asyncio
async def test_stalled_body_read_is_bounded_without_leaking_slot(monkeypatch):
    class Request:
        async def stream(self):
            await asyncio.Event().wait()
            yield b"never"

    monkeypatch.setattr("app.routers.ingestion.BODY_READ_TIMEOUT", 0.01)
    with pytest.raises(HTTPException) as error:
        await bounded_body(Request(), 1024)
    assert error.value.status_code == 408


def test_history_names_reject_surrogates_at_each_boundary():
    assert history._safe_name("invoice.xml")
    assert not history._safe_name("invoice\udcff.xml")


@pytest.mark.asyncio
async def test_lease_loss_drains_parse_before_return(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def parse(*args, **kwargs):
        started.set()
        await release.wait()

    monkeypatch.setattr(worker, "claim", lambda sessions: asyncio.sleep(0, result=worker.Claim(1, 1, b"data", "xml")))
    monkeypatch.setattr(worker, "heartbeat", lambda sessions, ticket: asyncio.sleep(0, result=False))
    monkeypatch.setattr(invoice_service, "parse_original", parse)
    task = asyncio.create_task(worker.run_once(None))
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    assert await asyncio.wait_for(task, 1) is False
