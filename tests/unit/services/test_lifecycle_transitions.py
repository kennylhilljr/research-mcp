"""The lifecycle transition table of LLD-cache-v2 5.5 against the real ``cache.db`` schema."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from research_mcp.core.errors import ErrorCode
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    Migrator,
    StateStore,
)
from research_mcp.services.cache import DocumentRow, DocumentsRepo, FileRow
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.lifecycle import Event, LifecycleService, TrashPorts
from research_mcp.settings import CacheSettings
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)
DAY = timedelta(days=1)
# Not the defaults, so a period written into the code shows up.
SETTINGS = CacheSettings(retention_days=100, review_lead_days=5, reask_days=9, trash_days=11)
RETENTION, LEAD, REASK, TRASH = 100 * DAY, 5 * DAY, 9 * DAY, 11 * DAY
OWNER = ("owner", "ui")
AGENT = ("agent", "mcp")
SYSTEM = ("system", "system")
WORK = "work-1"


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    async with database.write() as conn:
        await conn.execute(
            "INSERT INTO works (work_id, work_type, title, title_key, csl_json, created_at, "
            "updated_at) VALUES (?, 'article', 't', 't', '{}', ?, ?)",
            (WORK, NOW.isoformat(), NOW.isoformat()),
        )
    yield database
    await database.close()


class Collections:
    """The injected pinning-collection check."""

    def __init__(self) -> None:
        self.held: set[str] = set()

    async def __call__(self, conn: aiosqlite.Connection, work_id: str) -> bool:
        assert conn.in_transaction
        return work_id in self.held


@pytest.fixture
def collections() -> Collections:
    return Collections()


@pytest.fixture
async def state(tmp_path: Path) -> AsyncIterator[StateStore]:
    database = Database(tmp_path / "state.db")
    await database.open(Migrator(STATE_MIGRATIONS))
    yield StateStore(database)
    await database.close()


async def _sent(event: HealthEvent) -> None:
    """The emitter of the purge notice."""


@pytest.fixture
def service(
    db: Database, collections: Collections, state: StateStore, tmp_path: Path
) -> LifecycleService:
    return LifecycleService(
        db,
        clock=FakeClock(NOW),
        settings=SETTINGS,
        pinned_by=collections,
        trash=TrashPorts(tmp_path, state, _sent),
    )


def _document(doc_id: str = "doc-1", **fields: Any) -> DocumentRow:
    values: dict[str, Any] = {
        "doc_id": doc_id,
        "work_id": WORK,
        "kind": "pdf",
        "source": "arxiv",
        "state": "cached",
        "cached_at": NOW - DAY,
        "expires_at": NOW + 50 * DAY,
        "fetch_recipe_json": "{}",
        **fields,
    }
    return DocumentRow(**values)


def _file(doc_id: str = "doc-1") -> FileRow:
    return FileRow(
        file_id=f"file-{doc_id}",
        doc_id=doc_id,
        sha256="a" * 64,
        size_bytes=1,
        media_type="application/pdf",
        fetched_at=NOW,
    )


async def _store(db: Database, **fields: Any) -> None:
    document = _document(**fields)
    async with db.write() as conn:
        await DocumentsRepo(db).insert(conn, document, _file(document.doc_id))


async def _get(db: Database, doc_id: str = "doc-1") -> DocumentRow:
    found = await DocumentsRepo(db).get(doc_id)
    assert found is not None
    return found


async def _outbox(db: Database) -> list[tuple[str, dict[str, Any]]]:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT kind, payload_json FROM outbox ORDER BY outbox_id")
        rows = await cursor.fetchall()
    return [(kind, json.loads(payload)) for kind, payload in rows]


@dataclass
class Row:
    event: Event
    start: dict[str, Any] | None
    to: str
    expected: dict[str, Any]
    actor: tuple[str, str] | None = None
    decided: tuple[str, str] = SYSTEM
    args: dict[str, Any] = field(default_factory=dict)


def _expiring(**fields: Any) -> dict[str, Any]:
    return {
        "state": "expiring",
        "review_batch_id": "b1",
        "decided_by": "system",
        "decided_channel": "system",
        **fields,
    }


def _discarded(**fields: Any) -> dict[str, Any]:
    return {
        "state": "discarded",
        "expires_at": None,
        "discarded_at": NOW - DAY,
        "trash_until": NOW + DAY,
        **fields,
    }


def _requested(actor: tuple[str, str] = OWNER, **fields: Any) -> dict[str, Any]:
    """The columns of a document with a pending archive request by ``actor``."""
    decided_by, channel = actor
    return {
        "archive_upload_state": "pending",
        "archive_path": REQUEST,
        "decided_by": decided_by,
        "decided_channel": channel,
        **fields,
    }


REVIEWED = {"batch_id": "b1"}
REQUEST = "request:1"
PINNED = {"state": "pinned", "expires_at": None, "pinned_at": NOW - DAY}
TRASHED = {"expires_at": None, "discarded_at": NOW, "trash_until": NOW + TRASH}
PINNED_NOW = {"expires_at": None, "pinned_at": NOW}

# One case per row of LLD-cache-v2 5.5. Rows 4 and 10 are the request and then the verification.
ROWS = [
    Row(Event.FETCH, None, "cached", {"expires_at": NOW - DAY + RETENTION}, AGENT, AGENT),
    Row(
        Event.REVIEW_DUE,
        {"expires_at": NOW + LEAD},
        "expiring",
        {"review_batch_id": "b2", "reask_count": 0},
        args={"batch_id": "b2"},
    ),
    Row(
        Event.REVIEW_DUE,
        {"state": "kept", "next_ask_at": NOW, "reask_count": 1},
        "expiring",
        {"review_batch_id": "b2", "reask_count": 2, "next_ask_at": None},
        args={"batch_id": "b2"},
    ),
    Row(
        Event.ARCHIVE_VERIFIED,
        _expiring(**_requested(AGENT)),
        "archived",
        {"archived_at": NOW, "archive_path": "/drive/a.pdf", "expires_at": None},
        decided=AGENT,
        args={"archive_path": "/drive/a.pdf", "request_id": REQUEST},
    ),
    Row(
        Event.DISCARD,
        _expiring(),
        "discarded",
        TRASHED,
        AGENT,
        AGENT,
        REVIEWED,
    ),
    Row(Event.DISCARD, PINNED | {"pin_direct": True}, "discarded", TRASHED, OWNER, OWNER),
    Row(Event.KEEP, _expiring(), "cached", {"expires_at": NOW + RETENTION}, OWNER, OWNER, REVIEWED),
    Row(
        Event.PIN, _expiring(), "pinned", PINNED_NOW | {"pin_direct": True}, AGENT, AGENT, REVIEWED
    ),
    Row(
        Event.BATCH_CLOSE,
        _expiring(),
        "kept",
        {"next_ask_at": NOW + REASK},
        args={"batch_id": "b1"},
    ),
    Row(
        Event.ARCHIVE_VERIFIED,
        _requested(OWNER, state="kept"),
        "archived",
        {"archived_at": NOW, "archive_path": "/drive/a.pdf", "expires_at": None},
        decided=OWNER,
        args={"archive_path": "/drive/a.pdf", "request_id": REQUEST},
    ),
    Row(
        Event.RESTORE,
        _discarded(),
        "cached",
        {"expires_at": NOW + RETENTION, "discarded_at": None, "trash_until": None},
        OWNER,
        OWNER,
    ),
    Row(Event.PIN, {"state": "kept"}, "pinned", PINNED_NOW | {"pin_direct": True}, OWNER, OWNER),
    Row(
        Event.UNPIN,
        PINNED | {"pin_direct": True},
        "cached",
        {"pin_direct": False, "pinned_at": None, "expires_at": NOW + RETENTION},
        AGENT,
        AGENT,
    ),
    Row(Event.COLLECTION_ADD, {}, "pinned", PINNED_NOW | {"pin_direct": False}),
    Row(Event.COLLECTION_REMOVE, PINNED, "cached", {"expires_at": NOW + RETENTION}),
    Row(
        Event.PURGE,
        _discarded(trash_until=NOW, decided_by="owner", decided_channel="ui"),
        "discarded",
        {"purged_at": NOW},
        decided=("system", "purge"),
    ),
]


@pytest.mark.parametrize("row", ROWS, ids=[f"row{n:02}" for n in range(1, 17)])
async def test_lifecycle_transition_row(db: Database, service: LifecycleService, row: Row) -> None:
    """@spec CACHE-30: each row of the transition table, its columns and its outbox row."""
    args = dict(row.args)
    if row.start is None:
        args["new"] = (_document(), _file())
    else:
        await _store(db, **row.start)
    if row.event is Event.PURGE:  # needs a recorded decision and the notice of an earlier day
        assert await service.trash_purge_notice(NOW - DAY) == 1
    if row.actor:
        args["decided_by"], args["channel"] = row.actor

    # An agent discards only through ``decide``, which applies the row with ``_transition``.
    agent_discard = row.event is Event.DISCARD and row.actor == AGENT
    apply = service._transition if agent_discard else service.transition
    result = await apply("doc-1", row.event, **args)

    before = "(none)" if row.start is None else row.start.get("state", "cached")
    assert (result.ok, result.from_state, result.state) == (True, before, row.to)
    document = await _get(db)
    assert document.state == row.to
    assert (document.decided_by, document.decided_channel) == row.decided
    assert {name: getattr(document, name) for name in row.expected} == row.expected
    ((kind, payload),) = await _outbox(db)
    assert kind == "transition"
    assert (payload["from_state"], payload["to_state"]) == (before, row.to)
    assert (payload["decided_by"], payload["channel"]) == row.decided
    assert payload["ts"] == NOW.isoformat()


ILLEGAL: dict[str, tuple[dict[str, Any], Event, dict[str, Any]]] = {
    "review-not-due": ({"expires_at": NOW + LEAD + DAY}, Event.REVIEW_DUE, {"batch_id": "b"}),
    "reask-not-due": (
        {"state": "kept", "next_ask_at": NOW + DAY},
        Event.REVIEW_DUE,
        {"batch_id": "b"},
    ),
    "review-pinned": (PINNED, Event.REVIEW_DUE, {"batch_id": "b"}),
    "keep-cached": ({}, Event.KEEP, REVIEWED),
    "keep-other-batch": (_expiring(), Event.KEEP, {"batch_id": "b0"}),
    "close-other-batch": (_expiring(), Event.BATCH_CLOSE, {"batch_id": "b0"}),
    "close-after-archive-request": (
        _expiring(**_requested()),
        Event.BATCH_CLOSE,
        REVIEWED,
    ),
    "discard-after-archive-request": (
        _expiring(**_requested()),
        Event.DISCARD,
        REVIEWED,
    ),
    "pin-after-archive-request": (_expiring(**_requested()), Event.PIN, {}),
    "archive-requested-twice": (_requested(), Event.ARCHIVE, {}),
    "review-after-archive-request": (
        _requested(expires_at=NOW),
        Event.REVIEW_DUE,
        {"batch_id": "b"},
    ),
    "collection-add-after-review-archive": (
        _expiring(**_requested()),
        Event.COLLECTION_ADD,
        {},
    ),
    "collection-add-after-library-archive": (_requested(), Event.COLLECTION_ADD, {}),
    "collection-remove-after-archive-request": (
        PINNED | _requested(),
        Event.COLLECTION_REMOVE,
        {},
    ),
    "discard-expiring-outside-review": (_expiring(), Event.DISCARD, {}),
    "archive-expiring-outside-review": (_expiring(), Event.ARCHIVE, {}),
    "review-discard-of-cached": ({}, Event.DISCARD, REVIEWED),
    "verify-cached-unrequested": (
        {"decided_by": "owner", "decided_channel": "ui"},
        Event.ARCHIVE_VERIFIED,
        {"archive_path": "/a", "request_id": REQUEST},
    ),
    "verify-other-request": (
        _requested(),
        Event.ARCHIVE_VERIFIED,
        {"archive_path": "/a", "request_id": "request:0"},
    ),
    "verify-expiring-unrequested": (
        _expiring(),
        Event.ARCHIVE_VERIFIED,
        {"archive_path": "/a", "request_id": REQUEST},
    ),
    "verify-archived-twice": (
        _requested(state="archived", archive_path="/a"),
        Event.ARCHIVE_VERIFIED,
        {"archive_path": "/b", "request_id": REQUEST},
    ),
    "discard-archived": ({"state": "archived", "archive_path": "/a"}, Event.DISCARD, {}),
    "restore-too-late": (_discarded(trash_until=NOW), Event.RESTORE, {}),
    "restore-purged": (_discarded(purged_at=NOW), Event.RESTORE, {}),
    "purge-early": (_discarded(), Event.PURGE, {}),
    "purge-twice": (_discarded(trash_until=NOW, purged_at=NOW), Event.PURGE, {}),
    "purge-cached": ({}, Event.PURGE, {}),
    "pin-discarded": (_discarded(), Event.PIN, {}),
    "unpin-cached": ({}, Event.UNPIN, {}),
    "collection-add-discarded": (_discarded(), Event.COLLECTION_ADD, {}),
    "collection-remove-cached": ({}, Event.COLLECTION_REMOVE, {}),
    "archive-discarded": (_discarded(), Event.ARCHIVE, {}),
    "fetch-existing": ({}, Event.FETCH, {"new": (_document(), _file())}),
}


@pytest.mark.parametrize("case", ILLEGAL)
async def test_illegal_transition_changes_nothing(
    db: Database, service: LifecycleService, case: str
) -> None:
    """@spec CACHE-30: an illegal transition changes nothing and reports the current state."""
    start, event, args = ILLEGAL[case]
    await _store(db, **start)
    before = await _get(db)
    if event not in (Event.REVIEW_DUE, Event.BATCH_CLOSE, Event.PURGE):
        args = {"decided_by": "owner", "channel": "ui", **args}

    result = await service.transition("doc-1", event, **args)

    assert (result.ok, result.state, result.code) == (
        False,
        before.state,
        ErrorCode.INVALID_ARGUMENT,
    )
    assert await _get(db) == before
    assert await _outbox(db) == []


async def test_agent_cannot_discard_outside_a_review(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: row 6 is the owner's, on the UI."""
    await _store(db)
    result = await service.transition("doc-1", Event.DISCARD, decided_by="agent", channel="mcp")
    assert (result.ok, result.state) == (False, "cached")
    assert await _outbox(db) == []


async def test_missing_document_and_wrong_actor(service: LifecycleService) -> None:
    """@spec CACHE-30: a missing document is reported; a bad actor is a programming error."""
    result = await service.transition("nope", Event.PIN, decided_by="owner", channel="ui")
    assert (result.ok, result.state, result.code) == (False, None, ErrorCode.NOT_FOUND)
    for decided_by, channel in ((None, None), ("owner", "mcp"), ("system", "system")):
        with pytest.raises(ValueError):
            await service.transition("nope", Event.PIN, decided_by=decided_by, channel=channel)


CHOICES = (Event.ARCHIVE, Event.DISCARD, Event.KEEP, Event.PIN)


@pytest.mark.parametrize("actors", [(OWNER, AGENT), (AGENT, OWNER)], ids=["owner", "agent"])
@pytest.mark.parametrize("second", CHOICES)
@pytest.mark.parametrize("first", CHOICES)
async def test_racing_review_decisions_apply_once(
    db: Database,
    service: LifecycleService,
    first: Event,
    second: Event,
    actors: tuple[tuple[str, str], tuple[str, str]],
) -> None:
    """@spec CACHE-30: of two racing review decisions, as ``decide`` applies them, the loser
    reports the current state."""
    await _store(db, **_expiring())

    results = await asyncio.gather(
        *(
            service._transition("doc-1", event, decided_by=who, channel=channel, batch_id="b1")
            for event, (who, channel) in zip((first, second), actors, strict=True)
        )
    )

    assert sorted(r.ok for r in results) == [False, True]
    winner = 0 if results[0].ok else 1
    document = await _get(db)
    assert results[0].state == results[1].state == document.state
    assert (document.decided_by, document.decided_channel) == actors[winner]
    assert len(await _outbox(db)) == 1


async def test_review_decision_names_its_batch(service: LifecycleService) -> None:
    """@spec CACHE-30: keep exists only in a review, so it always names the batch."""
    with pytest.raises(ValueError, match="batch_id"):
        await service.transition("doc-1", Event.KEEP, decided_by="owner", channel="ui")


async def test_archive_request_survives_a_collection_pin(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: a pinning collection does not replace a pending archive decision."""
    await _store(db, **_expiring())
    asked = await service.transition(
        "doc-1", Event.ARCHIVE, decided_by="agent", channel="mcp", batch_id="b1"
    )

    added = await service.transition("doc-1", Event.COLLECTION_ADD)
    done = await service.transition(
        "doc-1",
        Event.ARCHIVE_VERIFIED,
        archive_path="/drive/a.pdf",
        batch_id="b1",
        request_id=asked.request_id,
    )

    assert (added.ok, added.state) == (False, "expiring")
    assert (done.ok, done.state) == (True, "archived")
    document = await _get(db)
    assert (document.decided_by, document.decided_channel) == AGENT
    assert [payload["decided_by"] for _, payload in await _outbox(db)] == ["agent", "agent"]


@pytest.mark.parametrize(
    ("start", "event", "state"),
    [
        ({}, Event.DISCARD, "discarded"),
        ({}, Event.PIN, "pinned"),
        (PINNED | {"pin_direct": True}, Event.PIN, "pinned"),
        (PINNED | {"pin_direct": True}, Event.UNPIN, "cached"),
    ],
)
async def test_later_decision_withdraws_a_library_archive_request(
    db: Database, service: LifecycleService, start: dict[str, Any], event: Event, state: str
) -> None:
    """@spec CACHE-30: a verification that comes after another decision is refused."""
    await _store(db, **start)
    asked = await service.transition("doc-1", Event.ARCHIVE, decided_by="agent", channel="mcp")
    later = await service.transition("doc-1", event, decided_by="owner", channel="ui")
    before = await _get(db)

    stale = await service.transition(
        "doc-1", Event.ARCHIVE_VERIFIED, archive_path="/a", request_id=asked.request_id
    )

    assert (asked.ok, later.ok, later.state) == (True, True, state)
    assert (stale.ok, stale.state) == (False, state)
    assert await _get(db) == before
    assert (before.decided_by, before.archive_upload_state, before.archive_path) == (
        "owner",
        None,
        None,
    )
    assert len(await _outbox(db)) == 2


async def test_verification_belongs_to_one_archive_request(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: a late verification of a withdrawn request does not meet a newer one."""
    await _store(db)
    first = await service.transition("doc-1", Event.ARCHIVE, decided_by="agent", channel="mcp")
    await service.transition("doc-1", Event.PIN, decided_by="owner", channel="ui")
    second = await service.transition("doc-1", Event.ARCHIVE, decided_by="owner", channel="ui")
    before, events = await _get(db), await _outbox(db)

    late = await service.transition(
        "doc-1", Event.ARCHIVE_VERIFIED, archive_path="/drive/a.pdf", request_id=first.request_id
    )
    assert (late.ok, late.state) == (False, "pinned")
    assert (await _get(db), await _outbox(db)) == (before, events)

    done = await service.transition(
        "doc-1", Event.ARCHIVE_VERIFIED, archive_path="/drive/b.pdf", request_id=second.request_id
    )
    document = await _get(db)
    assert (done.ok, document.state, document.archive_path) == (True, "archived", "/drive/b.pdf")
    assert (document.decided_by, document.decided_channel) == OWNER


async def test_fetch_cannot_bring_an_archive_request(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: only an accepted archive request allows a verification."""
    new = (_document(archive_upload_state="pending", archive_path=REQUEST), _file())
    await service.transition("doc-1", Event.FETCH, decided_by="system", channel="system", new=new)
    before = await _get(db)

    result = await service.transition(
        "doc-1", Event.ARCHIVE_VERIFIED, archive_path="/drive/a.pdf", request_id=REQUEST
    )

    assert (before.archive_upload_state, before.archive_path) == (None, None)
    assert (result.ok, result.state) == (False, "cached")
    assert await _get(db) == before
    assert len(await _outbox(db)) == 1


async def test_verification_names_its_request(service: LifecycleService) -> None:
    """@spec CACHE-30: a verification without a request id is a programming error."""
    with pytest.raises(ValueError, match="request_id"):
        await service.transition("doc-1", Event.ARCHIVE_VERIFIED, archive_path="/a")


async def test_summaries_hide_a_pending_archive_request(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: only an archived document has an archive path."""
    await _store(db, **_requested())
    ((summary,),) = (await service.summaries([WORK])).values()
    assert (summary.state, summary.archive_path) == ("cached", None)


async def test_archive_request_then_verification(db: Database, service: LifecycleService) -> None:
    """@spec CACHE-30: the decision is recorded at request time, the state at verification."""
    await _store(db, **_expiring())

    asked = await service.transition(
        "doc-1", Event.ARCHIVE, decided_by="agent", channel="mcp", batch_id="b1"
    )
    assert (asked.ok, asked.state) == (True, "expiring")
    assert (await _get(db)).decided_by == "agent"
    done = await service.transition(
        "doc-1", Event.ARCHIVE_VERIFIED, archive_path="/drive/a.pdf", request_id=asked.request_id
    )

    assert (done.ok, done.state) == (True, "archived")
    decision, change = await _outbox(db)
    assert (decision[0], decision[1]["to_state"]) == ("decision", "archived")
    assert (change[0], change[1]["decided_by"], change[1]["batch_id"]) == (
        "transition",
        "agent",
        "b1",
    )


async def test_transition_joins_the_callers_transaction(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: the change and its outbox row roll back with the caller's transaction."""
    await _store(db)

    async def fail() -> None:
        async with db.write() as conn:
            await service.transition(
                "doc-1", Event.PIN, decided_by="owner", channel="ui", conn=conn
            )
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await fail()
    assert (await _get(db)).state == "cached"
    assert await _outbox(db) == []


async def test_fetch_into_a_pinning_collection_is_pinned(
    db: Database, service: LifecycleService, collections: Collections
) -> None:
    """@spec CACHE-30: row 1 goes straight to pinned."""
    collections.held.add(WORK)

    result = await service.transition(
        "doc-1", Event.FETCH, decided_by="agent", channel="mcp", new=(_document(), _file())
    )

    document = await _get(db)
    assert (result.state, document.state, document.pin_direct) == ("pinned", "pinned", False)
    assert (document.expires_at, document.pinned_at) == (None, NOW)
    assert (document.decided_by, document.decided_channel) == SYSTEM


async def test_set_pin_keeps_an_item_a_collection_holds(
    db: Database, service: LifecycleService, collections: Collections
) -> None:
    """@spec CACHE-30: unpinning a held item keeps it pinned and says so."""
    collections.held.add(WORK)
    await _store(db, **PINNED, pin_direct=True)

    (held,) = await service.set_pin(["doc-1"], False, decided_by="owner", channel="ui")

    assert (held.ok, held.state, held.kept_by_collection) == (True, "pinned", True)
    document = await _get(db)
    assert (document.state, document.pin_direct, document.expires_at) == ("pinned", False, None)
    assert len(await _outbox(db)) == 1
    (again,) = await service.set_pin(["doc-1"], False, decided_by="owner", channel="ui")
    assert (again.ok, again.state, again.kept_by_collection) == (True, "pinned", True)
    assert len(await _outbox(db)) == 1


async def test_set_pin_records_a_direct_pin_and_reports_each_item(
    db: Database, service: LifecycleService
) -> None:
    """@spec CACHE-30: a direct pin on a collection pin survives leaving the collection."""
    await _store(db, **PINNED)

    pinned, missing = await service.set_pin(
        ["doc-1", "nope"], True, decided_by="agent", channel="mcp"
    )
    (repeat,) = await service.set_pin(["doc-1"], True, decided_by="agent", channel="mcp")
    removed = await service.transition("doc-1", Event.COLLECTION_REMOVE)

    assert (pinned.id, pinned.ok, pinned.state) == ("doc-1", True, "pinned")
    assert (missing.id, missing.ok, missing.code) == ("nope", False, ErrorCode.NOT_FOUND)
    assert (repeat.ok, removed.ok, removed.state) == (True, True, "pinned")
    assert (await _get(db)).pin_direct
    assert len(await _outbox(db)) == 1


async def test_summaries(db: Database, service: LifecycleService) -> None:
    """@spec CACHE-30: the documents of each work with state, dates and archive path."""
    await _store(db, state="archived", archive_path="/drive/a.pdf", archived_at=NOW)
    await _store(db, doc_id="doc-2")

    found = await service.summaries([WORK, "unknown"])

    assert found["unknown"] == []
    first, second = found[WORK]
    assert (first.doc_id, first.state, first.archive_path, first.archived_at) == (
        "doc-1",
        "archived",
        "/drive/a.pdf",
        NOW,
    )
    assert (second.doc_id, second.state, second.expires_at) == ("doc-2", "cached", NOW + 50 * DAY)
