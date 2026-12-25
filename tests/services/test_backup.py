"""The nightly backup over real ``state.db`` and ``cache.db`` files (LLD-cache-v2 5.11)."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import anyio
import pytest

from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    Migrator,
    StateStore,
)
from research_mcp.services import backup
from research_mcp.services.backup import BackupError, BackupService
from research_mcp.settings import Settings
from research_mcp.testing.clock import FakeClock

# 01:30 UTC on 2 December is still 1 December in the zone below: folders use the local date.
NOW = datetime(2026, 12, 2, 1, 30, tzinfo=UTC)
TODAY = "2026-12-01"
DAY_S = 24 * 60 * 60
CONFIG = b'[contact]\nemail = "owner@example.net"\n'


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **_rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


class Setup:
    """A service over open stores in a temporary folder."""

    def __init__(self, tmp_path: Path, state: StateStore, cache: Database) -> None:
        self.state, self.cache = state, cache
        self.clock = FakeClock(NOW)
        self.config = tmp_path / "config.toml"
        self.config.write_bytes(CONFIG)
        self.root = tmp_path / "state" / "backups"
        self.service = BackupService(
            state,
            offline_settings(tmp_path),
            self.clock,
            config_path=self.config,
            tz=ZoneInfo("America/New_York"),
        )

    def names(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir())

    def runs(self) -> list[tuple[Any, ...]]:
        sql = "SELECT check_name, ok, detail FROM maintenance_runs ORDER BY rowid"
        return query(self.state.db.path, sql)


def offline_settings(tmp_path: Path) -> Settings:
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        }
    )
    settings.paths.create_directories()
    return settings


def query(path: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    offline_settings(tmp_path)
    state = Database(tmp_path / "state" / "state.db")
    cache = Database(tmp_path / "state" / "cache" / "cache.db")
    await state.open(Migrator(STATE_MIGRATIONS))
    await cache.open(Migrator(CACHE_MIGRATIONS))
    try:
        yield Setup(tmp_path, StateStore(state), cache)
    finally:
        await cache.close()
        await state.close()


def older_folders(root: Path, *names: str) -> None:
    for name in names:
        (root / name).mkdir(parents=True)
        (root / name / "state.db").write_bytes(b"older")


def corrupt(path: Path) -> None:
    path.write_bytes(b"not a database" * 1000)


def truncate(path: Path) -> None:
    path.write_bytes(b"")


def delete(path: Path) -> None:
    path.unlink()


def other_schema(path: Path) -> None:
    """A sound database that is not a copy of the source."""
    path.unlink()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE unrelated (x)")


def break_the_check(
    monkeypatch: pytest.MonkeyPatch, database: str, damage: Callable[[Path], None]
) -> None:
    """Damage the copy of ``database`` just before it is verified."""
    real = backup._verify

    def damaged(path: Path, *args: Any) -> None:
        if path.name == database:
            damage(path)
        real(path, *args)

    monkeypatch.setattr(backup, "_verify", damaged)


async def test_nightly_online_backup_of_state_cache_and_config_keeps_seven(setup: Setup) -> None:
    """@spec CACHE-49: each night copies state.db, cache.db and config.toml with the online
    backup API into an owner-only folder named by the local date, and keeps seven."""
    async with setup.cache.write() as conn:  # still in the WAL, so a file copy would miss it
        await conn.execute("CREATE TABLE marker (x)")
        await conn.execute("INSERT INTO marker VALUES (42)")
    older_folders(setup.root, "pre-upgrade-20260101T000000Z", ".failed-2026-01-01", "notes")

    first = await setup.service.backup_state()

    assert first == setup.root / TODAY
    assert sorted(p.name for p in first.iterdir()) == ["cache.db", "config.toml", "state.db"]
    assert query(first / "cache.db", "SELECT x FROM marker") == [(42,)]
    assert query(first / "state.db", "PRAGMA user_version") == [
        (Migrator(STATE_MIGRATIONS).latest,)
    ]
    assert (first / "config.toml").read_bytes() == CONFIG
    assert setup.root.stat().st_mode & 0o777 == 0o700
    assert first.stat().st_mode & 0o777 == 0o700
    assert {p.stat().st_mode & 0o777 for p in first.iterdir()} == {0o600}
    assert setup.runs() == [("backup_state", 1, TODAY)]

    for _ in range(8):
        setup.clock.advance(DAY_S)
        await setup.service.backup_state()

    assert setup.names() == [
        ".failed-2026-01-01",
        *(f"2026-12-0{day}" for day in range(3, 10)),
        "notes",
        "pre-upgrade-20260101T000000Z",
    ]


async def test_second_run_replaces_the_day_and_config_is_optional(setup: Setup) -> None:
    """@spec CACHE-49: a second run on one day replaces that day's folder, a leftover of an
    interrupted run is discarded, and a missing config.toml is not an error."""
    await setup.service.backup_state()
    setup.config.unlink()
    older_folders(setup.root, f".tmp-{TODAY}")

    again = await setup.service.backup_state()

    assert setup.names() == [TODAY]
    assert sorted(p.name for p in again.iterdir()) == ["cache.db", "state.db"]


async def test_copy_is_one_snapshot_while_a_writer_continues(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-49: a write between two backup steps is not blocked, does not restart the
    copy and is not in it."""
    monkeypatch.setattr(backup, "STEP_PAGES", 1)
    source = setup.cache.path
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE marker (x)")
    steps = 0

    def write_meanwhile() -> None:
        nonlocal steps
        steps += 1
        if steps > 1000:  # without a pinned snapshot the copy restarts forever
            raise AssertionError("the copy keeps restarting")
        with closing(sqlite3.connect(source, timeout=0)) as conn, conn:
            conn.execute("INSERT INTO marker VALUES (1)")

    pages = query(source, "PRAGMA page_count")[0][0]
    target = setup.root.parent / "copy.db"
    await anyio.to_thread.run_sync(backup._copy_database, source, target, write_meanwhile)

    assert 1 < steps <= pages + 1
    assert query(target, "SELECT count(*) FROM marker") == [(0,)]
    assert query(source, "SELECT count(*) FROM marker") == [(steps,)]


@pytest.mark.parametrize("damage", [corrupt, truncate, delete, other_schema])
@pytest.mark.parametrize("database", ["state.db", "cache.db"])
async def test_failed_backup_prunes_nothing(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    database: str,
    damage: Callable[[Path], None],
) -> None:
    """@spec CACHE-49: a corrupt, empty, missing or foreign copy is kept under .failed-<date>,
    recorded with ok = 0, and neither prunes nor replaces a folder."""
    kept = [f"2026-11-{day}" for day in range(10, 20)]
    older_folders(setup.root, *kept, TODAY)
    break_the_check(monkeypatch, database, damage)

    for _ in range(2):  # a second failure on the same day replaces the first
        with pytest.raises(BackupError):
            await setup.service.backup_state()

    assert setup.names() == [f".failed-{TODAY}", *kept, TODAY]
    assert (setup.root / TODAY / "state.db").read_bytes() == b"older"
    # Verification is read-only: it never recreates a copy that is gone.
    assert (setup.root / f".failed-{TODAY}" / database).exists() is (damage is not delete)
    code = "schema_mismatch" if damage in (truncate, other_schema) else "integrity_check_failed"
    assert setup.runs() == [("backup_state", 0, f"{code}:{database}")] * 2


async def test_missing_database_is_a_failed_backup(setup: Setup) -> None:
    """@spec CACHE-49: a database that cannot be copied fails the backup; it is not created."""
    await setup.cache.close()
    setup.cache.path.unlink()

    with pytest.raises(BackupError):
        await setup.service.backup_state()

    assert setup.names() == [f".failed-{TODAY}"]
    assert setup.runs() == [("backup_state", 0, "OperationalError")]
    assert not setup.cache.path.exists()


async def test_failed_publish_puts_the_earlier_folder_back(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-49: when the verified copy cannot be renamed into place, the earlier
    folder of that date is still there."""
    older_folders(setup.root, TODAY)
    real = backup.os.rename

    def rename(src: Path, dst: Path) -> None:
        if src.name.startswith(".tmp-") and dst.name == TODAY:
            raise OSError("no")
        real(src, dst)

    monkeypatch.setattr(backup.os, "rename", rename)

    with pytest.raises(BackupError):
        await setup.service.backup_state()

    assert setup.names() == [f".failed-{TODAY}", TODAY]
    assert (setup.root / TODAY / "state.db").read_bytes() == b"older"


async def test_cancelled_backup_leaves_no_partial_folder(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-49: stopping the daemon during a copy ends it at the next step and leaves
    neither a partial folder nor a maintenance row."""
    with anyio.CancelScope() as scope:
        real = backup._copy_database

        def cancelled(source: Path, target: Path, on_step: Any) -> int:
            anyio.from_thread.run_sync(scope.cancel)
            return real(source, target, on_step)

        monkeypatch.setattr(backup, "_copy_database", cancelled)
        await setup.service.backup_state()

    assert scope.cancelled_caught
    assert setup.names() == []
    assert setup.runs() == []


@pytest.mark.parametrize("when", ["before", "after"])
async def test_cancel_during_verification_keeps_the_earlier_folder(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """@spec CACHE-49: a cancel while the last copy is verified publishes nothing, so the
    earlier folder of that date stays and no row is written."""
    older_folders(setup.root, TODAY)
    real = backup._verify
    with anyio.CancelScope() as scope:

        def cancelled(path: Path, *args: Any) -> None:
            last = path.name == "cache.db"
            if last and when == "before":
                anyio.from_thread.run_sync(scope.cancel)
            real(path, *args)
            if last and when == "after":
                anyio.from_thread.run_sync(scope.cancel)

        monkeypatch.setattr(backup, "_verify", cancelled)
        await setup.service.backup_state()

    assert scope.cancelled_caught
    assert setup.names() == [TODAY]
    assert (setup.root / TODAY / "state.db").read_bytes() == b"older"
    assert setup.runs() == []


async def test_cancel_during_publication_still_records_it(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-49: once the rename has started a cancel cannot separate the published
    folder from its maintenance row."""
    older_folders(setup.root, TODAY)
    real = backup._publish
    with anyio.CancelScope() as scope:

        def cancelled(*args: Path) -> None:
            anyio.from_thread.run_sync(scope.cancel)
            real(*args)

        monkeypatch.setattr(backup, "_publish", cancelled)
        await setup.service.backup_state()

    assert setup.names() == [TODAY]
    assert (setup.root / TODAY / "cache.db").exists()
    assert setup.runs() == [("backup_state", 1, TODAY)]


async def test_integrity_check_can_be_interrupted(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-49: a long integrity check asks for a cancel while SQLite is running."""
    monkeypatch.setattr(backup, "VERIFY_OPS", 1)
    copy = await setup.service.backup_state() / "cache.db"
    version = Migrator(CACHE_MIGRATIONS).latest
    calls = 0

    class Stop(Exception):
        pass

    def count() -> None:
        nonlocal calls
        calls += 1

    def stop() -> None:
        raise Stop

    backup._verify(copy, version, count)
    assert calls > 1
    with pytest.raises(Stop):
        backup._verify(copy, version, stop)


async def test_names_that_are_not_dates_are_not_nightly_folders(setup: Setup) -> None:
    """@spec CACHE-49: a folder shaped like a date that no calendar has is neither pruned
    nor counted among the seven."""
    valid = [f"2026-11-{day}" for day in range(20, 26)]
    impossible = ["0000-00-00", "2026-02-30", "9999-99-99"]
    older_folders(setup.root, *valid, *impossible)

    await setup.service.backup_state()

    assert setup.names() == sorted([*valid, *impossible, TODAY])
