"""The encodings, the ``embed`` worker task and cosine ranking, with a recording fake model."""

from __future__ import annotations

import base64
import json
import struct
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.platform.stores import CACHE_MIGRATIONS, Database, Migrator
from research_mcp.services.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    TOP_K,
    EmbeddingService,
    embed,
    rank,
)
from research_mcp.testing.workers import FakeWorkerRunner


class FakeModel:
    """Records its calls. The text ``"3 4"`` encodes to the vector ``[3, 4]``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.query_threads: set[int] = set()

    def passage_embed(self, texts: Iterable[str], **kwargs: Any) -> Iterator[Any]:
        batch = list(texts)
        self.calls.append(("passage", batch))
        for text in batch:
            # float64, so the stored type is the code's choice and not the model's.
            yield np.array([float(part) for part in text.split()], dtype=np.float64)

    def query_embed(self, query: str) -> Iterator[Any]:
        self.calls.append(("query", query))
        self.query_threads.add(threading.get_ident())
        yield np.array([float(part) for part in query.split()], dtype=np.float64)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "cache.db")
    await database.open(Migrator(CACHE_MIGRATIONS))
    yield database
    await database.close()


def _packed(*values: float) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


@pytest.mark.anyio
async def test_query_encoding_for_queries_passage_encoding_for_chunks(db: Database) -> None:
    """@spec CACHE-23: chunks use the passage encoding and queries the query encoding."""
    model = FakeModel()
    loads: list[tuple[str, str]] = []

    def load(name: str, cache_dir: str) -> FakeModel:
        loads.append((name, cache_dir))
        return model

    runner = FakeWorkerRunner(tasks={"embed": partial(embed, load=load)})
    service = EmbeddingService(db, runner, Path("models"), load=load, has_extra=lambda _: True)

    vectors = await service.encode_chunks(["1 0", "0 1", "1 0"])

    assert sorted(vectors.values()) == sorted([_packed(1, 0), _packed(0, 1)])
    assert model.calls == [("passage", ["1 0", "0 1"])]
    assert [task for task, _ in runner.calls] == ["embed"]  # one task for the document
    assert loads == [(DEFAULT_EMBEDDING_MODEL, "models")]

    model.calls.clear()
    assert await service.encode_query("3 4") == _packed(3, 4)
    assert await service.encode_query("4 3") == _packed(4, 3)

    assert model.calls == [("query", "3 4"), ("query", "4 3")]
    assert len(runner.calls) == 1
    assert len(loads) == 2  # the query model is loaded once and kept
    assert threading.get_ident() not in model.query_threads


@pytest.mark.anyio
async def test_a_failed_worker_task_is_raised(db: Database) -> None:
    """@spec CACHE-22: a failed encoding is an error, unlike a missing extra."""
    runner = FakeWorkerRunner(failure="crash")
    service = EmbeddingService(db, runner, Path("models"), has_extra=lambda _: True)

    with pytest.raises(ToolError) as caught:
        await service.encode_chunks(["1 0"])

    assert caught.value.code is ErrorCode.EXTRACT_FAILED


def test_embed_task_encodes_in_batches_and_returns_float32_little_endian() -> None:
    """@spec CACHE-22: the task returns base64 float32 little-endian vectors, in order."""
    model = FakeModel()

    result = embed(["1 2", "3 4", "5 6"], "m", "dir", batch_size=2, load=lambda *_: model)

    assert model.calls == [("passage", ["1 2", "3 4"]), ("passage", ["5 6"])]
    assert json.loads(json.dumps(result)) == result
    assert [base64.b64decode(v) for v in result] == [_packed(1, 2), _packed(3, 4), _packed(5, 6)]


def test_the_default_model_is_bge_small() -> None:
    """@spec CACHE-22: the model name that keys the stored vectors."""
    assert DEFAULT_EMBEDDING_MODEL == "BAAI/bge-small-en-v1.5"


def test_rank_is_exact_cosine_best_first_and_stops_at_the_top_50() -> None:
    """@spec CACHE-22: cosine, not a dot product, over every vector given."""
    # The longer the vector the wider its angle, so a dot product would reverse the order.
    vectors = [(n, _packed(n, n * n)) for n in range(60, 0, -1)]

    hits = rank(_packed(2, 0), vectors)

    assert TOP_K == 50
    assert [hit.chunk_id for hit in hits] == list(range(1, 51))
    assert hits[0].score == pytest.approx(1 / 2**0.5)


def test_rank_scores_a_zero_vector_as_zero() -> None:
    """@spec CACHE-22: a vector without a direction gives 0, not NaN."""
    hits = rank(_packed(1, 0), [(1, _packed(0, 0)), (2, _packed(1, 0)), (3, _packed(-1, 0))])

    assert [(hit.chunk_id, hit.score) for hit in hits] == [(2, 1.0), (1, 0.0), (3, -1.0)]
    assert [hit.score for hit in rank(_packed(0, 0), [(1, _packed(1, 0))])] == [0.0]


def test_import_loads_neither_fastembed_nor_numpy() -> None:
    """@spec CACHE-22: the optional libraries are imported only when used."""
    code = (
        "import sys, research_mcp.services.embeddings\n"
        "assert not {'numpy', 'fastembed'} & set(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
