"""Bounded snapshots of one upload or one server-listed directory."""

import os
import re
import shutil
import stat
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import islice

from sqlalchemy import func, select

from app.config import get_settings
from app.models.ingestion import HistoryBatch, HistoryLine, IngestionCandidate, IngestionItem
from app.models.user import User
from app.services import ingestion
from invoice_core.parsers.structured import Budget, InvalidInput, MAX_FILE_BYTES, filename_extension


NUMBER_PATTERN = r"^[0-9]{8,20}$"


def _safe_name(name):
    return not any(0xD800 <= ord(char) <= 0xDFFF for char in name)


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _names(fd):
    with os.scandir(fd) as entries:
        visible = (e.name for e in entries if not e.name.startswith(".")
                   and e.name not in {"@eaDir", "#recycle", "#snapshot"})
        names = list(islice(visible, 501))
    if len(names) > 500:
        raise InvalidInput("Directory limit")
    return sorted(names)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def directories():
    root = get_settings().history_root
    if not root:
        return {}
    if not os.path.isabs(root):
        raise InvalidInput("Invalid root")
    with _directory(root) as fd:
        return _choices(root, fd)


def _choices(root, fd):
    result = {}
    for name in _names(fd):
        if not _safe_name(name):
            raise InvalidInput("Invalid filename")
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            key = sha256(repr((root, name, info.st_dev, info.st_ino)).encode()).hexdigest()
            result[key] = name
    return result


def snapshot(directory, upload):
    budget = Budget(max_bytes=64 * 1024 * 1024, max_file_bytes=min(MAX_FILE_BYTES, get_settings().max_file_size))
    fingerprint = sha256()
    lines = []
    visited = 0

    def accept(name, data):
        fingerprint.update(sha256(data).digest())
        if filename_extension(name) not in get_settings().allowed_extensions:
            budget.charge(len(data))
            lines.append((name, None))
            return
        try:
            members = list(ingestion.sources(name, data, budget, background=True))
        except InvalidInput:
            if budget.files > budget.max_files or budget.size > budget.max_bytes:
                raise
            members = []
        if not members:
            lines.append((name, None))
        for source in members:
            path = "/".join((name, *source.member_path))
            if len(path) > 1024 or not _safe_name(path):
                raise InvalidInput("Member path limit")
            lines.append((path, source))

    def visit(fd, prefix, depth):
        nonlocal visited
        if depth > 12:
            raise InvalidInput("Directory depth")
        before = _identity(os.fstat(fd))
        # Directory times include hidden metadata churn. Keep the inode and all visible children.
        fingerprint.update(repr((prefix, before[:2])).encode())
        for name in _names(fd):
            visited += 1
            path = prefix + name
            if (visited > 500 or len(path) > 1024 or any(ord(c) < 32 for c in name)
                    or not _safe_name(name)):
                raise InvalidInput("Directory limit")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with _directory(name, fd) as child:
                    visit(child, path + "/", depth + 1)
                continue
            fingerprint.update(repr((path, _identity(info))).encode())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > budget.max_file_bytes:
                lines.append((path, None))
            else:
                file_fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
                with os.fdopen(file_fd, "rb") as file:
                    if _identity(os.fstat(file_fd)) != _identity(info):
                        raise InvalidInput("Changed file")
                    data = file.read(budget.max_file_bytes + 1)
                    if len(data) != info.st_size or _identity(os.fstat(file_fd)) != _identity(info):
                        raise InvalidInput("Changed file")
                accept(path, data)
        if _identity(os.fstat(fd)) != before:
            raise InvalidInput("Changed directory")

    if directory:
        root = get_settings().history_root
        if not os.path.isabs(root) or upload:
            raise InvalidInput("Invalid workspace")
        with _directory(root) as fd:
            name = _choices(root, fd).get(directory)
            if not name:
                raise InvalidInput("Unknown workspace")
            with _directory(name, fd) as child:
                visit(child, "", 0)
    else:
        accept("upload.zip", upload)
    if not lines or len(lines) > 500:
        raise InvalidInput("Invalid batch size")
    return fingerprint.hexdigest(), lines


def valid_fields(fields):
    try:
        if date.fromisoformat(fields["issue_date"]).isoformat() != fields["issue_date"]:
            return False
        amount = Decimal(fields["total_with_tax"])
        number = str(fields["invoice_number"]).strip()
        return (re.fullmatch(NUMBER_PATTERN, number) is not None
                and amount.is_finite() and abs(amount) < 10**10
                and amount.as_tuple().exponent >= -2)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


def admin_ids():
    query = select(User.id).filter_by(role="admin", is_active=True)
    return query if get_settings().oidc_enabled else query.where(User.oidc_issuer.is_(None))


async def active_admin(db, actor_id):
    return await db.scalar(admin_ids().where(User.id == actor_id).with_for_update(read=True))


async def context(db, candidate_id):
    return (await db.execute(
        select(HistoryBatch, HistoryLine).select_from(HistoryLine)
        .join(IngestionItem, IngestionItem.id == HistoryLine.item_id)
        .join(HistoryBatch, HistoryBatch.token == IngestionItem.source_id)
        .where(HistoryLine.candidate_id == candidate_id).with_for_update(read=True, of=HistoryBatch)
    )).one_or_none()


def volume_free():
    path = get_settings().history_db_volume
    try:
        return shutil.disk_usage(path).free if os.path.isabs(path) else None
    except OSError:
        return None


async def runnable(db, batch):
    return (get_settings().history_enabled and batch.state == "running"
            and (volume_free() or 0) >= 1024**3 and await active_admin(db, batch.actor_id))


async def capacity(db):
    settings = get_settings()
    used = await db.scalar(select(func.sum(HistoryBatch.reserved_bytes)).where(
        HistoryBatch.confirmed_at >= func.date_trunc("day", func.clock_timestamp())
    )) or 0
    # Merged attachments still occupy space, including after the primary is deleted.
    staged = await db.scalar(select(func.sum(func.octet_length(IngestionCandidate.file_data)))) or 0
    return {"daily": used, "daily_limit": settings.history_daily_bytes,
            "staged": staged, "staging_limit": settings.history_staging_bytes, "free": volume_free()}


def pause_reason(space, charge):
    if space["free"] is None or space["free"] < 1024**3 + charge * 3:
        return "volume"
    if space["daily"] + charge > space["daily_limit"]:
        return "daily"
    if space["staged"] + charge > space["staging_limit"]:
        return "staging"
