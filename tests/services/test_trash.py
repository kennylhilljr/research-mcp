"""Discard, undo and the announced purge over real databases and files (LLD-cache-v2 5.5)."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode
from research_mcp.platform.redact import Redactor
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    Migrator,
    ReviewBatchRow,
    StateStore,
)
from research_mcp.services import lifecycle as lifecycle_module
from research_mcp.services.cache import (
    ChunksRepo,
    DocumentRow,
    DocumentsRepo,
    ExtractionRow,
    FileRow,
)
from research_mcp.services.embeddings import EmbeddingsRepo
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.lifecycle import (
    Decision,
    Event,
    LifecycleService,
    ReviewPorts,
    TrashPorts,
)
from research_mcp.services.notify import NotifyService
from research_mcp.settings import CacheSettings
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.notifier import FakeNotifier

NOW = datetime(2026, 12, 25, 10, tzinfo=UTC)
DAY = timedelta(days=1)
BYTES = b"%PDF-1.7 paper"
SHA = hashlib.sha256(BYTES).hexdigest()
OWNER = {"decided_by": "owner", "channel": "ui"}


async def _rows(db: Database, sql: str, *params: Any) -> list[Any]:
    async with db.read() as conn:
        cursor = await conn.execute(sql, params)
        found = await cursor.fetchall()
        await cursor.close()
    return [tuple(row) for row in found]


class Cache:
    """The service with its databases, its files and the notices it sent."""

    def __init__(self, db: Database, state: Database, data_dir: Path) -> None:
        self.db, self.state = db, StateStore(state)
        self.home = data_dir / "files" / SHA[:2] / f"{SHA}.pdf"
        self.trashed = data_dir / "trash" / SHA[:2] / f"{SHA}.pdf"
        self.clock = FakeClock(NOW)
        self.data_dir = data_dir
        self.events: list[HealthEvent] = []
        self.emit_error: Exception | None = None
        self.notify = NotifyService(
            self.state, self.clock, Redactor(), notifier=FakeNotifier(), zone=UTC
        )
        self.service = self.start()

    def start(self) -> LifecycleService:
        """A service as after a restart."""
        return LifecycleService(
            self.db,
            clock=self.clock,
            settings=CacheSettings(),
            trash=TrashPorts(self.data_dir, self.state, self._emit),
            review=ReviewPorts(self.state, self._emit),
        )

    async def _emit(self, event: HealthEvent) -> object:
        if self.emit_error is not None:
            raise self.emit_error
        self.events.append(event)
        return await self.notify.emit(event)

    async def store(self, doc_id: str, text: str = "", **fields: Any) -> None:
        """A cached document of its own work with ``BYTES`` as its file and two chunks:
        ``shared`` and its own text."""
        self.home.parent.mkdir(parents=True, exist_ok=True)
        self.home.write_bytes(BYTES)
        values = {
            "doc_id": doc_id,
            "work_id": f"work-{doc_id}",
            "kind": "pdf",
            "source": "arxiv",
            "state": "cached",
            "cached_at": NOW,
            "expires_at": NOW + 3 * DAY,
            "fetch_recipe_json": '{"url": "https://arxiv.org/x.pdf"}',
        }
        file = FileRow(
            file_id=f"file-{doc_id}",
            doc_id=doc_id,
            sha256=SHA,
            size_bytes=len(BYTES),
            media_type="application/pdf",
            storage_path=str(self.home),
            fetched_at=NOW,
        )
        extraction = ExtractionRow(
            extraction_id=f"ex-{doc_id}",
            file_id=file.file_id,
            parser="p",
            parser_version="1",
            chunker_version="1",
            extracted_at=NOW,
        )
        texts = ["shared", text or f"only {doc_id}"]
        async with self.db.write() as conn:
            await conn.execute(
                "INSERT INTO works (work_id, work_type, title, title_key, csl_json, created_at, "
                "updated_at) VALUES (?, 'article', ?, 't', '{\"a\": 1}', ?, ?)",
                (f"work-{doc_id}", f"Title\nof {doc_id}", NOW.isoformat(), NOW.isoformat()),
            )
            await DocumentsRepo(self.db).insert(conn, DocumentRow(**(values | fields)), file)
            await ChunksRepo(self.db).replace(
                conn, doc_id, extraction, [{"ord": i, "content": t} for i, t in enumerate(texts)]
            )
            vectors = {hashlib.sha256(t.encode()).hexdigest(): b"\0" * 4 for t in texts}
            await EmbeddingsRepo(self.db).add(conn, vectors, "m", now=NOW)

    async def document(self, doc_id: str) -> DocumentRow:
        found = await DocumentsRepo(self.db).get(doc_id)
        assert found is not None
        return found

    async def path(self, doc_id: str) -> str | None:
        (file,) = await DocumentsRepo(self.db).files(doc_id)
        return file.storage_path

    async def count(self, table: str) -> int:
        return int((await _rows(self.db, f"SELECT count(*) FROM {table}"))[0][0])  # noqa: S608

    async def matches(self, word: str) -> int:
        found = await _rows(self.db, "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?", word)
        return len(found)

    async def discard(self, *doc_ids: str) -> None:
        results = await self.service.discard(list(doc_ids), **OWNER)
        assert all(r.ok and r.state == "discarded" for r in results)

    async def daily(self) -> int:
        """The two jobs of 10:00."""
        await self.service.trash_purge_notice(self.clock.now())
        return await self.service.trash_purge(self.clock.now())

    def advance(self, period: timedelta) -> None:
        self.clock.advance(period.total_seconds())


@pytest.fixture
async def cache(tmp_path: Path) -> AsyncIterator[Cache]:
    db, state = Database(tmp_path / "cache.db"), Database(tmp_path / "state.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    await state.open(Migrator(STATE_MIGRATIONS))
    yield Cache(db, state, tmp_path / "data")
    await db.close()
    await state.close()


async def test_discard_keeps_metadata_undo_restores_notice_before_purge_shared_file_survives(
    cache: Cache,
) -> None:
    """@spec CACHE-36: the life of two discards of one file, one undone and one purged."""
    await cache.store("a", text="zebra")
    await cache.store("b")

    # A live document shares the file, so the discard leaves it in place.
    await cache.discard("a")
    assert (cache.home.exists(), cache.trashed.exists()) == (True, False)
    assert await cache.path("a") == str(cache.home)
    # The last live document takes it to the trash; the text waits for the purge.
    await cache.discard("b")
    assert (cache.home.exists(), cache.trashed.read_bytes()) == (False, BYTES)
    assert await cache.path("a") == await cache.path("b") == str(cache.trashed)
    assert (await cache.count("chunks"), await cache.count("embeddings")) == (4, 3)

    cache.advance(DAY)
    (undone,) = await cache.service.undo_discard(["b"], **OWNER)
    assert (undone.ok, undone.state) == (True, "cached")
    assert (await cache.document("b")).expires_at == cache.clock.now() + 120 * DAY
    assert (cache.home.read_bytes(), cache.trashed.exists()) == (BYTES, False)
    assert await cache.path("b") == str(cache.home)

    cache.advance(4 * DAY)  # the trash of "a" ends in 48 hours
    assert (await cache.daily(), cache.events) == (0, [])
    cache.advance(DAY)
    assert await cache.daily() == 0
    (event,) = cache.events
    assert (event.kind, event.ui_path) == ("cache_trash_purge_notice", "/ui/archive")
    assert event.body == "Title of a (undo until 2027-01-01 10:00 UTC)"
    cache.advance(DAY)
    assert await cache.daily() == 1
    assert len(cache.events) == 1

    purged = await cache.document("a")
    assert (purged.state, purged.purged_at) == ("discarded", cache.clock.now())
    assert purged.fetch_recipe_json == '{"url": "https://arxiv.org/x.pdf"}'
    assert await _rows(cache.db, "SELECT csl_json FROM works WHERE work_id = 'work-a'") == [
        ('{"a": 1}',)
    ]
    assert await cache.path("a") is None
    assert (await cache.matches("zebra"), await cache.matches("shared")) == (0, 1)
    # The vector of the shared text stays, because a chunk of "b" uses it.
    assert (await cache.count("chunks"), await cache.count("embeddings")) == (2, 2)
    assert (cache.home.read_bytes(), await cache.path("b")) == (BYTES, str(cache.home))
    (late,) = await cache.service.undo_discard(["a"], **OWNER)
    assert (late.ok, late.code) == (False, ErrorCode.INVALID_ARGUMENT)


async def test_last_purge_removes_the_file(cache: Cache) -> None:
    """@spec CACHE-36: another discard still in its trash period keeps the file."""
    await cache.store("a")
    await cache.store("b")
    await cache.discard("a")
    cache.advance(2 * DAY)
    await cache.discard("b")

    cache.advance(4 * DAY)
    assert await cache.daily() == 0
    cache.advance(DAY)
    assert await cache.daily() == 1
    assert cache.trashed.exists()
    assert (await cache.document("b")).purged_at is None
    cache.advance(DAY)
    assert await cache.daily() == 0
    cache.advance(DAY)
    assert await cache.daily() == 1
    assert not cache.trashed.exists()
    assert not cache.home.exists()
    assert (await cache.count("embeddings"), await cache.count("files")) == (0, 2)


async def test_missed_notice_is_sent_and_the_purge_waits(cache: Cache) -> None:
    """@spec CACHE-36: after a long sleep the item is announced first and purged a day later,
    also when both jobs catch up together or the notice cannot be sent."""
    await cache.store("a")
    await cache.discard("a")
    cache.advance(20 * DAY)

    cache.emit_error = RuntimeError("no channel")
    with pytest.raises(RuntimeError, match="no channel"):
        await cache.service.trash_purge(cache.clock.now())
    cache.emit_error = None
    assert await cache.service.trash_purge(cache.clock.now()) == 0
    assert "undo period over" in cache.events[0].body
    cache.service = cache.start()
    cache.advance(timedelta(minutes=1))
    assert await cache.daily() == 0
    assert cache.trashed.exists()

    cache.advance(DAY)
    assert await cache.daily() == 1
    assert not cache.trashed.exists()
    assert len(cache.events) == 1


async def test_a_new_discard_needs_a_new_notice(cache: Cache) -> None:
    """@spec CACHE-36: the notice of a discard that was undone does not count for the next."""
    await cache.store("a")
    await cache.discard("a")
    cache.advance(6 * DAY)
    await cache.daily()
    await cache.service.undo_discard(["a"], **OWNER)
    await cache.discard("a")
    cache.advance(8 * DAY)

    assert await cache.service.trash_purge(cache.clock.now()) == 0
    assert [e.kind for e in cache.events] == ["cache_trash_purge_notice"] * 2
    # Both were stored: the second is not taken for a repeat of the first.
    assert len(await cache.state.notification_list()) == 2


async def test_undo_drops_the_trash_copy_of_a_file_fetched_again(cache: Cache) -> None:
    """@spec CACHE-36: the same bytes came back to files/ through a later fetch."""
    await cache.store("a")
    await cache.discard("a")
    await cache.store("b")
    assert (cache.home.exists(), cache.trashed.exists()) == (True, True)

    (undone,) = await cache.service.undo_discard(["a"], **OWNER)

    assert undone.ok
    assert (cache.home.exists(), cache.trashed.exists()) == (True, False)
    assert await cache.path("a") == str(cache.home)


async def test_purge_drops_the_trash_copy_of_a_live_file(cache: Cache) -> None:
    """@spec CACHE-36: the live copy in files/ survives and the trash is emptied."""
    await cache.store("a")
    await cache.discard("a")
    await cache.store("b")
    cache.advance(6 * DAY)
    await cache.daily()
    cache.advance(DAY)

    assert await cache.daily() == 1
    assert (cache.home.exists(), cache.trashed.exists()) == (True, False)


async def test_only_a_recorded_decision_is_purged(cache: Cache) -> None:
    """@spec CACHE-36: no live document and no discard without a decision is purged."""
    trash = {"state": "discarded", "discarded_at": NOW - 9 * DAY, "trash_until": NOW - 2 * DAY}
    await cache.store("a", **trash)
    await cache.store("b", **trash, decided_by="system", decided_channel="system")
    await cache.store("c", expires_at=NOW - 9 * DAY, **{"decided_by": "owner"})
    for _ in range(2):
        assert await cache.daily() == 0
        cache.advance(DAY)
    assert cache.events == []
    assert await cache.count("chunks") == 6
    assert cache.home.exists()


async def test_agent_discards_only_in_a_review(cache: Cache) -> None:
    """@spec CACHE-36: a refused discard leaves the file; one in the batch moves it."""
    agent = {"decided_by": "agent", "channel": "mcp"}
    await cache.store("a", state="expiring", review_batch_id="b1")

    refused, missing = await cache.service.discard(["a", "nope"], **agent)
    assert (refused.ok, refused.state, missing.code) == (False, "expiring", ErrorCode.NOT_FOUND)
    assert cache.home.exists()

    await cache.state.review_batch_insert(
        ReviewBatchRow(batch_id="b1", created_at=NOW, closes_at=NOW + DAY, item_count=1)
    )
    result = await cache.service.decide("b1", [Decision(doc_id="a", choice="discard")], **agent)
    assert ([i.state for i in result.applied], cache.home.exists(), cache.trashed.exists()) == (
        ["discarded"],
        False,
        True,
    )


async def _crash(*args: object) -> None:
    raise RuntimeError("crash")


@pytest.fixture
def crash_after_rename(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Stops the next file move after it changed the disk and before its rows commit."""
    real = lifecycle_module._keep_one

    def stop(keep: Path, other: Path) -> bool:
        monkeypatch.setattr(lifecycle_module, "_keep_one", real)
        real(keep, other)
        raise RuntimeError("crash")

    return lambda: monkeypatch.setattr(lifecycle_module, "_keep_one", stop)


@pytest.mark.parametrize("crashes", [("discard",), ("purge",), ("discard", "purge")])
async def test_crash_between_commit_and_file_removal(
    cache: Cache, monkeypatch: pytest.MonkeyPatch, crashes: tuple[str, ...]
) -> None:
    """@spec CACHE-36: the decision and the purge stand after a crash, and a later run removes
    the file, also one that never reached the trash."""
    await cache.store("a")
    if "discard" in crashes:
        with monkeypatch.context() as patch:
            patch.setattr(cache.service, "settle_file", _crash)
            with pytest.raises(RuntimeError, match="crash"):
                await cache.discard("a")
        assert (await cache.document("a")).state == "discarded"
        assert cache.home.exists()
    else:
        await cache.discard("a")
    cache.advance(6 * DAY)
    if crashes == ("discard", "purge"):
        await cache.service.trash_purge_notice(cache.clock.now())  # the file stays in files/
    else:
        await cache.daily()
    cache.advance(DAY)
    if "purge" in crashes:
        with monkeypatch.context() as patch:
            patch.setattr(cache.service, "settle_file", _crash)
            with pytest.raises(RuntimeError, match="crash"):
                await cache.daily()
        assert (await cache.document("a")).purged_at == cache.clock.now()
        assert await cache.count("chunks") == 0
        assert cache.home.exists() == ("discard" in crashes)
        assert cache.trashed.exists() != cache.home.exists()
        cache.service = cache.start()

    assert await cache.daily() == (0 if "purge" in crashes else 1)
    assert not cache.trashed.exists()
    assert not cache.home.exists()
    assert await cache.path("a") is None


async def test_undo_interrupted_after_the_rename(
    cache: Cache, crash_after_rename: Callable[[], None]
) -> None:
    """@spec CACHE-36: the discard still stands, its file is found again and undo works."""
    await cache.store("a")
    await cache.discard("a")
    crash_after_rename()
    with pytest.raises(RuntimeError, match="crash"):
        await cache.service.undo_discard(["a"], **OWNER)
    assert (await cache.document("a")).state == "discarded"
    assert cache.home.exists()

    cache.service = cache.start()
    await cache.daily()
    assert (cache.home.exists(), cache.trashed.exists()) == (False, True)
    (undone,) = await cache.service.undo_discard(["a"], **OWNER)
    assert undone.ok
    assert (cache.home.read_bytes(), await cache.path("a")) == (BYTES, str(cache.home))


async def test_a_stale_trash_path_of_a_live_document_is_repaired(
    cache: Cache, crash_after_rename: Callable[[], None]
) -> None:
    """@spec CACHE-36: a live row that still names the trash, with the file already home."""
    await cache.store("a")
    await cache.discard("a")
    await cache.service.transition("a", Event.RESTORE, **OWNER)
    crash_after_rename()
    with pytest.raises(RuntimeError, match="crash"):
        await cache.daily()
    assert (cache.home.exists(), cache.trashed.exists()) == (True, False)
    assert await cache.path("a") == str(cache.trashed)

    await cache.daily()
    assert await cache.path("a") == str(cache.home)
    assert cache.home.read_bytes() == BYTES


async def test_undo_without_a_copy_is_not_reported_as_done(cache: Cache) -> None:
    """@spec CACHE-36: the document stays discarded, and the undo works once a copy is back."""
    await cache.store("a")
    await cache.discard("a")
    cache.trashed.unlink()
    before = await cache.document("a")
    events = await cache.count("outbox")

    (failed,) = await cache.service.undo_discard(["a"], **OWNER)

    assert (failed.ok, failed.state, failed.code) == (False, "discarded", ErrorCode.NOT_FOUND)
    assert (await cache.document("a"), await cache.count("outbox")) == (before, events)
    cache.trashed.write_bytes(BYTES)
    (undone,) = await cache.service.undo_discard(["a"], **OWNER)
    assert (undone.ok, cache.home.exists()) == (True, True)


async def test_undo_that_cannot_move_the_file_can_be_repeated(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-36: a failed rename fails its own item only."""

    def refuse(src: Path, dst: Path) -> None:
        raise PermissionError("no")

    await cache.store("a")
    await cache.discard("a")
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle_module.os, "replace", refuse)
        failed, missing = await cache.service.undo_discard(["a", "nope"], **OWNER)
    assert (failed.ok, failed.state, failed.code) == (False, "discarded", ErrorCode.INTERNAL)
    assert missing.code == ErrorCode.NOT_FOUND
    assert missing.state is None
    assert cache.trashed.exists()

    (undone,) = await cache.service.undo_discard(["a"], **OWNER)
    assert (undone.ok, cache.home.exists()) == (True, True)


async def test_direct_purge_needs_the_decision_and_the_notice(cache: Cache) -> None:
    """@spec CACHE-36: the transition itself refuses an unannounced purge, and an allowed one
    deletes the text with it and leaves the file to the next run."""
    await cache.store("a")
    await cache.store(
        "b", state="discarded", discarded_at=NOW, trash_until=NOW + DAY, decided_by="system"
    )
    await cache.discard("a")
    cache.advance(8 * DAY)
    before = await cache.document("a")
    unwired = LifecycleService(cache.db, clock=cache.clock, settings=CacheSettings())
    for service in (cache.service, unwired):
        for doc_id in ("a", "b"):
            refused = await service.transition(doc_id, Event.PURGE)
            assert (refused.ok, refused.code) == (False, ErrorCode.INVALID_ARGUMENT)
    assert await cache.document("a") == before
    assert await cache.daily() == 0
    assert not (await cache.service.transition("a", Event.PURGE)).ok  # announced just now
    assert (cache.trashed.exists(), await cache.count("chunks")) == (True, 4)

    cache.advance(DAY)
    assert (await cache.service.transition("a", Event.PURGE)).ok
    assert await cache.count("chunks") == 2
    await cache.daily()
    assert await cache.path("a") is None
    assert cache.trashed.exists()  # "b" was never decided on


@pytest.mark.parametrize("wired", [True, False])
@pytest.mark.parametrize("decided", [("system", "system"), ("owner", "ui"), (None, None)])
async def test_direct_purge_without_a_stored_path_is_refused(
    cache: Cache, wired: bool, decided: tuple[str | None, str | None]
) -> None:
    """@spec CACHE-36: a purge without a decision or a notice deletes no text either."""
    decided_by, channel = decided
    await cache.store(
        "a",
        state="discarded",
        discarded_at=NOW - 9 * DAY,
        trash_until=NOW - DAY,
        decided_by=decided_by,
        decided_channel=channel,
    )
    async with cache.db.write() as conn:
        await conn.execute("UPDATE files SET storage_path = NULL")
    before = await cache.document("a")
    service = cache.service
    if not wired:
        service = LifecycleService(cache.db, clock=cache.clock, settings=CacheSettings())

    refused = await service.transition("a", Event.PURGE)

    assert (refused.ok, refused.code) == (False, ErrorCode.INVALID_ARGUMENT)
    assert await cache.document("a") == before
    counts = [await cache.count(t) for t in ("chunks", "extractions", "embeddings", "outbox")]
    assert counts == [2, 1, 2, 0]


async def test_undo_without_a_recorded_path_is_not_reported_as_done(cache: Cache) -> None:
    """@spec CACHE-36: no stored path means that no copy is known to restore."""
    await cache.store("a")
    await cache.discard("a")
    cache.trashed.unlink()
    async with cache.db.write() as conn:
        await conn.execute("UPDATE files SET storage_path = NULL")
    before = await cache.document("a")

    for _ in range(2):  # the undo stays possible
        (failed,) = await cache.service.undo_discard(["a"], **OWNER)
        assert (failed.ok, failed.state, failed.code) == (
            False,
            "discarded",
            ErrorCode.NOT_FOUND,
        )
    assert await cache.document("a") == before


async def test_one_hash_under_two_names_is_settled_name_by_name(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-36: removing <hash>.bin keeps the record of <hash>.pdf, so a crash between
    the two leaves no file behind."""
    await cache.store("a")
    await cache.store("b")
    home, trashed = cache.home.with_suffix(".bin"), cache.trashed.with_suffix(".bin")
    home.write_bytes(BYTES)
    async with cache.db.write() as conn:
        await conn.execute("UPDATE files SET storage_path = ? WHERE doc_id = 'b'", (str(home),))
    await cache.discard("a", "b")
    await cache.service.trash_purge(NOW)
    assert (await cache.path("a"), await cache.path("b")) == (str(cache.trashed), str(trashed))
    assert (cache.trashed.exists(), trashed.exists()) == (True, True)
    cache.advance(6 * DAY)
    await cache.daily()
    cache.advance(DAY)

    settle = cache.service.settle_file
    settled: list[str] = []

    async def crash_on_the_second(name: str) -> bool:
        if settled:
            raise RuntimeError("crash")
        settled.append(name)
        return await settle(name)

    monkeypatch.setattr(cache.service, "settle_file", crash_on_the_second)
    with pytest.raises(RuntimeError, match="crash"):
        await cache.daily()
    assert settled == [trashed.name]
    assert (cache.trashed.exists(), trashed.exists()) == (True, False)
    assert (await cache.path("a"), await cache.path("b")) == (str(cache.trashed), None)

    cache.service = cache.start()
    await cache.daily()
    assert not cache.trashed.exists()
    assert await cache.path("a") is None


@pytest.mark.parametrize("other", ["discarded", "live"])
@pytest.mark.parametrize("first", ["purged", "archived"])
async def test_a_file_kept_for_another_name_is_removed_with_the_last_use(
    cache: Cache, monkeypatch: pytest.MonkeyPatch, first: str, other: str
) -> None:
    """@spec CACHE-36: <hash>.pdf of a finished document stays while the document of <hash>.bin
    needs the bytes. The finished document records no path any more, and the last purge of the
    hash still removes the file, also after a restart and a removal that failed."""
    await cache.store("a")
    await cache.store("b")
    home, trashed = cache.home.with_suffix(".bin"), cache.trashed.with_suffix(".bin")
    home.write_bytes(BYTES)
    async with cache.db.write() as conn:
        await conn.execute("UPDATE files SET storage_path = ? WHERE doc_id = 'b'", (str(home),))
    if first == "purged":
        await cache.discard("a")
        cache.advance(2 * DAY)
    else:
        asked = await cache.service.transition("a", Event.ARCHIVE, **OWNER)
        verified = await cache.service.transition(
            "a", Event.ARCHIVE_VERIFIED, archive_path="/archive/a", request_id=asked.request_id
        )
        assert verified.ok
        assert await cache.service.settle_file(cache.home.name)
    if other == "discarded":
        await cache.discard("b")
    cache.advance(4 * DAY)
    await cache.daily()
    cache.advance(DAY)
    assert await cache.daily() == (1 if first == "purged" else 0)
    # It stays where it was when "a" was done with it: in files/ while "b" was live.
    kept = cache.trashed if (first, other) == ("purged", "discarded") else cache.home
    assert kept.read_bytes() == BYTES
    assert await cache.path("a") is None
    if first == "purged":
        assert (await cache.document("a")).purged_at == cache.clock.now()

    cache.service = cache.start()
    if other == "live":
        await cache.discard("b")
        cache.advance(5 * DAY)

    def refuse(*paths: Path) -> None:
        raise PermissionError("no")

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle_module, "_remove", refuse)
        for _ in range(3):
            await cache.daily()
            cache.advance(DAY)
    assert (await cache.document("b")).purged_at is not None
    assert kept.exists()

    cache.service = cache.start()
    await cache.daily()
    assert not any(path.exists() for path in (cache.home, cache.trashed, home, trashed))
    assert (await cache.path("a"), await cache.path("b")) == (None, None)


async def _before_the_last_purge(cache: Cache) -> None:
    """<hash>.pdf of the purged "a" stays in the trash, and the next daily run purges "b" with
    <hash>.bin, the last document of the hash."""
    await cache.store("a")
    await cache.store("b")
    home = cache.home.with_suffix(".bin")
    home.write_bytes(BYTES)
    async with cache.db.write() as conn:
        await conn.execute("UPDATE files SET storage_path = ? WHERE doc_id = 'b'", (str(home),))
    await cache.discard("a")
    cache.advance(2 * DAY)
    await cache.discard("b")
    cache.advance(4 * DAY)
    for purged in (0, 1, 0):
        assert await cache.daily() == purged
        cache.advance(DAY)
    assert (cache.trashed.exists(), await cache.path("a")) == (True, None)


async def test_last_purge_is_repeated_when_the_trash_cannot_be_read(cache: Cache) -> None:
    """@spec CACHE-36: no access to the folder is not taken for a folder without files."""
    await _before_the_last_purge(cache)
    trashed = cache.trashed.with_suffix(".bin")
    shard = cache.trashed.parent
    shard.chmod(0)
    try:
        assert await cache.daily() == 1
    finally:
        shard.chmod(0o700)
    assert (cache.trashed.exists(), trashed.exists()) == (True, True)
    assert await cache.path("b") == str(trashed)

    cache.service = cache.start()
    await cache.daily()
    assert (cache.trashed.exists(), trashed.exists()) == (False, False)
    assert await cache.path("b") is None


async def test_last_purge_leaves_files_that_only_look_like_a_copy(cache: Cache) -> None:
    """@spec CACHE-36: a file that shares the hash prefix goes only when it has a name that the
    downloader gives and the bytes of the hash."""
    await _before_the_last_purge(cache)
    others = {
        cache.trashed.with_name(f"{SHA}.pdf.bak"): b"notes",
        cache.trashed.with_name(f"{SHA}.txt"): BYTES,
        cache.trashed.with_suffix(".html"): b"<p>other bytes",
        cache.home.with_name(f"{SHA}.pdf.bak"): BYTES,
    }
    for path, content in others.items():
        path.write_bytes(content)

    assert await cache.daily() == 1

    assert {path: path.read_bytes() for path in others if path.exists()} == others
    assert not cache.trashed.exists()
    assert not cache.trashed.with_suffix(".bin").exists()
    assert await cache.path("b") is None


async def test_purge_leaves_unknown_files_in_the_trash(cache: Cache) -> None:
    """@spec CACHE-36: a file that no document ever had was never decided on."""
    unknown = cache.trashed.with_name(f"{'0' * 64}.pdf")
    orphan = cache.data_dir / "trash" / "orphans" / "2026-12-01" / f"{SHA}.pdf"
    for path in (unknown, orphan):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    assert await cache.daily() == 0
    assert unknown.exists()
    assert orphan.exists()


async def test_a_file_that_cannot_be_moved_does_not_undo_the_decision(cache: Cache) -> None:
    """@spec CACHE-36: the discard stands and the file waits for the purge."""
    await cache.store("a")
    blocker = cache.data_dir / "trash"
    blocker.write_bytes(b"in the way")

    await cache.discard("a")

    assert cache.home.exists()
    assert await cache.path("a") == str(cache.home)
    blocker.unlink()
    await cache.daily()
    assert (cache.home.exists(), cache.trashed.exists()) == (False, True)
