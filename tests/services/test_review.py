"""The daily review run and the closing of due batches over real databases (LLD-cache-v2 5.6)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest

from research_mcp.core.envelope import Untrusted
from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.models import JsonValue
from research_mcp.platform.redact import Redactor
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    CacheStore,
    Database,
    Migrator,
    OutboxDrain,
    ReviewBatchRow,
    StateStore,
)
from research_mcp.services.cache import DocumentRow, DocumentsRepo, FileRow
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.lifecycle import (
    Event,
    LifecycleService,
    ReviewPorts,
    TransitionResult,
    TrashPorts,
)
from research_mcp.services.notify import NotifyService
from research_mcp.settings import CacheSettings
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.notifier import FakeNotifier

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


WEBHOOK_URL = "https://inbox.example.test/hook"


class FakeHttp:
    """Records the webhook posts; the only call ``NotifyService`` makes."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, Any]] = []

    async def post_json(self, url: str, *, source: str, json: JsonValue) -> JsonValue:
        self.posts.append((url, json))
        return {}


class Review:
    """A service that reviews, with the real ``NotifyService`` over fake channels."""

    def __init__(
        self,
        cache: Cache,
        data_dir: Path,
        *,
        recheck_on: bool = True,
        settings: CacheSettings | None = None,
    ) -> None:
        self.cache = cache
        self.clock = FakeClock(NOW)
        self.notifier, self.http = FakeNotifier(), FakeHttp()
        self.events: list[HealthEvent] = []
        self.checks: list[str] = []  # the state of document "a" at each recheck
        self.recheck_error: Exception | None = None
        self.notify = NotifyService(
            cache.state,
            self.clock,
            Redactor(),
            http=self.http,  # type: ignore[arg-type]
            notifier=self.notifier,
            webhook_url=WEBHOOK_URL,
            zone=UTC,
        )
        self.service = LifecycleService(
            cache.db,
            clock=self.clock,
            settings=settings or CacheSettings(),
            trash=TrashPorts(data_dir, cache.state, self._emit),
            review=ReviewPorts(cache.state, self._emit, self._recheck, recheck_on),
        )

    async def _emit(self, event: HealthEvent) -> object:
        self.events.append(event)
        return await self.notify.emit(event)

    async def _recheck(self) -> None:
        found = await DocumentsRepo(self.cache.db).get("a")
        self.checks.append(found.state if found else "none")
        if self.recheck_error is not None:
            raise self.recheck_error

    async def run(self) -> str | None:
        return await self.service.run_review(self.clock.now())

    async def batches(self) -> list[ReviewBatchRow]:
        async with self.cache.state.db.read() as conn:
            cursor = await conn.execute("SELECT batch_id FROM review_batches ORDER BY rowid")
            ids = [row[0] for row in await cursor.fetchall()]
            await cursor.close()
        rows = [await self.cache.state.review_batch_get(batch_id) for batch_id in ids]
        return [row for row in rows if row is not None]


async def _due(cache: Cache, doc_id: str, **fields: Any) -> None:
    """A ``cached`` document that expires in one day, or what ``fields`` say."""
    values = {"state": "cached", "review_batch_id": None, "expires_at": NOW + DAY}
    await cache.store(doc_id, **(values | fields))


@pytest.fixture
def review(cache: Cache, tmp_path: Path) -> Review:
    return Review(cache, tmp_path)


async def test_daily_review_builds_one_batch_one_notification_one_webhook(
    cache: Cache, review: Review
) -> None:
    """@spec CACHE-31: one run builds one batch of everything due and sends one notice and
    one webhook message; a repeat sends nothing."""
    await _due(cache, "a")
    await _due(cache, "lead-edge", expires_at=NOW + 3 * DAY)
    await _due(cache, "overdue", expires_at=NOW - 30 * DAY)
    await _due(cache, "asked", state="kept", expires_at=NOW - DAY, next_ask_at=NOW)
    await _due(cache, "fresh", expires_at=NOW + 3 * DAY + timedelta(seconds=1))
    await _due(cache, "waiting", state="kept", next_ask_at=NOW + DAY)
    await _due(cache, "pinned", state="pinned", expires_at=None)
    await _due(cache, "pending", archive_upload_state="pending", archive_path="request:1")

    batch_id = await review.run()

    assert batch_id is not None
    [batch] = await review.batches()
    assert batch == ReviewBatchRow(
        batch_id=batch_id,
        created_at=NOW,
        notified_at=NOW,
        closes_at=NOW + DAY,
        item_count=4,
    )
    for doc_id in ("a", "lead-edge", "overdue", "asked"):
        document = await cache.document(doc_id)
        assert (document.state, document.review_batch_id) == ("expiring", batch_id)
    assert (await cache.document("asked")).reask_count == 1
    for doc_id in ("fresh", "waiting", "pinned", "pending"):
        assert (await cache.document(doc_id)).review_batch_id is None

    [event] = review.events
    assert (event.kind, event.ui_path, event.dedupe_key) == (
        "review_batch_ready",
        f"/ui/review/{batch_id}",
        f"review_batch_ready:{batch_id}",
    )
    assert review.notifier.tools() == ["terminal-notifier"]
    [(url, payload)] = review.http.posts
    assert url == WEBHOOK_URL
    assert (payload["type"], payload["ui_path"]) == ("review_batch_ready", event.ui_path)

    assert await review.run() is None
    assert len(await review.batches()) == 1
    assert (len(review.notifier.runs), len(review.http.posts)) == (1, 1)


async def test_nothing_due_makes_no_batch_and_sends_nothing(cache: Cache, review: Review) -> None:
    """@spec CACHE-31: with no candidate there is no batch and no notice."""
    await _due(cache, "a", expires_at=NOW + 30 * DAY)

    assert await review.run() is None

    assert await review.batches() == []
    assert (review.events, review.notifier.runs, review.http.posts) == ([], [], [])


async def test_only_accepted_transitions_are_counted(
    cache: Cache, review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-31: a candidate that changed after it was selected is not counted, and a
    run whose candidates are all refused makes no batch."""
    await _due(cache, "a")
    await _due(cache, "b")
    transition = review.service.transition
    pin = {"decided_by": "owner", "channel": "ui"}
    pinned = ["a"]

    async def racing(doc_id: str, event: Event, **kwargs: Any) -> TransitionResult:
        if event is Event.REVIEW_DUE and doc_id in pinned:
            await transition(doc_id, Event.PIN, conn=kwargs["conn"], **pin)
        return await transition(doc_id, event, **kwargs)

    monkeypatch.setattr(review.service, "transition", racing)
    assert await review.run() is not None
    assert [batch.item_count for batch in await review.batches()] == [1]

    await _due(cache, "c")
    pinned.append("c")
    assert await review.run() is None
    assert len(await review.batches()) == 1


@pytest.mark.parametrize("fails", ["insert", "emit"])
async def test_crash_is_recovered_by_the_next_run(
    cache: Cache, review: Review, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """@spec CACHE-31: after a crash before the batch row or before the notice, the next run
    gives the same batch one row and one notice."""
    await _due(cache, "a")

    async def crash(*args: object) -> None:
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        if fails == "insert":
            patch.setattr(cache.state, "review_batch_insert", crash)
        else:
            patch.setattr(review.notify, "emit", crash)
        with pytest.raises(RuntimeError, match="crash"):
            await review.run()
    batch_id = (await cache.document("a")).review_batch_id
    assert len(await review.batches()) == (0 if fails == "insert" else 1)
    assert review.notifier.runs == []

    review.clock.advance(3600)
    await review.run()
    await review.run()

    [batch] = await review.batches()
    assert (batch.batch_id, batch.item_count) == (batch_id, 1)
    assert batch.notified_at is not None
    assert batch.closes_at == batch.notified_at + DAY
    assert (len(review.notifier.runs), len(review.http.posts)) == (1, 1)
    assert review.events[-1].dedupe_key == f"review_batch_ready:{batch_id}"


async def test_an_adopted_batch_and_new_items_are_each_announced(
    cache: Cache, review: Review
) -> None:
    """@spec CACHE-31: items left without a batch row keep their batch, new items get their
    own, and each batch is announced once."""
    await cache.store("orphan", "lost")
    await _due(cache, "a")

    batch_id = await review.run()

    assert [(b.batch_id, b.item_count) for b in await review.batches()] == [
        ("lost", 1),
        (batch_id, 1),
    ]
    assert sorted(e.ui_path or "" for e in review.events) == sorted(
        ["/ui/review/lost", f"/ui/review/{batch_id}"]
    )


async def test_interrupted_selection_assigns_no_item(
    cache: Cache, review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-31: the items of a batch change in one transaction, so a run interrupted
    between two of them changes none and the next run makes one batch with one notice."""
    await _due(cache, "a")
    await _due(cache, "b")
    transition = review.service.transition

    async def interrupted(doc_id: str, event: Event, **kwargs: Any) -> TransitionResult:
        if doc_id == "b":
            raise RuntimeError("crash")
        return await transition(doc_id, event, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(review.service, "transition", interrupted)
        with pytest.raises(RuntimeError, match="crash"):
            await review.run()
    assert [(await cache.document(d)).state for d in ("a", "b")] == ["cached", "cached"]
    assert await cache.outbox() == 0

    batch_id = await review.run()

    assert [(b.batch_id, b.item_count) for b in await review.batches()] == [(batch_id, 2)]
    assert (len(review.notifier.runs), len(review.http.posts)) == (1, 1)


async def test_every_open_batch_without_a_notice_is_sent(
    cache: Cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-31: an older open batch whose notice was lost is still announced once a
    newer one exists."""
    review = Review(cache, tmp_path, settings=CacheSettings(batch_open_hours=72))

    async def crash(*args: object) -> None:
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(review.notify, "emit", crash)
        for doc_id in ("a", "b"):
            await _due(cache, doc_id)
            with pytest.raises(RuntimeError, match="crash"):
                await review.run()
            review.clock.advance(DAY.total_seconds())
    first, second = await review.batches()
    assert review.http.posts == []

    await review.run()
    await review.run()

    assert sorted(payload["ui_path"] for _, payload in review.http.posts) == sorted(
        f"/ui/review/{batch.batch_id}" for batch in (first, second)
    )
    assert len(review.notifier.runs) == 2


async def test_a_run_closes_due_batches_first(cache: Cache, review: Review) -> None:
    """@spec CACHE-33: a run keeps the unanswered items of a due batch and does not send it
    again."""
    await cache.batch("b1")
    await cache.store("a")

    assert await review.run() is None

    assert (await cache.document("a")).state == "kept"
    assert await cache.closed_at("b1") == NOW
    assert review.events == []


async def test_recheck_runs_before_the_selection(cache: Cache, review: Review) -> None:
    """@spec CACHE-31: the integrity recheck sees the items before any is selected."""
    await _due(cache, "a")

    await review.run()

    assert review.checks == ["cached"]


async def test_failing_recheck_is_logged_and_the_review_goes_on(
    cache: Cache, review: Review, caplog: pytest.LogCaptureFixture
) -> None:
    """@spec CACHE-31: a failed recheck does not stop the batch or its notice."""
    await _due(cache, "a")
    review.recheck_error = RuntimeError("upstream is down")

    assert await review.run() is not None

    assert review.checks == ["cached"]
    assert [r.message for r in caplog.records].count("cache.review_recheck_failed") == 1
    assert len(review.http.posts) == 1


async def test_recheck_can_be_turned_off(cache: Cache, tmp_path: Path) -> None:
    """@spec CACHE-31: with ``integrity.recheck_before_review`` off nothing is rechecked."""
    review = Review(cache, tmp_path, recheck_on=False)
    await _due(cache, "a")

    assert await review.run() is not None
    assert review.checks == []


async def test_reviewing_needs_the_review_ports(cache: Cache) -> None:
    """@spec CACHE-31: a service made without its review ports reviews nothing."""
    unwired = LifecycleService(cache.db, clock=FakeClock(NOW), settings=CacheSettings())
    with pytest.raises(RuntimeError, match="review ports"):
        await unwired.run_review(NOW)


async def test_ninety_simulated_days_without_answers_delete_nothing(
    cache: Cache, review: Review, tmp_path: Path
) -> None:
    """@spec CACHE-33: 90 days of reviews and purges with no answer delete no document, no
    row of its file and no stored file."""
    stored = {}
    for doc_id, expires_at in (("a", NOW + DAY), ("b", NOW - DAY), ("c", NOW + 40 * DAY)):
        path = tmp_path / "files" / f"{doc_id}.pdf"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(doc_id.encode())
        stored[doc_id] = path
        await _due(cache, doc_id, expires_at=expires_at)
        async with cache.db.write() as conn:
            await conn.execute(
                "UPDATE files SET storage_path = ? WHERE doc_id = ?", (str(path), doc_id)
            )

    for _ in range(90):
        await review.run()
        assert await review.service.trash_purge(review.clock.now()) == 0
        review.clock.advance(DAY.total_seconds())

    repo = DocumentsRepo(cache.db)
    for doc_id, path in stored.items():
        document = await cache.document(doc_id)
        assert document.state in ("expiring", "kept")
        assert (document.discarded_at, document.purged_at) == (None, None)
        assert document.reask_count >= 6
        assert [f.storage_path for f in await repo.files(doc_id)] == [str(path)]
        assert path.read_bytes() == doc_id.encode()
    batches = await review.batches()
    assert len(batches) > 6
    assert len(review.notifier.runs) + len(review.http.posts) == 2 * len(batches)
    assert {e.kind for e in review.events} == {"review_batch_ready"}


async def _work(cache: Cache, work_id: str, title: str, integrity: str) -> None:
    csl = {
        "type": "article-journal",
        "title": title,
        "author": [{"family": "Turing", "given": "Alan"}],
        "issued": {"date-parts": [[1950]]},
    }
    async with cache.db.write() as conn:
        await conn.execute(
            "INSERT INTO works (work_id, work_type, title, title_key, csl_json, "
            "integrity_status, created_at, updated_at) "
            "VALUES (?, 'paper', ?, ?, ?, ?, ?, ?)",
            (work_id, title, work_id, json.dumps(csl), integrity, NOW.isoformat(), NOW.isoformat()),
        )


async def test_review_items_show_citation_size_age_asks_access_and_integrity_change(
    cache: Cache, review: Review
) -> None:
    """@spec CACHE-35: each item of the newest open batch shows its citation, size, age, times
    asked, last access and integrity change."""
    await cache.batch("older", NOW + 2 * DAY)
    await cache.state.review_batch_insert(
        ReviewBatchRow(batch_id="b1", created_at=NOW, closes_at=NOW + DAY, item_count=4)
    )
    await _work(cache, "w-retracted", "Computing Machinery", "retracted")
    await _work(cache, "w-same", "Already corrected", "corrected")
    await _work(cache, "w-unknown", "Not checked now", "unknown")
    accessed = NOW - 5 * DAY
    await cache.store("a", work_id="w-retracted", reask_count=2, last_accessed_at=accessed)
    await cache.store("b", work_id="w-same", integrity_at_fetch="corrected")
    await cache.store("c", work_id="w-unknown", integrity_at_fetch="ok", state="cached")
    await cache.store("d", source="web")
    await cache.store("other", "older")

    found = await review.service.review_list()

    assert (found.batch_id, found.created_at, found.closes_at, found.open) == (
        "b1",
        NOW,
        NOW + DAY,
        True,
    )
    first, same, unchecked, bare = found.items
    assert first.title == Untrusted(source="cache", content="Computing Machinery")
    assert first.citation.source == "cache"
    for part in ("Turing, Alan", "Computing Machinery", "1950"):
        assert part in first.citation.content
    assert (first.doc_id, first.source, first.size_bytes, first.age_days) == ("a", "arxiv", 1, 120)
    assert (first.times_asked, first.last_accessed_at) == (2, accessed)
    assert first.integrity_change == "retracted since caching"
    assert (same.integrity_change, same.last_accessed_at) == (None, None)
    assert unchecked.integrity_change is None
    assert (bare.doc_id, bare.source, bare.integrity_change) == ("d", "web", None)
    assert bare.citation.content.startswith("@misc{item")
    assert [item.decision for item in found.items] == [None] * 4
    assert bare.title == Untrusted(source="cache", content="")
    assert [item.doc_id for item in (await review.service.review_list("older")).items] == ["other"]


async def test_review_list_without_an_open_batch_or_with_an_unknown_id(
    cache: Cache, review: Review
) -> None:
    """@spec CACHE-35: no open batch gives an empty result; an unknown id is ``not_found``."""
    await cache.batch("due", NOW)

    empty = await review.service.review_list()

    assert (empty.batch_id, empty.open, empty.items) == (None, False, [])
    due = await review.service.review_list("due")
    assert (due.batch_id, due.open) == ("due", False)
    with pytest.raises(ToolError) as raised:
        await review.service.review_list("missing")
    assert raised.value.code is ErrorCode.NOT_FOUND


async def test_review_list_uses_the_injected_citation_formatter(cache: Cache) -> None:
    """@spec CACHE-35: the citation comes from the formatter the service was given."""
    await cache.batch("b1", NOW + DAY)
    await _work(cache, "w", "A title", "ok")
    await cache.store("a", work_id="w")
    ports = ReviewPorts(cache.state, _emit, _recheck, cite=lambda csl: f"cited {csl['title']}")
    service = LifecycleService(
        cache.db, clock=FakeClock(NOW), settings=CacheSettings(), review=ports
    )

    [item] = (await service.review_list()).items

    assert item.citation == Untrusted(source="cache", content="cited A title")


async def test_review_list_has_the_fields_of_the_contract(cache: Cache, review: Review) -> None:
    """@spec CACHE-35: the result has the fields of ``ReviewBatchView`` and ``ReviewItem``,
    and a document with no work is cited by its address."""
    await cache.batch("b1", NOW + DAY)
    await cache.store("a", landing_url="https://example.test/page", reask_count=2)

    found = (await review.service.review_list()).model_dump()

    assert set(found) == {"batch_id", "created_at", "closes_at", "open", "items"}
    [item] = found["items"]
    assert set(item) == {
        "doc_id",
        "title",
        "citation",
        "source",
        "size_bytes",
        "age_days",
        "times_asked",
        "last_accessed_at",
        "integrity_change",
        "decision",
    }
    assert item["times_asked"] == 2
    assert "https://example.test/page" in item["citation"]["content"]


@pytest.mark.parametrize("drained", [False, True])
async def test_review_list_shows_the_recorded_decision(
    cache: Cache, review: Review, drained: bool
) -> None:
    """@spec CACHE-35: each answered item shows its choice, from the outbox or from
    ``review_events``; a later change keeps it, and a batch close is no decision."""
    await cache.batch("b1", NOW + DAY)
    for doc_id in ("archive", "discard", "keep", "pin", "silent"):
        await cache.store(doc_id)
    answers = {
        "archive": Event.ARCHIVE,
        "discard": Event.DISCARD,
        "keep": Event.KEEP,
        "pin": Event.PIN,
    }
    owner: dict[str, Any] = {"decided_by": "owner", "channel": "ui"}
    for doc_id, event in answers.items():
        assert (await review.service.transition(doc_id, event, batch_id="b1", **owner)).ok
    review.clock.advance(60)
    assert (await review.service.transition("keep", Event.PIN, **owner)).ok
    assert await review.service.close_due_batches(NOW + DAY) == 1
    if drained:
        await OutboxDrain(CacheStore(cache.db), cache.state).drain()
        assert await cache.outbox() == 0

    found = await review.service.review_list("b1")

    assert found.open is False
    assert {item.doc_id: item.decision for item in found.items} == {
        "archive": "archive",
        "discard": "discard",
        "keep": "keep",
        "pin": "pin",
        "silent": None,
    }


async def test_review_list_reads_past_a_malformed_outbox_row(cache: Cache, review: Review) -> None:
    """@spec CACHE-35: a malformed row, which the drainer leaves in the outbox for a person,
    neither breaks the list nor counts as a decision."""
    await cache.batch("b1", NOW + DAY)
    await cache.store("a")
    event = {
        "doc_id": "a",
        "batch_id": "b1",
        "from_state": "expiring",
        "to_state": "discarded",
        "channel": "ui",
    }
    async with cache.db.write() as conn:
        for payload in ("not json", json.dumps(event), json.dumps(event | {"ts": "someday"})):
            await conn.execute(
                "INSERT INTO outbox (ts, kind, payload_json) VALUES (?, 'transition', ?)",
                (NOW.isoformat(), payload),
            )
    assert [item.decision for item in (await review.service.review_list()).items] == [None]

    owner: dict[str, Any] = {"decided_by": "owner", "channel": "ui"}
    assert (await review.service.transition("a", Event.KEEP, batch_id="b1", **owner)).ok

    assert [item.decision for item in (await review.service.review_list()).items] == ["keep"]


async def test_review_list_runs_on_the_oldest_supported_sqlite(
    cache: Cache, review: Review
) -> None:
    """@spec PLAT-50: SQLite 3.37 is supported, and it has no ``->`` or ``->>`` (added in 3.38)."""
    await cache.batch("b1", NOW + DAY)
    await cache.store("a")
    statements: list[str] = []
    for db in (cache.db, cache.state.db):
        async with db.read() as first, db.read() as second:  # both pooled readers
            await first.set_trace_callback(statements.append)
            await second.set_trace_callback(statements.append)

    assert len((await review.service.review_list()).items) == 1

    assert any("FROM outbox" in sql for sql in statements)
    assert [sql for sql in statements if "->" in sql] == []
