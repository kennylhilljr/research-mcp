"""Chunk and query embeddings and exact cosine search (LLD-cache-v2 5.3, 5.4).

``embed`` is the ``embed`` worker task, so chunks are encoded in a subprocess. A query is one
short text and is encoded in a thread of the daemon, which keeps the model loaded. Vectors are
float32 little-endian BLOBs keyed by ``(content_sha256, model)``, so equal text shares one.

``fastembed`` and ``numpy`` belong to the optional ``embeddings`` extra and are imported only
when used. Without it the service reports ``available = False``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import aiosqlite
import anyio

from research_mcp.core.models import Clock
from research_mcp.platform.stores import Database, _iso
from research_mcp.platform.workers import WorkerRunner

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
TOP_K = 50
BATCH_SIZE = 32


class EmbeddingModel(Protocol):
    """The part of ``fastembed.TextEmbedding`` that is used; each vector is a NumPy array."""

    def passage_embed(self, texts: Iterable[str], **kwargs: Any) -> Iterable[Any]: ...

    def query_embed(self, query: str) -> Iterable[Any]: ...


ModelLoader = Callable[[str, str], EmbeddingModel]


class Hit(NamedTuple):
    chunk_id: int
    score: float


class SemanticResult(NamedTuple):
    hits: list[Hit]  # best first
    coverage: float  # embedded candidate chunks divided by all candidate chunks
    available: bool


def load_model(model: str, cache_dir: str) -> EmbeddingModel:
    """The ``fastembed`` model, downloaded into ``cache_dir`` on first use."""
    from fastembed import TextEmbedding

    loaded: EmbeddingModel = TextEmbedding(model_name=model, cache_dir=cache_dir)
    return loaded


def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _float32(vector: Any) -> bytes:
    import numpy as np

    return np.asarray(vector, dtype="<f4").tobytes()


# @spec CACHE-22
def embed(
    texts: Sequence[str],
    model: str,
    cache_dir: str,
    batch_size: int = BATCH_SIZE,
    *,
    load: ModelLoader = load_model,
) -> list[str]:
    """The ``embed`` worker task: one base64 float32 little-endian vector for each text."""
    encoder = load(model, cache_dir)
    return [
        base64.b64encode(_float32(vector)).decode("ascii")
        for batch in batched(texts, batch_size)
        for vector in encoder.passage_embed(list(batch), batch_size=batch_size)
    ]


class EmbeddingsRepo:
    """The ``embeddings`` table. Writes take the caller's ``Database.write()`` connection."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def add(
        self,
        conn: aiosqlite.Connection,
        vectors: Mapping[str, bytes],
        model: str,
        now: datetime,
    ) -> int:
        """Store the vectors, keyed by ``content_sha256``, and return how many are new.

        A hash that no chunk uses is left out, so chunks that were removed while their text
        was being encoded leave nothing behind."""
        cursor = await conn.execute(
            "SELECT DISTINCT content_sha256 FROM chunks "
            "WHERE content_sha256 IN (SELECT value FROM json_each(?))",
            (json.dumps(list(vectors)),),
        )
        used = [str(row[0]) for row in await cursor.fetchall()]
        await cursor.close()
        cursor = await conn.executemany(
            "INSERT OR IGNORE INTO embeddings (content_sha256, model, dim, vector, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(sha, model, len(vectors[sha]) // 4, vectors[sha], _iso(now)) for sha in used],
        )
        added = cursor.rowcount
        await cursor.close()
        return added

    async def stored(self, hashes: Sequence[str], model: str) -> set[str]:
        """Those of ``hashes`` that have a vector of ``model``."""
        async with self.db.read() as conn:
            cursor = await conn.execute(
                "SELECT content_sha256 FROM embeddings "
                "WHERE model = ? AND content_sha256 IN (SELECT value FROM json_each(?))",
                (model, json.dumps(list(hashes))),
            )
            found = await cursor.fetchall()
            await cursor.close()
        return {str(row[0]) for row in found}

    async def remove_unused(self, conn: aiosqlite.Connection) -> int:
        """Delete the vectors, of every model, whose hash no chunk uses; return how many.

        Call it in the transaction that removes chunks, after they are gone."""
        cursor = await conn.execute(
            "DELETE FROM embeddings WHERE content_sha256 NOT IN (SELECT content_sha256 FROM chunks)"
        )
        removed = cursor.rowcount
        await cursor.close()
        return removed

    async def document_texts(self, doc_id: str) -> list[str]:
        """The chunk texts of one document, in ``ord`` order."""
        async with self.db.read() as conn:
            cursor = await conn.execute(
                "SELECT content FROM chunks WHERE doc_id = ? ORDER BY ord", (doc_id,)
            )
            found = await cursor.fetchall()
            await cursor.close()
        return [str(row[0]) for row in found]

    async def candidates(
        self, chunk_ids: Sequence[int], model: str
    ) -> list[tuple[int, bytes | None]]:
        """Each existing chunk of ``chunk_ids`` once, with its vector or ``None``."""
        async with self.db.read() as conn:
            cursor = await conn.execute(
                "SELECT c.chunk_id, e.vector FROM chunks c LEFT JOIN embeddings e "
                "ON e.content_sha256 = c.content_sha256 AND e.model = ? "
                "WHERE c.chunk_id IN (SELECT value FROM json_each(?)) ORDER BY c.chunk_id",
                (model, json.dumps(list(chunk_ids))),
            )
            found = await cursor.fetchall()
            await cursor.close()
        return [(int(row[0]), row[1]) for row in found]


def _rank(query: bytes, vectors: Sequence[tuple[int, bytes]]) -> list[Hit]:
    """The ``TOP_K`` vectors with the highest cosine similarity to ``query``."""
    import numpy as np

    target = np.frombuffer(query, dtype="<f4")
    matrix = np.frombuffer(b"".join(v for _, v in vectors), dtype="<f4").reshape(len(vectors), -1)
    norms = np.linalg.norm(matrix, axis=1) * np.linalg.norm(target)
    # A zero vector has no direction; it scores 0.
    scores = np.divide(matrix @ target, norms, out=np.zeros_like(norms), where=norms > 0)
    best = np.argsort(-scores, kind="stable")[:TOP_K]
    return [Hit(vectors[i][0], float(scores[i])) for i in best]


class EmbeddingService:
    """Embeds chunks and queries and ranks candidate chunks against a query.

    ``loader`` makes the query model. Chunks are encoded by the ``embed`` task of
    ``workers``, a subprocess that loads its own model with ``load_model``.
    """

    def __init__(
        self,
        db: Database,
        workers: WorkerRunner,
        model_cache_dir: Path,
        *,
        clock: Clock,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        loader: ModelLoader = load_model,
        has_module: Callable[[str], bool] = _installed,
    ) -> None:
        self.repo = EmbeddingsRepo(db)
        self.workers = workers
        self.model_cache_dir = model_cache_dir
        self.clock = clock
        self.model_name = model_name
        self._loader = loader
        self._has_module = has_module
        self._model: EmbeddingModel | None = None
        self._loading = threading.Lock()

    @property
    def available(self) -> bool:
        """Whether the ``embeddings`` extra is installed."""
        return self._has_module("fastembed") and self._has_module("numpy")

    # @spec CACHE-23
    async def passage_embed(self, texts: Sequence[str]) -> dict[str, bytes]:
        """Encode, in one worker task, each distinct text that has no stored vector.

        The result is keyed by ``content_sha256``, ready for ``EmbeddingsRepo.add``. It is
        empty without the extra. A failed task raises ``ToolError(EXTRACT_FAILED)``."""
        if not self.available:
            return {}
        wanted = {hashlib.sha256(text.encode("utf-8")).hexdigest(): text for text in texts}
        for sha in await self.repo.stored(list(wanted), self.model_name):
            del wanted[sha]
        if not wanted:
            return {}
        encoded = await self.workers.run(
            "embed",
            {
                "texts": list(wanted.values()),
                "model": self.model_name,
                "cache_dir": str(self.model_cache_dir),
            },
        )
        return {sha: base64.b64decode(v) for sha, v in zip(wanted, encoded, strict=True)}

    # @spec CACHE-22
    async def embed_document(self, doc_id: str) -> int:
        """Give every chunk of the document a vector; return how many vectors were added."""
        vectors = await self.passage_embed(await self.repo.document_texts(doc_id))
        if not vectors:
            return 0
        async with self.repo.db.write() as conn:
            return await self.repo.add(conn, vectors, self.model_name, self.clock.now())

    # @spec CACHE-23
    async def query_embed(self, query: str) -> bytes | None:
        """The query vector, computed off the event loop; ``None`` without the extra."""
        if not self.available:
            return None
        return await anyio.to_thread.run_sync(self._encode_query, query)

    def _encode_query(self, query: str) -> bytes:
        with self._loading:
            if self._model is None:
                self._model = self._loader(self.model_name, str(self.model_cache_dir))
        return _float32(next(iter(self._model.query_embed(query))))

    async def search(self, query: str, chunk_ids: Sequence[int]) -> SemanticResult:
        """Exact cosine search over the candidate chunks: the best ``TOP_K``.

        The caller chooses the candidates (LLD-cache-v2 5.4)."""
        if not self.available:
            return SemanticResult([], 0.0, False)
        found = await self.repo.candidates(chunk_ids, self.model_name)
        vectors = [(chunk_id, vector) for chunk_id, vector in found if vector is not None]
        if not vectors:
            return SemanticResult([], 0.0, True)
        target = await self.query_embed(query)
        assert target is not None  # noqa: S101 (available was checked above)
        hits = await anyio.to_thread.run_sync(_rank, target, vectors)
        return SemanticResult(hits, len(vectors) / len(found), True)
