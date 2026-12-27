"""The document lifecycle of LLD-cache-v2 5.5 (CACHE-30).

``LifecycleService.transition`` is the only code that changes the state of a document; every
caller goes through it. It changes database rows only. Whether a review batch is open lives in
``state.db`` (3.3), so the caller checks that before it sends a review event.

``discard``, ``undo_discard`` and ``trash_purge`` also handle the stored files. ``settle_file``
puts a file where the committed rows say it belongs and only then changes ``storage_path``. So
that column, also of a purged or archived document, is the durable record of a file that is not
settled yet: every ``trash_purge`` run settles what an interrupted or failed call left. A file
that stays only because another document has the same bytes under another extension needs no
record: its name is the hash with an extension of the downloader, and the last use of the hash
removes the copies under all of these names.

A pending archive request is ``archive_upload_state = 'pending'`` with the id of the request in
``archive_path``, on a document that is not archived yet. Once the copy is verified, the path of
the copy replaces the id and ``pending`` means that it waits for its upload (5.7). So both
columns describe an archived copy only together with ``state = 'archived'``.

``CollectionsRepo`` holds the collections of 5.9, and ``LifecycleService.collections`` is the
logic of the ``collections`` tool, including the pins of rows 14 and 15.

``run_review``, ``close_due_batches`` and ``review_list`` are the review batch of 5.6. A batch
spans two databases: the items are marked ``expiring`` in ``cache.db`` first, and the row of
``state.db.review_batches`` follows the notice. So ``expiring`` items with no batch row mean an
interrupted run, which the next ``run_review`` finishes.

``decide`` answers a batch, for the UI and for ``cache_review_decide``; it is the only path from
an agent to a discard. ``decide`` and ``request_archive`` submit the archive job after their
commit. A request whose job was not submitted, or did not finish, stays in ``pending_archives``
until the document is archived or a later action withdraws the request.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

import aiosqlite
import anyio
import anyio.to_thread
from pydantic import BaseModel, ConfigDict
from ulid import ULID

from research_mcp.core.envelope import Untrusted
from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.ids import IdentifierError, parse_any
from research_mcp.core.models import Clock
from research_mcp.platform.download import EXTENSIONS
from research_mcp.platform.stores import (
    Database,
    MaintenanceRunRow,
    ReviewBatchRow,
    StateStore,
    _iso,
)
from research_mcp.services.cache import (
    NO_STATE,
    DocumentRow,
    DocumentsRepo,
    DocumentState,
    FileRow,
    OutboxRepo,
    WorkRow,
    WorksRepo,
    _all,
    _execute,
    _reading,
)
from research_mcp.services.cite import _names, _string, _year
from research_mcp.services.embeddings import EmbeddingsRepo
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import CacheSettings

_log = logging.getLogger(__name__)

# Whether a pinning collection holds the work, read on the open transaction.
PinnedByCollection = Callable[[aiosqlite.Connection, str], Awaitable[bool]]

# The bounds of the ``collections`` tool arguments (the name bound is that of ``cite``).
_MAX_NAME = 200
_MAX_COLLECTION_IDS = 200

NOTICE_LEAD = timedelta(hours=24)
# How long before its purge an item must have been announced. The jobs run daily, so this only
# stops a notice that was missed from being sent moments before the purge.
NOTICE_MIN_AGE = timedelta(hours=12)
_TITLE_CHARS = 100
_NOTICE_TITLES = 10  # the most titles in the notice of discards through MCP
# The review notice states its window, and the stored notice is the record of that promise:
# recovery reads it back, so the two must match.
_REVIEW_BODY = "Answer within {hours} hours. Unanswered items are kept."
_REVIEW_HOURS = re.compile(r"Answer within (\d+) hours\.")
# Every extension of a stored file (``Downloader``).
_STORED_EXTENSIONS = sorted({*EXTENSIONS.values(), "bin"})


class Event(StrEnum):
    """What happens to a document. The numbers are the rows of LLD-cache-v2 5.5."""

    FETCH = "fetch"  # 1
    REVIEW_DUE = "review_due"  # 2, 3
    ARCHIVE = "archive"  # 4, 10: the request
    ARCHIVE_VERIFIED = "archive_verified"  # 4, 10: the archive job verified the copy
    DISCARD = "discard"  # 5, 6
    KEEP = "keep"  # 7
    PIN = "pin"  # 8, 12
    BATCH_CLOSE = "batch_close"  # 9
    RESTORE = "restore"  # 11
    UNPIN = "unpin"  # 13
    COLLECTION_ADD = "collection_add"  # 8, 14
    COLLECTION_REMOVE = "collection_remove"  # 15
    PURGE = "purge"  # 16


# Events with a fixed actor. ARCHIVE_VERIFIED keeps the actor recorded by the request.
_SYSTEM_EVENTS = {
    Event.REVIEW_DUE: ("system", "system"),
    Event.BATCH_CLOSE: ("system", "system"),
    Event.COLLECTION_ADD: ("system", "system"),
    Event.COLLECTION_REMOVE: ("system", "system"),
    Event.PURGE: ("system", "purge"),
}
_PEOPLE = {("owner", "ui"), ("agent", "mcp")}
_ACTIVE = ("cached", "pinned", "expiring", "kept")
# The columns of a document with neither an archived copy nor an archive request.
_NO_ARCHIVE = {"archive_upload_state": None, "archive_path": None}


class TransitionResult(NamedTuple):
    """``state`` is the state now, also when nothing was done; ``None`` for no document."""

    ok: bool
    from_state: str | None
    state: DocumentState | None
    code: ErrorCode | None = None
    request_id: str | None = None  # of an accepted ``ARCHIVE``


class ArchiveRequest(NamedTuple):
    """What the archive job needs to report the copy with ``ARCHIVE_VERIFIED``."""

    doc_id: str
    request_id: str


# Submits one ``archive`` job for the requests and returns its job id. The same request can come
# twice, because ``pending_archives`` also lists requests whose job is still running.
SubmitArchive = Callable[[Sequence[ArchiveRequest]], Awaitable[str]]


class TrashPorts(NamedTuple):
    """What the discard and purge methods need besides ``cache.db``."""

    data_dir: Path
    store: StateStore  # remembers in ``maintenance_runs`` which discards were announced
    emit: Callable[[HealthEvent], Awaitable[object]]  # ``NotifyService.emit``


class ReviewPorts(NamedTuple):
    """What the review methods need besides ``cache.db``."""

    store: StateStore  # holds ``review_batches``
    emit: Callable[[HealthEvent], Awaitable[object]]  # ``NotifyService.emit``
    recheck: Callable[[], Awaitable[object]] | None = None  # ``IntegrityService.recheck_cache``
    recheck_before_review: bool = True  # ``integrity.recheck_before_review``


class ReviewItem(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    doc_id: str
    title: Untrusted
    citation: Untrusted
    source: str
    size_bytes: int
    age_days: int  # whole days since it was cached
    times_asked: int  # earlier reviews that asked about it (``reask_count``)
    last_accessed_at: datetime | None
    integrity_change: str | None


class ReviewList(BaseModel):
    """``batch_id`` is ``None``, with no items, when no batch is open."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    batch_id: str | None = None
    closes_at: datetime | None = None
    items: list[ReviewItem] = []


# What a review decision does (rows 4, 5, 7 and 8).
_CHOICES = {
    "archive": Event.ARCHIVE,
    "discard": Event.DISCARD,
    "keep": Event.KEEP,
    "pin": Event.PIN,
}


class Decision(BaseModel):
    """``choice`` is ``archive``, ``discard``, ``keep`` or ``pin``. It is a plain string, so
    that ``decide`` answers any other value with ``invalid_argument``."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    doc_id: str
    choice: str


class AppliedDecision(BaseModel):
    """``state`` stays ``expiring`` for an archive until its job has verified the copy.
    ``job_not_submitted`` marks an archive decision that is recorded but has no job yet."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    doc_id: str
    choice: str
    state: DocumentState
    job_id: str | None = None
    job_not_submitted: bool = False


class RefusedDecision(BaseModel):
    """An item that changed since the batch opened; ``state`` is its state now."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    doc_id: str
    choice: str
    state: DocumentState
    code: ErrorCode


class ReviewDecisionResult(BaseModel):
    """``notified_discards`` counts the discards the owner was notified of."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    applied: list[AppliedDecision] = []
    refused: list[RefusedDecision] = []
    notified_discards: int = 0


class _Discarded(NamedTuple):
    doc_id: str
    trash_until: datetime
    title: str


# Who still needs a stored file; ``unknown`` when no document ever had it.
FileUse = Literal["live", "trash", "unused", "unknown"]


class ActionResult(BaseModel):
    """One item of ``LibraryActionResult``; ``kept_by_collection`` marks an unpin that a
    pinning collection overrides, ``job_not_submitted`` an archive request that is recorded but
    has no job yet."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    id: str
    ok: bool
    state: DocumentState | None = None
    job_id: str | None = None
    code: ErrorCode | None = None
    kept_by_collection: bool = False
    job_not_submitted: bool = False


class DocSummary(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    doc_id: str
    state: DocumentState
    cached_at: datetime
    expires_at: datetime | None
    next_ask_at: datetime | None
    pinned_at: datetime | None
    archived_at: datetime | None
    discarded_at: datetime | None
    trash_until: datetime | None
    purged_at: datetime | None
    archive_path: str | None


class CollectionInfo(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    name: str
    pin_members: bool
    size: int
    created_at: datetime


class CollectionList(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    collections: list[CollectionInfo]


class CollectionMember(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    work_id: str
    title: Untrusted
    added_at: datetime


class CollectionView(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    name: str
    pin_members: bool
    created_at: datetime
    members: list[CollectionMember]


class CollectionItemResult(BaseModel):
    """What ``create``, ``add`` or ``remove`` did with one id."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    id: str
    ok: bool
    work_id: str | None = None
    code: ErrorCode | None = None


class CollectionActionResult(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    name: str
    pin_members: bool
    results: list[CollectionItemResult]


class CollectionsRepo:
    """``collections`` and ``collection_items``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def create(
        self, conn: aiosqlite.Connection, name: str, *, pin_members: bool, now: datetime
    ) -> None:
        await _execute(
            conn,
            "INSERT INTO collections (name, pin_members, created_at) VALUES (?, ?, ?)",
            (name, int(pin_members), _iso(now)),
        )

    async def list_all(
        self, *, name: str | None = None, conn: aiosqlite.Connection | None = None
    ) -> list[CollectionInfo]:
        """Every collection by name, or only ``name``."""
        async with _reading(self.db, conn) as reader:
            found = await _all(
                reader,
                "SELECT c.name, c.pin_members, count(i.work_id), c.created_at "
                "FROM collections c LEFT JOIN collection_items i ON i.name = c.name "
                "WHERE ?1 IS NULL OR c.name = ?1 GROUP BY c.name ORDER BY c.name",
                (name,),
            )
        return [
            CollectionInfo(name=row[0], pin_members=bool(row[1]), size=row[2], created_at=row[3])
            for row in found
        ]

    async def get(
        self, name: str, *, conn: aiosqlite.Connection | None = None
    ) -> CollectionInfo | None:
        found = await self.list_all(name=name, conn=conn)
        return found[0] if found else None

    async def add(
        self, conn: aiosqlite.Connection, name: str, work_id: str, *, now: datetime
    ) -> None:
        """A member that is added again keeps its first ``added_at``."""
        await _execute(
            conn,
            "INSERT INTO collection_items (name, work_id, added_at) VALUES (?, ?, ?) "
            "ON CONFLICT (name, work_id) DO NOTHING",
            (name, work_id, _iso(now)),
        )

    async def remove(self, conn: aiosqlite.Connection, name: str, work_id: str) -> bool:
        """Whether the work was a member."""
        sql = "DELETE FROM collection_items WHERE name = ? AND work_id = ?"
        return bool(await _execute(conn, sql, (name, work_id)))

    async def items(
        self, name: str, *, conn: aiosqlite.Connection | None = None
    ) -> list[CollectionMember]:
        """The members in ``added_at`` order; those of one call keep the order given."""
        async with _reading(self.db, conn) as reader:
            found = await _all(
                reader,
                "SELECT i.work_id, w.title, i.added_at FROM collection_items i "
                "JOIN works w ON w.work_id = i.work_id WHERE i.name = ? "
                "ORDER BY i.added_at, i.rowid",
                (name,),
            )
        return [
            CollectionMember(
                work_id=work_id, title=Untrusted(source="cache", content=title), added_at=added_at
            )
            for work_id, title, added_at in found
        ]

    async def members(self, name: str) -> list[str]:
        """The work ids of ``name``; ``not_found`` for an unknown collection."""
        async with self.db.read() as conn:
            if await self.get(name, conn=conn) is None:
                raise _unknown_collection()
            return [member.work_id for member in await self.items(name, conn=conn)]

    async def holds(self, conn: aiosqlite.Connection, work_id: str) -> bool:
        """Whether a pinning collection holds the work (``PinnedByCollection``)."""
        found = await _all(
            conn,
            "SELECT 1 FROM collection_items i JOIN collections c ON c.name = i.name "
            "WHERE i.work_id = ? AND c.pin_members = 1 LIMIT 1",
            (work_id,),
        )
        return bool(found)


class LifecycleService:
    def __init__(
        self,
        db: Database,
        *,
        clock: Clock,
        settings: CacheSettings,
        pinned_by: PinnedByCollection | None = None,
        trash: TrashPorts | None = None,
        review: ReviewPorts | None = None,
        submit_archive: SubmitArchive | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.collections_repo = CollectionsRepo(db)
        self.pinned_by = pinned_by or self.collections_repo.holds
        self.works = WorksRepo(db)
        self.documents = DocumentsRepo(db)
        self.outbox = OutboxRepo()
        self.embeddings = EmbeddingsRepo(db)
        self._trash_ports = trash
        self._notice_lock = anyio.Lock()
        self._review_ports = review
        self._submit_archive = submit_archive
        # A run between its two databases must not look interrupted to another run.
        self._review_lock = anyio.Lock()

    # @spec CACHE-30
    async def transition(
        self,
        doc_id: str,
        event: Event,
        *,
        decided_by: str | None = None,
        channel: str | None = None,
        batch_id: str | None = None,
        archive_path: str | None = None,
        archive_fallback: bool = False,
        request_id: str | None = None,
        new: tuple[DocumentRow, FileRow] | None = None,
        conn: aiosqlite.Connection | None = None,
    ) -> TransitionResult:
        """Apply ``event`` to one document in one ``cache.db`` transaction.

        A transition that the table does not allow from the stored state changes nothing and
        returns ``ok=False`` with that state. A successful one writes an outbox row, except
        where the table leaves the document as it is (rows 13 and 15, a repeated pin).

        ``decided_by`` and ``channel`` are required for what a person or agent asks for and
        ignored for system events.

        ``batch_id`` makes ``ARCHIVE``, ``DISCARD``, ``KEEP`` or ``PIN`` a review decision: it
        applies only while the document is ``expiring`` in that batch. Without it they are
        actions outside a review, which cannot archive or discard an ``expiring`` document.
        ``KEEP``, ``REVIEW_DUE`` and ``BATCH_CLOSE`` always need it.

        A ``DISCARD`` by an agent is always refused here. Only ``decide`` makes one, because it
        checks that the batch is open and notifies the owner.

        While an archive request is pending, system events and review decisions are refused. A
        later action outside the review withdraws the request, so its verification is refused.
        An accepted ``ARCHIVE`` returns a ``request_id``; the archive job hands it back with
        ``ARCHIVE_VERIFIED``, which applies only while that same request is pending.

        ``new`` is required for ``FETCH``, and ``archive_path`` and ``request_id`` for
        ``ARCHIVE_VERIFIED``.
        Pass ``conn`` to join a transaction of ``Database.write()``.

        ``PURGE`` also needs a recorded decision and an earlier notice (``_may_purge``), and
        deletes the text of the document in the same transaction.
        """
        if event == Event.DISCARD and decided_by == "agent":
            batch_id = None  # as outside a review, where only the owner discards
        return await self._transition(
            doc_id,
            event,
            decided_by=decided_by,
            channel=channel,
            batch_id=batch_id,
            archive_path=archive_path,
            archive_fallback=archive_fallback,
            request_id=request_id,
            new=new,
            conn=conn,
        )

    async def _transition(
        self,
        doc_id: str,
        event: Event,
        *,
        decided_by: str | None,
        channel: str | None,
        batch_id: str | None,
        archive_path: str | None = None,
        archive_fallback: bool = False,
        request_id: str | None = None,
        new: tuple[DocumentRow, FileRow] | None = None,
        conn: aiosqlite.Connection | None = None,
    ) -> TransitionResult:
        """``transition`` without its refusal of agent discards. Only ``transition`` and
        ``decide`` call it."""
        decided_by, channel = _actor(event, decided_by, channel)
        _require(doc_id, event, batch_id, archive_path, request_id, new)

        async with nullcontext(conn) if conn else self.db.write() as writer:
            document = await self.documents.get(doc_id, conn=writer)
            if event is Event.FETCH:
                if document is not None:
                    return _refused(document.state)
                # ``_require`` and ``_actor`` checked ``new`` and the actor.
                row, file = cast("tuple[DocumentRow, FileRow]", new)
                return await self._create(writer, row, file, str(decided_by), str(channel))
            if document is None:
                return TransitionResult(False, None, None, ErrorCode.NOT_FOUND)

            now = self.clock.now()
            changes = await self._changes(
                writer, document, event, now, decided_by, batch_id, request_id
            )
            if changes is None:
                return _refused(document.state)
            if event is Event.PURGE:
                if not await self._may_purge(document, now):
                    return _refused(document.state)
                await self._delete_text(writer, doc_id)
            if event is Event.ARCHIVE_VERIFIED:
                changes |= {"archive_path": archive_path, "archive_fallback": archive_fallback}
                # Nothing else writes these while the request is pending.
                decided_by, channel = document.decided_by, document.decided_channel
            state: DocumentState = changes.get("state", document.state)
            if not changes:
                return TransitionResult(True, document.state, state)
            decided_by, channel = str(decided_by), str(channel)  # set for every event above
            changes |= {"decided_by": decided_by, "decided_channel": channel}
            await self._update(writer, document.model_copy(update=changes), list(changes))

            in_review = "expiring" in (document.state, state)
            record = (
                self.outbox.add_decision if event is Event.ARCHIVE else self.outbox.add_transition
            )
            await record(
                writer,
                doc_id=doc_id,
                batch_id=(batch_id or document.review_batch_id) if in_review else None,
                from_state=document.state,
                to_state="archived" if event is Event.ARCHIVE else state,
                decided_by=decided_by,
                channel=channel,
                ts=now,
            )
            requested = changes["archive_path"] if event is Event.ARCHIVE else None
            return TransitionResult(True, document.state, state, request_id=requested)

    async def _changes(
        self,
        conn: aiosqlite.Connection,
        document: DocumentRow,
        event: Event,
        now: datetime,
        decided_by: str | None,
        batch_id: str | None,
        request_id: str | None,
    ) -> dict[str, Any] | None:
        """The columns ``event`` sets besides ``decided_*``; ``None`` when it is not allowed."""
        in_batch = document.state == "expiring" and document.review_batch_id == batch_id
        if batch_id is not None and event is not Event.REVIEW_DUE and not in_batch:
            return None
        pending = document.state in _ACTIVE and document.archive_upload_state == "pending"
        if event is Event.ARCHIVE_VERIFIED:
            return _verified(now) if pending and document.archive_path == request_id else None
        if pending and (
            document.state == "expiring" or event is Event.ARCHIVE or event in _SYSTEM_EVENTS
        ):
            return None
        changes = await self._row(conn, document, event, now, decided_by, batch_id)
        if pending and changes is not None:
            changes |= _NO_ARCHIVE
        return changes

    async def _row(
        self,
        conn: aiosqlite.Connection,
        document: DocumentRow,
        event: Event,
        now: datetime,
        decided_by: str | None,
        batch_id: str | None,
    ) -> dict[str, Any] | None:
        """The columns of the event's table row, for a document with no archive request."""
        match event:
            case Event.REVIEW_DUE:
                return self._review_due(document, now, batch_id)
            case Event.KEEP | Event.BATCH_CLOSE:
                return self._unanswered_or_kept(document, event, now)
            case Event.ARCHIVE:
                # Rows 4 and 10: the state changes when the archive job verifies the copy.
                if not _in_reach(document, batch_id):
                    return None
                return {"archive_upload_state": "pending", "archive_path": f"request:{ULID()}"}
            case Event.DISCARD | Event.RESTORE | Event.PURGE:
                return self._trash(document, event, now, decided_by, batch_id)
            case Event.PIN | Event.COLLECTION_ADD:
                return _pinned(document, event, now)
            case Event.UNPIN | Event.COLLECTION_REMOVE:
                return await self._unpinned(conn, document, event, now)
        return None

    def _fresh(self, now: datetime) -> datetime:
        return now + timedelta(days=self.settings.retention_days)

    def _review_due(
        self, document: DocumentRow, now: datetime, batch_id: str | None
    ) -> dict[str, Any] | None:
        """Rows 2 and 3."""
        lead = timedelta(days=self.settings.review_lead_days)
        expires, ask = document.expires_at, document.next_ask_at
        changes = {"state": "expiring", "review_batch_id": batch_id, "next_ask_at": None}
        if document.state == "cached" and expires is not None and expires - now <= lead:
            return changes
        if document.state == "kept" and ask is not None and ask <= now:
            return changes | {"reask_count": document.reask_count + 1}
        return None

    def _unanswered_or_kept(
        self, document: DocumentRow, event: Event, now: datetime
    ) -> dict[str, Any] | None:
        """Rows 7 and 9."""
        if document.state != "expiring":
            return None
        if event is Event.KEEP:
            return {"state": "cached", "expires_at": self._fresh(now)}
        reask = timedelta(days=self.settings.reask_days)
        return {"state": "kept", "next_ask_at": now + reask}

    def _trash(
        self,
        document: DocumentRow,
        event: Event,
        now: datetime,
        decided_by: str | None,
        batch_id: str | None,
    ) -> dict[str, Any] | None:
        """Rows 5, 6, 11 and 16."""
        state, until = document.state, document.trash_until
        if event is Event.DISCARD:
            # Outside a review only the owner discards, on the UI Cache page.
            allowed = batch_id is not None or decided_by == "owner"
            if allowed and _in_reach(document, batch_id):
                return {
                    "state": "discarded",
                    "discarded_at": now,
                    "trash_until": now + timedelta(days=self.settings.trash_days),
                    "expires_at": None,
                    "next_ask_at": None,
                    "pinned_at": None,
                    "pin_direct": False,
                }
        elif state == "discarded" and document.purged_at is None and until is not None:
            if event is Event.PURGE and until <= now:
                return {"purged_at": now}
            if event is Event.RESTORE and now < until:
                return {
                    "state": "cached",
                    "expires_at": self._fresh(now),
                    "discarded_at": None,
                    "trash_until": None,
                }
        return None

    async def _unpinned(
        self, conn: aiosqlite.Connection, document: DocumentRow, event: Event, now: datetime
    ) -> dict[str, Any] | None:
        """Rows 13 and 15."""
        if document.state != "pinned":
            return None
        held = await self._held(conn, document.work_id)
        unpin = event is Event.UNPIN
        if held or (document.pin_direct and not unpin):
            return {"pin_direct": False} if unpin and document.pin_direct else {}
        return {
            "state": "cached",
            "expires_at": self._fresh(now),
            "pinned_at": None,
            "pin_direct": False,
        }

    async def _create(
        self,
        conn: aiosqlite.Connection,
        document: DocumentRow,
        file: FileRow,
        decided_by: str,
        channel: str,
    ) -> TransitionResult:
        """Row 1: insert the document as ``cached``, or ``pinned`` for a pinning collection."""
        now = self.clock.now()
        if await self._held(conn, document.work_id):
            changes = _pin(now)
            decided_by = channel = "system"
        else:
            changes = {"state": "cached", "expires_at": self._fresh(document.cached_at)}
        # Only an accepted ARCHIVE makes an archive request, never the row of the caller.
        changes |= _NO_ARCHIVE | {"decided_by": decided_by, "decided_channel": channel}
        document = document.model_copy(update=changes)
        await self.documents.insert(conn, document, file)
        await self.outbox.add_transition(
            conn,
            doc_id=document.doc_id,
            batch_id=None,
            from_state=NO_STATE,
            to_state=document.state,
            decided_by=decided_by,
            channel=channel,
            ts=now,
        )
        return TransitionResult(True, NO_STATE, document.state)

    async def _held(self, conn: aiosqlite.Connection, work_id: str | None) -> bool:
        return work_id is not None and await self.pinned_by(conn, work_id)

    async def _update(
        self, conn: aiosqlite.Connection, document: DocumentRow, columns: Sequence[str]
    ) -> None:
        values = dict(zip(DocumentRow.columns(), document.to_db(), strict=True))
        assignments = ", ".join(f"{name} = ?" for name in columns)
        cursor = await conn.execute(
            f"UPDATE documents SET {assignments} WHERE doc_id = ?",  # noqa: S608 (model fields)
            (*(values[name] for name in columns), document.doc_id),
        )
        await cursor.close()

    # @spec CACHE-30
    async def set_pin(
        self, doc_ids: list[str], pinned: bool, *, decided_by: str, channel: str
    ) -> list[ActionResult]:
        """Pin or unpin each document in its own transaction. An unpin of a document that a
        pinning collection holds leaves it pinned and sets ``kept_by_collection``."""
        event = Event.PIN if pinned else Event.UNPIN
        results = []
        for doc_id in doc_ids:
            done = await self.transition(doc_id, event, decided_by=decided_by, channel=channel)
            results.append(
                ActionResult(
                    id=doc_id,
                    ok=done.ok,
                    state=done.state,
                    code=done.code,
                    kept_by_collection=done.ok and not pinned and done.state == "pinned",
                )
            )
        return results

    @property
    def _ports(self) -> TrashPorts:
        if self._trash_ports is None:
            raise RuntimeError("LifecycleService was made without its trash ports")
        return self._trash_ports

    # @spec CACHE-36
    async def discard(
        self, doc_ids: list[str], *, decided_by: str, channel: str
    ) -> list[ActionResult]:
        """Row 6, for the UI Cache page: record each decision, then move the file to the trash.
        The chunks and vectors stay until the purge. Every item is refused for an agent, which
        discards through ``decide`` only."""
        _ = self._ports  # before any row changes
        results = []
        for doc_id in doc_ids:
            done = await self.transition(
                doc_id, Event.DISCARD, decided_by=decided_by, channel=channel
            )
            if done.ok:
                await self._settle_files(doc_id)
            results.append(ActionResult(id=doc_id, ok=done.ok, state=done.state, code=done.code))
        return results

    async def _settle_files(self, doc_id: str) -> None:
        """After a discard. The decision stands when a file cannot be moved; the daily run tries
        again."""
        for name in _stored_names(await self.documents.files(doc_id)):
            await self.settle_file(name)

    # @spec CACHE-36
    async def undo_discard(
        self, doc_ids: list[str], *, decided_by: str, channel: str
    ) -> list[ActionResult]:
        """Row 11: until ``trash_until``, make each document ``cached`` for a new retention
        period and bring its file back.

        A document whose file did not come back stays discarded, so the undo can be repeated:
        ``not_found`` when no copy of the file exists or none is recorded, ``internal`` when
        it cannot be moved."""
        _ = self._ports
        results = []
        for doc_id in doc_ids:
            code: ErrorCode | None = None
            try:
                # Nothing is deleted for good here, so the file moves before the commit.
                async with self.db.write() as conn:
                    done = await self.transition(
                        doc_id, Event.RESTORE, decided_by=decided_by, channel=channel, conn=conn
                    )
                    if done.ok:
                        files = await self.documents.files(doc_id, conn=conn)
                        if not files or any(f.storage_path is None for f in files):
                            raise FileNotFoundError(doc_id)
                        for name in _stored_names(files):
                            if not await self._settle(conn, name):
                                raise FileNotFoundError(name)
            except FileNotFoundError:
                code = ErrorCode.NOT_FOUND
            except OSError as exc:
                _log.warning("cache.file_not_restored", extra={"error": type(exc).__name__})
                code = ErrorCode.INTERNAL
            if code is not None:
                results.append(ActionResult(id=doc_id, ok=False, state="discarded", code=code))
                continue
            results.append(ActionResult(id=doc_id, ok=done.ok, state=done.state, code=done.code))
        return results

    # @spec CACHE-36
    async def settle_file(self, name: str) -> bool:
        """The file deletion rule (CACHE-INV-2) for the stored file ``<sha256>.<ext>``. Call it
        after the commit that changed a document; the archive does so too.

        While a live document uses the hash, the file is in ``files/``. Else, while a discard
        of it waits for its purge, it is in ``trash/``. Only a file that neither uses is
        removed. Returns whether that is so now: ``False`` when a file that is needed has no
        copy, or when it could not be moved or removed, which is logged.
        """
        try:
            async with self.db.write() as conn:
                return await self._settle(conn, name)
        except OSError as exc:
            _log.warning("cache.file_not_settled", extra={"error": type(exc).__name__})
            return False

    async def _settle(self, conn: aiosqlite.Connection, name: str) -> bool:
        """``settle_file`` on the open transaction; raises ``OSError``. The write lock keeps
        a document from starting to use the file meanwhile.

        Whether the file is needed depends on its hash alone. The rows change only where they
        record this very name: the same bytes may be stored under another extension too, and
        that path stays the record of a file that is not settled yet. Once the hash is unused,
        its copies that no row records any more go too, under every name the downloader gives.
        The path of this last document is cleared only after they are gone."""
        home, trashed = (
            self._ports.data_dir / folder / name[:2] / name for folder in ("files", "trash")
        )
        sha256 = name.partition(".")[0]
        use = await _file_use(conn, sha256)
        if use == "unknown":
            return True
        settled = True
        if use == "unused":
            rows = await _all(
                conn,
                "SELECT storage_path FROM files WHERE sha256 = ? AND storage_path IS NOT NULL",
                (sha256,),
            )
            recorded = {_stored_name(sha256, path) for (path,) in rows} | {name}
            names = {f"{sha256}.{extension}" for extension in _STORED_EXTENSIONS} - recorded
            copies = [path.with_name(n) for path in (home, trashed) for n in sorted(names)]
            await anyio.to_thread.run_sync(_remove, home, trashed)
            await anyio.to_thread.run_sync(_remove_copies, sha256, copies)
        else:
            keep, other = (home, trashed) if use == "live" else (trashed, home)
            settled = await anyio.to_thread.run_sync(_keep_one, keep, other)
            if settled:
                await _execute(
                    conn,
                    "UPDATE files SET storage_path = ? "
                    "WHERE sha256 = ? AND substr(storage_path, -length(?)) = ?",
                    (str(keep), sha256, name, name),
                )
        # A document that no longer needs the file is done with it.
        await _execute(
            conn,
            "UPDATE files SET storage_path = NULL "
            "WHERE sha256 = ? AND substr(storage_path, -length(?)) = ? AND doc_id IN "
            "(SELECT doc_id FROM documents WHERE state = 'archived' OR purged_at IS NOT NULL)",
            (sha256, name, name),
        )
        return settled

    # @spec CACHE-36
    async def trash_purge_notice(self, now: datetime) -> int:
        """Announce, in one notification, every discard not announced yet whose trash period
        ends within 24 hours or is over; return how many. When the emitter raises, nothing is
        recorded and the next run tries again."""
        ports = self._ports
        async with self._notice_lock:
            items = [
                item
                for item in await self._discarded(now + NOTICE_LEAD)
                if await self._announced_at(item.doc_id, item.trash_until) is None
            ]
            if items:
                await ports.emit(_purge_notice(items, now))
            for item in items:
                await ports.store.maintenance_run_put(
                    MaintenanceRunRow(
                        ts=now,
                        check_name=_notice_check(item.doc_id),
                        ok=True,
                        detail=_iso(item.trash_until),
                    )
                )
        return len(items)

    # @spec CACHE-36
    async def trash_purge(self, now: datetime) -> int:
        """Row 16: purge the discards whose trash period is over and that an earlier run
        announced; return how many. Those that no run announced are announced now, and a later
        run purges them."""
        purged = 0
        _ = self._ports
        for item in await self._discarded(now):
            purged += (await self.transition(item.doc_id, Event.PURGE)).ok
        for name in await self._unsettled():
            await self.settle_file(name)
        await self.trash_purge_notice(now)
        return purged

    async def _may_purge(self, document: DocumentRow, now: datetime) -> bool:
        """Whether a person or agent decided this discard (CACHE-INV-1) and an earlier run
        announced it. Without its trash ports the service cannot tell, so it refuses."""
        until = document.trash_until
        if self._trash_ports is None or until is None:
            return False
        if (document.decided_by, document.decided_channel) not in _PEOPLE:
            return False
        announced = await self._announced_at(document.doc_id, until)
        return announced is not None and now - announced >= NOTICE_MIN_AGE

    async def _delete_text(self, conn: aiosqlite.Connection, doc_id: str) -> None:
        """The extractions, chunks and unused vectors of a purged document."""
        await _execute(conn, "DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        await _execute(
            conn,
            "DELETE FROM extractions WHERE file_id IN (SELECT file_id FROM files WHERE doc_id = ?)",
            (doc_id,),
        )
        await self.embeddings.remove_orphans(conn)

    async def _unsettled(self) -> list[str]:
        """The files that may not be where they belong: those of a discard, purged or not, those
        an archived document still records, and those recorded in the trash."""
        trash = f"{self._ports.data_dir / 'trash'}{os.sep}"
        async with self.db.read() as conn:
            found = await _all(
                conn,
                "SELECT DISTINCT f.sha256, f.storage_path FROM files f "
                "JOIN documents d ON d.doc_id = f.doc_id WHERE f.storage_path IS NOT NULL "
                "AND (d.state IN ('discarded', 'archived') "
                "OR substr(f.storage_path, 1, length(?1)) = ?1)",
                (trash,),
            )
        return sorted({_stored_name(sha256, path) for sha256, path in found})

    async def _discarded(self, until: datetime) -> list[_Discarded]:
        """The discards decided by a person or agent, not purged, whose trash period ends by
        ``until`` (CACHE-INV-1)."""
        async with self.db.read() as conn:
            found = await _all(
                conn,
                "SELECT d.doc_id, d.trash_until, coalesce(w.title, '') FROM documents d "
                "LEFT JOIN works w ON w.work_id = d.work_id "
                "WHERE d.state = 'discarded' AND d.purged_at IS NULL AND d.trash_until <= ? "
                "AND (d.decided_by, d.decided_channel) IN (VALUES ('owner', 'ui'), "
                "('agent', 'mcp')) ORDER BY d.trash_until, d.doc_id",
                (_iso(until),),
            )
        return [
            _Discarded(doc_id, datetime.fromisoformat(trash_until), title)
            for doc_id, trash_until, title in found
        ]

    async def _announced_at(self, doc_id: str, trash_until: datetime) -> datetime | None:
        """When this discard was announced; one before an undo has another ``trash_until``."""
        row = await self._ports.store.maintenance_run_latest(_notice_check(doc_id))
        return row.ts if row is not None and row.detail == _iso(trash_until) else None

    @property
    def _reviews(self) -> ReviewPorts:
        if self._review_ports is None:
            raise RuntimeError("LifecycleService was made without its review ports")
        return self._review_ports

    # @spec CACHE-31
    async def run_review(self, now: datetime) -> str | None:
        """Close the due batches, finish an interrupted run, then put every document due for a
        review into one new batch and announce it. Return the id of the last batch recorded,
        or ``None`` when there was none."""
        ports = self._reviews
        async with self._review_lock:
            # First, so that a failing recovery cannot hold up the batches already recorded.
            await self._close_due(now)
            announced = await self._finish_interrupted()
            # Again: the window of a recovered batch may be over.
            await self._close_due(now)
            due = await self._due_for_review(now)
            if not due:
                return announced
            await self._recheck(ports)
            batch_id = str(ULID())
            count = 0
            async with self.db.write() as conn:
                for doc_id in due:
                    done = await self.transition(
                        doc_id, Event.REVIEW_DUE, batch_id=batch_id, conn=conn
                    )
                    count += done.ok
            if not count:
                return announced
            await self._announce(batch_id, count)
            return batch_id

    # @spec CACHE-33
    async def close_due_batches(self, now: datetime) -> int:
        """Row 9 for every batch whose window is over: what has no decision becomes ``kept``.
        Return how many batches were closed."""
        async with self._review_lock:
            return await self._close_due(now)

    async def _close_due(self, now: datetime) -> int:
        store = self._reviews.store
        batches = await store.review_batches_due(now)
        for batch in batches:
            async with self.db.write() as conn:
                for doc_id in await self._in_batch(batch.batch_id, conn=conn):
                    # Refused while an archive request is pending: its job finishes it.
                    await self.transition(
                        doc_id, Event.BATCH_CLOSE, batch_id=batch.batch_id, conn=conn
                    )
            # Last, so that an interrupted close is done again.
            await store.review_batch_set_closed(batch.batch_id, now)
        return len(batches)

    async def _finish_interrupted(self) -> str | None:
        """Record each batch that has ``expiring`` items but no row, announcing it if that
        did not happen yet."""
        async with self.db.read() as conn:
            found = await _all(
                conn,
                "SELECT review_batch_id, count(*) FROM documents WHERE state = 'expiring' "
                "AND review_batch_id IS NOT NULL GROUP BY review_batch_id ORDER BY review_batch_id",
            )
        last = None
        for batch_id, count in found:
            if await self._reviews.store.review_batch_get(batch_id) is None:
                await self._announce(batch_id, count)
                last = batch_id
        return last

    async def _due_for_review(self, now: datetime) -> list[str]:
        """The documents of rows 2 and 3."""
        lead = timedelta(days=self.settings.review_lead_days)
        async with self.db.read() as conn:
            found = await _all(
                conn,
                "SELECT doc_id FROM documents WHERE coalesce(archive_upload_state, '') != "
                "'pending' AND ((state = 'cached' AND expires_at <= ?) "
                "OR (state = 'kept' AND next_ask_at <= ?)) ORDER BY doc_id",
                (_iso(now + lead), _iso(now)),
            )
        return [doc_id for (doc_id,) in found]

    async def _in_batch(
        self, batch_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> list[str]:
        async with _reading(self.db, conn) as reader:
            found = await _all(
                reader,
                "SELECT doc_id FROM documents WHERE state = 'expiring' AND review_batch_id = ? "
                "ORDER BY doc_id",
                (batch_id,),
            )
        return [doc_id for (doc_id,) in found]

    async def _recheck(self, ports: ReviewPorts) -> None:
        if not ports.recheck_before_review or ports.recheck is None:
            return
        try:
            await ports.recheck()
        except Exception as exc:  # noqa: BLE001 (the review goes on with the stored status)
            _log.warning("cache.review_recheck_failed", extra={"error": type(exc).__name__})

    async def _announce(self, batch_id: str, count: int) -> None:
        """Send the one notice of a batch, then record the batch with a window that starts at
        that notice. A batch whose notice is already stored is not announced again, and keeps
        the window that notice promised, whatever the setting is now."""
        ports = self._reviews
        noun = "item is" if count == 1 else "items are"
        hours = self.settings.batch_open_hours
        key = f"review_batch_ready:{batch_id}"
        sent = await ports.store.notification_by_dedupe_key(key)
        if sent is None:
            await ports.emit(
                HealthEvent(
                    "review_batch_ready",
                    f"{count} cached {noun} due for review",
                    "info",
                    f"/ui/review/{batch_id}",
                    key,
                    body=_REVIEW_BODY.format(hours=hours),
                )
            )
            sent = await ports.store.notification_by_dedupe_key(key)
        # An emitter that stores nothing leaves only the clock and the setting.
        notified = self.clock.now() if sent is None else sent.ts
        promised = None if sent is None else _REVIEW_HOURS.match(sent.body)
        if promised is not None:
            hours = int(promised[1])
        await ports.store.review_batch_insert(
            ReviewBatchRow(
                batch_id=batch_id,
                created_at=notified,
                notified_at=notified,
                closes_at=notified + timedelta(hours=hours),
                item_count=count,
            )
        )

    # @spec CACHE-35
    async def review_list(self, batch_id: str | None = None) -> ReviewList:
        """The items of a batch that are still ``expiring``; without an id, of the newest open
        batch. Raises ``ToolError`` ``not_found`` for an unknown id."""
        store = self._reviews.store
        now = self.clock.now()
        if batch_id is None:
            batch = await store.review_batch_newest_open(now)
            if batch is None:
                return ReviewList()
        else:
            batch = await store.review_batch_get(batch_id)
            if batch is None:
                raise _unknown_batch()
        items = []
        async with self.db.read() as conn:
            for doc_id in await self._in_batch(batch.batch_id, conn=conn):
                document = await self.documents.get(doc_id, conn=conn)
                if document is None:
                    continue
                files = await self.documents.files(doc_id, conn=conn)
                work = (
                    None
                    if document.work_id is None
                    else await self.works.get(document.work_id, conn=conn)
                )
                items.append(_review_item(document, files, work, now))
        return ReviewList(batch_id=batch.batch_id, closes_at=batch.closes_at, items=items)

    # @spec CACHE-32, CACHE-34
    async def decide(
        self, batch_id: str, decisions: Sequence[Decision], *, decided_by: str, channel: str
    ) -> ReviewDecisionResult:
        """Rows 4, 5, 7 and 8: apply the decisions of an open batch in one transaction.

        Raises ``ToolError``, with nothing applied: ``not_found`` for an unknown batch,
        ``invalid_argument`` for a closed one, an unknown choice, a repeated document or one
        outside the batch. An item of the batch that is no longer waiting for a decision is
        ``refused`` and does not stop the others.

        After the commit nothing undoes a decision: a notice that fails is logged and not
        counted, and an archive without a job stays in ``pending_archives``."""
        ports = self._reviews
        batch = await ports.store.review_batch_get(batch_id)
        if batch is None:
            raise _unknown_batch()
        if batch.closed_at is not None:
            raise _closed_batch()
        choices = {decision.choice for decision in decisions}
        if not choices <= _CHOICES.keys():
            raise _invalid("A choice is archive, discard, keep or pin")
        if len({decision.doc_id for decision in decisions}) != len(decisions):
            raise _invalid("A document may have only one decision")
        if "discard" in choices:
            _ = self._ports  # before any row changes

        # A caller that goes away must not leave a discard without its notice.
        with anyio.CancelScope(shield=True):
            async with self.db.write() as conn:
                # Under the write lock, so waiting for it cannot carry a decision past the end.
                if self.clock.now() >= batch.closes_at:
                    raise _closed_batch()
                titles = await self._batch_titles(conn, batch_id, decisions)
                done = [
                    await self._transition(
                        decision.doc_id,
                        _CHOICES[decision.choice],
                        decided_by=decided_by,
                        channel=channel,
                        batch_id=batch_id,
                        conn=conn,
                    )
                    for decision in decisions
                ]
            results = list(zip(decisions, done, strict=True))
            discarded = [d.doc_id for d, result in results if d.choice == "discard" and result.ok]
            notified = 0
            if channel == "mcp" and discarded:
                event = _discard_notice(
                    batch_id, {doc_id: titles[doc_id] for doc_id in discarded}, self.settings
                )
                notified = len(discarded) if await self._notify_discards(event) else 0
            job_id = await self._submit(
                [ArchiveRequest(d.doc_id, r.request_id) for d, r in results if r.request_id]
            )
            for doc_id in discarded:
                await self._settle_files(doc_id)

        applied, refused = [], []
        for decision, result in results:
            # ``_batch_titles`` found every document, so each has a state.
            state = cast("DocumentState", result.state)
            doc_id, choice = decision.doc_id, decision.choice
            if result.code is not None:
                refused.append(
                    RefusedDecision(doc_id=doc_id, choice=choice, state=state, code=result.code)
                )
                continue
            archive = result.request_id is not None
            applied.append(
                AppliedDecision(
                    doc_id=doc_id,
                    choice=choice,
                    state=state,
                    job_id=job_id if archive else None,
                    job_not_submitted=archive and job_id is None,
                )
            )
        return ReviewDecisionResult(applied=applied, refused=refused, notified_discards=notified)

    async def _batch_titles(
        self, conn: aiosqlite.Connection, batch_id: str, decisions: Sequence[Decision]
    ) -> dict[str, str]:
        """The title of each document; ``invalid_argument`` for one outside the batch. A document
        that was decided or changed since the batch opened still names the batch."""
        titles = {}
        for decision in decisions:
            document = await self.documents.get(decision.doc_id, conn=conn)
            if document is None or document.review_batch_id != batch_id:
                raise _invalid("A document is not in this review batch")
            work = document.work_id and await self.works.get(document.work_id, conn=conn)
            titles[document.doc_id] = _title(document, work or None)
        return titles

    async def _notify_discards(self, event: HealthEvent) -> bool:
        try:
            await self._reviews.emit(event)
        except Exception as exc:  # noqa: BLE001 (the discards are committed)
            _log.error("cache.discard_notice_failed", extra={"error": type(exc).__name__})
            return False
        return True

    async def _submit(self, requests: Sequence[ArchiveRequest]) -> str | None:
        """The id of the one job for the committed ``requests``; ``None`` when there are none or
        it could not be submitted, also because the service has no ``submit_archive``."""
        if not requests:
            return None
        if self._submit_archive is None:
            _log.warning("cache.archive_not_submitted", extra={"error": "no submit_archive"})
            return None
        try:
            return await self._submit_archive(requests)
        except Exception as exc:  # noqa: BLE001 (the requests stay in ``pending_archives``)
            _log.warning("cache.archive_not_submitted", extra={"error": type(exc).__name__})
            return None

    # @spec CACHE-30
    async def request_archive(
        self, doc_ids: Sequence[str], *, decided_by: str = "agent", channel: str = "mcp"
    ) -> list[ActionResult]:
        """Row 10, for ``library archive``: record a request for each document, each in its own
        transaction, then submit one job for them. A document under review is refused; it is
        archived through ``decide``."""
        done = {
            doc_id: await self.transition(
                doc_id, Event.ARCHIVE, decided_by=decided_by, channel=channel
            )
            for doc_id in dict.fromkeys(doc_ids)
        }
        job_id = await self._submit(
            [ArchiveRequest(doc_id, r.request_id) for doc_id, r in done.items() if r.request_id]
        )
        return [
            ActionResult(
                id=doc_id,
                ok=result.ok,
                state=result.state,
                job_id=job_id if result.ok else None,
                code=result.code,
                job_not_submitted=result.ok and job_id is None,
            )
            for doc_id, result in done.items()
        ]

    async def pending_archives(self) -> list[ArchiveRequest]:
        """Every recorded archive decision whose document is not archived yet, for the hourly
        reconcile to submit again. Its job may still be running."""
        marks = ", ".join("?" for _ in _ACTIVE)
        async with self.db.read() as conn:
            found = await _all(
                conn,
                "SELECT doc_id, archive_path FROM documents "  # noqa: S608 (parameter marks)
                f"WHERE archive_upload_state = 'pending' AND state IN ({marks}) ORDER BY doc_id",
                _ACTIVE,
            )
        return [ArchiveRequest(doc_id, request_id) for doc_id, request_id in found]

    # @spec CACHE-45
    async def collections(
        self,
        action: str,
        name: str | None = None,
        ids: Sequence[str] = (),
        pin_members: bool = False,
    ) -> CollectionList | CollectionView | CollectionActionResult:
        """The ``collections`` tool. ``pin_members`` is honored only by ``create``.

        Raises ``ToolError``: ``disabled`` while ``cache.collections_enabled`` is off,
        ``invalid_argument`` for a bad argument or a name that is taken, ``not_found`` for an
        unknown collection. An id with no stored work fails only its own item.
        """
        if not self.settings.collections_enabled:
            raise ToolError(ErrorCode.DISABLED, "Collections are disabled")
        if action not in ("create", "add", "remove", "list", "show"):
            raise _invalid("Unknown collections action")
        if action == "list":
            return CollectionList(collections=await self.collections_repo.list_all())
        if name is None or not name.strip() or len(name) > _MAX_NAME:
            raise _invalid(f"A collection name of 1 to {_MAX_NAME} characters is needed")
        if len(ids) > _MAX_COLLECTION_IDS:
            raise _invalid(f"At most {_MAX_COLLECTION_IDS} ids per call")
        if action == "show":
            async with self.db.read() as conn:
                found = await self.collections_repo.get(name, conn=conn)
                if found is None:
                    raise _unknown_collection()
                return CollectionView(
                    name=name,
                    pin_members=found.pin_members,
                    created_at=found.created_at,
                    members=await self.collections_repo.items(name, conn=conn),
                )
        return await self._change_collection(action, name, ids, pin_members)

    async def _change_collection(
        self, action: str, name: str, ids: Sequence[str], pin_members: bool
    ) -> CollectionActionResult:
        """``create``, ``add`` or ``remove``, with the pins it causes, in one transaction."""
        async with self.db.write() as conn:
            found = await self.collections_repo.get(name, conn=conn)
            if action == "create":
                if found is not None:
                    raise _invalid("A collection with this name exists")
                await self.collections_repo.create(
                    conn, name, pin_members=pin_members, now=self.clock.now()
                )
                pins = pin_members
            elif found is None:
                raise _unknown_collection()
            else:
                pins = found.pin_members
            results = [
                await self._change_member(conn, name, raw, remove=action == "remove", pins=pins)
                for raw in dict.fromkeys(ids)
            ]
        return CollectionActionResult(name=name, pin_members=pins, results=results)

    async def _change_member(
        self, conn: aiosqlite.Connection, name: str, raw: str, *, remove: bool, pins: bool
    ) -> CollectionItemResult:
        """Add or remove the work of one id; for a pinning collection, rows 14 and 15."""
        work = await self.works.get(raw, conn=conn)
        if work is None:
            try:
                ident = parse_any(raw)
            except IdentifierError:
                return CollectionItemResult(id=raw, ok=False, code=ErrorCode.INVALID_ARGUMENT)
            work = await self.works.find_by_identifier(ident.scheme, ident.value, conn=conn)
        if work is None:
            return CollectionItemResult(id=raw, ok=False, code=ErrorCode.NOT_FOUND)
        work_id = work.work_id
        if not remove:
            await self.collections_repo.add(conn, name, work_id, now=self.clock.now())
        elif not await self.collections_repo.remove(conn, name, work_id):
            return CollectionItemResult(id=raw, ok=False, work_id=work_id, code=ErrorCode.NOT_FOUND)
        if pins:
            event = Event.COLLECTION_REMOVE if remove else Event.COLLECTION_ADD
            for document in await self.documents.list_by_work(work_id, conn=conn):
                # The table refuses the states a collection does not change.
                await self.transition(document.doc_id, event, conn=conn)
        return CollectionItemResult(id=raw, ok=True, work_id=work_id)

    async def summaries(self, work_ids: list[str]) -> dict[str, list[DocSummary]]:
        """The documents of each work; a work with none has an empty list."""
        found: dict[str, list[DocSummary]] = {}
        for work_id in work_ids:
            found[work_id] = [_summary(row) for row in await self.documents.list_by_work(work_id)]
        return found


def _review_item(
    document: DocumentRow, files: Sequence[FileRow], work: WorkRow | None, now: datetime
) -> ReviewItem:
    title = _title(document, work)
    status = work.integrity_status if work else "unknown"
    changed = status not in ("unknown", document.integrity_at_fetch)
    return ReviewItem(
        doc_id=document.doc_id,
        title=Untrusted(source="cache", content=title),
        citation=Untrusted(source="cache", content=_citation(work) if work else title),
        source=document.source,
        size_bytes=sum(file.size_bytes for file in files),
        age_days=(now - document.cached_at).days,
        times_asked=document.reask_count,
        last_accessed_at=document.last_accessed_at,
        integrity_change=f"{status} since caching" if changed else None,
    )


def _title(document: DocumentRow, work: WorkRow | None) -> str:
    return work.title if work else document.origin_url or document.doc_id


def _citation(work: WorkRow) -> str:
    """One line from the stored CSL snapshot. It needs no extra and no network."""
    csl = json.loads(work.csl_json)
    authors = "; ".join(f"{family}, {given}" if given else family for family, given in _names(csl))
    year = _year(csl)
    parts = [
        " ".join(filter(None, (authors, f"({year})" if year else None))),
        _string(csl, "title") or work.title,
        _string(csl, "container-title"),
    ]
    text = " ".join(f"{part.rstrip('.')}." for part in parts if part)
    doi = _string(csl, "DOI")
    return f"{text} https://doi.org/{doi}" if doi else text


async def _file_use(conn: aiosqlite.Connection, sha256: str) -> FileUse:
    """Who needs the file. A discard needs it until its own purge, which can be later than
    ``trash_until`` when its notice was missed."""
    marks = ", ".join("?" for _ in _ACTIVE)
    ((rows, live, waiting),) = await _all(
        conn,
        f"SELECT count(*), max(d.state IN ({marks})), "  # noqa: S608 (parameter marks)
        "max(d.state = 'discarded' AND d.purged_at IS NULL) "
        "FROM files f JOIN documents d ON d.doc_id = f.doc_id WHERE f.sha256 = ?",
        (*_ACTIVE, sha256),
    )
    if not rows:
        return "unknown"
    return "live" if live else "trash" if waiting else "unused"


def _stored_names(files: Sequence[FileRow]) -> set[str]:
    return {_stored_name(f.sha256, f.storage_path) for f in files if f.storage_path}


def _stored_name(sha256: str, storage_path: str) -> str:
    return f"{sha256}{Path(storage_path).suffix}"


def _notice_check(doc_id: str) -> str:
    """The ``maintenance_runs.check_name`` of an announced discard."""
    return f"trash_purge_notice:{doc_id}"


def _notice_title(title: str, doc_id: str) -> str:
    """One line per item, whatever the title holds."""
    return " ".join(title.split())[:_TITLE_CHARS] or doc_id


def _discard_notice(batch_id: str, titles: dict[str, str], settings: CacheSettings) -> HealthEvent:
    """The notice of discards through MCP, by document id."""
    count = len(titles)
    # The undo comes first, because a long notification is cut at its end.
    days = f"{settings.trash_days} day{'' if settings.trash_days == 1 else 's'}"
    lines = [f"To undo within {days}, use library with restore."]
    shown = list(titles.items())[:_NOTICE_TITLES]
    lines += [_notice_title(title, doc_id) for doc_id, title in shown]
    if count > len(shown):
        lines.append(f"and {count - len(shown)} more")
    # A document is discarded once per batch, so the ids tell two calls at one moment apart.
    digest = hashlib.sha256("\n".join(sorted(titles)).encode("utf-8")).hexdigest()[:32]
    return HealthEvent(
        "cache_mcp_discard",
        f"An agent discarded {count} cached {'item' if count == 1 else 'items'}",
        "warning",
        "/ui/archive",
        f"mcp-discard:{batch_id}:{digest}",
        body="\n".join(lines),
        urgent=True,  # the owner can only catch a wrong discard in time (LLD-cache-v2 2.5)
    )


def _purge_notice(items: Sequence[_Discarded], now: datetime) -> HealthEvent:
    lines = []
    for item in items:
        title = _notice_title(item.title, item.doc_id)
        until = item.trash_until.astimezone(UTC)
        undo = f"undo until {until:%Y-%m-%d %H:%M} UTC" if until > now else "undo period over"
        lines.append(f"{title} ({undo})")
    # The key names the discards, so a repeat after a crash is not sent twice and a second
    # notice on the same day for other items is not swallowed.
    ids = "\n".join(f"{item.doc_id} {_iso(item.trash_until)}" for item in items)
    digest = hashlib.sha256(ids.encode("utf-8")).hexdigest()[:32]
    noun = "item" if len(items) == 1 else "items"
    return HealthEvent(
        "cache_trash_purge_notice",
        f"{len(items)} discarded {noun} will be deleted soon",
        "warning",
        "/ui/archive",
        f"purge-notice:{digest}",
        body="\n".join(lines),
        urgent=True,  # the owner can only catch a wrong discard in time (LLD-cache-v2 2.5)
    )


# These run in a worker thread.


def _remove(*paths: Path) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def _remove_copies(sha256: str, paths: Sequence[Path]) -> None:
    """Remove those of ``paths`` that hold the bytes of the hash. Only a missing file is passed
    over: any other error is raised, so the caller tries again later."""
    for path in paths:
        try:
            with path.open("rb") as file:
                same = hashlib.file_digest(file, "sha256").hexdigest() == sha256
        except FileNotFoundError:
            continue
        if same:
            _remove(path)


def _keep_one(keep: Path, other: Path) -> bool:
    """Leave the file only at ``keep``; whether it is there. Both have the same bytes."""
    if keep.exists():
        other.unlink(missing_ok=True)
    elif other.exists():
        keep.parent.mkdir(parents=True, exist_ok=True)
        os.replace(other, keep)
    else:
        return False
    return True


def _invalid(message: str) -> ToolError:
    return ToolError(ErrorCode.INVALID_ARGUMENT, message)


def _unknown_batch() -> ToolError:
    return ToolError(ErrorCode.NOT_FOUND, "No review batch has this id")


def _closed_batch() -> ToolError:
    return _invalid("This review batch is closed")


def _unknown_collection() -> ToolError:
    return ToolError(ErrorCode.NOT_FOUND, "No collection has this name")


def _summary(document: DocumentRow) -> DocSummary:
    summary = DocSummary.model_validate(document.model_dump(include=set(DocSummary.model_fields)))
    if document.state == "archived":
        return summary
    return summary.model_copy(update={"archive_path": None})  # it may hold a request id


def _actor(event: Event, decided_by: str | None, channel: str | None) -> tuple[str | None, ...]:
    """Who acts; ``ARCHIVE_VERIFIED`` takes it from the document later."""
    if event in _SYSTEM_EVENTS:
        return _SYSTEM_EVENTS[event]
    allowed = (decided_by, channel) in _PEOPLE
    if event is Event.FETCH:
        allowed = allowed or (decided_by, channel) == ("system", "system")
    if event is not Event.ARCHIVE_VERIFIED and not allowed:
        raise ValueError(f"{event}: not an actor: {decided_by!r} on {channel!r}")
    return decided_by, channel


def _require(
    doc_id: str,
    event: Event,
    batch_id: str | None,
    archive_path: str | None,
    request_id: str | None,
    new: tuple[DocumentRow, FileRow] | None,
) -> None:
    """The arguments that only some events take."""
    if event in (Event.REVIEW_DUE, Event.BATCH_CLOSE, Event.KEEP) and batch_id is None:
        raise ValueError(f"{event} needs a batch_id")
    if event is Event.ARCHIVE_VERIFIED and not (archive_path and request_id):
        raise ValueError(f"{event} needs an archive_path and a request_id")
    if event is Event.FETCH and (new is None or new[0].doc_id != doc_id):
        raise ValueError(f"{event} needs the new document {doc_id}")


def _in_reach(document: DocumentRow, batch_id: str | None) -> bool:
    """Whether an archive or discard may apply: a review decision to an ``expiring`` document
    (``_changes`` matched the batch), an action outside a review to the other active ones."""
    if batch_id is not None:
        return document.state == "expiring"
    return document.state in ("cached", "pinned", "kept")


def _verified(now: datetime) -> dict[str, Any]:
    """Rows 4 and 10, once the copy is verified."""
    return {"state": "archived", "archived_at": now, "expires_at": None, "next_ask_at": None}


def _pinned(document: DocumentRow, event: Event, now: datetime) -> dict[str, Any] | None:
    """Rows 8, 12 and 14."""
    state = document.state
    if event is Event.COLLECTION_ADD:
        if state == "pinned":
            return {}
        return _pin(now) if state in ("cached", "kept", "expiring") else None
    # A direct pin of a collection's pin only records that it is direct.
    if state == "pinned":
        return {} if document.pin_direct else {"pin_direct": True}
    if state in ("cached", "kept", "expiring"):
        return _pin(now) | {"pin_direct": True}
    return None


def _pin(now: datetime) -> dict[str, Any]:
    return {"state": "pinned", "pinned_at": now, "expires_at": None, "next_ask_at": None}


def _refused(state: DocumentState) -> TransitionResult:
    return TransitionResult(False, state, state, ErrorCode.INVALID_ARGUMENT)
