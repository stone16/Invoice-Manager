import asyncio
import os
import threading
from datetime import timedelta

import pytest
pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
from fastapi import HTTPException

from app.routers.ingestion import bounded_body
from app.services import history, invoice_service, worker
from invoice_core.parsers.structured import InvalidInput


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


def test_history_snapshot_rejects_surrogates_before_directory_or_line_state(monkeypatch, tmp_path):
    root = str(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / os.fsdecode(b"bad\xff.xml")).write_bytes(b"data")
    fd = os.open(root, os.O_DIRECTORY)
    try:
        choices = history._choices(root, fd)
    finally:
        os.close(fd)
    token, = choices
    monkeypatch.setattr(history.get_settings(), "history_root", root)
    with pytest.raises(InvalidInput):
        history.snapshot(token, b"")


@pytest.mark.asyncio
async def test_lease_loss_drains_parse_before_return(monkeypatch):
    started = asyncio.Event()
    lost = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocking_parse():
        release.wait(2)
        finished.set()

    async def parse(*args, **kwargs):
        started.set()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, blocking_parse)

    async def lose(*args):
        lost.set()
        return False

    monkeypatch.setattr(worker, "LEASE", timedelta(milliseconds=10))
    monkeypatch.setattr(worker, "claim", lambda sessions: asyncio.sleep(0, result=worker.Claim(1, 1, b"data", "xml")))
    monkeypatch.setattr(worker, "heartbeat", lose)
    monkeypatch.setattr(invoice_service, "parse_original", parse)
    task = asyncio.create_task(worker.run_once(None))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(lost.wait(), 1)
        # Let run_once execute its lease-loss branch. The old implementation
        # cancelled the parser and returned while its executor thread was live.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        assert not task.done() and not finished.is_set()
    finally:
        release.set()
    assert await asyncio.wait_for(task, 2) is False
    assert finished.is_set()
