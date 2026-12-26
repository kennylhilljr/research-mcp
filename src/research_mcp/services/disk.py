"""Disk use samples, thresholds and the ``disk_warning`` notice (LLD-cache-v2 5.8).

``DiskService.sample`` is the job ``disk_sample`` (every 15 minutes). It writes one
``state.db.disk_samples`` row, notifies when the level changes and prunes old rows. The
service is also the ``DiskPort`` of ``HealthService``.

``cache_bytes`` is ``cache.db`` with its ``-wal`` and ``-shm`` files. The cache total that
``disk.cache_warn_bytes`` limits adds the files, the trash and the model cache; the index
and the embeddings are already inside ``cache.db``. A size that could not be read is null.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import UTC
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import quote

import anyio
import anyio.to_thread

from research_mcp.core.models import Clock
from research_mcp.platform.stores import BUSY_TIMEOUT_MS, DiskSampleRow, StateStore
from research_mcp.services.health import DiskSample
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import Settings

Level = Literal["ok", "warning", "critical"]

_DBSTAT = "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"
_INDEX_NAMES = "SELECT name FROM sqlite_master WHERE type = 'index'"
_FTS_PREFIX = "chunks_fts_"
# Without dbstat: the bytes held in the FTS shadow tables and the embeddings rows.
_FTS_SIZES = (
    "SELECT COALESCE(SUM(LENGTH(block)), 0) FROM chunks_fts_data",
    "SELECT COALESCE(SUM(LENGTH(sz)), 0) FROM chunks_fts_docsize",
    "SELECT COALESCE(SUM(LENGTH(term)), 0) FROM chunks_fts_idx",
)
_EMBEDDINGS_SIZE = (
    "SELECT COALESCE(SUM(LENGTH(vector) + LENGTH(content_sha256) + LENGTH(model)"
    " + LENGTH(created_at)), 0) FROM embeddings"
)


class ArchiveFolderPort(Protocol):
    """``ArchiveService``: the confirmed archive folder, or None."""

    def confirmed_folder(self) -> Path | None: ...


def _free_bytes(folder: Path) -> int:
    return shutil.disk_usage(folder).free


def _tree_bytes(root: Path) -> int | None:
    """The size of the regular files under ``root``. Links are neither followed nor
    counted; a missing folder is empty; None when a part cannot be read."""
    total = 0
    pending = [root]
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            return 0
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        pass  # removed during the scan
    except FileNotFoundError:
        return total
    except OSError:
        return None
    return total


def _database_bytes(path: Path) -> int | None:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += path.with_name(path.name + suffix).lstat().st_size
        except FileNotFoundError:
            if not suffix:
                return None
        except OSError:
            return None
    return total


def _inner_sizes(path: Path) -> tuple[int | None, int | None]:
    """The index (FTS shadow tables and indexes) and embeddings bytes inside ``cache.db``."""
    uri = f"file:{quote(str(path))}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)) as conn:
            try:
                sizes = dict(conn.execute(_DBSTAT).fetchall())
            except sqlite3.OperationalError:  # SQLite built without dbstat
                index = sum(int(conn.execute(q).fetchone()[0]) for q in _FTS_SIZES)
                return index, int(conn.execute(_EMBEDDINGS_SIZE).fetchone()[0])
            indexes = {row[0] for row in conn.execute(_INDEX_NAMES)}
    except sqlite3.Error:
        return None, None
    index = sum(n for name, n in sizes.items() if name in indexes or name.startswith(_FTS_PREFIX))
    return index, sizes.get("embeddings", 0)


def _cache_total(row: DiskSampleRow) -> int | None:
    parts = (row.cache_bytes, row.files_bytes, row.trash_bytes, row.model_cache_bytes)
    known = [part for part in parts if part is not None]
    return sum(known) if known else None


class DiskService:
    """Samples disk use; one instance per daemon."""

    def __init__(
        self,
        store: StateStore,
        settings: Settings,
        clock: Clock,
        emit: Callable[[HealthEvent], Awaitable[object]],
        *,
        archive: ArchiveFolderPort | None = None,
        free_space: Callable[[Path], int] = _free_bytes,
    ) -> None:
        self._store, self._clock, self._emit = store, clock, emit
        self._disk = settings.disk
        self._data = Path(settings.paths.data_dir)
        self._models = Path(settings.paths.model_cache_dir)
        self._archive = archive
        self._free_space = free_space
        self._lock = anyio.Lock()

    # @spec CACHE-46
    async def sample(self) -> DiskSampleRow:
        """Write one sample, notify when the level changed and prune samples over 90 days.

        The previous level comes from the last stored sample, so a restart repeats nothing."""
        async with self._lock:
            previous = await self._store.disk_sample_latest()
            row = await anyio.to_thread.run_sync(self._measure)
            await self._store.disk_sample_insert(row)
            level = self._level(row)
            if level != "ok" and level != ("ok" if previous is None else self._level(previous)):
                await self._emit(self._notice(row, level))
            await self._store.disk_samples_prune(row.ts)
            return row

    async def latest(self) -> DiskSample | None:
        """The ``DiskPort`` of ``HealthService``; its ``cache_bytes`` is the cache total."""
        row = await self._store.disk_sample_latest()
        if row is None:
            return None
        return DiskSample(_cache_total(row), row.free_cache_vol, row.free_archive_vol)

    def _level(self, row: DiskSampleRow) -> Level:
        free = [f for f in (row.free_cache_vol, row.free_archive_vol) if f is not None]
        if any(f < self._disk.free_crit_bytes for f in free):
            return "critical"
        total = _cache_total(row)
        if any(f < self._disk.free_warn_bytes for f in free) or (
            total is not None and total > self._disk.cache_warn_bytes
        ):
            return "warning"
        return "ok"

    def _notice(self, row: DiskSampleRow, level: Level) -> HealthEvent:
        free = [f for f in (row.free_cache_vol, row.free_archive_vol) if f is not None]
        if level == "critical":
            subject, body = "Disk space is critically low", "Free disk space is below the limit."
        elif any(f < self._disk.free_warn_bytes for f in free):
            subject, body = "Disk space is low", "Free disk space is low."
        else:
            subject, body = "Disk use is high", "The cache is over its warning size."
        return HealthEvent(
            "disk_warning",
            subject,
            "warning",
            "/ui/status",
            f"disk_warning:{row.ts.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}",
            body=body,
        )

    # The methods below run in a worker thread.

    def _measure(self) -> DiskSampleRow:
        database = self._data / "cache.db"
        index, embeddings = _inner_sizes(database)
        return DiskSampleRow(
            ts=self._clock.now(),
            cache_bytes=_database_bytes(database),
            files_bytes=_tree_bytes(self._data / "files"),
            index_bytes=index,
            embeddings_bytes=embeddings,
            trash_bytes=_tree_bytes(self._data / "trash"),
            model_cache_bytes=_tree_bytes(self._models),
            free_cache_vol=self._free(self._data),
            free_archive_vol=self._archive_free(),
        )

    def _free(self, folder: Path) -> int | None:
        try:
            return self._free_space(folder)
        except OSError:
            return None

    def _archive_free(self) -> int | None:
        folder = None if self._archive is None else self._archive.confirmed_folder()
        try:
            if folder is None or not folder.is_dir():
                return None
        except OSError:
            return None
        return self._free(folder)
