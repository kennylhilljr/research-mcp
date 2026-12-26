"""Disk samples, thresholds and notices over real ``state.db`` and ``cache.db`` files.

Free space is injected; folder and database sizes are read from ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    DiskSampleRow,
    Migrator,
    StateStore,
)
from research_mcp.services import disk as disk_module
from research_mcp.services.disk import DiskService
from research_mcp.services.health import DiskSample
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import Settings
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
ROOMY, WARN, CRIT = 10_000_000, 500_000, 50_000
FREE_WARN, FREE_CRIT = 1_000_000, 100_000
CACHE_WARN = 5_000_000


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


class FakeArchiveFolder:
    def __init__(self, folder: Path | None) -> None:
        self.folder = folder

    def confirmed_folder(self) -> Path | None:
        return self.folder


@pytest.fixture
async def state(tmp_path: Path) -> AsyncIterator[StateStore]:
    database = Database(tmp_path / "state.db")
    await database.open(Migrator(STATE_MIGRATIONS))
    yield StateStore(database)
    await database.close()


async def _make_cache_db(path: Path) -> None:
    database = Database(path)
    await database.open(Migrator(CACHE_MIGRATIONS))
    async with database.write() as conn:
        await conn.execute(
            "INSERT INTO documents(doc_id, kind, source, state, cached_at, fetch_recipe_json)"
            " VALUES ('d', 'text', 's', 'cached', 't', '{}')"
        )
        await conn.execute("INSERT INTO files VALUES ('f','d','h',1,'m',NULL,NULL,NULL,NULL,"
                           "NULL,NULL,NULL,'t')")  # fmt: skip
        await conn.execute("INSERT INTO extractions VALUES ('e','f','p','1','1',0,'t')")
        await conn.execute(
            "INSERT INTO chunks(extraction_id, doc_id, ord, content, content_sha256)"
            " VALUES ('e', 'd', 0, ?, 'c')",
            (" ".join(f"word{n}" for n in range(500)),),
        )
        await conn.execute("INSERT INTO embeddings VALUES ('c', 'm', 1024, ?, 't')", (bytes(4096),))
    await database.close()


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(size))


@pytest.mark.parametrize("dbstat", [True, False])
async def test_samples_thresholds_and_notices(
    tmp_path: Path, state: StateStore, monkeypatch: pytest.MonkeyPatch, dbstat: bool
) -> None:
    """@spec CACHE-46: one row per sample, three levels, one notice per level change."""
    if not dbstat:
        monkeypatch.setattr(disk_module, "_DBSTAT", "SELECT name, pgsize FROM no_dbstat")
    data, models, archive = tmp_path / "data", tmp_path / "models", tmp_path / "archive"
    archive.mkdir()
    data.mkdir()
    await _make_cache_db(data / "cache.db")
    _write(data / "files" / "ab" / "one.pdf", 1000)
    _write(data / "trash" / "cd" / "two.pdf", 200)
    _write(models / "model.onnx", 300)
    outside = tmp_path / "outside"
    _write(outside / "big", 5000)
    (data / "files" / "link_dir").symlink_to(outside, target_is_directory=True)
    (data / "files" / "link_file").symlink_to(outside / "big")

    settings = OfflineSettings(
        paths={"state_dir": tmp_path, "data_dir": data, "model_cache_dir": models},
        disk={
            "cache_warn_bytes": CACHE_WARN,
            "free_warn_bytes": FREE_WARN,
            "free_crit_bytes": FREE_CRIT,
        },
    )
    free = {"data": ROOMY, "archive": ROOMY}
    clock = FakeClock(NOW)
    events: list[HealthEvent] = []
    folder = FakeArchiveFolder(archive)

    def free_space(path: Path) -> int:
        return free["archive" if path == archive else "data"]

    async def emit(event: HealthEvent) -> None:
        events.append(event)

    def service() -> DiskService:
        return DiskService(state, settings, clock, emit, archive=folder, free_space=free_space)

    async def sample(svc: DiskService) -> DiskSampleRow:
        clock.advance(900)
        return await svc.sample()

    disk = service()
    assert await disk.latest() is None
    await state.disk_sample_insert(DiskSampleRow(ts=NOW - timedelta(days=91)))

    row = await sample(disk)
    assert await state.disk_sample_latest() == row
    assert (row.files_bytes, row.trash_bytes, row.model_cache_bytes) == (1000, 200, 300)
    assert (row.free_cache_vol, row.free_archive_vol) == (ROOMY, ROOMY)
    assert row.cache_bytes is not None and row.cache_bytes >= (data / "cache.db").stat().st_size
    assert row.index_bytes is not None and 0 < row.index_bytes < row.cache_bytes
    assert row.embeddings_bytes is not None and 4096 <= row.embeddings_bytes < row.cache_bytes
    total = row.cache_bytes + 1000 + 200 + 300
    assert await disk.latest() == DiskSample(total, ROOMY, ROOMY)
    async with state.db.read() as conn:
        cursor = await conn.execute("SELECT COUNT(*) FROM disk_samples")
        assert await cursor.fetchone() == (1,)  # the 91 day old sample is pruned
    assert events == []

    free["data"] = WARN
    await sample(disk)
    await sample(disk)
    await sample(service())  # a restart repeats nothing
    assert len(events) == 1

    free["archive"] = CRIT
    await sample(disk)
    await sample(service())
    assert len(events) == 2

    free["archive"] = ROOMY
    await sample(disk)  # critical to warning is a change
    assert len(events) == 3
    free["data"] = ROOMY
    await sample(disk)  # back to ok: no notice
    assert len(events) == 3

    # The cache total counts the files and folders, not only cache.db.
    _write(data / "trash" / "big.pdf", CACHE_WARN)
    await sample(disk)
    assert len(events) == 4 and events[-1].subject == "Disk use is high"
    assert {(e.kind, e.severity) for e in events} == {("disk_warning", "warning")}
    assert len({e.dedupe_key for e in events}) == 4

    folder.folder = tmp_path / "unmounted"
    assert (await sample(disk)).free_archive_vol is None
    folder.folder = None
    assert (await sample(disk)).free_archive_vol is None
