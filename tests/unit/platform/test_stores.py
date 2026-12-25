"""Stores and migrations: Database, Migrator, StateStore and CacheStore."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from research_mcp.core.models import CallRecord
from research_mcp.platform import stores
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    CacheStore,
    CallRollupRow,
    CredentialRow,
    Database,
    DiskSampleRow,
    JobRow,
    MigrationError,
    Migrator,
    NotificationRow,
    ReviewBatchRow,
    ReviewEventRow,
    SearchRow,
    SourceHealthRow,
    StateStore,
)

DOCS = Path(__file__).resolve().parents[3] / "docs"
T0 = datetime(2026, 10, 23, 9, 0, tzinfo=UTC)


def sql_block(doc: Path, heading: str) -> str:
    """The first ```sql block after the heading line that starts with ``heading``."""
    text = doc.read_text(encoding="utf-8")
    start = text.index("\n" + heading)
    match = re.search(r"```sql\n(.*?)```", text[start:], re.DOTALL)
    assert match is not None, f"no sql block after {heading!r} in {doc.name}"
    return match.group(1)


def statements(script: str) -> list[str]:
    out: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return out


# The unique index LLD-cache-v2 3.5 asks for in prose; migration 0002 creates it.
REVIEW_EVENTS_INDEX = (
    "CREATE UNIQUE INDEX review_events_unique ON review_events(ts, doc_id, to_state);"
)


def expected_state_schema() -> str:
    """LLD-health-v2 3 (owner of state.db) with `searches` as LLD-search-v2 3 extends it and
    the unique index of LLD-cache-v2 3.5."""
    health = statements(sql_block(DOCS / "lld/LLD-health-v2.md", "## 3. Data model"))
    searches = statements(sql_block(DOCS / "lld/LLD-search-v2.md", "## 3."))
    replaced = [searches[0] if s.startswith("CREATE TABLE searches") else s for s in health]
    return "\n".join([*replaced, REVIEW_EVENTS_INDEX])


def expected_cache_schema() -> str:
    return sql_block(DOCS / "lld/LLD-cache-v2.md", "### 3.1 `cache.db` schema")


def normalized(sql: str) -> str:
    """The statement without comments, with whitespace collapsed."""
    return " ".join(re.sub(r"--[^\n]*", "", sql).split())


def describe(conn: sqlite3.Connection) -> dict[str, object]:
    """Tables with their columns, foreign keys, constraints and indexes; triggers; FTS tables."""
    shape: dict[str, object] = {}
    objects = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' "
        "AND name NOT LIKE 'chunks_fts_%' ORDER BY type, name"
    ).fetchall()
    for kind, name, sql in objects:
        if kind == "table":
            shape[f"table:{name}"] = {
                "columns": conn.execute(f"PRAGMA table_xinfo({name})").fetchall(),
                "foreign_keys": conn.execute(f"PRAGMA foreign_key_list({name})").fetchall(),
                "sql": normalized(sql),
            }
        elif kind == "index":
            shape[f"index:{name}"] = conn.execute(f"PRAGMA index_info({name})").fetchall()
        elif kind == "trigger":
            shape[f"trigger:{name}"] = normalized(sql)
    return shape


def reference(script: str) -> dict[str, object]:
    conn = sqlite3.connect(":memory:")
    try:
        for statement in statements(script):
            conn.execute(statement)
        return describe(conn)
    finally:
        conn.close()


def migrated(path: Path) -> dict[str, object]:
    conn = sqlite3.connect(path)
    try:
        return describe(conn)
    finally:
        conn.close()


@pytest.fixture
async def state_db(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield db
    await db.close()


@pytest.fixture
async def cache_db(tmp_path: Path) -> AsyncIterator[Database]:
    (tmp_path / "cache").mkdir()
    db = Database(tmp_path / "cache" / "cache.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    yield db
    await db.close()


def write_migrations(folder: Path, scripts: dict[str, str]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, body in scripts.items():
        (folder / name).write_text(body, encoding="utf-8")
    return folder


def user_version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def table_names(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


# PLAT-50


async def test_migrator_transaction_and_user_version(tmp_path: Path) -> None:
    """@spec PLAT-50: each script runs in an explicit BEGIN IMMEDIATE and COMMIT, a failing
    script leaves no partial schema, user_version is set for both databases, and SQLite older
    than 3.37 is refused."""
    for name, folder in (("state.db", STATE_MIGRATIONS), ("cache.db", CACHE_MIGRATIONS)):
        path = tmp_path / name
        db = Database(path)
        trace: list[str] = []
        await db.open(Migrator(folder), trace=trace.append)
        await db.close()
        latest = Migrator(folder).latest
        assert latest >= 1
        assert user_version(path) == latest
        begins = [s for s in trace if s.strip().upper().startswith("BEGIN")]
        commits = [s for s in trace if s.strip().upper() == "COMMIT"]
        assert begins == ["BEGIN IMMEDIATE"] * latest
        assert len(commits) == latest

    folder = write_migrations(
        tmp_path / "bad",
        {
            "0001_init.sql": "CREATE TABLE a (x INTEGER);\n",
            "0002_more.sql": "CREATE TABLE b (y INTEGER);\nCREATE TABLE c (z INTEGER;\n",
        },
    )
    path = tmp_path / "bad.db"
    db = Database(path)
    with pytest.raises(MigrationError, match="0002_more.sql"):
        await db.open(Migrator(folder))
    await db.close()
    assert table_names(path) == {"a"}
    assert user_version(path) == 1


async def test_migrator_refuses_old_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """@spec PLAT-50: the store refuses SQLite older than 3.37 before it touches the file."""
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 36, 9))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.36.9")
    path = tmp_path / "state.db"
    db = Database(path)
    with pytest.raises(MigrationError, match=r"3\.37"):
        await db.open(Migrator(STATE_MIGRATIONS))
    await db.close()
    assert not path.exists()


async def test_migrator_applies_only_new_scripts(tmp_path: Path) -> None:
    """@spec PLAT-50: a second open applies only scripts newer than user_version."""
    folder = write_migrations(tmp_path / "m", {"0001_init.sql": "CREATE TABLE a (x INTEGER);\n"})
    path = tmp_path / "x.db"
    db = Database(path)
    await db.open(Migrator(folder))
    await db.close()
    write_migrations(folder, {"0002_more.sql": "CREATE TABLE b (y INTEGER);\n"})
    db = Database(path)
    trace: list[str] = []
    await db.open(Migrator(folder), trace=trace.append)
    await db.close()
    assert table_names(path) == {"a", "b"}
    assert user_version(path) == 2
    assert not any("CREATE TABLE a" in s for s in trace)


def test_migrator_rejects_gaps_in_numbering(tmp_path: Path) -> None:
    """@spec PLAT-50: migration numbers start at 1 and have no gaps."""
    folder = write_migrations(
        tmp_path / "gap", {"0001_init.sql": "SELECT 1;\n", "0003_x.sql": "SELECT 1;\n"}
    )
    with pytest.raises(MigrationError, match="0002"):
        Migrator(folder)


async def test_state_upgrade_from_1_to_2_keeps_data(tmp_path: Path) -> None:
    """@spec PLAT-50: migration 0002 upgrades a version 1 state.db that holds data: it removes
    only rows that repeat (ts, doc_id, to_state), keeps the first, and makes the key unique."""
    old = write_migrations(
        tmp_path / "v1",
        {"0001_init.sql": (STATE_MIGRATIONS / "0001_init.sql").read_text(encoding="utf-8")},
    )
    path = tmp_path / "state.db"
    db = Database(path)
    await db.open(Migrator(old))
    insert = "INSERT INTO review_events VALUES (?, ?, ?, 'expiring', ?, 'owner', 'ui')"
    first = ("t1", "d1", "b1", "kept")
    others = [("t2", "d1", "b1", "kept"), ("t1", "d2", "b1", "kept"), ("t1", "d1", "b1", "cached")]
    async with db.write() as conn:
        await conn.executemany(insert, [first, ("t1", "d1", "b2", "kept"), first, *others])
        await conn.execute("INSERT INTO schedule_runs VALUES ('review', NULL, 't')")
    await db.close()
    assert user_version(path) == 1

    db = Database(path)
    await db.open(Migrator(STATE_MIGRATIONS))
    try:
        assert user_version(path) == 2
        async with db.read() as conn:
            cur = await conn.execute(
                "SELECT ts, doc_id, batch_id, to_state FROM review_events ORDER BY rowid"
            )
            assert await cur.fetchall() == [first, *others]
            cur = await conn.execute("SELECT job FROM schedule_runs")
            assert await cur.fetchall() == [("review",)]
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            async with db.write() as conn:
                await conn.execute(insert, first)
    finally:
        await db.close()


# PLAT-51


async def test_newer_database_is_refused(tmp_path: Path) -> None:
    """@spec PLAT-51: a database whose user_version is newer than the newest migration fails
    to open with a clear error and is left unchanged."""
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE future (x INTEGER)")
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()

    latest = Migrator(STATE_MIGRATIONS).latest
    db = Database(path)
    with pytest.raises(MigrationError) as info:
        await db.open(Migrator(STATE_MIGRATIONS))
    await db.close()
    message = str(info.value)
    assert "state.db" in message
    assert "99" in message
    assert str(latest) in message
    assert "newer" in message
    assert user_version(path) == 99
    assert table_names(path) == {"future"}


# PLAT-52


async def test_pragmas_and_serialized_writes(state_db: Database) -> None:
    """@spec PLAT-52: every connection uses WAL, foreign_keys=ON, busy_timeout=5000 and
    synchronous=NORMAL, and writes are serialized through one writer."""
    async with state_db.write() as conn:
        rows = [await (await conn.execute(f"PRAGMA {p}")).fetchone() for p in PRAGMAS]
        assert [r[0] if r else None for r in rows] == ["wal", 1, 5000, 1]
    async with state_db.read() as conn:
        rows = [await (await conn.execute(f"PRAGMA {p}")).fetchone() for p in PRAGMAS]
        assert [r[0] if r else None for r in rows] == ["wal", 1, 5000, 1]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            await conn.execute("DELETE FROM schedule_runs")

    async with state_db.write() as conn:
        await conn.execute(
            "INSERT INTO schedule_runs (job, last_run_at, next_due_at) VALUES ('n', NULL, '0')"
        )

    active = 0
    peak = 0

    async def bump() -> None:
        nonlocal active, peak
        async with state_db.write() as conn:
            active += 1
            peak = max(peak, active)
            cur = await conn.execute("SELECT next_due_at FROM schedule_runs WHERE job = 'n'")
            row = await cur.fetchone()
            assert row is not None
            await asyncio.sleep(0)
            await conn.execute(
                "UPDATE schedule_runs SET next_due_at = ? WHERE job = 'n'", (str(int(row[0]) + 1),)
            )
            active -= 1

    await asyncio.gather(*(bump() for _ in range(25)))
    assert peak == 1
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT next_due_at FROM schedule_runs WHERE job = 'n'")
        assert await cur.fetchone() == ("25",)


PRAGMAS = ("journal_mode", "foreign_keys", "busy_timeout", "synchronous")


async def test_failed_write_rolls_back(state_db: Database) -> None:
    """@spec PLAT-52: an exception inside a write block rolls the transaction back."""
    with pytest.raises(RuntimeError):
        async with state_db.write() as conn:
            await conn.execute(
                "INSERT INTO schedule_runs (job, last_run_at, next_due_at) VALUES ('r', NULL, 'x')"
            )
            raise RuntimeError("boom")
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT count(*) FROM schedule_runs")
        assert await cur.fetchone() == (0,)


WAIT = 5.0  # seconds; a bounded wait turns missing progress into a failure, not a hang


class QueuedStatement:
    """Stands in for stores._run. The watched statement (BEGIN IMMEDIATE unless told
    otherwise) runs in its own task that the caller's cancellation cannot reach, as a
    statement already handed to aiosqlite's worker thread still runs after its caller is
    cancelled."""

    def __init__(
        self,
        real_run: Callable[..., Awaitable[None]],
        *,
        begin_before_gate: bool,
        sql: str = "BEGIN IMMEDIATE",
    ) -> None:
        self.real_run = real_run
        self.sql = sql
        self.begin_before_gate = begin_before_gate
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.jobs: list[asyncio.Task[None]] = []

    async def __call__(
        self, conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()
    ) -> None:
        if sql != self.sql:
            await self.real_run(conn, sql, params)
            return

        async def worker() -> None:
            if self.begin_before_gate:
                await self.real_run(conn, sql, params)
                self.entered.set()
                await self.gate.wait()
            else:
                self.entered.set()
                await self.gate.wait()
                await self.real_run(conn, sql, params)

        job = asyncio.ensure_future(worker())
        self.jobs.append(job)
        await asyncio.shield(job)

    async def settle(self, task: asyncio.Task[Any]) -> None:
        """Release the gate and drain the caller and every queued statement, whatever
        happened, so a failing test leaks no task into teardown or the next case."""
        self.gate.set()
        tasks = [task, *self.jobs]
        _, pending = await asyncio.wait(tasks, timeout=WAIT)
        for left in pending:
            left.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), WAIT)


async def spin() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def insert_cancelled_row(db: Database) -> None:
    async with db.write() as conn:
        await conn.execute(
            "INSERT INTO schedule_runs (job, last_run_at, next_due_at) VALUES ('c', NULL, '0')"
        )


async def assert_next_write_is_the_only_row(db: Database) -> None:
    async with db.write() as conn:
        await conn.execute(
            "INSERT INTO schedule_runs (job, last_run_at, next_due_at) VALUES ('ok', NULL, '0')"
        )
    async with db.read() as conn:
        cur = await conn.execute("SELECT job FROM schedule_runs")
        assert await cur.fetchall() == [("ok",)]


@pytest.mark.parametrize("begin_before_gate", [True, False])
async def test_cancelled_write_during_begin_leaves_no_transaction(
    state_db: Database, monkeypatch: pytest.MonkeyPatch, begin_before_gate: bool
) -> None:
    """@spec PLAT-52: a write() cancelled while its BEGIN IMMEDIATE is queued, before or after
    the statement runs, leaves the writer outside a transaction and the next write() succeeds."""
    real_run = stores._run
    fake = QueuedStatement(real_run, begin_before_gate=begin_before_gate)
    monkeypatch.setattr(stores, "_run", fake)
    task = asyncio.create_task(insert_cancelled_row(state_db))
    try:
        await asyncio.wait_for(fake.entered.wait(), WAIT)
        task.cancel()
        await spin()
        fake.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT)
        await asyncio.wait_for(asyncio.gather(*fake.jobs), WAIT)
    finally:
        await fake.settle(task)
    assert state_db._writer is not None
    assert not state_db._writer.in_transaction
    assert not state_db._write_lock.locked()
    monkeypatch.setattr(stores, "_run", real_run)
    await assert_next_write_is_the_only_row(state_db)


async def test_second_cancel_during_cleanup_keeps_lock_until_clean(
    state_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec PLAT-52: a write() cancelled again while it is cleaning up a cancelled BEGIN keeps
    the write lock until the transaction is rolled back, then propagates the cancellation, and
    the next write() succeeds."""
    real_run = stores._run
    fake = QueuedStatement(real_run, begin_before_gate=False)
    monkeypatch.setattr(stores, "_run", fake)
    task = asyncio.create_task(insert_cancelled_row(state_db))
    try:
        await asyncio.wait_for(fake.entered.wait(), WAIT)
        task.cancel()
        await spin()
        task.cancel()
        await spin()
        assert not task.done(), "the cancelled write gave up before its BEGIN settled"
        assert state_db._write_lock.locked()
        fake.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT)
        await asyncio.wait_for(asyncio.gather(*fake.jobs), WAIT)
    finally:
        await fake.settle(task)
    assert state_db._writer is not None
    assert not state_db._writer.in_transaction
    assert not state_db._write_lock.locked()
    monkeypatch.setattr(stores, "_run", real_run)
    await assert_next_write_is_the_only_row(state_db)


@pytest.mark.parametrize("begin_before_gate", [True, False])
async def test_cancelled_write_during_commit_propagates_cancellation(
    state_db: Database, monkeypatch: pytest.MonkeyPatch, begin_before_gate: bool
) -> None:
    """@spec PLAT-52: a write() cancelled while its COMMIT is queued, before or after the
    statement runs, raises CancelledError (not a failed ROLLBACK), keeps the committed row,
    and leaves the writer outside a transaction with the lock free."""
    real_run = stores._run
    fake = QueuedStatement(real_run, begin_before_gate=begin_before_gate, sql="COMMIT")
    monkeypatch.setattr(stores, "_run", fake)
    task = asyncio.create_task(insert_cancelled_row(state_db))
    try:
        await asyncio.wait_for(fake.entered.wait(), WAIT)
        task.cancel()
        await spin()
        fake.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT)
        await asyncio.wait_for(asyncio.gather(*fake.jobs), WAIT)
    finally:
        await fake.settle(task)
    assert state_db._writer is not None
    assert not state_db._writer.in_transaction
    assert not state_db._write_lock.locked()
    monkeypatch.setattr(stores, "_run", real_run)
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT job FROM schedule_runs")
        assert await cur.fetchall() == [("c",)]


@pytest.mark.parametrize("begin_before_gate", [True, False])
async def test_cancelled_migration_during_begin_leaves_no_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, begin_before_gate: bool
) -> None:
    """@spec PLAT-52: a migration step cancelled while its BEGIN IMMEDIATE is queued leaves no
    open transaction, leaves the schema and user_version unchanged, and a later apply
    succeeds."""
    folder = write_migrations(tmp_path / "m", {"0001_init.sql": "CREATE TABLE a (x INTEGER);\n"})
    path = tmp_path / "x.db"
    conn = await aiosqlite.connect(path, isolation_level=None)
    try:
        real_run = stores._run
        fake = QueuedStatement(real_run, begin_before_gate=begin_before_gate)
        monkeypatch.setattr(stores, "_run", fake)
        task = asyncio.create_task(Migrator(folder).apply(conn, "x.db"))
        try:
            await asyncio.wait_for(fake.entered.wait(), WAIT)
            task.cancel()
            await spin()
            fake.gate.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, WAIT)
            await asyncio.wait_for(asyncio.gather(*fake.jobs), WAIT)
        finally:
            await fake.settle(task)
        assert not conn.in_transaction
        assert user_version(path) == 0
        assert table_names(path) == set()
        monkeypatch.setattr(stores, "_run", real_run)
        assert await Migrator(folder).apply(conn, "x.db") == 1
    finally:
        if conn.in_transaction:
            await conn.rollback()
        await conn.close()
    assert user_version(path) == 1
    assert table_names(path) == {"a"}


async def test_foreign_keys_enforced(cache_db: Database) -> None:
    """@spec PLAT-52: foreign_keys=ON rejects a row that points at no parent."""
    with pytest.raises(sqlite3.IntegrityError):
        async with cache_db.write() as conn:
            await conn.execute(
                "INSERT INTO identifiers VALUES ('doi', '10.1/x', '10.1/x', 'missing', 's', 't')"
            )


# PLAT-53


async def test_schemas_match_spec(state_db: Database, cache_db: Database) -> None:
    """@spec PLAT-53: the created state.db and cache.db schemas match the SPEC 8.1 and 10.1
    schemas held in LLD-health-v2 3, LLD-search-v2 3 and LLD-cache-v2 3.1."""
    assert migrated(state_db.path) == reference(expected_state_schema())
    assert migrated(cache_db.path) == reference(expected_cache_schema())


async def test_fts_triggers_keep_index_in_sync(cache_db: Database) -> None:
    """@spec PLAT-53: the external-content FTS table follows inserts, updates and deletes of
    chunks through triggers, and snippet() returns the chunk text."""
    async with cache_db.write() as conn:
        await insert_document(conn, "d1", state="cached")
        await conn.execute(
            "INSERT INTO files VALUES ('f1','d1','aa',1,'application/pdf',"
            "NULL,NULL,NULL,NULL,NULL,NULL,NULL,'t')"
        )
        await conn.execute("INSERT INTO extractions VALUES ('e1','f1','p','1','1',0,'t')")
        await conn.execute(
            "INSERT INTO chunks (chunk_id, extraction_id, doc_id, ord, section, title, content,"
            " content_sha256) VALUES (1, 'e1', 'd1', 0, 'Intro', 'Policy as code',"
            " 'Governance pipelines adopt policy engines.', 'h')"
        )

    async def search(term: str) -> list[tuple[int, str]]:
        async with cache_db.read() as conn:
            cur = await conn.execute(
                "SELECT rowid, snippet(chunks_fts, 0, '[', ']', '...', 8) FROM chunks_fts "
                "WHERE chunks_fts MATCH ?",
                (term,),
            )
            return [(int(r[0]), str(r[1])) for r in await cur.fetchall()]

    hits = await search("pipelines")
    assert hits == [(1, "Governance [pipelines] adopt policy engines.")]
    assert [h[0] for h in await search("title:policy")] == [1]
    assert [h[0] for h in await search("section:intro")] == [1]

    async with cache_db.write() as conn:
        await conn.execute("UPDATE chunks SET content = 'Rewritten body text.' WHERE chunk_id = 1")
    assert await search("pipelines") == []
    assert [h[0] for h in await search("rewritten")] == [1]

    async with cache_db.write() as conn:
        await conn.execute("DELETE FROM chunks WHERE chunk_id = 1")
    assert await search("rewritten") == []
    async with cache_db.write() as conn:
        await conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('integrity-check')")


async def insert_document(
    conn: aiosqlite.Connection, doc_id: str, *, state: str, **extra: object
) -> None:
    columns = {
        "doc_id": doc_id,
        "kind": "pdf",
        "source": "arxiv",
        "state": state,
        "cached_at": "2026-10-23T09:00:00+00:00",
        "fetch_recipe_json": "{}",
        **extra,
    }
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO documents ({names}) VALUES ({marks})"  # noqa: S608 (test constants)
    await conn.execute(sql, tuple(columns.values()))


async def test_document_checks_and_collection_default(cache_db: Database) -> None:
    """@spec PLAT-53: CHECK constraints reject an archived document without archive_path and a
    discarded document without discarded_at, and a new collection does not pin its members."""
    for state, column, value in (
        ("archived", "archive_path", "/archive/2026/x.pdf"),
        ("discarded", "discarded_at", "2026-10-23T09:00:00+00:00"),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            async with cache_db.write() as conn:
                await insert_document(conn, f"bad-{state}", state=state)
        async with cache_db.write() as conn:
            await insert_document(conn, f"ok-{state}", state=state, **{column: value})

    async with cache_db.write() as conn:
        await conn.execute("INSERT INTO collections (name, created_at) VALUES ('c', 't')")
    async with cache_db.read() as conn:
        cur = await conn.execute("SELECT pin_members FROM collections WHERE name = 'c'")
        assert await cur.fetchone() == (0,)
        cur = await conn.execute("SELECT pin_direct FROM documents WHERE doc_id = 'ok-archived'")
        assert await cur.fetchone() == (0,)


# StateStore and CacheStore methods M0 needs (LLD-platform-v2 3.1)


def call(source: str, offset: int) -> CallRecord:
    return CallRecord(
        ts=T0 + timedelta(seconds=offset),
        source=source,
        op="search",
        status=200,
        error_code=None,
        latency_ms=12,
        bytes=345,
        rl_remaining="9/10",
        rl_reset=None,
        cred_expires_at=None,
        correlation_id="c1",
        attempt=1,
    )


async def test_record_call_buffers_until_flush(state_db: Database) -> None:
    """record_call buffers in memory; flush writes the batch and returns it."""
    store = StateStore(state_db)
    store.record_call(call("arxiv", 0))
    store.record_call(call("crossref", 1))
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT count(*) FROM calls")
        assert await cur.fetchone() == (0,)
    flushed = await store.flush()
    assert [c.source for c in flushed] == ["arxiv", "crossref"]
    assert await store.flush() == []
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT ts, source, status, rl_remaining, attempt FROM calls")
        assert await cur.fetchall() == [
            ("2026-10-23T09:00:00+00:00", "arxiv", 200, "9/10", 1),
            ("2026-10-23T09:00:01+00:00", "crossref", 200, "9/10", 1),
        ]


async def test_jobs_round_trip(state_db: Database) -> None:
    """job_insert, job_update, job_get and job_list keep the jobs table typed."""
    store = StateStore(state_db)
    job = JobRow(
        job_id="01J0000000000000000000000A",
        kind="reindex",
        state="pending",
        params_json='{"a": 1}',
        created_at=T0,
        updated_at=T0,
    )
    await store.job_insert(job)
    assert await store.job_get(job.job_id) == job
    later = T0 + timedelta(minutes=1)
    await store.job_update(job.job_id, state="running", progress=0.5, updated_at=later)
    got = await store.job_get(job.job_id)
    assert got is not None
    assert (got.state, got.progress, got.updated_at) == ("running", 0.5, later)
    assert [j.job_id for j in await store.job_list()] == [job.job_id]
    assert [j.job_id for j in await store.job_list(state="running")] == [job.job_id]
    assert await store.job_list(state="failed") == []
    assert await store.job_get("missing") is None
    with pytest.raises(ValueError, match="job_id"):
        await store.job_update(job.job_id, job_id="other")
    with pytest.raises(ValueError, match="nope"):
        await store.job_update(job.job_id, nope=1)
    with pytest.raises(KeyError):
        await store.job_update("missing", state="running")


async def test_schedule_round_trip(state_db: Database) -> None:
    """schedule_set upserts the job's run times; schedule_get reads them back."""
    store = StateStore(state_db)
    assert await store.schedule_get("review") is None
    await store.schedule_set("review", None, T0)
    row = await store.schedule_get("review")
    assert row is not None
    assert (row.job, row.last_run_at, row.next_due_at) == ("review", None, T0)
    await store.schedule_set("review", T0, T0 + timedelta(days=1))
    row = await store.schedule_get("review")
    assert row is not None
    assert (row.last_run_at, row.next_due_at) == (T0, T0 + timedelta(days=1))


async def test_source_health_round_trip(state_db: Database) -> None:
    """source_health_put upserts one row per source; get and list read them back."""
    store = StateStore(state_db)
    row = SourceHealthRow(source="arxiv", state="ok", updated_at=T0)
    await store.source_health_put(row)
    assert await store.source_health_get("arxiv") == row
    changed = row.model_copy(update={"state": "down", "consecutive_failures": 3})
    await store.source_health_put(changed)
    await store.source_health_put(SourceHealthRow(source="crossref", state="ok", updated_at=T0))
    assert await store.source_health_get("arxiv") == changed
    assert [r.source for r in await store.source_health_list()] == ["arxiv", "crossref"]
    assert await store.source_health_get("missing") is None


async def test_outbox_drain_reads_oldest_first_then_deletes(cache_db: Database) -> None:
    """outbox_drain returns the oldest rows up to the limit; outbox_delete removes them."""
    async with cache_db.write() as conn:
        for i in range(3):
            await conn.execute(
                "INSERT INTO outbox (ts, kind, payload_json) VALUES (?, 'transition', ?)",
                (f"2026-10-23T09:00:0{i}+00:00", f'{{"i": {i}}}'),
            )
    store = CacheStore(cache_db)
    rows = await store.outbox_drain(2)
    assert [r.payload_json for r in rows] == ['{"i": 0}', '{"i": 1}']
    assert rows[0].ts == T0
    assert await store.outbox_drain(10) == [*rows, *(await store.outbox_drain(10))[2:]]
    await store.outbox_delete([r.outbox_id for r in rows])
    remaining = await store.outbox_drain(10)
    assert [r.payload_json for r in remaining] == ['{"i": 2}']


# Review batches, review events and disk samples (LLD-cache-v2 3.3, 3.5)


def review_batch(batch_id: str, created_at: datetime) -> ReviewBatchRow:
    return ReviewBatchRow(
        batch_id=batch_id,
        created_at=created_at,
        notified_at=created_at,
        closes_at=created_at + timedelta(hours=24),
        item_count=3,
    )


async def test_review_batches_open_due_and_closed(state_db: Database) -> None:
    """A batch is open while closed_at is null and now < closes_at, then due until it is
    closed; closing twice keeps the first time (LLD-cache-v2 3.3, 5.6)."""
    store = StateStore(state_db)
    older = review_batch("b1", T0)
    newer = review_batch("b2", T0 + timedelta(hours=1))
    await store.review_batch_insert(newer)
    await store.review_batch_insert(older)
    with pytest.raises(sqlite3.IntegrityError):
        await store.review_batch_insert(older)
    assert await store.review_batch_get("b1") == older
    assert await store.review_batch_get("missing") is None

    just_before = older.closes_at - timedelta(microseconds=1)
    assert await store.review_batch_newest_open(just_before) == newer
    assert await store.review_batches_due(just_before) == []
    assert await store.review_batches_due(older.closes_at) == [older]
    assert await store.review_batch_newest_open(newer.closes_at) is None
    assert await store.review_batches_due(newer.closes_at) == [older, newer]

    closed = await store.review_batch_set_closed("b2", T0 + timedelta(hours=2))
    assert closed == newer.model_copy(update={"closed_at": T0 + timedelta(hours=2)})
    assert await store.review_batch_set_closed("b2", T0 + timedelta(hours=3)) == closed
    assert await store.review_batch_get("b2") == closed
    assert await store.review_batch_newest_open(just_before) == older
    assert await store.review_batches_due(newer.closes_at) == [older]
    with pytest.raises(KeyError):
        await store.review_batch_set_closed("missing", T0)


async def test_review_events_ignore_a_repeated_key(state_db: Database) -> None:
    """A repeated (ts, doc_id, to_state) is ignored; events list by document, oldest first."""
    store = StateStore(state_db)
    kept = ReviewEventRow(
        ts=T0, doc_id="d1", from_state="expiring", to_state="kept", decided_by="system"
    )
    asked = kept.model_copy(update={"ts": T0 - timedelta(days=1), "to_state": "expiring"})
    other = kept.model_copy(update={"doc_id": "d2"})
    await store.review_events_add([kept, asked, other])
    await store.review_events_add([kept.model_copy(update={"decided_by": "owner"})])
    await store.review_events_add([])
    assert await store.review_event_list("d1") == [asked, kept]
    assert await store.review_event_list("d2") == [other]
    assert await store.review_event_list("missing") == []


async def test_disk_samples_latest_and_prune(state_db: Database) -> None:
    """The latest sample is the newest by time; prune removes those older than 90 days."""
    store = StateStore(state_db)
    assert await store.disk_sample_latest() is None
    newest = DiskSampleRow(ts=T0, cache_bytes=1, model_cache_bytes=2, free_archive_vol=3)
    edge = DiskSampleRow(ts=T0 - timedelta(days=90))
    old = DiskSampleRow(ts=edge.ts - timedelta(seconds=1))
    for row in (newest, old, edge):
        await store.disk_sample_insert(row)
    assert await store.disk_sample_latest() == newest
    assert await store.disk_samples_prune(T0) == 1
    assert await store.disk_samples_prune(T0) == 0
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT count(*) FROM disk_samples")
        assert await cur.fetchone() == (2,)


def test_naive_datetimes_are_rejected() -> None:
    """Stored times are UTC: a naive datetime is refused."""
    with pytest.raises(ValueError, match="timezone"):
        SourceHealthRow(source="arxiv", state="ok", updated_at=datetime(2026, 1, 1))


# StateStore and CacheStore methods M1 adds (M1-31; LLD-health-v3 3, 5.3 to 5.8;
# LLD-search-v3 3, 5.9 to 5.11)


def m1_call(
    source: str,
    at: datetime,
    *,
    op: str = "search",
    status: int | None = 200,
    error_code: str | None = None,
    latency_ms: int = 10,
) -> CallRecord:
    return call(source, 0).model_copy(
        update={
            "ts": at,
            "op": op,
            "status": status,
            "error_code": error_code,
            "latency_ms": latency_ms,
        }
    )


async def record(store: StateStore, *calls: CallRecord) -> None:
    for c in calls:
        store.record_call(c)
    await store.flush()


def search_row(search_id: str) -> SearchRow:
    return SearchRow(
        search_id=search_id,
        ts=T0,
        query_hash="ab" * 32,
        query_len=17,
        sources_json='["arxiv", "crossref"]',
        statuses_json='[{"source": "arxiv", "state": "ok"}]',
        latency_ms=420,
        filters_json='{"year_from": 2020}',
    )


def notification(notification_id: str, *, ts: datetime = T0, held: bool = False) -> NotificationRow:
    return NotificationRow(
        notification_id=notification_id,
        ts=ts,
        kind="source_down",
        severity="critical",
        subject="arXiv is down",
        body="Five calls failed in 15 minutes.",
        ui_path="/sources/arxiv",
        channels_json=f'{{"held": {"true" if held else "false"}, "delivered": [], "failed": []}}',
        dedupe_key=f"source_down:arxiv:{notification_id}",
    )


def credential(name: str, **fields: object) -> CredentialRow:
    return CredentialRow.model_validate(
        {
            "name": name,
            "service": f"research-mcp/{name}",
            "required_by": '["github"]',
            "state": "ok",
            "updated_at": T0,
            **fields,
        }
    )


async def test_search_put_writes_one_row_without_query_text(state_db: Database) -> None:
    """search_put stores the hash, length, sources, statuses, latency and filters; a repeated
    search_id is refused rather than overwritten (LLD-search-v3 5.11)."""
    store = StateStore(state_db)
    row = search_row("01J00000000000000000000001")
    await store.search_put(row)
    assert await store.search_get(row.search_id) == row
    assert await store.search_get("missing") is None
    with pytest.raises(sqlite3.IntegrityError):
        await store.search_put(row.model_copy(update={"query_len": 3}))
    assert await store.search_get(row.search_id) == row
    async with state_db.read() as conn:
        cur = await conn.execute("SELECT filters_json FROM searches")
        assert await cur.fetchall() == [('{"year_from": 2020}',)]
    default = SearchRow.model_validate(
        {**search_row("x").model_dump(exclude={"filters_json"}), "search_id": "y"}
    )
    assert default.filters_json == "{}"


async def test_health_reads_of_calls(state_db: Database) -> None:
    """The last N non-probe calls newest first, a time window, the last 2xx non-probe call and
    the per-source count since a time (LLD-health-v3 5.4, 5.5; SRC-29)."""
    store = StateStore(state_db)
    at = [T0 + timedelta(minutes=m) for m in range(6)]
    await record(
        store,
        m1_call("arxiv", at[0]),
        m1_call("arxiv", at[1], status=500, error_code="upstream_5xx"),
        m1_call("arxiv", at[2], op="probe"),
        m1_call("arxiv", at[3], status=204),
        m1_call("arxiv", at[4], status=429, error_code="rate_limited"),
        m1_call("crossref", at[5]),
        m1_call("crossref", at[0] - timedelta(days=1)),
    )

    recent = await store.calls_recent("arxiv", 3)
    assert [c.ts for c in recent] == [at[4], at[3], at[1]]
    assert all(c.op != "probe" for c in await store.calls_recent("arxiv"))
    with_probes = await store.calls_recent("arxiv", 2, include_probes=True)
    assert [c.ts for c in with_probes] == [at[4], at[3]]
    assert [c.op for c in await store.calls_recent("arxiv", 5, include_probes=True)].count(
        "probe"
    ) == 1
    with pytest.raises(ValueError, match="limit"):
        await store.calls_recent("arxiv", 0)

    window = await store.calls_window("arxiv", at[1], at[4])
    assert [c.ts for c in window] == [at[3], at[1]]
    assert [c.ts for c in await store.calls_window("arxiv", at[1], include_probes=True)] == [
        at[4],
        at[3],
        at[2],
        at[1],
    ]
    assert await store.calls_window("pubmed", T0) == []

    last = await store.call_last_success("arxiv")
    assert last is not None
    assert (last.ts, last.status, last.op) == (at[3], 204, "search")
    assert await store.call_last_success("arxiv", since=at[4]) is None
    assert await store.call_last_success("pubmed") is None

    assert await store.call_counts_since(T0) == {"arxiv": 5, "crossref": 1}
    assert await store.call_counts_since(at[0] - timedelta(days=2)) == {"arxiv": 5, "crossref": 2}
    assert await store.call_counts_since(at[5] + timedelta(seconds=1)) == {}


async def test_call_rollups_and_pruning(state_db: Database) -> None:
    """calls_unrolled lists the completed (hour, source) pairs without a rollup row;
    call_rollup_put is INSERT OR REPLACE; prune_telemetry removes old calls only from rolled-up
    hours and old rollups (LLD-health-v3 5.3; HLTH-FR-1)."""
    store = StateStore(state_db)
    h9, h10, h11 = (T0 + timedelta(hours=n) for n in range(3))
    await record(
        store,
        m1_call("arxiv", h9 + timedelta(minutes=5)),
        m1_call("arxiv", h9 + timedelta(minutes=59, seconds=59, microseconds=5)),
        m1_call("crossref", h9 + timedelta(minutes=30)),
        m1_call("arxiv", h10 + timedelta(minutes=1)),
        m1_call("arxiv", h11 + timedelta(minutes=1)),
    )
    now = h11 + timedelta(minutes=5)
    assert await store.calls_unrolled(now) == [(h9, "arxiv"), (h9, "crossref"), (h10, "arxiv")]

    first = CallRollupRow(hour=h9, source="arxiv", calls=2, errors=0, p50_ms=10, p95_ms=10)
    await store.call_rollup_put([first])
    await store.call_rollup_put([first.model_copy(update={"calls": 3})])
    assert await store.calls_unrolled(now) == [(h9, "crossref"), (h10, "arxiv")]
    assert [r.calls for r in await store.call_rollup_list(h9)] == [3]
    await store.call_rollup_put([])
    with pytest.raises(ValueError, match="minute 0"):
        await store.call_rollup_put([first.model_copy(update={"hour": h9 + timedelta(minutes=1)})])

    old = CallRollupRow(hour=h9 - timedelta(days=400), source="arxiv", calls=1)
    await store.call_rollup_put([old, CallRollupRow(hour=h10, source="arxiv", calls=1)])
    assert [r.hour for r in await store.call_rollup_list(old.hour, h10)] == [old.hour, h9]
    assert [r.hour for r in await store.call_rollup_list(h10, source="arxiv")] == [h10]
    assert await store.call_rollup_list(h10, source="crossref") == []

    # Every call before h11 is old enough; crossref's hour is not rolled up, so it stays.
    pruned = await store.prune_telemetry(calls_before=h11, rollups_before=h9 - timedelta(days=1))
    assert pruned == (3, 1)
    assert await store.call_counts_since(h9 - timedelta(days=1)) == {"arxiv": 1, "crossref": 1}
    assert [r.hour for r in await store.call_rollup_list(old.hour)] == [h9, h10]
    assert await store.prune_telemetry(calls_before=h11, rollups_before=old.hour) == (0, 0)


async def test_credentials_hold_metadata_only(state_db: Database) -> None:
    """credential_put upserts one metadata row per name; the row type has no field that can
    hold a credential value and refuses unknown fields (LLD-health-v3 5.7; HLTH-43)."""
    store = StateStore(state_db)
    gh = credential("GITHUB_TOKEN", fingerprint="0a1b2c3d", expires_at=T0 + timedelta(days=30))
    await store.credential_put(gh)
    adc = credential("GOOGLE_SIGNIN", service="gcloud_adc", account="owner@example.com")
    await store.credential_put(adc)
    assert await store.credential_get("GITHUB_TOKEN") == gh
    assert [c.name for c in await store.credential_list()] == ["GITHUB_TOKEN", "GOOGLE_SIGNIN"]
    assert await store.credential_get("missing") is None

    later = T0 + timedelta(hours=1)
    updated = await store.credential_update(
        "GITHUB_TOKEN", state="invalid", last_result="auth_failed", updated_at=later
    )
    assert (updated.state, updated.last_result, updated.updated_at) == (
        "invalid",
        "auth_failed",
        later,
    )
    assert await store.credential_get("GITHUB_TOKEN") == updated
    await store.credential_put(gh)
    assert await store.credential_get("GITHUB_TOKEN") == gh

    with pytest.raises(ValueError, match="value"):
        await store.credential_update("GITHUB_TOKEN", value="ghp_secret")
    with pytest.raises(ValueError, match="name"):
        await store.credential_update("GITHUB_TOKEN", name="OTHER")
    with pytest.raises(KeyError):
        await store.credential_update("missing", state="ok")
    with pytest.raises(ValueError, match="value"):
        credential("X", value="ghp_secret")
    assert not {"value", "secret", "token", "password"} & set(CredentialRow.columns())


async def test_notifications_acknowledge_and_snooze(state_db: Database) -> None:
    """Notifications are stored once per id, found by dedupe key, listed by time and held
    flag, and carry their acknowledged and snoozed state (LLD-health-v3 5.8; HLTH-FR-35)."""
    store = StateStore(state_db)
    first = notification("n1")
    held = notification("n2", ts=T0 + timedelta(minutes=1), held=True)
    await store.notification_put(first)
    await store.notification_put(held)
    with pytest.raises(sqlite3.IntegrityError):
        await store.notification_put(first)

    assert await store.notification_get("n1") == first
    assert await store.notification_get("missing") is None
    assert await store.notification_by_dedupe_key(first.dedupe_key) == first
    assert await store.notification_by_dedupe_key("nope") is None
    assert [n.notification_id for n in await store.notification_list()] == ["n1", "n2"]
    assert [n.notification_id for n in await store.notification_list(held=True)] == ["n2"]
    assert [n.notification_id for n in await store.notification_list(held=False)] == ["n1"]
    since = await store.notification_list(T0 + timedelta(seconds=1))
    assert [n.notification_id for n in since] == ["n2"]

    ack = await store.notification_acknowledge("n1", T0 + timedelta(hours=1))
    assert ack.acknowledged_at == T0 + timedelta(hours=1)
    snoozed = await store.notification_snooze("n2", T0 + timedelta(days=3))
    assert snoozed.snoozed_until == T0 + timedelta(days=3)
    released = await store.notification_update(
        "n2", channels_json='{"held": false, "delivered": ["macos"], "failed": []}'
    )
    assert released.snoozed_until == T0 + timedelta(days=3)
    assert await store.notification_get("n2") == released
    assert [n.notification_id for n in await store.notification_list(held=True)] == []
    with pytest.raises(KeyError):
        await store.notification_acknowledge("missing", T0)
    with pytest.raises(ValueError, match="dedupe"):
        await store.notification_update("n1", dedupe_key_x="x")
    with pytest.raises(ValueError, match="notification_id"):
        await store.notification_update("n1", notification_id="n9")


async def insert_work(conn: aiosqlite.Connection, work_id: str, *, status: str = "unknown") -> None:
    await conn.execute(
        "INSERT INTO works (work_id, work_type, title, title_key, csl_json, integrity_status,"
        " created_at, updated_at) VALUES (?, 'article', 'T', 't', ?, ?, ?, ?)",
        (work_id, f'{{"id": "{work_id}"}}', status, T0.isoformat(), T0.isoformat()),
    )


async def test_cache_works_are_empty_in_m1(cache_db: Database) -> None:
    """With an empty cache (M1 creates no works rows) cite and integrity find nothing and
    write nothing (M1-31 clarification)."""
    store = CacheStore(cache_db)
    assert await store.work_get("w1") is None
    assert await store.work_by_identifier("doi", "10.1/x") is None
    assert await store.work_integrity_set("w1", "retracted", T0) is None
    assert await store.cached_work_ids() == []
    async with cache_db.read() as conn:
        cur = await conn.execute("SELECT count(*) FROM works")
        assert await cur.fetchone() == (0,)


async def test_cache_works_cite_and_integrity_columns(cache_db: Database) -> None:
    """A work's csl_json is read by work id or identifier; integrity_status and
    integrity_checked_at are written and the previous status returned; cached works are listed
    in resumable pages (LLD-search-v3 5.9, 5.10)."""
    async with cache_db.write() as conn:
        for work_id in ("w1", "w2", "w3", "w4"):
            await insert_work(conn, work_id)
        await conn.execute(
            "INSERT INTO identifiers VALUES ('doi', '10.1/x', 'DOI:10.1/X', 'w1', 'crossref', ?)",
            (T0.isoformat(),),
        )
        await insert_document(conn, "d1", state="cached", work_id="w1")
        await insert_document(conn, "d1b", state="pinned", work_id="w1")
        await insert_document(
            conn, "d3", state="archived", work_id="w3", archive_path="/a/2026/w3.pdf"
        )
        await insert_document(
            conn, "d4", state="discarded", work_id="w4", discarded_at=T0.isoformat()
        )
    store = CacheStore(cache_db)

    by_id = await store.work_get("w1")
    assert by_id is not None
    assert (by_id.csl_json, by_id.integrity_status, by_id.integrity_checked_at) == (
        '{"id": "w1"}',
        "unknown",
        None,
    )
    assert await store.work_by_identifier("doi", "10.1/x") == by_id
    assert await store.work_by_identifier("doi", "10.1/y") is None
    assert await store.work_by_identifier("arxiv", "10.1/x") is None

    assert await store.work_integrity_set("w1", "retracted", T0) == "unknown"
    assert await store.work_integrity_set("w1", "retracted", T0 + timedelta(days=1)) == "retracted"
    checked = await store.work_get("w1")
    assert checked is not None
    assert (checked.integrity_status, checked.integrity_checked_at) == (
        "retracted",
        T0 + timedelta(days=1),
    )
    async with cache_db.read() as conn:
        cur = await conn.execute("SELECT csl_json, updated_at FROM works WHERE work_id = 'w1'")
        assert await cur.fetchone() == ('{"id": "w1"}', T0.isoformat())

    assert await store.cached_work_ids() == ["w1", "w3"]
    assert await store.cached_work_ids(limit=1) == ["w1"]
    assert await store.cached_work_ids(after="w1", limit=1) == ["w3"]
    assert await store.cached_work_ids(after="w3") == []
    with pytest.raises(ValueError, match="limit"):
        await store.cached_work_ids(limit=0)


async def test_m1_store_writes_are_serialized(state_db: Database) -> None:
    """@spec PLAT-52: the M1 StateStore writes go through the one serialized writer, so many
    concurrent writes all land and no two transactions overlap."""
    store = StateStore(state_db)
    active = 0
    peak = 0
    write = state_db.write

    @asynccontextmanager
    async def watched() -> AsyncIterator[aiosqlite.Connection]:
        nonlocal active, peak
        async with write() as conn:
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                yield conn
            finally:
                active -= 1

    state_db.write = watched  # type: ignore[method-assign]
    try:
        await asyncio.gather(
            *(store.search_put(search_row(f"s{i}")) for i in range(10)),
            *(store.notification_put(notification(f"n{i}")) for i in range(10)),
            *(store.credential_put(credential(f"C{i}")) for i in range(10)),
            *(
                store.call_rollup_put([CallRollupRow(hour=T0, source=f"src{i}", calls=i)])
                for i in range(10)
            ),
        )
    finally:
        del state_db.write
    assert peak == 1
    async with state_db.read() as conn:
        for table in ("searches", "notifications", "credentials", "call_rollups"):
            cur = await conn.execute(f"SELECT count(*) FROM {table}")  # noqa: S608 (constants)
            assert await cur.fetchone() == (10,), table


async def test_m1_store_failed_write_rolls_back(state_db: Database) -> None:
    """@spec PLAT-52: a failing M1 store write rolls its whole transaction back."""
    store = StateStore(state_db)
    rows = [
        CallRollupRow(hour=T0, source="arxiv", calls=1),
        CallRollupRow(hour=T0, source="crossref", calls=1),
    ]

    class Boom(Exception):
        pass

    original = state_db.write

    @asynccontextmanager
    async def failing() -> AsyncIterator[aiosqlite.Connection]:
        async with original() as conn:
            yield conn
            raise Boom

    state_db.write = failing  # type: ignore[method-assign]
    try:
        with pytest.raises(Boom):
            await store.call_rollup_put(rows)
    finally:
        del state_db.write
    assert await store.call_rollup_list(T0 - timedelta(days=1)) == []
