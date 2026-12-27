"""The daily review batch and its close over real databases (LLD-cache-v2 5.6)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.models import JsonValue
from research_mcp.platform.redact import Redactor
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    Migrator,
    StateStore,
)
from research_mcp.services.cache import DocumentRow, DocumentsRepo, FileRow
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.lifecycle import Event, LifecycleService, ReviewPorts
from research_mcp.services.notify import NotifyService
from research_mcp.settings import CacheSettings
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.notifier import FakeNotifier

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)
DAY = timedelta(days=1)
WEBHOOK = "https://inbox.example.com/hook"


class Webhook:
    """The ``HttpPort`` of the notice webhook; records each POST."""

    def __init__(self) -> None:
        self.posts: list[dict[str, JsonValue]] = []

    async def post_json(self, url: str, *, source: str, json: dict[str, JsonValue]) -> None:
        self.posts.append(json)


class Review:
    def __init__(self, db: Database, state: Database, data_dir: Path) -> None:
        self.db, self.state, self.data_dir = db, StateStore(state), data_dir
        self.clock = FakeClock(NOW)
        self.notifier, self.webhook = FakeNotifier(), Webhook()
        self.notify = NotifyService(
            self.state,
            self.clock,
            Redactor(),
            http=self.webhook,  # type: ignore[arg-type]
            notifier=self.notifier,
            webhook_url=WEBHOOK,
            zone=UTC,
        )
        self.emit_error: Exception | None = None
        self.recheck_error: Exception | None = None
        self.rechecks = 0
        self.recheck_takes = timedelta()
        self.emits = 0
        self.service = self.start()

    def start(self, *, batch_open_hours: int = 24, **ports: Any) -> LifecycleService:
        """A service as after a restart."""
        return LifecycleService(
            self.db,
            clock=self.clock,
            settings=CacheSettings(batch_open_hours=batch_open_hours),
            review=ReviewPorts(self.state, self._emit, self._recheck, **ports),
        )

    async def _emit(self, event: HealthEvent) -> object:
        if self.emit_error is not None:
            raise self.emit_error
        self.emits += 1
        return await self.notify.emit(event)

    async def _recheck(self) -> None:
        """As ``IntegrityService.recheck_cache``: the work of ``a`` turns out retracted."""
        self.rechecks += 1
        self.advance(self.recheck_takes)
        if self.recheck_error is not None:
            raise self.recheck_error
        await self.sql("UPDATE works SET integrity_status = 'retracted' WHERE work_id = 'work-a'")

    async def sql(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        async with self.db.write() as conn:
            cursor = await conn.execute(sql, params)
            found = await cursor.fetchall()
            await cursor.close()
        return [tuple(row) for row in found]

    async def store(self, doc_id: str, **fields: Any) -> None:
        """A cached document with a work, a file on disk and its row."""
        content = f"%PDF {doc_id}".encode()
        sha = hashlib.sha256(content).hexdigest()
        path = self.data_dir / "files" / sha[:2] / f"{sha}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        csl = {
            "title": f"Title of {doc_id}",
            "author": [{"family": "Curie", "given": "Marie"}],
            "issued": {"date-parts": [[2024]]},
            "container-title": "Journal of Tests",
            "DOI": f"10.1000/{doc_id}",
        }
        await self.sql(
            "INSERT INTO works (work_id, work_type, title, title_key, csl_json, created_at, "
            "updated_at) VALUES (?, 'article', ?, 't', ?, ?, ?)",
            f"work-{doc_id}",
            f"Title of {doc_id}",
            json.dumps(csl),
            NOW.isoformat(),
            NOW.isoformat(),
        )
        values = {
            "doc_id": doc_id,
            "work_id": f"work-{doc_id}",
            "kind": "pdf",
            "source": "arxiv",
            "state": "cached",
            "cached_at": NOW - 117 * DAY,
            "expires_at": NOW + 3 * DAY,
            "fetch_recipe_json": "{}",
        }
        file = FileRow(
            file_id=f"file-{doc_id}",
            doc_id=doc_id,
            sha256=sha,
            size_bytes=len(content),
            media_type="application/pdf",
            storage_path=str(path),
            fetched_at=NOW,
        )
        async with self.db.write() as conn:
            await DocumentsRepo(self.db).insert(conn, DocumentRow(**(values | fields)), file)

    async def document(self, doc_id: str) -> DocumentRow:
        found = await DocumentsRepo(self.db).get(doc_id)
        assert found is not None
        return found

    async def run(self) -> str | None:
        return await self.service.run_review(self.clock.now())

    def advance(self, period: timedelta) -> None:
        self.clock.advance(period.total_seconds())


@pytest.fixture
async def review(tmp_path: Path) -> AsyncIterator[Review]:
    db, state = Database(tmp_path / "cache.db"), Database(tmp_path / "state.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    await state.open(Migrator(STATE_MIGRATIONS))
    yield Review(db, state, tmp_path / "data")
    await db.close()
    await state.close()


async def test_daily_review_builds_one_batch_one_notification_one_webhook(review: Review) -> None:
    """@spec CACHE-31: the due items share one batch with one notice and one webhook call."""
    await review.store("a")
    await review.store("b", expires_at=NOW - 30 * DAY)  # long past, after a sleep
    await review.store("c", state="kept", expires_at=None, next_ask_at=NOW)
    await review.store("later", expires_at=NOW + 4 * DAY)
    await review.store("pinned", state="pinned", expires_at=None)
    await review.store("archiving", archive_upload_state="pending", archive_path="request:1")

    batch_id = await review.run()

    assert batch_id is not None
    for doc_id in ("a", "b", "c"):
        document = await review.document(doc_id)
        assert (document.state, document.review_batch_id) == ("expiring", batch_id)
    assert (await review.document("later")).state == "cached"
    assert (await review.document("pinned")).state == "pinned"
    assert (await review.document("archiving")).state == "cached"
    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert (batch.item_count, batch.notified_at, batch.closes_at) == (3, NOW, NOW + DAY)
    (notice,) = await review.state.notification_list()
    assert (notice.kind, notice.ui_path) == ("review_batch_ready", f"/ui/review/{batch_id}")
    assert notice.subject == "3 cached items are due for review"
    assert len(review.notifier.runs) == 1
    (post,) = review.webhook.posts
    assert post["type"] == "review_batch_ready"

    # A second run the same day finds nothing and sends nothing.
    assert await review.run() is None
    assert (len(review.notifier.runs), len(review.webhook.posts), review.rechecks) == (1, 1, 1)


async def test_nothing_due_creates_no_batch(review: Review) -> None:
    """@spec CACHE-31: no candidates, no batch, no notice and no recheck."""
    await review.store("later", expires_at=NOW + 4 * DAY)

    assert await review.run() is None

    assert (await review.service.review_list()).batch_id is None
    assert (review.webhook.posts, review.rechecks) == ([], 0)


async def test_ninety_simulated_days_without_answers_delete_nothing(review: Review) -> None:
    """@spec CACHE-33: unanswered items are kept and asked again; files and rows all stay."""
    for doc_id in ("a", "b"):
        await review.store(doc_id)
    files = sorted(review.data_dir.rglob("*.pdf"))

    for _ in range(90):
        await review.run()
        review.advance(DAY)
    await review.service.close_due_batches(review.clock.now())

    assert sorted(review.data_dir.rglob("*.pdf")) == files
    assert len(files) == 2
    for doc_id in ("a", "b"):
        document = await review.document(doc_id)
        assert document.state in ("kept", "expiring")
        assert document.reask_count >= 10
        assert (document.discarded_at, document.purged_at) == (None, None)
        (file,) = await DocumentsRepo(review.db).files(doc_id)
        assert file.storage_path is not None
    # Asked once, then every eight days: one day open and seven until the next ask.
    assert len(review.webhook.posts) == 12


async def test_closing_keeps_the_undecided_and_leaves_archive_requests(review: Review) -> None:
    """@spec CACHE-33: row 9 after the window, once, and not for a recorded archive decision."""
    for doc_id in ("a", "b", "c"):
        await review.store(doc_id)
    batch_id = await review.run()
    assert batch_id is not None
    owner = {"decided_by": "owner", "channel": "ui", "batch_id": batch_id}
    assert (await review.service.transition("b", Event.ARCHIVE, **owner)).ok  # type: ignore[arg-type]
    assert (await review.service.transition("c", Event.KEEP, **owner)).ok  # type: ignore[arg-type]

    review.advance(DAY - timedelta(seconds=1))
    assert await review.service.close_due_batches(review.clock.now()) == 0
    review.advance(timedelta(seconds=1))
    assert await review.service.close_due_batches(review.clock.now()) == 1
    assert await review.service.close_due_batches(review.clock.now()) == 0

    kept = await review.document("a")
    assert (kept.state, kept.next_ask_at) == ("kept", review.clock.now() + 7 * DAY)
    archiving = await review.document("b")
    assert (archiving.state, archiving.archive_upload_state) == ("expiring", "pending")
    assert (await review.document("c")).state == "cached"
    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert batch.closed_at == review.clock.now()


async def test_the_next_run_records_a_batch_that_was_interrupted(review: Review) -> None:
    """@spec CACHE-31: expiring items without a batch row get one, with one notice."""
    await review.store("a")
    review.emit_error = OSError("crash")
    with pytest.raises(OSError, match="crash"):
        await review.run()
    batch_id = (await review.document("a")).review_batch_id
    assert batch_id is not None
    assert await review.state.review_batch_get(batch_id) is None

    review.emit_error = None
    review.advance(DAY)
    review.service = review.start()
    assert await review.run() == batch_id

    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert (batch.item_count, batch.closes_at) == (1, review.clock.now() + DAY)
    assert len(review.webhook.posts) == 1
    assert await review.run() is None
    assert len(review.webhook.posts) == 1


async def test_the_window_starts_at_the_notice_not_at_the_start_of_the_run(
    review: Review,
) -> None:
    """@spec CACHE-31: a slow recheck does not shorten the time to answer."""
    await review.store("a")
    review.recheck_takes = timedelta(minutes=30)

    batch_id = await review.run()

    assert batch_id is not None
    sent = NOW + timedelta(minutes=30)
    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert (batch.notified_at, batch.closes_at) == (sent, sent + DAY)
    review.advance(DAY - timedelta(seconds=1))
    assert await review.service.close_due_batches(review.clock.now()) == 0


@pytest.mark.parametrize(("restart_after", "state"), [(DAY / 2, "expiring"), (DAY, "kept")])
async def test_a_sent_notice_keeps_its_deadline_when_the_batch_row_failed(
    review: Review, monkeypatch: pytest.MonkeyPatch, restart_after: timedelta, state: str
) -> None:
    """@spec CACHE-31: recovery reuses the stored notice and does not send it again."""
    await review.store("a")

    async def fail(row: object) -> None:
        raise OSError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(review.state, "review_batch_insert", fail)
        with pytest.raises(OSError, match="crash"):
            await review.run()
    batch_id = (await review.document("a")).review_batch_id
    assert batch_id is not None
    assert len(review.webhook.posts) == 1

    review.advance(restart_after)
    review.service = review.start()
    await review.run()

    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert (batch.notified_at, batch.closes_at) == (NOW, NOW + DAY)
    assert (await review.document("a")).state == state
    assert (review.emits, len(review.notifier.runs), len(review.webhook.posts)) == (1, 1, 1)


async def test_a_changed_window_setting_does_not_move_an_announced_deadline(
    review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-31: recovery keeps the window that the notice promised."""
    await review.store("a")

    async def fail(row: object) -> None:
        raise OSError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(review.state, "review_batch_insert", fail)
        with pytest.raises(OSError, match="crash"):
            await review.run()
    batch_id = (await review.document("a")).review_batch_id
    assert batch_id is not None

    review.advance(DAY / 2)
    review.service = review.start(batch_open_hours=12)
    await review.run()

    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert (batch.closes_at, batch.closed_at) == (NOW + DAY, None)
    assert (await review.document("a")).state == "expiring"


async def test_a_failing_recovery_does_not_stop_due_batches_from_closing(
    review: Review,
) -> None:
    """@spec CACHE-33: a recorded batch closes although an interrupted one cannot be sent."""
    await review.store("a")
    first = await review.run()
    assert first is not None
    await review.store("b")
    review.emit_error = OSError("crash")
    with pytest.raises(OSError, match="crash"):
        await review.run()

    review.advance(DAY)
    with pytest.raises(OSError, match="crash"):
        await review.run()

    assert (await review.document("a")).state == "kept"
    batch = await review.state.review_batch_get(first)
    assert batch is not None
    assert batch.closed_at == review.clock.now()
    assert (await review.document("b")).state == "expiring"


async def test_a_failed_recheck_does_not_stop_the_review(review: Review) -> None:
    """@spec CACHE-35: the batch is built with the stored integrity status."""
    await review.store("a")
    review.recheck_error = RuntimeError("source down")

    assert await review.run() is not None

    (item,) = (await review.service.review_list()).items
    assert (review.rechecks, item.integrity_change) == (1, None)


async def test_the_recheck_can_be_switched_off(review: Review) -> None:
    """@spec CACHE-35: ``integrity.recheck_before_review`` off makes no call."""
    await review.store("a")
    review.service = review.start(recheck_before_review=False)

    assert await review.run() is not None

    assert review.rechecks == 0


async def test_review_items_show_citation_size_age_asks_access_and_integrity_change(
    review: Review,
) -> None:
    """@spec CACHE-35: every field of an item, from the newest open batch or by id."""
    accessed = NOW - 5 * DAY
    await review.store("a", reask_count=2, last_accessed_at=accessed)
    batch_id = await review.run()
    assert batch_id is not None

    listed = await review.service.review_list()

    assert (listed.batch_id, listed.closes_at) == (batch_id, NOW + DAY)
    (item,) = listed.items
    assert item.doc_id == "a"
    assert item.title.content == "Title of a"
    assert item.citation.content == (
        "Curie, Marie (2024). Title of a. Journal of Tests. https://doi.org/10.1000/a"
    )
    assert (item.source, item.size_bytes, item.age_days) == ("arxiv", len(b"%PDF a"), 117)
    assert (item.times_asked, item.last_accessed_at) == (2, accessed)
    assert item.integrity_change == "retracted since caching"

    review.advance(DAY)  # past the window: no open batch, but the id still answers
    assert (await review.service.review_list()).batch_id is None
    assert (await review.service.review_list(batch_id)).items != []
    with pytest.raises(ToolError) as raised:
        await review.service.review_list("unknown")
    assert raised.value.code is ErrorCode.NOT_FOUND
