"""The ``cache.db`` repositories the M2 services share (LLD-cache-v2 3.1, 3.4, 3.5).

``WorksRepo``, ``DocumentsRepo``, ``ChunksRepo`` and ``OutboxRepo``. A method that can be part
of a larger transaction takes the open connection of ``Database.write()``. It must be given
that connection there: the write lock is not reentrant, so a second ``write()`` would wait
for itself. Times come from the caller, and every value reaches SQL as a parameter
(SEC-INV-8).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal, NamedTuple

import aiosqlite
from ulid import ULID

from research_mcp.core.ids import Identifier, title_key
from research_mcp.core.models import Work, WorkRecord

# The row helpers of the platform stores, so both write times and booleans the same way.
from research_mcp.platform.stores import Database, _insert, _iso, _Row, _select
from research_mcp.services.works import to_csl

DocumentState = Literal["cached", "pinned", "expiring", "kept", "archived", "discarded"]
ExtractStatus = Literal["pending", "ok", "extract_failed", "needs_ocr"]
# The ``from_state`` of a document that did not exist before (LLD-cache-v2 5.2 step 5).
NO_STATE = "(none)"


class WorkRow(_Row):
    """A row of ``cache.db.works``."""

    work_id: str
    work_type: str
    title: str
    title_key: str
    authors_json: str = "[]"
    first_author_family: str | None = None
    year: int | None = None
    published_at: str | None = None  # an ISO date, not a time
    venue: str | None = None
    abstract: str | None = None
    csl_json: str
    integrity_status: str = "unknown"
    integrity_checked_at: datetime | None = None
    metadata_refreshed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class DocumentRow(_Row):
    """A row of ``cache.db.documents``."""

    doc_id: str
    work_id: str | None = None
    kind: Literal["pdf", "html", "text"]
    origin_url: str | None = None
    landing_url: str | None = None
    source: str
    license: str | None = None
    oa_status: str | None = None
    state: DocumentState
    cached_at: datetime
    expires_at: datetime | None = None
    review_batch_id: str | None = None
    reask_count: int = 0
    next_ask_at: datetime | None = None
    pinned_at: datetime | None = None
    pin_direct: bool = False
    archived_at: datetime | None = None
    archive_path: str | None = None
    archive_fallback: bool = False
    archive_upload_state: Literal["pending", "uploaded", "unknown"] | None = None
    discarded_at: datetime | None = None
    trash_until: datetime | None = None
    purged_at: datetime | None = None
    decided_by: str | None = None
    decided_channel: str | None = None
    last_accessed_at: datetime | None = None
    fetch_recipe_json: str
    extract_status: ExtractStatus = "pending"
    integrity_at_fetch: str = "unknown"


class FileRow(_Row):
    """A row of ``cache.db.files``."""

    file_id: str
    doc_id: str
    sha256: str
    size_bytes: int
    media_type: str
    storage_path: str | None = None
    version_label: str | None = None
    page_count: int | None = None
    final_url: str | None = None
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    fetched_at: datetime


class ExtractionRow(_Row):
    """A row of ``cache.db.extractions``."""

    extraction_id: str
    file_id: str
    parser: str
    parser_version: str
    chunker_version: str
    needs_ocr: bool = False
    extracted_at: datetime


class ChunkRow(_Row):
    """A row of ``cache.db.chunks``."""

    chunk_id: int
    extraction_id: str
    doc_id: str
    ord: int
    page_start: int | None = None
    page_end: int | None = None
    char_start: int | None = None
    char_end: int | None = None
    section: str | None = None
    title: str = ""
    content: str
    content_sha256: str


class DocumentPage(NamedTuple):
    documents: list[DocumentRow]
    next_cursor: str | None


class StateTotal(NamedTuple):
    documents: int
    size_bytes: int


@asynccontextmanager
async def _reading(
    db: Database, conn: aiosqlite.Connection | None
) -> AsyncIterator[aiosqlite.Connection]:
    """``conn`` when the caller has a transaction open, else a reader."""
    if conn is not None:
        yield conn
    else:
        async with db.read() as reader:
            yield reader


@asynccontextmanager
async def _writing(
    db: Database, conn: aiosqlite.Connection | None
) -> AsyncIterator[aiosqlite.Connection]:
    """``conn`` when the caller has a transaction open, else a transaction of its own."""
    if conn is not None:
        yield conn
    else:
        async with db.write() as writer:
            yield writer


async def _all(conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()) -> list[Any]:
    cursor = await conn.execute(sql, params)
    found = await cursor.fetchall()
    await cursor.close()
    return list(found)


async def _execute(conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()) -> int:
    """Run one statement and return the number of rows it changed."""
    cursor = await conn.execute(sql, params)
    changed = cursor.rowcount
    await cursor.close()
    return changed


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# A missing value never erases a stored one: a lookup that one source answered knows less.
# ``title_key`` follows the title and ``first_author_family`` the authors, even when empty.
_UPDATE_WORK = """
UPDATE works SET work_type = :work_type,
  title = coalesce(nullif(:title, ''), title),
  title_key = CASE WHEN :title = '' THEN title_key ELSE :title_key END,
  authors_json = coalesce(nullif(:authors_json, '[]'), authors_json),
  first_author_family = CASE WHEN :authors_json = '[]' THEN first_author_family
    ELSE :first_author_family END,
  year = coalesce(:year, year),
  published_at = coalesce(:published_at, published_at),
  venue = coalesce(:venue, venue),
  abstract = coalesce(:abstract, abstract),
  csl_json = :csl_json,
  metadata_refreshed_at = :now,
  updated_at = :now
WHERE work_id = :work_id
"""
# The hash leaves out the retrieval time, so fetching the same record again only moves the time.
_PUT_SOURCE_RECORD = """
INSERT INTO source_records (source_record_id, work_id, source, upstream_id, adapter_version,
  retrieved_at, payload_sha256, payload_json)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (source, upstream_id, payload_sha256) DO UPDATE SET
  retrieved_at = excluded.retrieved_at,
  adapter_version = excluded.adapter_version,
  payload_json = excluded.payload_json,
  work_id = coalesce(source_records.work_id, excluded.work_id)
"""


class WorksRepo:
    """``works``, ``identifiers`` and ``source_records``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def upsert(
        self,
        conn: aiosqlite.Connection,
        work: Work,
        records: Sequence[WorkRecord] = (),
        *,
        now: datetime,
    ) -> str:
        """Store ``work`` and its source records and return the ``work_id``.

        The work is the one the first known identifier of ``work.ids`` (then of the records)
        points at, else a new one. An identifier that already belongs to another work stays
        with that work and is left out of this work's ``csl_json``. ``integrity_status`` is
        set only on a new work; the integrity service owns it afterwards.
        """
        ids: dict[tuple[str, str], Identifier] = {}
        sources: dict[tuple[str, str], str] = {}
        for ident in work.ids:
            ids.setdefault((ident.scheme, ident.value), ident)
        for record in records:
            for ident in record.ids:
                ids.setdefault((ident.scheme, ident.value), ident)
                sources.setdefault((ident.scheme, ident.value), record.provenance.source)

        work_id = None
        for scheme, value in ids:
            work_id = await self._owner(conn, scheme, value)
            if work_id is not None:
                break
        is_new = work_id is None
        work_id = work_id or str(ULID())

        owned = [
            ident for key, ident in ids.items() if await self._owner(conn, *key) in (None, work_id)
        ]
        stored = await _all(
            conn,
            "SELECT scheme, value FROM identifiers WHERE work_id = ? ORDER BY scheme, value",
            (work_id,),
        )
        known = {(i.scheme, i.value) for i in owned}
        earlier = [Identifier(s, v) for s, v in stored if (s, v) not in known]
        csl = to_csl(work.model_copy(update={"work_id": work_id, "ids": [*owned, *earlier]}))
        if not work.title.content:
            del csl["title"]
        if not is_new:
            old = await _all(conn, "SELECT csl_json FROM works WHERE work_id = ?", (work_id,))
            csl = {**json.loads(old[0][0]), **csl}

        first = work.authors[0] if work.authors else None
        published = next((r.published_at for r in records if r.published_at), None)
        row = WorkRow(
            work_id=work_id,
            work_type=work.work_type,
            title=work.title.content,
            title_key=title_key(work.title.content),
            authors_json=json.dumps([a.model_dump() for a in work.authors]),
            first_author_family=first.family if first else None,
            year=work.year,
            published_at=published.isoformat() if published else None,
            venue=work.venue,
            abstract=work.abstract.content if work.abstract else None,
            csl_json=json.dumps(csl),
            integrity_status=work.integrity_status,
            metadata_refreshed_at=now,
            created_at=now,
            updated_at=now,
        )
        if is_new:
            await _execute(conn, _insert(WorkRow, "works"), row.to_db())
        else:
            params = dict(zip(WorkRow.columns(), row.to_db(), strict=True))
            await _execute(conn, _UPDATE_WORK, {**params, "now": _iso(now)})  # type: ignore[arg-type]

        fallback = work.found_in[0] if work.found_in else "unknown"
        for key, ident in ids.items():
            raw = ident.value if ident.version is None else f"{ident.value}v{ident.version}"
            await _execute(
                conn,
                "INSERT INTO identifiers (scheme, value, raw, work_id, source, first_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (scheme, value) DO NOTHING",
                (*key, raw, work_id, sources.get(key, fallback), _iso(now)),
            )
        for record in records:
            origin = record.provenance
            digest = _sha256(record.model_dump_json(exclude={"provenance": {"retrieved_at"}}))
            await _execute(
                conn,
                _PUT_SOURCE_RECORD,
                (
                    str(ULID()),
                    work_id,
                    origin.source,
                    origin.upstream_id,
                    origin.adapter_version,
                    _iso(origin.retrieved_at),
                    digest,
                    record.model_dump_json(),
                ),
            )
        return work_id

    async def _owner(self, conn: aiosqlite.Connection, scheme: str, value: str) -> str | None:
        found = await _all(
            conn, "SELECT work_id FROM identifiers WHERE scheme = ? AND value = ?", (scheme, value)
        )
        return str(found[0][0]) if found else None

    async def get(
        self, work_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> WorkRow | None:
        async with _reading(self.db, conn) as reader:
            found = await _all(reader, _select(WorkRow, "works") + " WHERE work_id = ?", (work_id,))
        return WorkRow.from_db(found[0]) if found else None

    async def find_by_identifier(
        self, scheme: str, value: str, *, conn: aiosqlite.Connection | None = None
    ) -> WorkRow | None:
        """The work of a normalized identifier (``core.ids.parse_any``)."""
        async with _reading(self.db, conn) as reader:
            owner = await self._owner(reader, scheme, value)
            return None if owner is None else await self.get(owner, conn=reader)


class DocumentsRepo:
    """``documents`` and ``files``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def insert(
        self, conn: aiosqlite.Connection, document: DocumentRow, file: FileRow
    ) -> None:
        if file.doc_id != document.doc_id:
            raise ValueError("the file belongs to another document")
        await _execute(conn, _insert(DocumentRow, "documents"), document.to_db())
        await _execute(conn, _insert(FileRow, "files"), file.to_db())

    async def get(
        self, doc_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> DocumentRow | None:
        found = await self._documents(" WHERE doc_id = ?", (doc_id,), conn)
        return found[0] if found else None

    async def files(
        self, doc_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> list[FileRow]:
        """The files of one document, oldest first."""
        sql = _select(FileRow, "files") + " WHERE doc_id = ? ORDER BY fetched_at, file_id"
        async with _reading(self.db, conn) as reader:
            found = await _all(reader, sql, (doc_id,))
        return [FileRow.from_db(row) for row in found]

    async def list_by_work(
        self, work_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> list[DocumentRow]:
        return await self._documents(" WHERE work_id = ? ORDER BY doc_id", (work_id,), conn)

    async def list_page(
        self,
        states: Sequence[DocumentState] = (),
        *,
        cursor: str | None = None,
        limit: int = 50,
        conn: aiosqlite.Connection | None = None,
    ) -> DocumentPage:
        """One page in ``doc_id`` order, of the given states (none given means all).

        ``next_cursor`` is ``None`` on the last page. It is a plain ``doc_id``: a service that
        hands it to a client wraps it with ``core.budget.encode_cursor``."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        where = " WHERE doc_id > ?"
        if states:
            where += f" AND state IN ({', '.join('?' for _ in states)})"
        found = await self._documents(
            where + " ORDER BY doc_id LIMIT ?", (cursor or "", *states, limit + 1), conn
        )
        page = found[:limit]
        return DocumentPage(page, page[-1].doc_id if len(found) > limit else None)

    async def totals_by_state(
        self, *, conn: aiosqlite.Connection | None = None
    ) -> dict[str, StateTotal]:
        """Documents and recorded file bytes per state; a state with no document is left out.

        The bytes are ``files.size_bytes``, also of files that left the cache, and a file that
        two documents share counts for each. Disk use is measured by ``DiskService``."""
        async with _reading(self.db, conn) as reader:
            found = await _all(
                reader,
                "SELECT d.state, count(DISTINCT d.doc_id), coalesce(sum(f.size_bytes), 0) "
                "FROM documents d LEFT JOIN files f ON f.doc_id = d.doc_id GROUP BY d.state",
            )
        return {str(state): StateTotal(int(n), int(size)) for state, n, size in found}

    async def set_extract_status(
        self, doc_id: str, status: ExtractStatus, *, conn: aiosqlite.Connection | None = None
    ) -> None:
        """A missing document raises ``KeyError``."""
        sql = "UPDATE documents SET extract_status = ? WHERE doc_id = ?"
        async with _writing(self.db, conn) as writer:
            if not await _execute(writer, sql, (status, doc_id)):
                raise KeyError(doc_id)

    async def touch(
        self, doc_id: str, at: datetime, *, conn: aiosqlite.Connection | None = None
    ) -> None:
        """Set ``last_accessed_at``; a missing document raises ``KeyError``."""
        sql = "UPDATE documents SET last_accessed_at = ? WHERE doc_id = ?"
        async with _writing(self.db, conn) as writer:
            if not await _execute(writer, sql, (_iso(at), doc_id)):
                raise KeyError(doc_id)

    async def _documents(
        self, where: str, params: Sequence[Any], conn: aiosqlite.Connection | None
    ) -> list[DocumentRow]:
        async with _reading(self.db, conn) as reader:
            found = await _all(reader, _select(DocumentRow, "documents") + where, params)
        return [DocumentRow.from_db(row) for row in found]


class ChunksRepo:
    """``extractions`` and ``chunks``; the schema triggers keep ``chunks_fts`` current."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # @spec CACHE-18
    async def replace(
        self,
        conn: aiosqlite.Connection,
        doc_id: str,
        extraction: ExtractionRow,
        chunks: Sequence[Mapping[str, Any]],
    ) -> None:
        """Make ``extraction`` and ``chunks`` (as ``chunking.chunk`` returns them) the only
        ones of the document. ``extraction.file_id`` must be a file of ``doc_id``."""
        owned = await _all(
            conn,
            "SELECT 1 FROM files WHERE file_id = ? AND doc_id = ?",
            (extraction.file_id, doc_id),
        )
        if not owned:
            raise KeyError(extraction.file_id)
        await _execute(conn, "DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        await _execute(
            conn,
            "DELETE FROM extractions WHERE file_id IN (SELECT file_id FROM files WHERE doc_id = ?)",
            (doc_id,),
        )
        await _execute(conn, _insert(ExtractionRow, "extractions"), extraction.to_db())
        # ``chunk_id`` is left to SQLite.
        columns = ChunkRow.columns()[1:]
        sql = (
            f"INSERT INTO chunks ({', '.join(columns)}) "  # noqa: S608 (model fields)
            f"VALUES ({', '.join('?' for _ in columns)})"
        )
        for chunk in chunks:
            row = ChunkRow.model_validate(
                {
                    **chunk,
                    "chunk_id": 0,
                    "extraction_id": extraction.extraction_id,
                    "doc_id": doc_id,
                    "content_sha256": _sha256(chunk["content"]),
                }
            )
            await _execute(conn, sql, row.to_db()[1:])

    async def extraction(
        self, doc_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> ExtractionRow | None:
        columns = ", ".join(f"e.{name}" for name in ExtractionRow.columns())
        sql = (
            f"SELECT {columns} FROM extractions e JOIN files f "  # noqa: S608 (model fields)
            "ON f.file_id = e.file_id WHERE f.doc_id = ?"
        )
        async with _reading(self.db, conn) as reader:
            found = await _all(reader, sql, (doc_id,))
        return ExtractionRow.from_db(found[0]) if found else None

    async def read(
        self, doc_id: str, *, conn: aiosqlite.Connection | None = None
    ) -> list[ChunkRow]:
        """Every chunk of the document, in ``ord`` order."""
        return await self._chunks(doc_id, "", (), conn)

    async def by_pages(
        self, doc_id: str, first: int, last: int, *, conn: aiosqlite.Connection | None = None
    ) -> list[ChunkRow]:
        """The chunks that hold any text of pages ``first`` to ``last``, inclusive."""
        return await self._chunks(
            doc_id, " AND page_end >= ? AND page_start <= ?", (first, last), conn
        )

    async def by_section(
        self, doc_id: str, section: str, *, conn: aiosqlite.Connection | None = None
    ) -> list[ChunkRow]:
        """The chunks under a heading that equals ``section``, ignoring case."""
        # Matched here because SQLite folds the case of ASCII letters only.
        wanted = section.casefold()
        return [
            row
            for row in await self.read(doc_id, conn=conn)
            if row.section is not None and row.section.casefold() == wanted
        ]

    async def by_range(
        self, doc_id: str, first: int, last: int, *, conn: aiosqlite.Connection | None = None
    ) -> list[ChunkRow]:
        """The chunks with ``first <= ord <= last``."""
        return await self._chunks(doc_id, " AND ord BETWEEN ? AND ?", (first, last), conn)

    async def _chunks(
        self,
        doc_id: str,
        condition: str,
        params: Sequence[Any],
        conn: aiosqlite.Connection | None,
    ) -> list[ChunkRow]:
        sql = _select(ChunkRow, "chunks") + " WHERE doc_id = ?" + condition + " ORDER BY ord"
        async with _reading(self.db, conn) as reader:
            found = await _all(reader, sql, (doc_id, *params))
        return [ChunkRow.from_db(row) for row in found]


class OutboxRepo:
    """Adds ``outbox`` rows in the transaction that changes the document (LLD-cache-v2 3.5).

    ``CacheStore`` drains and deletes them."""

    # @spec CACHE-30
    async def add_transition(
        self,
        conn: aiosqlite.Connection,
        *,
        doc_id: str,
        batch_id: str | None,
        from_state: str,
        to_state: DocumentState,
        decided_by: str,
        channel: str,
        ts: datetime,
    ) -> None:
        """A state change that happened; ``from_state`` is ``NO_STATE`` for a new document."""
        await self._add(
            conn,
            "transition",
            ts,
            doc_id=doc_id,
            batch_id=batch_id,
            from_state=from_state,
            to_state=to_state,
            decided_by=decided_by,
            channel=channel,
        )

    async def add_decision(
        self,
        conn: aiosqlite.Connection,
        *,
        doc_id: str,
        batch_id: str | None,
        from_state: str,
        to_state: DocumentState,
        decided_by: str,
        channel: str,
        ts: datetime,
    ) -> None:
        """A decision that takes effect later, such as an archive request."""
        await self._add(
            conn,
            "decision",
            ts,
            doc_id=doc_id,
            batch_id=batch_id,
            from_state=from_state,
            to_state=to_state,
            decided_by=decided_by,
            channel=channel,
        )

    async def _add(
        self,
        conn: aiosqlite.Connection,
        kind: Literal["transition", "decision"],
        ts: datetime,
        **payload: str | None,
    ) -> None:
        at = _iso(ts)
        await _execute(
            conn,
            "INSERT INTO outbox (ts, kind, payload_json) VALUES (?, ?, ?)",
            (at, kind, json.dumps({**payload, "ts": at})),
        )
