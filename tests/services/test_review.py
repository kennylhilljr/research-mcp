"""The daily review batch and its close over real databases (LLD-cache-v2 5.6)."""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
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
from research_mcp.services.lifecycle import (
    ArchiveRequest,
    Decision,
    Event,
    LifecycleService,
    ReviewDecisionResult,
    ReviewPorts,
    TrashPorts,
)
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
        self.jobs: list[list[ArchiveRequest]] = []
        self.submit_error: Exception | None = None
        self.service = self.start()

    def start(
        self, *, batch_open_hours: int = 24, submits: bool = True, **ports: Any
    ) -> LifecycleService:
        """A service as after a restart."""
        return LifecycleService(
            self.db,
            clock=self.clock,
            settings=CacheSettings(batch_open_hours=batch_open_hours),
            review=ReviewPorts(self.state, self._emit, self._recheck, **ports),
            trash=TrashPorts(self.data_dir, self.state, self._emit),
            submit_archive=self._submit if submits else None,
        )

    async def _submit(self, requests: Sequence[ArchiveRequest]) -> str:
        """As ``JobService.submit``. The decisions must be committed by now."""
        await anyio.lowlevel.checkpoint()
        assert set(requests) <= set(await self.service.pending_archives())
        if self.submit_error is not None:
            raise self.submit_error
        self.jobs.append(list(requests))
        return f"job-{len(self.jobs)}"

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

    async def open_batch(self, *doc_ids: str) -> str:
        for doc_id in doc_ids:
            await self.store(doc_id)
        batch_id = await self.run()
        assert batch_id is not None
        return batch_id

    async def decide(
        self, batch_id: str, *choices: tuple[str, str], actor: tuple[str, str] = ("agent", "mcp")
    ) -> ReviewDecisionResult:
        return await self.service.decide(
            batch_id,
            [Decision(doc_id=doc_id, choice=choice) for doc_id, choice in choices],
            decided_by=actor[0],
            channel=actor[1],
        )

    async def outbox(self) -> list[dict[str, Any]]:
        """The rows by people, with their kind."""
        rows = await self.sql("SELECT kind, payload_json FROM outbox ORDER BY rowid")
        events = [{"kind": kind, **json.loads(payload)} for kind, payload in rows]
        return [event for event in events if event["decided_by"] != "system"]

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


CHOICES = (("a", "archive"), ("b", "discard"), ("c", "keep"), ("d", "pin"))


@pytest.mark.parametrize("bulk", [True, False])
@pytest.mark.parametrize("actor", [("agent", "mcp"), ("owner", "ui")])
async def test_per_item_and_bulk_decisions_apply_archive_discard_keep_pin(
    review: Review, bulk: bool, actor: tuple[str, str]
) -> None:
    """@spec CACHE-32: the four choices, in one call or in one call per item."""
    batch_id = await review.open_batch("a", "b", "c", "d")
    review.advance(timedelta(hours=1))
    now = review.clock.now()

    calls = [CHOICES] if bulk else [(choice,) for choice in CHOICES]
    results = [await review.decide(batch_id, *call, actor=actor) for call in calls]

    applied = [(i.doc_id, i.choice, i.state, i.job_id) for r in results for i in r.applied]
    assert applied == [
        ("a", "archive", "expiring", "job-1"),
        ("b", "discard", "discarded", None),
        ("c", "keep", "cached", None),
        ("d", "pin", "pinned", None),
    ]
    assert [item for r in results for item in r.refused] == []
    a, b, c, d = [await review.document(doc_id) for doc_id in "abcd"]
    assert {(x.decided_by, x.decided_channel) for x in (a, b, c, d)} == {actor}
    assert (a.state, a.archive_upload_state, a.archived_at) == ("expiring", "pending", None)
    assert b.trash_until == now + 7 * DAY
    assert c.expires_at == now + 120 * DAY
    assert (d.pin_direct, d.expires_at) == (True, None)
    (file,) = await DocumentsRepo(review.db).files("b")
    assert [str(path) for path in (review.data_dir / "trash").rglob("*.pdf")] == [file.storage_path]
    events = [(e["kind"], e["doc_id"], e["to_state"], e["batch_id"]) for e in await review.outbox()]
    assert events == [
        ("decision", "a", "archived", batch_id),
        ("transition", "b", "discarded", batch_id),
        ("transition", "c", "cached", batch_id),
        ("transition", "d", "pinned", batch_id),
    ]

    # The archive takes effect when its job verified the copy.
    ((request,),) = review.jobs
    done = await review.service.transition(
        "a", Event.ARCHIVE_VERIFIED, archive_path="/drive/a.pdf", request_id=request.request_id
    )
    assert (request.doc_id, done.state) == ("a", "archived")
    assert await review.service.pending_archives() == []


async def test_batch_closes_by_clock_and_rejects_late_decisions(review: Review) -> None:
    """@spec CACHE-33, CACHE-34: past ``closes_at`` nothing applies, also before the close."""
    batch_id = await review.open_batch("a", "b")
    review.advance(DAY - timedelta(seconds=1))
    assert len((await review.decide(batch_id, ("b", "keep"))).applied) == 1

    review.advance(timedelta(seconds=1))
    batch = await review.state.review_batch_get(batch_id)
    assert batch is not None
    assert batch.closed_at is None
    with pytest.raises(ToolError) as late:
        await review.decide(batch_id, ("a", "discard"))
    assert late.value.code is ErrorCode.INVALID_ARGUMENT
    assert (await review.document("a")).state == "expiring"

    assert await review.service.close_due_batches(review.clock.now()) == 1
    with pytest.raises(ToolError) as closed:
        await review.decide(batch_id, ("a", "discard"))
    assert closed.value.code is ErrorCode.INVALID_ARGUMENT
    assert (await review.document("a")).state == "kept"
    assert len(review.webhook.posts) == 1  # only the batch notice


@pytest.mark.parametrize(
    "bad",
    [("other", "discard"), ("missing", "keep"), ("a", "keep"), ("b", "delete"), ("b", "")],
)
async def test_one_invalid_decision_rejects_the_whole_call(
    review: Review, bad: tuple[str, str]
) -> None:
    """@spec CACHE-34: outside the batch, repeated or unknown: nothing is applied or sent."""
    await review.store("other", expires_at=NOW + 50 * DAY)
    batch_id = await review.open_batch("a", "b")

    with pytest.raises(ToolError) as raised:
        await review.decide(batch_id, ("a", "discard"), bad)

    assert raised.value.code is ErrorCode.INVALID_ARGUMENT
    assert [(await review.document(d)).state for d in ("a", "b")] == ["expiring"] * 2
    assert (await review.outbox(), review.jobs, len(review.webhook.posts)) == ([], [], 1)


async def test_an_unknown_batch_is_not_found(review: Review) -> None:
    """@spec CACHE-34: an unknown id."""
    with pytest.raises(ToolError) as raised:
        await review.decide("unknown", ("a", "keep"))
    assert raised.value.code is ErrorCode.NOT_FOUND


async def test_items_that_changed_since_the_batch_opened_are_reported_per_item(
    review: Review,
) -> None:
    """@spec CACHE-34: a pinned item and one with an archive request do not stop the others."""
    batch_id = await review.open_batch("a", "b", "c")
    assert (await review.service.set_pin(["a"], True, decided_by="owner", channel="ui"))[0].ok
    await review.decide(batch_id, ("b", "archive"))

    result = await review.decide(batch_id, ("a", "discard"), ("b", "discard"), ("c", "keep"))

    assert [(i.doc_id, i.choice, i.state, i.code) for i in result.refused] == [
        ("a", "discard", "pinned", ErrorCode.INVALID_ARGUMENT),
        ("b", "discard", "expiring", ErrorCode.INVALID_ARGUMENT),
    ]
    assert [i.doc_id for i in result.applied] == ["c"]
    assert result.notified_discards == 0
    assert len(review.webhook.posts) == 1


async def test_an_archive_that_cannot_be_submitted_stays_recorded_for_a_retry(
    review: Review,
) -> None:
    """@spec CACHE-32: the result says so, and the close leaves the request alone."""
    batch_id = await review.open_batch("a", "b")
    review.submit_error = RuntimeError("the job service is not running")

    result = await review.decide(batch_id, ("a", "archive"), ("b", "keep"))

    assert [(i.doc_id, i.job_id, i.job_not_submitted) for i in result.applied] == [
        ("a", None, True),
        ("b", None, False),
    ]
    review.advance(DAY)
    await review.service.close_due_batches(review.clock.now())
    review.service = review.start()
    (request,) = await review.service.pending_archives()
    assert (request.doc_id, (await review.document("a")).state) == ("a", "expiring")
    done = await review.service.transition(
        "a", Event.ARCHIVE_VERIFIED, archive_path="/drive/a.pdf", request_id=request.request_id
    )
    assert done.ok
    assert await review.service.pending_archives() == []


async def test_mcp_discards_notify_the_owner_at_once(review: Review) -> None:
    """@spec CACHE-34: at most 10 titles and a count, also in quiet hours, and how to undo."""
    ids = [f"d{i:02}" for i in range(13)]
    batch_id = await review.open_batch(*ids)
    review.advance(timedelta(hours=14))  # 23:00, in quiet hours

    result = await review.decide(batch_id, *((doc_id, "discard") for doc_id in ids[:12]))
    assert result.notified_discards == 12
    # Another call at the same moment has its own notice.
    assert (await review.decide(batch_id, (ids[12], "discard"))).notified_discards == 1

    _, post, second = review.webhook.posts
    assert (post["type"], post["ui_path"]) == ("cache_mcp_discard", "/ui/archive")
    assert post["subject"] == "An agent discarded 12 cached items"
    assert str(post["body"]).splitlines() == [
        "To undo within 7 days, use library with restore.",
        *(f"Title of {doc_id}" for doc_id in ids[:10]),
        "and 2 more",
    ]
    assert second["subject"] == "An agent discarded 1 cached item"


async def test_owner_discards_in_the_ui_send_no_notice(review: Review) -> None:
    """@spec CACHE-34: only channel ``mcp`` notifies."""
    batch_id = await review.open_batch("a")

    result = await review.decide(batch_id, ("a", "discard"), actor=("owner", "ui"))

    assert (result.notified_discards, len(review.webhook.posts)) == (0, 1)


async def test_a_failed_discard_notice_is_not_counted(review: Review) -> None:
    """@spec CACHE-34: the committed decisions are still reported and carried out."""
    batch_id = await review.open_batch("a", "b")
    review.emit_error = OSError("disk full")

    result = await review.decide(batch_id, ("a", "discard"), ("b", "archive"))

    assert [i.state for i in result.applied] == ["discarded", "expiring"]
    assert (result.notified_discards, len(review.jobs)) == (0, 1)


async def test_a_cancelled_caller_does_not_suppress_the_discard_notice(
    review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-34: a cancel after the commit leaves neither notice nor file behind."""
    batch_id = await review.open_batch("a")
    emit = review.notify.emit

    with anyio.CancelScope() as scope:

        async def cancelled(event: HealthEvent) -> object:
            scope.cancel()
            await anyio.lowlevel.checkpoint()
            return await emit(event)

        monkeypatch.setattr(review.notify, "emit", cancelled)
        await review.decide(batch_id, ("a", "discard"))

    assert [post["type"] for post in review.webhook.posts][1:] == ["cache_mcp_discard"]
    assert list((review.data_dir / "trash").rglob("*.pdf")) != []


async def test_library_archive_requests_one_job_and_reports_each_item(review: Review) -> None:
    """@spec CACHE-30: row 10 for cached, pinned and kept; other items are refused."""
    await review.open_batch("expiring")
    await review.store("a", expires_at=NOW + 50 * DAY)
    await review.store("b", state="pinned", expires_at=None)
    await review.store("c", state="kept", expires_at=None, next_ask_at=NOW + DAY)

    results = await review.service.request_archive(["a", "b", "c", "a", "expiring", "missing"])

    assert [(r.id, r.ok, r.state, r.job_id, r.code) for r in results] == [
        ("a", True, "cached", "job-1", None),
        ("b", True, "pinned", "job-1", None),
        ("c", True, "kept", "job-1", None),
        ("expiring", False, "expiring", None, ErrorCode.INVALID_ARGUMENT),
        ("missing", False, None, None, ErrorCode.NOT_FOUND),
    ]
    assert [[r.doc_id for r in job] for job in review.jobs] == [["a", "b", "c"]]
    assert await review.service.pending_archives() == review.jobs[0]
    document = await review.document("a")
    assert (document.decided_by, document.decided_channel) == ("agent", "mcp")


async def test_library_archive_reports_a_job_that_was_not_submitted(review: Review) -> None:
    """@spec CACHE-30: row 10 keeps the request for the hourly retry."""
    await review.store("a", expires_at=NOW + 50 * DAY)
    review.submit_error = RuntimeError("the job service is not running")

    (result,) = await review.service.request_archive(["a"])

    assert (result.ok, result.job_id, result.job_not_submitted) == (True, None, True)
    assert [r.doc_id for r in await review.service.pending_archives()] == ["a"]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("event", [Event.DISCARD, "discard"])
async def test_an_agent_cannot_discard_around_decide(
    review: Review, late: bool, event: Any
) -> None:
    """@spec CACHE-34: neither ``discard`` nor ``transition`` skips the checks and the notice,
    also after the window and before the close job runs."""
    batch_id = await review.open_batch("a")
    if late:
        review.advance(DAY)
    agent = {"decided_by": "agent", "channel": "mcp"}

    (refused,) = await review.service.discard(["a"], **agent)
    every: dict[str, Any] = {
        **agent,
        "batch_id": batch_id,
        "archive_path": "/drive/a.pdf",
        "archive_fallback": True,
        "request_id": "request:1",
        "new": None,
    }
    # A new parameter must be tried here too.
    parameters = inspect.signature(review.service.transition).parameters
    assert set(parameters) == {"doc_id", "event", "conn", *every}
    direct = await review.service.transition("a", event, **every)
    assert not direct.ok
    async with review.db.write() as conn:
        direct = await review.service.transition(
            "a",
            event,
            conn=conn,
            **every,
        )

    assert (refused.ok, refused.code) == (False, ErrorCode.INVALID_ARGUMENT)
    assert (direct.ok, direct.code) == (False, ErrorCode.INVALID_ARGUMENT)
    assert (await review.document("a")).state == "expiring"
    assert (await review.outbox(), list((review.data_dir / "trash").rglob("*.pdf"))) == ([], [])


async def test_a_service_without_a_submitter_still_records_archive_decisions(
    review: Review,
) -> None:
    """@spec CACHE-32: ``decide`` and ``request_archive`` keep the request for a retry."""
    batch_id = await review.open_batch("a", "b")
    await review.store("c", expires_at=NOW + 50 * DAY)
    review.service = review.start(submits=False)

    result = await review.decide(batch_id, ("a", "archive"), ("b", "keep"))
    (requested,) = await review.service.request_archive(["c"])

    assert [(i.doc_id, i.state, i.job_not_submitted) for i in result.applied] == [
        ("a", "expiring", True),
        ("b", "cached", False),
    ]
    assert (requested.ok, requested.job_id, requested.job_not_submitted) == (True, None, True)
    assert [r.doc_id for r in await review.service.pending_archives()] == ["a", "c"]
