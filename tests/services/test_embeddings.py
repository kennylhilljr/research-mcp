"""Embeddings against the real ``cache.db`` schema and the cache repositories."""

from __future__ import annotations

import hashlib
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
    EmbeddingService,
    embed,
)
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.workers import FakeWorkerRunner

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)


class FakeModel:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def passage_embed(self, texts: Iterable[str], **kwargs: Any) -> Iterator[Any]:
        for text in texts:
            self.texts.append(text)
            yield np.array([len(text), 1.0], dtype=np.float32)

    def query_embed(self, query: str) -> Iterator[Any]:
        yield np.array([1.0, 0.0], dtype=np.float32)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    yield database
    await database.close()


async def _document(db: Database, doc_id: str, *contents: str) -> None:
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
    async with db.write() as conn:
        await DocumentsRepo(db).insert(conn, document, file)
    await _chunks(db, doc_id, *contents)


async def _chunks(db: Database, doc_id: str, *contents: str) -> None:
    extraction = ExtractionRow(
        extraction_id=f"e-{doc_id}",
        file_id=f"f-{doc_id}",
        parser="text",
        parser_version="1",
        chunker_version="2.0",
        extracted_at=NOW,
    )
    chunks = [{"ord": n, "content": content} for n, content in enumerate(contents)]
    async with db.write() as conn:
        await ChunksRepo(db).replace(conn, doc_id, extraction, chunks)


async def _stored(db: Database) -> list[tuple[str, str, int, bytes]]:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT content_sha256, model, dim, vector FROM embeddings ORDER BY 1, 2"
        )
        return [tuple(row) for row in await cursor.fetchall()]  # type: ignore[misc]


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _service(db: Database, model: FakeModel, name: str) -> EmbeddingService:
    workers = FakeWorkerRunner(tasks={"embed": partial(embed, load=lambda *_: model)})
    return EmbeddingService(
        db,
        workers,
        Path("models"),
        clock=FakeClock(NOW),
        model_name=name,
        loader=lambda *_: model,
        has_module=lambda _: True,
    )


@pytest.mark.anyio
async def test_every_chunk_embedded_keyed_by_hash_and_model_removed_with_chunks(
    db: Database,
) -> None:
    """@spec CACHE-22: every chunk is embedded, keyed by hash and model, and removed with it."""
    model = FakeModel()
    service = _service(db, model, DEFAULT_EMBEDDING_MODEL)
    await _document(db, "d1", "shared", "only one", "shared")
    await _document(db, "d2", "shared", "only two")

    assert await service.embed_document("d1") == 2
    assert await service.embed_document("d2") == 1
    assert await service.embed_document("d2") == 0

    assert model.texts == ["shared", "only one", "only two"]  # equal text is encoded once
    vector = np.array([6, 1], dtype="<f4").tobytes()
    assert (_hash("shared"), DEFAULT_EMBEDDING_MODEL, 2, vector) in await _stored(db)
    assert {row[0] for row in await _stored(db)} == {
        _hash(t) for t in ("shared", "only one", "only two")
    }
    ids = [c.chunk_id for d in ("d1", "d2") for c in await ChunksRepo(db).read(d)]
    assert (await service.search("q", ids)).coverage == 1.0

    other = _service(db, model, "other-model")
    assert (await other.search("q", ids)).coverage == 0.0
    assert await other.embed_document("d1") == 2
    assert len(await _stored(db)) == 5

    # The first document's chunks go: "shared" is still used by the second.
    async with db.write() as conn:
        await conn.execute("DELETE FROM chunks WHERE doc_id = 'd1'")
        assert await service.repo.remove_unused(conn) == 2  # "only one", for both models
    assert sorted((row[0], row[1]) for row in await _stored(db)) == sorted(
        [
            (_hash("shared"), DEFAULT_EMBEDDING_MODEL),
            (_hash("shared"), "other-model"),
            (_hash("only two"), DEFAULT_EMBEDDING_MODEL),
        ]
    )

    async with db.write() as conn:
        await conn.execute("DELETE FROM chunks")
        assert await service.repo.remove_unused(conn) == 3
    assert await _stored(db) == []


@pytest.mark.anyio
async def test_chunks_removed_while_encoding_leave_no_vector(db: Database) -> None:
    """@spec CACHE-22: a vector is stored only while a chunk still uses its hash."""
    model = FakeModel()
    service = _service(db, model, DEFAULT_EMBEDDING_MODEL)
    vectors = await service.passage_embed(["gone"])

    async with db.write() as conn:
        assert await service.repo.add(conn, vectors, DEFAULT_EMBEDDING_MODEL, NOW) == 0

    assert await _stored(db) == []
