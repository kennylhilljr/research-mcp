"""The ``cache.db`` repositories the M2 services share (LLD-cache-v2 3.1, 3.4, 3.5).

``WorksRepo``, ``DocumentsRepo``, ``ChunksRepo`` and ``OutboxRepo``. A method that can be part
of a larger transaction takes the open connection of ``Database.write()``. It must be given
that connection there: the write lock is not reentrant, so a second ``write()`` would wait
for itself. Times come from the caller, and every value reaches SQL as a parameter
(SEC-INV-8).

``CacheService.fetch`` is steps 1 to 5 of the fetch pipeline (LLD-cache-v2 5.2) for one item.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import urlsplit

import aiosqlite
import anyio
from pydantic import BaseModel, ConfigDict
from ulid import ULID

from research_mcp.core.envelope import Untrusted
from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, IdentifierError, normalize_url, parse_any, title_key
from research_mcp.core.models import Clock, DownloadedFile, OaLocation, Work, WorkRecord
from research_mcp.platform.download import Downloader, DownloadPolicy

# The row helpers of the platform stores, so both write times and booleans the same way.
from research_mcp.platform.stores import Database, _insert, _iso, _Row, _select
from research_mcp.services.works import WorksService, to_csl
from research_mcp.settings import Settings
from research_mcp.sources.registry import SourceRegistry, default_has_extra

if TYPE_CHECKING:
    # ``lifecycle`` imports this module, so it is only imported for types here.
    from research_mcp.services.lifecycle import LifecycleService

DocumentState = Literal["cached", "pinned", "expiring", "kept", "archived", "discarded"]
ExtractStatus = Literal["pending", "ok", "extract_failed", "needs_ocr"]
# The ``from_state`` of a document that did not exist before (LLD-cache-v2 5.2 step 5).
NO_STATE = "(none)"

PDF_INSTALL_HINT = "uv tool install 'research-mcp[pdf]'"
# The ``source`` of a document fetched from a URL of the caller; no adapter has this id.
CALLER_SOURCE = "caller"
_PDF_TYPE = "application/pdf"
_MEDIA_TYPES = frozenset({_PDF_TYPE, "text/html"})
# The preference order of CACHE-FR-1, and the class of each source that reports a location.
# No setting holds the order yet, so this is the configured one.
_PREFERENCE = (
    "publisher", "arxiv", "pmc", "repository", "unpaywall", "openalex", "core", "osf",
)  # fmt: skip
_SOURCE_CLASS = {
    "doaj": "publisher",
    "ietf": "publisher",
    "nist": "publisher",
    "arxiv": "arxiv",
    "europe_pmc": "pmc",
    "biorxiv": "repository",
    "medrxiv": "repository",
    "hal": "repository",
    "zenodo": "repository",
    "openaire": "repository",
    "loc": "repository",
    "dspace": "repository",
    "unpaywall": "unpaywall",
    "openalex": "openalex",
    "semantic_scholar": "openalex",
    "core": "core",
    "osf": "osf",
}
_KINDS = {"pdf": 0, "html": 1, "landing": 2}
_RETRYABLE = frozenset(
    {ErrorCode.UPSTREAM_ERROR, ErrorCode.UPSTREAM_TIMEOUT, ErrorCode.RATE_LIMITED}
)
_SUMMARY_CHARS = 600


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


class FetchResult(BaseModel):
    """What ``fetch`` returns for one item (contract: cache tools v1)."""

    model_config = ConfigDict(frozen=True, defer_build=True)

    doc_id: str
    work_id: str | None
    state: DocumentState
    title: Untrusted
    kind: Literal["pdf", "html", "text"]
    source: str
    final_url: str | None
    license: str | None
    oa_status: str | None
    expires_at: datetime | None
    pages: int | None
    chunks: int
    coverage: float
    extract_status: ExtractStatus
    summary: Untrusted
    reused: bool


class _Request(NamedTuple):
    ident: Identifier
    url: str | None  # set only for a URL that is downloaded as it is


class _Target(NamedTuple):
    """One place to download from, and what the document records about it."""

    location: OaLocation
    identifier: str
    prefer: list[str]
    landing_url: str | None = None
    oa_status: str | None = None


def _invalid() -> ToolError:
    return ToolError(ErrorCode.INVALID_ARGUMENT, "fetch needs an identifier or an https URL")


# @spec CACHE-11
def _parse(text: str) -> _Request:
    """Step 1: an identifier ``core.ids`` can parse, or an ``https`` URL.

    A URL that names an identifier (a DOI or arXiv link) is that identifier.
    """
    text = text.strip()
    # Also after a prefix such as ``doi:``, which the normalizers would strip.
    if re.search(r"(?:^|:)\s*(?:http|file):", text, flags=re.I):
        raise _invalid()
    bare = text[4:].strip() if text[:4].lower() == "url:" else text
    is_https = bare.lower().startswith("https://")
    try:
        ident = parse_any(text)
    except IdentifierError:
        if not is_https:
            raise _invalid() from None
        try:
            ident = Identifier("url", normalize_url(bare))
        except IdentifierError:
            raise _invalid() from None
    if ident.scheme != "url":
        return _Request(ident, None)
    if not is_https:
        raise _invalid()
    return _Request(ident, bare)


def _is_pdf(location: OaLocation) -> bool:
    return location.kind == "pdf" or urlsplit(location.url).path.lower().endswith(".pdf")


def _pdf_unconfigured() -> ToolError:
    return ToolError(
        ErrorCode.UNCONFIGURED,
        f"The optional extra `pdf` is not installed. Install it: `{PDF_INSTALL_HINT}`",
    )


def _newest(documents: Sequence[DocumentRow]) -> DocumentRow | None:
    return max(documents, key=lambda d: (d.cached_at, d.doc_id), default=None)


def _live(documents: Sequence[DocumentRow]) -> DocumentRow | None:
    return _newest([d for d in documents if d.state != "discarded"])


def _recipe_target(document: DocumentRow) -> _Target | None:
    """The stored recipe as a target; ``None`` when it does not say where from."""
    recipe = json.loads(document.fetch_recipe_json)
    url, source = recipe.get("url"), recipe.get("source")
    if not url or not source:
        return None
    kind = recipe.get("kind") or ("pdf" if document.kind == "pdf" else "html")
    return _Target(
        OaLocation.model_validate(
            {
                "url": url,
                "source": source,
                "kind": kind,
                "license": document.license,
                "version": recipe.get("version"),
            }
        ),
        identifier=recipe.get("identifier", ""),
        prefer=recipe.get("prefer", []),
        landing_url=document.landing_url,
        oa_status=document.oa_status,
    )


class CacheService:
    def __init__(
        self,
        db: Database,
        *,
        works: WorksService,
        registry: SourceRegistry,
        downloader: Downloader,
        lifecycle: LifecycleService,
        clock: Clock,
        settings: Settings,
        has_extra: Callable[[str], bool] = default_has_extra,
    ) -> None:
        self.db = db
        self._works = works
        self._registry = registry
        self._downloader = downloader
        self._lifecycle = lifecycle
        self._clock = clock
        self._settings = settings
        self._has_extra = has_extra
        self.works_repo = WorksRepo(db)
        self.documents = DocumentsRepo(db)
        self.chunks = ChunksRepo(db)
        # A lock per identifier with the number of calls that use it.
        self._locks: dict[tuple[str, str], tuple[anyio.Lock, int]] = {}

    # @spec CACHE-10, CACHE-12
    async def fetch(
        self, id_or_url: str, *, prefer: Sequence[str] = (), pin: bool = False
    ) -> FetchResult:
        """One work or URL, from the cache or downloaded and stored as ``cached``.

        ``prefer`` names source ids or classes of ``_PREFERENCE``, best first. The document
        keeps ``extract_status = 'pending'``; nothing is extracted here.
        """
        request = _parse(id_or_url)
        async with self._single(request.ident):
            return await self._fetch(id_or_url, request, list(prefer), pin)

    @asynccontextmanager
    async def _single(self, ident: Identifier) -> AsyncIterator[None]:
        """One fetch of an identifier at a time, so a second one finds the first's document."""
        key = (ident.scheme, ident.value)
        lock, users = self._locks.get(key) or (anyio.Lock(), 0)
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks.pop(key)
            if users > 1:
                self._locks[key] = (lock, users - 1)

    async def _fetch(
        self, id_or_url: str, request: _Request, prefer: list[str], pin: bool
    ) -> FetchResult:
        ident = request.ident
        work: Work | None = None
        row = await self.works_repo.find_by_identifier(ident.scheme, ident.value)
        documents = await self.documents.list_by_work(row.work_id) if row else []
        if not documents and request.url is None:
            work, _ = await self._works.get_work(id_or_url.strip())
            # The work may be cached under another of its identifiers.
            for other in work.ids:
                row = row or await self.works_repo.find_by_identifier(other.scheme, other.value)
            documents = await self.documents.list_by_work(row.work_id) if row else []

        if (found := _live(documents)) is not None:
            return await self._reuse(found, pin)

        discarded = _newest(documents)
        target = _recipe_target(discarded) if discarded else None
        if row is not None and target is not None:
            downloaded = await self._download(target.location)
            return await self._record(row.work_id, None, target, downloaded, pin)

        if request.url is not None:
            work = _caller_work(ident)
            targets = [_caller_target(request.url, ident, prefer)]
        else:
            if work is None:
                work, _ = await self._works.get_work(id_or_url.strip())
            targets = self._targets(work, ident, prefer)
        target, downloaded = await self._first(targets)
        return await self._record(None, work, target, downloaded, pin)

    def _targets(self, work: Work, ident: Identifier, prefer: list[str]) -> list[_Target]:
        """The locations of ``work``, best first: by ``prefer``, then files before landing
        pages, then the order of CACHE-FR-1."""

        def order(location: OaLocation) -> tuple[int, bool, int, int]:
            registered = self._registry.get(location.source)
            kind = (registered.spec.instance_of if registered else None) or location.source
            group = _SOURCE_CLASS.get(kind, "")
            wanted = next(
                (i for i, name in enumerate(prefer) if name in (location.source, group)),
                len(prefer),
            )
            rank = _PREFERENCE.index(group) if group else len(_PREFERENCE)
            return wanted, location.kind == "landing", rank, _KINDS[location.kind]

        landing = next((x.url for x in work.oa_locations if x.kind == "landing"), None)
        return [
            _Target(location, f"{ident.scheme}:{ident.value}", prefer, landing)
            for location in sorted(work.oa_locations, key=order)
        ]

    async def _first(self, targets: Sequence[_Target]) -> tuple[_Target, DownloadedFile]:
        """Step 3: try each target until one downloads."""
        failure: ToolError | None = None
        for target in targets:
            try:
                return target, await self._download(target.location)
            except ToolError as exc:
                if exc.code is ErrorCode.UNCONFIGURED:
                    raise
                failure = exc
        raise failure or ToolError(ErrorCode.NOT_FOUND, "No open access location is known")

    # @spec CACHE-10
    async def _download(self, location: OaLocation) -> DownloadedFile:
        """Step 4: refuse a PDF without the extra, then download under the host policy."""
        has_pdf = self._has_extra("pdf")
        if _is_pdf(location) and not has_pdf:
            raise _pdf_unconfigured()
        max_bytes = self._settings.limits.download_bytes
        try:
            if location.source == CALLER_SOURCE:
                policy = DownloadPolicy(_MEDIA_TYPES, max_bytes, public_any=True)
            else:
                hosts = self._registry.policy(location.source).hosts
                policy = DownloadPolicy(_MEDIA_TYPES, max_bytes, allowed_hosts=hosts)
            downloaded = await self._downloader.download(location.url, policy=policy)
        except HttpError as exc:
            raise ToolError(
                exc.code, "The download failed", retryable=exc.code in _RETRYABLE
            ) from None
        if downloaded.media_type == _PDF_TYPE and not has_pdf:
            await self._drop_unused(downloaded)
            raise _pdf_unconfigured()
        return downloaded

    async def _drop_unused(self, downloaded: DownloadedFile) -> None:
        """Remove a downloaded file unless a document uses it. A file row that only shares the
        hash does not: it stays, without its path, when its file leaves the cache."""
        # Under the write lock, so no document can be recorded between check and removal.
        async with self.db.write() as conn:
            path = downloaded.storage_path
            used = await _all(conn, "SELECT 1 FROM files WHERE storage_path = ? LIMIT 1", (path,))
            if not used:
                await anyio.Path(path).unlink(missing_ok=True)

    async def _record(
        self,
        work_id: str | None,
        work: Work | None,
        target: _Target,
        downloaded: DownloadedFile,
        pin: bool,
    ) -> FetchResult:
        """Step 5, in one transaction. ``work`` is stored; ``work_id`` names a stored work."""
        from research_mcp.services.lifecycle import Event

        now = self._clock.now()
        location = target.location
        doc_id = str(ULID())
        recipe = {
            "identifier": target.identifier,
            "url": location.url,
            "source": location.source,
            "prefer": target.prefer,
            "kind": location.kind,
            "version": location.version,
        }
        async with self.db.write() as conn:
            if location.source == CALLER_SOURCE and work is not None:
                # The work of a bare URL knows nothing, so it never updates a stored one.
                url = work.ids[0]
                known = await self.works_repo.find_by_identifier(url.scheme, url.value, conn=conn)
                work_id = known.work_id if known else None
            if work is not None and work_id is None:
                work_id = await self.works_repo.upsert(conn, work, now=now)
            # A fetch under another identifier of the work may have stored it meanwhile.
            stored = str(work_id)  # the caller gives one of ``work`` and ``work_id``
            found = _live(await self.documents.list_by_work(stored, conn=conn))
            if found is None:
                row = await self.works_repo.get(stored, conn=conn)
                document = DocumentRow(
                    doc_id=doc_id,
                    work_id=stored,
                    kind="pdf" if downloaded.media_type == _PDF_TYPE else "html",
                    origin_url=location.url,
                    landing_url=target.landing_url,
                    source=location.source,
                    license=location.license,
                    oa_status=target.oa_status,
                    state="cached",
                    cached_at=now,
                    fetch_recipe_json=json.dumps(recipe),
                    integrity_at_fetch=row.integrity_status if row else "unknown",
                )
                file = FileRow(
                    file_id=str(ULID()),
                    doc_id=doc_id,
                    sha256=downloaded.sha256,
                    size_bytes=downloaded.size,
                    media_type=downloaded.media_type,
                    storage_path=downloaded.storage_path,
                    version_label=location.version,
                    final_url=downloaded.final_url,
                    http_status=downloaded.http_status,
                    etag=downloaded.etag,
                    last_modified=downloaded.last_modified,
                    fetched_at=now,
                )
                events = [Event.FETCH, Event.PIN] if pin else [Event.FETCH]
                for event in events:
                    await self._lifecycle.transition(
                        doc_id,
                        event,
                        decided_by="agent",
                        channel="mcp",
                        new=(document, file) if event is Event.FETCH else None,
                        conn=conn,
                    )
        if found is not None:
            # The unused file stays for orphan cleanup: another fetch may be about to use it.
            return await self._reuse(found, pin)
        return await self._result(doc_id, reused=False)

    async def _reuse(self, document: DocumentRow, pin: bool) -> FetchResult:
        if pin:
            from research_mcp.services.lifecycle import Event

            # The lifecycle table refuses a pin of an archived document, which stays archived.
            await self._lifecycle.transition(
                document.doc_id, Event.PIN, decided_by="agent", channel="mcp"
            )
        return await self._result(document.doc_id, reused=True)

    async def _result(self, doc_id: str, *, reused: bool) -> FetchResult:
        document = await self.documents.get(doc_id)
        if document is None:
            raise ToolError(ErrorCode.NOT_FOUND, "The document no longer exists")
        work = await self.works_repo.get(document.work_id) if document.work_id else None
        files = await self.documents.files(doc_id)
        file = files[-1] if files else None
        chunks = await self.chunks.read(doc_id)
        summary = (work.abstract if work else None) or "\n".join(c.content for c in chunks)[
            :_SUMMARY_CHARS
        ]
        return FetchResult(
            doc_id=doc_id,
            work_id=document.work_id,
            state=document.state,
            title=Untrusted(source="cache", content=work.title if work else ""),
            kind=document.kind,
            source=document.source,
            final_url=file.final_url if file else None,
            license=document.license,
            oa_status=document.oa_status,
            expires_at=document.expires_at,
            pages=file.page_count if file else None,
            chunks=len(chunks),
            coverage=0.0,  # nothing is embedded yet
            extract_status=document.extract_status,
            summary=Untrusted(source="cache", content=summary),
            reused=reused,
        )


def _caller_work(ident: Identifier) -> Work:
    """A URL that names no identifier has no metadata: the work is the URL."""
    return Work(
        ids=[ident],
        title=Untrusted(source=CALLER_SOURCE, content=ident.value),
        authors=[],
        year=None,
        venue=None,
        work_type="webpage",
        abstract=None,
        oa_locations=[],
        found_in=[CALLER_SOURCE],
    )


def _caller_target(url: str, ident: Identifier, prefer: list[str]) -> _Target:
    kind: Literal["pdf", "html"] = "pdf" if urlsplit(url).path.lower().endswith(".pdf") else "html"
    location = OaLocation(url=url, source=CALLER_SOURCE, kind=kind)
    return _Target(location, f"url:{ident.value}", prefer)
