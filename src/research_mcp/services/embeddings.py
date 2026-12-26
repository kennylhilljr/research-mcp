"""Chunk and query embeddings with exact vector search (LLD-cache-v2 5.3, 5.4).

Chunks are encoded by ``embed``, the ``embed`` worker task, in a subprocess. A query is one
short text, encoded in a thread of the daemon with a model that stays loaded. A vector is a
float32 little-endian BLOB keyed by ``(content_sha256, model)``, so equal text shares one.

``fastembed`` and ``numpy`` come with the optional ``embeddings`` extra, so they are imported
only inside the functions that use them.
"""

from __future__ import annotations

import base64
import hashlib
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import aiosqlite
import anyio

from research_mcp.platform.stores import Database, _iso
from research_mcp.platform.workers import WorkerRunner
from research_mcp.sources.registry import default_has_extra

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
TOP_K = 50
ENCODE_BATCH = 32
# Below the 999 parameters that every SQLite build allows in one statement.
SQL_BATCH = 500


class EmbeddingModel(Protocol):
    """The part of ``fastembed.TextEmbedding`` used here. Each vector is a NumPy array."""

    def passage_embed(self, texts: Iterable[str], **kwargs: Any) -> Iterable[Any]: ...

    def query_embed(self, query: str) -> Iterable[Any]: ...


# Takes the model name and the folder that holds the model files.
ModelLoader = Callable[[str, str], EmbeddingModel]


class Hit(NamedTuple):
    chunk_id: int
    score: float


class VectorSearch(NamedTuple):
    hits: list[Hit]  # best first
    coverage: float  # embedded candidate chunks divided by all candidate chunks
    available: bool  # False without the ``embeddings`` extra


def load_model(model: str, cache_dir: str) -> EmbeddingModel:
    """The ``fastembed`` model; its first use downloads the files into ``cache_dir``."""
    from fastembed import TextEmbedding

    loaded: EmbeddingModel = TextEmbedding(model_name=model, cache_dir=cache_dir)
    return loaded


def _to_blob(vector: Any) -> bytes:
    import numpy as np

    return np.asarray(vector, dtype="<f4").tobytes()


# @spec CACHE-22
def embed(
    texts: Sequence[str],
    model: str,
    cache_dir: str,
    batch_size: int = ENCODE_BATCH,
    *,
    load: ModelLoader = load_model,
) -> list[str]:
    """The ``embed`` worker task: the vector of each text of one document, in base64."""
    encoder = load(model, cache_dir)
    return [
        base64.b64encode(_to_blob(vector)).decode("ascii")
        for batch in batched(texts, batch_size)
        for vector in encoder.passage_embed(list(batch), batch_size=batch_size)
    ]


def rank(query: bytes, vectors: Sequence[tuple[int, bytes]]) -> list[Hit]:
    """The ``TOP_K`` chunks of ``(chunk_id, vector)`` nearest to ``query`` by cosine."""
    import numpy as np

    target = np.frombuffer(query, dtype="<f4")
    joined = b"".join(blob for _, blob in vectors)
    matrix = np.frombuffer(joined, dtype="<f4").reshape(len(vectors), target.size)
    norms = np.linalg.norm(matrix, axis=1) * np.linalg.norm(target)
    # A zero vector has no direction and scores 0.
    scores = np.divide(matrix @ target, norms, out=np.zeros_like(norms), where=norms > 0)
    best = np.argsort(-scores, kind="stable")[:TOP_K]
    return [Hit(vectors[index][0], float(scores[index])) for index in best]


class EmbeddingsRepo:
    """The ``embeddings`` table. Its writes take the connection of ``Database.write()``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def add(
        self, conn: aiosqlite.Connection, vectors: Mapping[str, bytes], model: str, *, now: datetime
    ) -> int:
        """Store vectors by ``content_sha256``, skip stored keys and return how many are new.

        Use the transaction that inserts the chunks. If the chunks were stored earlier and may
        have been removed since, call ``remove_orphans`` after this in the same transaction."""
        cursor = await conn.executemany(
            "INSERT INTO embeddings (content_sha256, model, dim, vector, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (content_sha256, model) DO NOTHING",
            [(sha, model, len(blob) // 4, blob, _iso(now)) for sha, blob in vectors.items()],
        )
        added = cursor.rowcount
        await cursor.close()
        return added

    async def remove_orphans(self, conn: aiosqlite.Connection) -> int:
        """Delete the vectors, of every model, whose hash no chunk has; return how many.

        Call it after removing chunks, in the same transaction."""
        cursor = await conn.execute(
            "DELETE FROM embeddings WHERE content_sha256 NOT IN (SELECT content_sha256 FROM chunks)"
        )
        removed = cursor.rowcount
        await cursor.close()
        return removed

    async def stored(self, hashes: Iterable[str], model: str) -> set[str]:
        """Those of ``hashes`` that already have a vector of ``model``."""
        rows = await self._batched(
            "SELECT content_sha256 FROM embeddings WHERE model = ? AND content_sha256 IN ({})",
            model,
            hashes,
        )
        return {row[0] for row in rows}

    async def candidates(
        self, chunk_ids: Iterable[int], model: str
    ) -> list[tuple[int, bytes | None]]:
        """Each chunk of ``chunk_ids`` that exists, once, with its vector or ``None``."""
        rows = await self._batched(
            "SELECT c.chunk_id, e.vector FROM chunks c LEFT JOIN embeddings e "
            "ON e.content_sha256 = c.content_sha256 AND e.model = ? WHERE c.chunk_id IN ({})",
            model,
            dict.fromkeys(chunk_ids),
        )
        return [(row[0], row[1]) for row in rows]

    async def _batched(self, sql: str, model: str, keys: Iterable[str | int]) -> list[Any]:
        """Run ``sql`` for each batch of ``keys``, with ``{}`` as their parameter marks."""
        rows: list[Any] = []
        async with self.db.read() as conn:
            for batch in batched(keys, SQL_BATCH):
                marks = ", ".join("?" for _ in batch)
                cursor = await conn.execute(sql.format(marks), (model, *batch))
                rows.extend(await cursor.fetchall())
                await cursor.close()
        return rows


class EmbeddingService:
    """Encodes chunks and queries, and ranks candidate chunks against a query.

    ``load`` makes the query model. The ``embed`` task loads its own in the subprocess.
    """

    def __init__(
        self,
        db: Database,
        runner: WorkerRunner,
        model_cache_dir: Path,
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
        load: ModelLoader = load_model,
        has_extra: Callable[[str], bool] = default_has_extra,
    ) -> None:
        self.repo = EmbeddingsRepo(db)
        self.model = model
        self._runner = runner
        self._cache_dir = str(model_cache_dir)
        self._load = load
        self._has_extra = has_extra
        self._query_model: EmbeddingModel | None = None
        self._loading = threading.Lock()

    @property
    def available(self) -> bool:
        """Whether the ``embeddings`` extra is installed."""
        return self._has_extra("embeddings")

    # @spec CACHE-22, CACHE-23
    async def encode_chunks(self, texts: Iterable[str]) -> dict[str, bytes]:
        """New vectors for the chunk texts of one document, for ``EmbeddingsRepo.add``.

        Keyed by ``content_sha256``; texts that already have a vector are left out. Empty
        without the extra. Raises ``ToolError(EXTRACT_FAILED)`` when the worker task fails.
        Call it outside a write transaction, because encoding takes seconds."""
        if not self.available:
            return {}
        by_hash = {hashlib.sha256(text.encode("utf-8")).hexdigest(): text for text in texts}
        stored = await self.repo.stored(by_hash, self.model)
        new = {sha: text for sha, text in by_hash.items() if sha not in stored}
        if not new:
            return {}
        encoded = await self._runner.run(
            "embed",
            {"texts": list(new.values()), "model": self.model, "cache_dir": self._cache_dir},
        )
        return {sha: base64.b64decode(blob) for sha, blob in zip(new, encoded, strict=True)}

    # @spec CACHE-23
    async def encode_query(self, query: str) -> bytes:
        """The query's vector. Needs the extra; check ``available`` first."""
        return await anyio.to_thread.run_sync(self._encode_query, query)

    def _encode_query(self, query: str) -> bytes:
        with self._loading:
            if self._query_model is None:
                self._query_model = self._load(self.model, self._cache_dir)
        return _to_blob(next(iter(self._query_model.query_embed(query))))

    # @spec CACHE-22
    async def search(self, query: str, chunk_ids: Iterable[int]) -> VectorSearch:
        """The ``TOP_K`` candidate chunks nearest to ``query``; the caller picks candidates."""
        if not self.available:
            return VectorSearch([], 0.0, False)
        candidates = await self.repo.candidates(chunk_ids, self.model)
        vectors = [(chunk_id, blob) for chunk_id, blob in candidates if blob is not None]
        if not vectors:
            return VectorSearch([], 0.0, True)
        target = await self.encode_query(query)
        hits = await anyio.to_thread.run_sync(rank, target, vectors)
        return VectorSearch(hits, len(vectors) / len(candidates), True)
