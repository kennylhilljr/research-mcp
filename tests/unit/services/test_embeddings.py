"""The embedding encodings, the ``embed`` task and cosine search, with a fake model."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
from base64 import b64decode
from collections.abc import AsyncIterator, Iterable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from research_mcp.platform.stores import CACHE_MIGRATIONS, Database, Migrator
from research_mcp.services.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    TOP_K,
    EmbeddingService,
    embed,
)
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.workers import FakeWorkerRunner

NOW = datetime(2026, 12, 25, 9, tzinfo=UTC)


class FakeModel:
    """Records every call. A text ``"x y"`` encodes to the vector ``[x, y]``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.threads: list[int] = []

    def passage_embed(self, texts: Iterable[str], **kwargs: Any) -> Iterator[Any]:
        batch = list(texts)
        self.calls.append(("passage", batch))
        for text in batch:
            yield np.array([float(v) for v in text.split()], dtype=np.float64)

    def query_embed(self, query: str) -> Iterator[Any]:
        self.calls.append(("query", query))
        self.threads.append(threading.get_ident())
        yield np.array([float(v) for v in query.split()], dtype=np.float32)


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
    db: Database, model: FakeModel, tmp_path: Path, *, installed: bool = True
) -> tuple[EmbeddingService, FakeWorkerRunner, list[tuple[str, str]]]:
    loads: list[tuple[str, str]] = []

    def load(name: str, cache_dir: str) -> FakeModel:
        loads.append((name, cache_dir))
        return model

    workers = FakeWorkerRunner(tasks={"embed": partial(embed, load=load)})
    service = EmbeddingService(
        db,
        workers,
        tmp_path / "models",
        clock=FakeClock(NOW),
        loader=load,
        has_module=lambda _: installed,
    )
    return service, workers, loads


async def _add_chunks(db: Database, *contents: str) -> list[int]:
    """Chunks of one document."""
    async with db.write() as conn:
        await conn.execute(
            "INSERT INTO documents (doc_id, kind, source, state, cached_at, fetch_recipe_json) "
            "VALUES ('d', 'text', 's', 'cached', 'now', '{}')"
        )
        await conn.execute(
            "INSERT INTO files (file_id, doc_id, sha256, size_bytes, media_type, fetched_at) "
            "VALUES ('f', 'd', 'x', 1, 'text/plain', 'now')"
        )
        await conn.execute(
            "INSERT INTO extractions (extraction_id, file_id, parser, parser_version, "
            "chunker_version, extracted_at) VALUES ('e', 'f', 'p', '1', '2.0', 'now')"
        )
        ids = []
        for ord_, content in enumerate(contents):
            cursor = await conn.execute(
                "INSERT INTO chunks (extraction_id, doc_id, ord, content, content_sha256) "
                "VALUES ('e', 'd', ?, ?, ?)",
                (ord_, content, hashlib.sha256(content.encode()).hexdigest()),
            )
            ids.append(cursor.lastrowid)
    return [i for i in ids if i is not None]


@pytest.mark.anyio
async def test_query_encoding_for_queries_passage_encoding_for_chunks(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-23: chunks use the passage encoding and queries the query encoding."""
    model = FakeModel()
    service, workers, loads = _service(db, model, tmp_path)
    ids = await _add_chunks(db, "1 0", "0 1")

    await service.embed_document("d")

    assert model.calls == [("passage", ["1 0", "0 1"])]
    assert [task for task, _ in workers.calls] == ["embed"]
    assert loads == [(DEFAULT_EMBEDDING_MODEL, str(tmp_path / "models"))]

    model.calls.clear()
    await service.search("1 0", ids)
    await service.search("0 1", ids)

    assert model.calls == [("query", "1 0"), ("query", "0 1")]
    assert len(loads) == 2  # the query model is loaded once
    assert threading.get_ident() not in model.threads


def test_the_default_model_is_bge_small() -> None:
    """@spec CACHE-22: the model that keys the stored vectors."""
    assert DEFAULT_EMBEDDING_MODEL == "BAAI/bge-small-en-v1.5"


def test_embed_task_returns_float32_little_endian_in_batches() -> None:
    """@spec CACHE-22: the ``embed`` task returns float32 little-endian vectors."""
    model = FakeModel()

    result = embed(["1 2", "3 4", "5 6"], "m", "dir", batch_size=2, load=lambda *_: model)

    assert model.calls == [("passage", ["1 2", "3 4"]), ("passage", ["5 6"])]
    assert json.loads(json.dumps(result)) == result
    assert b64decode(result[0]) == np.array([1, 2], dtype="<f4").tobytes()


@pytest.mark.anyio
async def test_search_ranks_the_candidates_by_cosine_and_returns_the_top_50(
    db: Database, tmp_path: Path
) -> None:
    """@spec CACHE-22: exact cosine over candidate chunks only, best 50 first."""
    model = FakeModel()
    service, _, _ = _service(db, model, tmp_path)
    # Longer vectors at a wider angle: a plain dot product would rank them first.
    contents = [f"{n} {n * n}" for n in range(1, 61)]
    ids = await _add_chunks(db, *contents, "1 0", "0 0")
    await service.embed_document("d")
    best, zero = ids[-2], ids[-1]

    found = await service.search("1 0", [i for i in ids if i != ids[0]])

    assert TOP_K == 50 and len(found.hits) == 50
    assert [h.chunk_id for h in found.hits[:3]] == [best, ids[1], ids[2]]
    assert found.hits[0].score == pytest.approx(1.0)
    assert found.hits[1].score == pytest.approx(2 / (20**0.5))
    assert zero not in [h.chunk_id for h in found.hits]
    assert (found.coverage, found.available) == (1.0, True)


@pytest.mark.anyio
async def test_coverage_counts_candidates_without_a_vector(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-22: coverage is embedded chunks over all candidate chunks."""
    model = FakeModel()
    service, _, _ = _service(db, model, tmp_path)
    ids = await _add_chunks(db, "1 0", "0 1", "1 1", "2 1")
    async with db.write() as conn:
        await service.repo.add(
            conn, await service.passage_embed(["1 0"]), DEFAULT_EMBEDDING_MODEL, NOW
        )

    found = await service.search("1 0", [*ids, ids[0], 999])

    assert [h.chunk_id for h in found.hits] == [ids[0]]
    assert found.coverage == 0.25

    model.calls.clear()
    for candidates in ([], [ids[1]]):
        empty = await service.search("1 0", candidates)
        assert (empty.hits, empty.coverage) == ([], 0.0)
    assert model.calls == []  # nothing to compare with, so the query is not encoded


@pytest.mark.anyio
async def test_a_missing_extra_is_reported_not_raised(db: Database, tmp_path: Path) -> None:
    """@spec CACHE-22: without the extra nothing is loaded and the state says so."""
    model = FakeModel()
    service, workers, loads = _service(db, model, tmp_path, installed=False)
    ids = await _add_chunks(db, "1 0")

    assert service.available is False
    assert await service.embed_document("d") == 0
    found = await service.search("1 0", ids)

    assert (found.hits, found.coverage, found.available) == ([], 0.0, False)
    assert (workers.calls, loads, model.calls) == ([], [], [])
    assert await service.passage_embed(["1 0"]) == {}
    assert await service.query_embed("1 0") is None


def test_importing_the_module_loads_neither_fastembed_nor_numpy() -> None:
    """@spec CACHE-22: the optional extra is imported only when it is used."""
    code = (
        "import sys, research_mcp.services.embeddings\n"
        "assert not {'numpy', 'fastembed'} & set(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
