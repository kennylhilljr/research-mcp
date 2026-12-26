"""Embedding storage and search over the real ``cache.db`` schema, with a fake model."""

from __future__ import annotations

import hashlib
import struct
from collections.abc import AsyncIterator, Iterable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from research_mcp.platform.stores import CACHE_MIGRATIONS, Database, Migrator
from research_mcp.services.cache import (
    ChunksRepo,
    DocumentRow,
    DocumentsRepo,
    ExtractionRow,
    FileRow,
)
from research_mcp.services.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    SQL_BATCH,
    EmbeddingService,
    embed,
)
from research_mcp.testing.workers import FakeWorkerRunner

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)


class FakeModel:
    """Encodes a text to ``[its length, 1]`` and any query to ``direction``."""

    def __init__(self, direction: tuple[float, float] = (1.0, 0.0)) -> None:
        self.direction = direction
        self.passages: list[str] = []
        self.queries: list[str] = []

    def passage_embed(self, texts: Iterable[str], **kwargs: Any) -> Iterator[Any]:
        for text in texts:
            self.passages.append(text)
            yield np.array([len(text), 1.0])

    def query_embed(self, query: str) -> Iterator[Any]:
        self.queries.append(query)
        yield np.array(self.direction)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    yield database
    await database.close()


def _service(
    db: Database,
    model: FakeModel,
    name: str = DEFAULT_EMBEDDING_MODEL,
    *,
    installed: bool = True,
) -> EmbeddingService:
    return EmbeddingService(
        db,
        FakeWorkerRunner(tasks={"embed": partial(embed, load=lambda *_: model)}),
        Path("models"),
        model=name,
        load=lambda *_: model,
        has_extra=lambda extra: installed and extra == "embeddings",
    )


async def _document(db: Database, doc_id: str, *contents: str) -> list[int]:
    """Store a document with these chunks and return their ids."""
    document = DocumentRow(
        doc_id=doc_id,
        kind="text",
        source="arxiv",
        state="cached",
        cached_at=NOW,
        fetch_recipe_json="{}",
    )
    file = FileRow(
        file_id=f"f-{doc_id}",
        doc_id=doc_id,
        sha256=doc_id,
        size_bytes=1,
        media_type="text/plain",
        fetched_at=NOW,
    )
    extraction = ExtractionRow(
        extraction_id=f"e-{doc_id}",
        file_id=file.file_id,
        parser="text",
        parser_version="1",
        chunker_version="2.0",
        extracted_at=NOW,
    )
    chunks = [{"ord": n, "content": content} for n, content in enumerate(contents)]
    async with db.write() as conn:
        await DocumentsRepo(db).insert(conn, document, file)
        await ChunksRepo(db).replace(conn, doc_id, extraction, chunks)
    return [row.chunk_id for row in await ChunksRepo(db).read(doc_id)]


async def _embed(db: Database, service: EmbeddingService, *texts: str) -> int:
    """What a caller does: encode outside the transaction, store inside it."""
    vectors = await service.encode_chunks(texts)
    async with db.write() as conn:
        return await service.repo.add(conn, vectors, service.model, now=NOW)


async def _stored(db: Database) -> set[tuple[str, str, int, bytes]]:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT content_sha256, model, dim, vector FROM embeddings")
        return {(row[0], row[1], row[2], row[3]) for row in await cursor.fetchall()}


def _row(text: str, model: str = DEFAULT_EMBEDDING_MODEL) -> tuple[str, str, int, bytes]:
    sha = hashlib.sha256(text.encode()).hexdigest()
    return sha, model, 2, struct.pack("<2f", len(text), 1)


@pytest.mark.anyio
async def test_every_chunk_embedded_keyed_by_hash_and_model_removed_with_chunks(
    db: Database,
) -> None:
    """@spec CACHE-22: all chunks embedded, keyed by hash and model, removed with the chunks."""
    model = FakeModel()
    service, other = _service(db, model), _service(db, model, "other")
    one, two = ("shared", "only one", "shared"), ("shared", "second")
    ids = [*await _document(db, "d1", *one), *await _document(db, "d2", *two)]

    assert await _embed(db, service, *one) == 2
    assert await _embed(db, service, *two) == 1
    assert model.passages == ["shared", "only one", "second"]  # a stored text is not encoded again
    assert await _stored(db) == {_row("shared"), _row("only one"), _row("second")}
    assert (await service.search("q", ids)).coverage == 1.0

    # Another model has its own vectors.
    assert (await other.search("q", ids)).coverage == 0.0
    assert await _embed(db, other, *one) == 2
    assert len(await _stored(db)) == 5

    async with db.write() as conn:
        await conn.execute("DELETE FROM chunks WHERE doc_id = 'd1'")
        assert await service.repo.remove_orphans(conn) == 2  # "only one", of both models
    assert await _stored(db) == {_row("shared"), _row("shared", "other"), _row("second")}

    async with db.write() as conn:
        await conn.execute("DELETE FROM chunks")
        assert await service.repo.remove_orphans(conn) == 3
    assert await _stored(db) == set()


@pytest.mark.anyio
async def test_orphan_removal_rolls_back_with_the_callers_transaction(db: Database) -> None:
    """@spec CACHE-22: vectors and chunks go together or not at all."""
    service = _service(db, FakeModel())
    await _document(db, "d", "text")
    await _embed(db, service, "text")

    with pytest.raises(RuntimeError):
        async with db.write() as conn:
            await conn.execute("DELETE FROM chunks")
            assert await service.repo.remove_orphans(conn) == 1
            raise RuntimeError

    assert await _stored(db) == {_row("text")}


@pytest.mark.anyio
async def test_adding_a_stored_key_keeps_the_first_vector(db: Database) -> None:
    """@spec CACHE-22: two documents that encode the same new text at once store it once."""
    service = _service(db, FakeModel())
    first = await service.encode_chunks(["text"])
    second = {sha: struct.pack("<2f", 9, 9) for sha in first}

    async with db.write() as conn:
        assert await service.repo.add(conn, first, service.model, now=NOW) == 1
        assert await service.repo.add(conn, second, service.model, now=NOW) == 0

    assert await _stored(db) == {_row("text")}


@pytest.mark.anyio
async def test_coverage_counts_chunks_and_search_stays_in_the_candidates(db: Database) -> None:
    """@spec CACHE-22: coverage is embedded chunks, not hashes, over candidate chunks."""
    model = FakeModel()
    service = _service(db, model)
    ids = await _document(db, "d", "same", "same", "same", "without a vector", "a longer text")
    await _embed(db, service, "same", "a longer text")

    # A repeated id counts once and an unknown id not at all.
    found = await service.search("q", [*ids[:4], ids[0], 999])

    assert found.coverage == 0.75
    assert [hit.chunk_id for hit in found.hits] == ids[:3]
    assert found.hits[0].score == pytest.approx(4 / 17**0.5)
    assert found.available is True

    model.queries.clear()
    for candidates in ([], [ids[3]]):
        assert await service.search("q", candidates) == ([], 0.0, True)
    assert model.queries == []  # nothing to compare, so the query is not encoded


@pytest.mark.anyio
async def test_more_candidates_than_one_sql_batch(db: Database) -> None:
    """@spec CACHE-22: lookups split into batches of parameters lose nothing."""
    service = _service(db, FakeModel(direction=(0.0, 1.0)))
    # The shorter a text, the nearer to the query; the best ones are in the last batches.
    texts = ["x" * n for n in range(SQL_BATCH * 2 + 1, 0, -1)]
    ids = await _document(db, "d", *texts)

    assert await _embed(db, service, *texts) == len(texts)
    assert await service.encode_chunks(texts) == {}
    found = await service.search("q", ids)

    assert found.coverage == 1.0
    assert [hit.chunk_id for hit in found.hits] == ids[:-51:-1]


@pytest.mark.anyio
async def test_a_missing_extra_is_a_reported_state(db: Database) -> None:
    """@spec CACHE-22: without the extra nothing is encoded and nothing is raised."""
    model = FakeModel()
    ids = await _document(db, "d", "text")
    await _embed(db, _service(db, model), "text")
    model.passages.clear()
    service = _service(db, model, installed=False)

    assert service.available is False
    assert await service.encode_chunks(["new"]) == {}
    assert await service.search("q", ids) == ([], 0.0, False)
    assert (model.passages, model.queries) == ([], [])
