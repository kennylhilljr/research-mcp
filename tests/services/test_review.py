"""Closing due review batches over real databases (LLD-cache-v2 5.6)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest

from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    Migrator,
    ReviewBatchRow,
    StateStore,
)
from research_mcp.services.cache import DocumentRow, DocumentsRepo, FileRow
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.lifecycle import LifecycleService, ReviewPorts
from research_mcp.settings import CacheSettings
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 26, 10, tzinfo=UTC)
DAY = timedelta(days=1)


async def _emit(event: HealthEvent) -> object:
    raise AssertionError("closing sends nothing")


async def _recheck() -> list[str]:
    raise AssertionError("closing checks nothing")


class Cache:
    def __init__(self, db: Database, state: Database) -> None:
        self.db, self.state = db, StateStore(state)
        self.service = LifecycleService(
            db,
            clock=FakeClock(NOW),
            settings=CacheSettings(),
            review=ReviewPorts(self.state, _emit, _recheck),
        )

    async def batch(self, batch_id: str, closes_at: datetime = NOW) -> None:
        await self.state.review_batch_insert(
            ReviewBatchRow(
                batch_id=batch_id, created_at=NOW - DAY, closes_at=closes_at, item_count=1
            )
        )

    async def store(self, doc_id: str, batch_id: str = "b1", **fields: Any) -> None:
        values = {
            "doc_id": doc_id,
            "kind": "pdf",
            "source": "arxiv",
            "state": "expiring",
            "review_batch_id": batch_id,
            "cached_at": NOW - 120 * DAY,
            "expires_at": NOW,
            "fetch_recipe_json": "{}",
        }
        file = FileRow(
            file_id=f"file-{doc_id}",
            doc_id=doc_id,
            sha256=doc_id,
            size_bytes=1,
            media_type="application/pdf",
            fetched_at=NOW,
        )
        async with self.db.write() as conn:
            await DocumentsRepo(self.db).insert(conn, DocumentRow(**(values | fields)), file)

    async def document(self, doc_id: str) -> DocumentRow:
        found = await DocumentsRepo(self.db).get(doc_id)
        assert found is not None
        return found

    async def closed_at(self, batch_id: str) -> datetime | None:
        row = await self.state.review_batch_get(batch_id)
        assert row is not None
        return row.closed_at

    async def outbox(self) -> int:
        async with self.db.read() as conn:
            cursor = await conn.execute("SELECT count(*) FROM outbox")
            row = await cursor.fetchone()
            await cursor.close()
        assert row is not None
        return int(row[0])


@pytest.fixture
async def cache(tmp_path: Path) -> AsyncIterator[Cache]:
    db, state = Database(tmp_path / "cache.db"), Database(tmp_path / "state.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    await state.open(Migrator(STATE_MIGRATIONS))
    yield Cache(db, state)
    await db.close()
    await state.close()


async def test_due_batch_keeps_unanswered_items_and_closes(cache: Cache) -> None:
    """@spec CACHE-33: unanswered items of a due batch are kept; nothing else changes."""
    await cache.batch("b1")
    await cache.batch("later", NOW + DAY)
    await cache.store("a")
    await cache.store("pending", archive_upload_state="pending", archive_path="request:1")
    await cache.store("answered", state="cached")
    await cache.store("open", "later")

    assert await cache.service.close_due_batches(NOW) == 1

    kept = await cache.document("a")
    assert (kept.state, kept.next_ask_at) == ("kept", NOW + 7 * DAY)
    pending = await cache.document("pending")
    assert (pending.state, pending.archive_path) == ("expiring", "request:1")
    assert (await cache.document("answered")).state == "cached"
    assert (await cache.document("open")).state == "expiring"
    assert (await cache.closed_at("b1"), await cache.closed_at("later")) == (NOW, None)
    assert await cache.outbox() == 1


async def test_closing_twice_and_at_once_is_safe(cache: Cache) -> None:
    """@spec CACHE-33: concurrent and repeated closes change each item once."""
    await cache.batch("b1")
    await cache.store("a")
    counts: list[int] = []

    async def close() -> None:
        counts.append(await cache.service.close_due_batches(NOW))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(close)
        tasks.start_soon(close)

    assert sorted(counts) == [0, 1]
    assert await cache.service.close_due_batches(NOW + DAY) == 0
    assert await cache.closed_at("b1") == NOW
    assert await cache.outbox() == 1


async def test_crash_before_closing_is_retried(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-33: a crash after the items were kept leaves the batch due."""
    await cache.batch("b1")
    await cache.store("a")

    async def crash(*args: object) -> None:
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(cache.state, "review_batch_set_closed", crash)
        with pytest.raises(RuntimeError, match="crash"):
            await cache.service.close_due_batches(NOW)
    assert (await cache.document("a")).state == "kept"
    assert await cache.closed_at("b1") is None

    assert await cache.service.close_due_batches(NOW) == 1
    assert await cache.closed_at("b1") == NOW
    assert await cache.outbox() == 1


async def test_closing_needs_the_review_ports(cache: Cache) -> None:
    """@spec CACHE-33: a service made without its review ports closes nothing."""
    unwired = LifecycleService(cache.db, clock=FakeClock(NOW), settings=CacheSettings())
    with pytest.raises(RuntimeError, match="review ports"):
        await unwired.close_due_batches(NOW)


async def test_reask_counts_from_the_close_time(cache: Cache) -> None:
    """@spec CACHE-33: a close whose time differs from the clock asks again 7 days after it."""
    await cache.batch("b1")
    await cache.store("a")

    assert await cache.service.close_due_batches(NOW + 9 * DAY) == 1

    assert (await cache.document("a")).next_ask_at == NOW + 16 * DAY
    assert await cache.closed_at("b1") == NOW + 9 * DAY
