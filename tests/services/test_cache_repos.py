"""The ``cache.db`` repositories against the real schema of migration 0001."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from research_mcp.core.envelope import Untrusted
from research_mcp.core.ids import Identifier
from research_mcp.core.models import Author, Provenance, Work, WorkRecord
from research_mcp.platform.stores import CACHE_MIGRATIONS, CacheStore, Database, Migrator
from research_mcp.services.cache import (
    NO_STATE,
    ChunksRepo,
    DocumentRow,
    DocumentsRepo,
    ExtractionRow,
    FileRow,
    OutboxRepo,
    StateTotal,
    WorksRepo,
)
from research_mcp.services.chunking import chunk

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
DOI = Identifier("doi", "10.1000/one")
ARXIV = Identifier("arxiv", "2401.00001", 2)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    yield database
    await database.close()


def _work(*ids: Identifier, title: str = "A Study of Things", **fields: Any) -> Work:
    values: dict[str, Any] = {
        "authors": [Author(name="Ada Lovelace", family="Lovelace")],
        "year": 2024,
        "venue": "Journal",
        "work_type": "article",
        "abstract": Untrusted(source="crossref", content="An abstract."),
        "oa_locations": [],
        "found_in": ["crossref"],
        **fields,
    }
    return Work(ids=list(ids), title=Untrusted(source="crossref", content=title), **values)


def _record(*ids: Identifier, source: str = "crossref", at: datetime = NOW) -> WorkRecord:
    return WorkRecord(
        ids=list(ids),
        title="A Study of Things",
        published_at=date(2024, 3, 1),
        provenance=Provenance(
            source=source, upstream_id="u1", adapter_version="1", retrieved_at=at
        ),
    )


async def _upsert(db: Database, work: Work, *records: WorkRecord, at: datetime = NOW) -> str:
    async with db.write() as conn:
        return await WorksRepo(db).upsert(conn, work, records, now=at)


async def _rows(db: Database, sql: str) -> list[tuple[Any, ...]]:
    async with db.read() as conn:
        cursor = await conn.execute(sql)
        return [tuple(row) for row in await cursor.fetchall()]


def _document(doc_id: str, **fields: Any) -> DocumentRow:
    values: dict[str, Any] = {
        "kind": "pdf",
        "source": "arxiv",
        "state": "cached",
        "cached_at": NOW,
        "expires_at": NOW + timedelta(days=120),
        "fetch_recipe_json": "{}",
        **fields,
    }
    return DocumentRow(doc_id=doc_id, **values)


def _file(doc_id: str, size: int = 10) -> FileRow:
    return FileRow(
        file_id=f"f-{doc_id}",
        doc_id=doc_id,
        sha256="a" * 64,
        size_bytes=size,
        media_type="application/pdf",
        fetched_at=NOW,
    )


async def _insert(db: Database, doc_id: str, size: int = 10, **fields: Any) -> DocumentRow:
    document = _document(doc_id, **fields)
    async with db.write() as conn:
        await DocumentsRepo(db).insert(conn, document, _file(doc_id, size))
    return document


@pytest.mark.anyio
async def test_upsert_stores_work_identifiers_and_records(db: Database) -> None:
    repo = WorksRepo(db)
    work_id = await _upsert(db, _work(DOI, ARXIV), _record(DOI))

    for ident in (DOI, ARXIV):
        found = await repo.find_by_identifier(ident.scheme, ident.value)
        assert found is not None and found.work_id == work_id
    row = await repo.get(work_id)
    assert row is not None
    assert (row.title_key, row.first_author_family) == ("study things", "Lovelace")
    assert row.published_at == "2024-03-01"
    csl = json.loads(row.csl_json)
    assert csl["id"] == work_id and csl["DOI"] == DOI.value
    assert await _rows(db, "SELECT scheme, raw, source FROM identifiers ORDER BY scheme") == [
        ("arxiv", "2401.00001v2", "crossref"),
        ("doi", DOI.value, "crossref"),
    ]
    assert await repo.find_by_identifier("doi", "10.1000/none") is None
    assert await repo.get("missing") is None


@pytest.mark.anyio
async def test_upsert_again_updates_without_erasing(db: Database) -> None:
    first = await _upsert(db, _work(DOI), _record(DOI))
    sparse = _work(DOI, ARXIV, title="New Title", authors=[], year=None, venue=None, abstract=None)
    again = await _upsert(db, sparse, _record(DOI, at=LATER), at=LATER)

    assert again == first
    row = await WorksRepo(db).get(first)
    assert row is not None
    assert (row.title, row.year, row.venue, row.abstract) == (
        "New Title",
        2024,
        "Journal",
        "An abstract.",
    )
    assert (row.created_at, row.updated_at) == (NOW, LATER)
    csl = json.loads(row.csl_json)
    assert csl["title"] == "New Title" and csl["container-title"] == "Journal"
    assert csl["author"] == [{"family": "Lovelace", "given": "Ada"}]
    # The same record fetched later is one row with the newer time, in the payload too.
    ((retrieved_at, payload),) = await _rows(
        db, "SELECT retrieved_at, payload_json FROM source_records"
    )
    assert retrieved_at == LATER.isoformat()
    assert WorkRecord.model_validate_json(payload).provenance.retrieved_at == LATER


@pytest.mark.anyio
async def test_a_new_title_or_author_list_replaces_what_is_derived_from_it(db: Database) -> None:
    work_id = await _upsert(db, _work(DOI))
    group = [Author(name="The Example Consortium")]
    await _upsert(db, _work(DOI, title="A", authors=group), at=LATER)

    row = await WorksRepo(db).get(work_id)
    assert row is not None
    assert (row.title, row.title_key) == ("A", "")
    assert [a["name"] for a in json.loads(row.authors_json)] == ["The Example Consortium"]
    assert row.first_author_family is None

    # A lookup with neither a title nor authors keeps each pair as it was.
    await _upsert(db, _work(DOI, title="Study", authors=[Author(name="B Li", family="Li")]))
    await _upsert(db, _work(DOI, title="", authors=[]))
    row = await WorksRepo(db).get(work_id)
    assert row is not None
    assert (row.title, row.title_key, row.first_author_family) == ("Study", "study", "Li")


@pytest.mark.anyio
async def test_identifiers_of_another_work_are_never_overwritten(db: Database) -> None:
    other_doi = Identifier("doi", "10.1000/two")
    pmid = Identifier("pmid", "42")
    one = await _upsert(db, _work(DOI))
    two = await _upsert(db, _work(other_doi, title="Other"))

    assert await _upsert(db, _work(DOI, other_doi, pmid), at=LATER) == one

    repo = WorksRepo(db)
    owners = {
        ident: found.work_id
        for ident in (DOI, other_doi, pmid)
        if (found := await repo.find_by_identifier(ident.scheme, ident.value)) is not None
    }
    assert owners == {DOI: one, other_doi: two, pmid: one}
    untouched = await repo.get(two)
    assert untouched is not None and untouched.title == "Other"


@pytest.mark.anyio
async def test_documents_insert_get_list_and_totals(db: Database) -> None:
    repo = DocumentsRepo(db)
    work_id = await _upsert(db, _work(DOI))
    first = await _insert(db, "d1", 10, work_id=work_id)
    await _insert(db, "d2", 20, state="pinned", expires_at=None, pin_direct=True)
    await _insert(db, "d3", 30)

    assert await repo.get("d1") == first
    assert await repo.get("nope") is None
    assert await repo.files("d1") == [_file("d1")]
    assert await repo.list_by_work(work_id) == [first]

    page = await repo.list_page(["cached"], limit=1)
    assert [d.doc_id for d in page.documents] == ["d1"] and page.next_cursor == "d1"
    page = await repo.list_page(["cached"], cursor=page.next_cursor, limit=1)
    assert [d.doc_id for d in page.documents] == ["d3"] and page.next_cursor is None
    assert [d.doc_id for d in (await repo.list_page()).documents] == ["d1", "d2", "d3"]
    with pytest.raises(ValueError):
        await repo.list_page(limit=0)

    assert await repo.totals_by_state() == {
        "cached": StateTotal(2, 40),
        "pinned": StateTotal(1, 20),
    }


@pytest.mark.anyio
async def test_documents_status_and_last_access(db: Database) -> None:
    repo = DocumentsRepo(db)
    await _insert(db, "d1")

    await repo.set_extract_status("d1", "needs_ocr")
    async with db.write() as conn:
        await repo.touch("d1", LATER, conn=conn)

    found = await repo.get("d1")
    assert found is not None
    assert (found.extract_status, found.last_accessed_at) == ("needs_ocr", LATER)
    with pytest.raises(KeyError):
        await repo.set_extract_status("nope", "ok")
    with pytest.raises(KeyError):
        await repo.touch("nope", LATER)


def _extraction(extraction_id: str, chunker: str = "2.0") -> ExtractionRow:
    return ExtractionRow(
        extraction_id=extraction_id,
        file_id="f-d1",
        parser="pymupdf",
        parser_version="1.24",
        chunker_version=chunker,
        extracted_at=NOW,
    )


async def _matches(db: Database, word: str) -> int:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (word,)
        )
        found = await cursor.fetchone()
    assert found is not None
    return int(found[0])


@pytest.mark.anyio
async def test_replace_records_the_extraction_and_swaps_chunks(db: Database) -> None:
    """@spec CACHE-18: the extraction row records parser, parser and chunker version."""
    repo = ChunksRepo(db)
    await _insert(db, "d1")
    old = chunk(["obsolete words here"], title="T")
    async with db.write() as conn:
        await repo.replace(conn, "d1", _extraction("e1", "1.0"), old)
    new = chunk(
        ["alpha page", "beta page", "gamma page"],
        [
            {"title": "Méthodes", "page": 2},
            {"title": "References", "page": 3},
        ],
        title="T",
    )
    async with db.write() as conn:
        await repo.replace(conn, "d1", _extraction("e2"), new)

    assert await repo.extraction("d1") == _extraction("e2")
    stored = await repo.read("d1")
    assert [c.content for c in stored] == ["alpha page", "beta page", "gamma page"]
    assert all(c.extraction_id == "e2" and len(c.content_sha256) == 64 for c in stored)
    assert await _matches(db, "obsolete") == 0 and await _matches(db, "beta") == 1
    assert await repo.by_pages("d1", 2, 3) == stored[1:]
    assert await repo.by_section("d1", "MÉTHODES") == [stored[1]]
    assert await repo.by_range("d1", 0, 1) == stored[:2]


@pytest.mark.anyio
async def test_reads_on_the_callers_connection_see_uncommitted_writes(db: Database) -> None:
    documents, chunks = DocumentsRepo(db), ChunksRepo(db)
    text = chunk(["alpha page", "beta page"], [{"title": "Methods", "page": 2}])
    async with db.write() as conn:
        await documents.insert(conn, _document("d1"), _file("d1"))
        await chunks.replace(conn, "d1", _extraction("e1"), text)

        page = await documents.list_page(["cached"], conn=conn)
        assert [d.doc_id for d in page.documents] == ["d1"]
        assert await documents.totals_by_state(conn=conn) == {"cached": StateTotal(1, 10)}
        stored = await chunks.read("d1", conn=conn)
        assert len(stored) == 2
        assert await chunks.by_pages("d1", 2, 2, conn=conn) == [stored[1]]
        assert await chunks.by_section("d1", "methods", conn=conn) == [stored[1]]
        assert await chunks.by_range("d1", 0, 0, conn=conn) == [stored[0]]

        # Without the connection a read sees only what is committed.
        assert await documents.totals_by_state() == {}
        assert await chunks.by_range("d1", 0, 1) == []


@pytest.mark.anyio
async def test_a_failed_replace_keeps_the_old_chunks(db: Database) -> None:
    repo = ChunksRepo(db)
    await _insert(db, "d1")
    async with db.write() as conn:
        await repo.replace(conn, "d1", _extraction("e1"), chunk(["kept text"]))
    duplicate = chunk(["new text"]) * 2  # two chunks with the same ord

    with pytest.raises(Exception, match="UNIQUE"):
        async with db.write() as conn:
            await repo.replace(conn, "d1", _extraction("e2"), duplicate)
    with pytest.raises(KeyError):
        async with db.write() as conn:
            await repo.replace(conn, "other", _extraction("e3"), [])

    assert [c.content for c in await repo.read("d1")] == ["kept text"]
    assert await repo.extraction("d1") == _extraction("e1")


@pytest.mark.anyio
async def test_outbox_rows_join_the_callers_transaction(db: Database) -> None:
    """@spec CACHE-30: a transition and a decision leave the outbox rows of LLD-cache-v2 3.5."""
    repo = OutboxRepo()
    async with db.write() as conn:
        await repo.add_transition(
            conn,
            doc_id="d1",
            batch_id=None,
            from_state=NO_STATE,
            to_state="cached",
            decided_by="system",
            channel="system",
            ts=NOW,
        )
        await repo.add_decision(
            conn,
            doc_id="d1",
            batch_id="b1",
            from_state="expiring",
            to_state="archived",
            decided_by="owner",
            channel="ui",
            ts=LATER,
        )

    rows = await CacheStore(db).outbox_drain(10)
    assert [r.kind for r in rows] == ["transition", "decision"]
    assert json.loads(rows[1].payload_json) == {
        "doc_id": "d1",
        "batch_id": "b1",
        "from_state": "expiring",
        "to_state": "archived",
        "decided_by": "owner",
        "channel": "ui",
        "ts": LATER.isoformat(),
    }

    with pytest.raises(RuntimeError):
        async with db.write() as conn:
            await repo.add_transition(
                conn,
                doc_id="d2",
                batch_id=None,
                from_state="cached",
                to_state="pinned",
                decided_by="owner",
                channel="ui",
                ts=NOW,
            )
            raise RuntimeError("roll back")
    assert len(await CacheStore(db).outbox_drain(10)) == 2
