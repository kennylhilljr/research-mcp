"""SQLite stores: Database (aiosqlite), Migrator, StateStore, CacheStore and OutboxDrain.

No SQL appears outside this module and the ``services/*`` repositories (SEC-INV-8). Every
connection runs in autocommit mode, so each transaction is the explicit ``BEGIN IMMEDIATE``
and ``COMMIT`` issued here (LLD-platform-v2 3.1).
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import quote

import aiosqlite
from pydantic import BaseModel, ConfigDict, field_validator

from research_mcp.core.models import CallRecord

MIN_SQLITE_VERSION = (3, 37, 0)
BUSY_TIMEOUT_MS = 5000
DISK_SAMPLE_RETENTION = timedelta(days=90)  # LLD-cache-v2 3.3
OUTBOX_PAGE = 500

_log = logging.getLogger(__name__)

# @spec PLAT-53
STATE_MIGRATIONS = Path(__file__).with_name("migrations") / "state"
CACHE_MIGRATIONS = Path(__file__).with_name("migrations") / "cache"

_SCRIPT_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
_CONNECTION_PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA foreign_keys = ON",
    f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}",
    "PRAGMA synchronous = NORMAL",
)


class MigrationError(RuntimeError):
    """A database cannot be opened at the schema this code expects."""


# @spec PLAT-50
def check_sqlite_version() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise MigrationError(
            f"SQLite {sqlite3.sqlite_version} is too old; research-mcp needs SQLite 3.37 or later"
        )


def split_statements(script: str) -> list[str]:
    """Split a script into single statements without ``executescript``, which commits."""
    statements: list[str] = []
    pending = ""
    pieces = script.split(";")
    for index, piece in enumerate(pieces):
        pending += piece if index == len(pieces) - 1 else piece + ";"
        if sqlite3.complete_statement(pending):
            statements.append(pending.strip())
            pending = ""
    if re.sub(r"--[^\n]*", "", pending).strip():
        raise MigrationError(f"incomplete statement at the end of the script: {pending.strip()!r}")
    return statements


async def _run(conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()) -> None:
    cursor = await conn.execute(sql, params)
    await cursor.close()


async def _scalar(conn: aiosqlite.Connection, sql: str) -> Any:
    cursor = await conn.execute(sql)
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None else row[0]


async def _rollback(
    conn: aiosqlite.Connection, pending: asyncio.Future[None] | None = None
) -> None:
    """Roll back the open transaction on ``conn``, if any, once ``pending`` (a statement already
    handed to aiosqlite's worker thread, which runs it even if its caller is cancelled) has
    finished. The cleanup runs to the end even if the caller is cancelled again, so a caller
    holding the write lock keeps it until the connection is clean. A cancellation that arrives
    meanwhile is raised once cleanup is done (PLAT-52)."""

    async def settle() -> None:
        if pending is not None:
            await asyncio.wait([pending])
            if not pending.cancelled():
                pending.exception()  # mark retrieved so asyncio does not log it
        if conn.in_transaction:
            await _run(conn, "ROLLBACK")

    work = asyncio.ensure_future(settle())
    interrupted = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            interrupted = True
    work.result()
    if interrupted:
        raise asyncio.CancelledError


async def _run_settled(conn: aiosqlite.Connection, sql: str) -> None:
    """Run a transaction-control statement that a cancelled caller cannot leave half done: on
    any error, wait for the statement to finish on the worker thread, then roll back whatever
    is still open (PLAT-52)."""
    statement = asyncio.ensure_future(_run(conn, sql))
    try:
        await asyncio.shield(statement)
    except BaseException:
        await _rollback(conn, statement)
        raise


async def _begin_immediate(conn: aiosqlite.Connection) -> None:
    """Start a BEGIN IMMEDIATE transaction that a cancelled caller cannot leave open (PLAT-52)."""
    await _run_settled(conn, "BEGIN IMMEDIATE")


async def _commit(conn: aiosqlite.Connection) -> None:
    """COMMIT; a caller cancelled while it is queued sees the commit settle, not a failed
    ROLLBACK queued behind it (PLAT-52)."""
    await _run_settled(conn, "COMMIT")


async def read_schema_version(path: Path) -> int:
    """``PRAGMA user_version`` of ``path``, opened read-only with the busy timeout and no
    migration, for ``doctor`` (LLD-health-v2 5.9). An unreadable file raises ``sqlite3.Error``."""
    uri = f"file:{quote(str(path))}?mode=ro"
    conn = await aiosqlite.connect(uri, uri=True, isolation_level=None)
    try:
        await _run(conn, f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        return int(await _scalar(conn, "PRAGMA user_version") or 0)
    finally:
        await conn.close()


class Migrator:
    """Applies ``migrations/<db>/NNNN_*.sql`` in order, one transaction per script."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.scripts = self._discover(directory)

    @property
    def latest(self) -> int:
        return len(self.scripts)

    @staticmethod
    def _discover(directory: Path) -> list[Path]:
        scripts = sorted(directory.glob("*.sql"))
        for expected, script in enumerate(scripts, start=1):
            match = _SCRIPT_NAME.fullmatch(script.name)
            if match is None or int(match.group(1)) != expected:
                raise MigrationError(
                    f"{directory}: expected migration {expected:04d}_*.sql, found {script.name}"
                )
        return scripts

    # @spec PLAT-50, PLAT-51
    async def apply(self, conn: aiosqlite.Connection, label: str) -> int:
        """Bring the database to ``latest``; refuse one whose schema is newer."""
        current = int(await _scalar(conn, "PRAGMA user_version"))
        self._refuse_newer(current, label)
        for version in range(current + 1, self.latest + 1):
            script = self.scripts[version - 1]
            statements = split_statements(script.read_text(encoding="utf-8"))
            await _begin_immediate(conn)
            try:
                # Another process may have migrated while this one waited for the lock.
                found = int(await _scalar(conn, "PRAGMA user_version"))
                self._refuse_newer(found, label)
                if found < version:
                    for statement in statements:
                        await _run(conn, statement)
                    await _run(conn, f"PRAGMA user_version = {version}")
                await _commit(conn)
            except sqlite3.Error as exc:
                await _rollback(conn)
                raise MigrationError(f"{label}: migration {script.name} failed: {exc}") from exc
            except BaseException:
                await _rollback(conn)
                raise
        return max(current, self.latest)

    def _refuse_newer(self, version: int, label: str) -> None:
        if version > self.latest:
            raise MigrationError(
                f"{label} has schema version {version}, newer than this version of research-mcp "
                f"supports ({self.latest}); upgrade research-mcp or restore a backup"
            )


# @spec PLAT-52
class Database:
    """One writer connection behind an ``asyncio.Lock`` and a small pool of readers."""

    def __init__(self, path: Path, *, readers: int = 2) -> None:
        if readers < 1:
            raise ValueError("readers must be at least 1")
        self.path = path
        self._reader_count = readers
        self._writer: aiosqlite.Connection | None = None
        self._readers: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        self._open_readers: list[aiosqlite.Connection] = []
        self._write_lock = asyncio.Lock()

    async def open(self, migrator: Migrator, *, trace: Callable[[str], None] | None = None) -> None:
        check_sqlite_version()
        try:
            self._writer = await self._connect(trace)
            await migrator.apply(self._writer, self.path.name)
            for _ in range(self._reader_count):
                reader = await self._connect(None)
                await _run(reader, "PRAGMA query_only = ON")
                self._open_readers.append(reader)
                self._readers.put_nowait(reader)
        except BaseException:
            await self.close()
            raise

    async def _connect(self, trace: Callable[[str], None] | None) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            if trace is not None:
                await conn.set_trace_callback(trace)
            for pragma in _CONNECTION_PRAGMAS:
                await _run(conn, pragma)
            mode = await _scalar(conn, "PRAGMA journal_mode")
            if str(mode).lower() != "wal":
                raise MigrationError(f"{self.path.name}: cannot enable WAL (journal_mode={mode})")
        except BaseException:
            await conn.close()
            raise
        return conn

    async def close(self) -> None:
        connections = [*self._open_readers, *([self._writer] if self._writer else [])]
        self._open_readers = []
        self._readers = asyncio.Queue()
        self._writer = None
        for conn in connections:
            await conn.close()

    @asynccontextmanager
    async def write(self) -> AsyncIterator[aiosqlite.Connection]:
        """One serialized ``BEGIN IMMEDIATE`` transaction; an exception rolls it back."""
        if self._writer is None:
            raise RuntimeError(f"{self.path.name} is not open")
        conn = self._writer
        async with self._write_lock:
            await _begin_immediate(conn)
            try:
                yield conn
                await _commit(conn)
            except BaseException:
                await _rollback(conn)
                raise

    @asynccontextmanager
    async def read(self) -> AsyncIterator[aiosqlite.Connection]:
        """A read-only connection from the pool."""
        if not self._open_readers:
            raise RuntimeError(f"{self.path.name} is not open")
        conn = await self._readers.get()
        try:
            yield conn
        finally:
            self._readers.put_nowait(conn)


def _to_db(value: Any) -> Any:
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("stored times need a timezone")
    return value.astimezone(UTC).isoformat()


class _Row(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)

    @field_validator("*", mode="after")
    @classmethod
    def _utc(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("stored times need a timezone")
            return value.astimezone(UTC)
        return value

    @classmethod
    def columns(cls) -> list[str]:
        return list(cls.model_fields)

    @classmethod
    def from_db(cls, row: Iterable[Any]) -> Self:
        return cls.model_validate(dict(zip(cls.columns(), row, strict=True)))

    def to_db(self) -> tuple[Any, ...]:
        return tuple(_to_db(getattr(self, name)) for name in self.columns())


JobState = Literal["pending", "running", "succeeded", "failed", "cancelled"]


class JobRow(_Row):
    """A row of ``state.db.jobs``."""

    job_id: str
    kind: str
    state: JobState
    params_json: str
    progress: float = 0.0
    cursor: str | None = None
    result_json: str | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime


class ScheduleRow(_Row):
    """A row of ``state.db.schedule_runs``."""

    job: str
    last_run_at: datetime | None
    next_due_at: datetime


class SourceHealthRow(_Row):
    """A row of ``state.db.source_health`` (column meanings in LLD-health-v2 3)."""

    source: str
    state: str
    reason: str | None = None
    fix_hint: str | None = None
    last_probe_at: datetime | None = None
    last_probe_ok: bool | None = None
    consecutive_failures: int = 0
    rate_limited_until: datetime | None = None
    budget_reset_at: datetime | None = None
    quota_remaining: str | None = None
    quota_reset: str | None = None
    baseline_p95_ms: int | None = None
    calls_today: int = 0
    api_version_seen: str | None = None
    enabled: bool = True
    updated_at: datetime


class OutboxRow(_Row):
    """A row of ``cache.db.outbox``: a transfer queue to ``state.db.review_events``."""

    outbox_id: int
    ts: datetime
    kind: str
    payload_json: str


class SearchRow(_Row):
    """A row of ``state.db.searches`` (LLD-search-v3 3, 5.11). It holds no query text."""

    search_id: str
    ts: datetime
    query_hash: str
    query_len: int
    sources_json: str
    statuses_json: str
    latency_ms: int | None = None
    filters_json: str = "{}"


class CallRollupRow(_Row):
    """A row of ``state.db.call_rollups``: one source in one completed hour (LLD-health-v3 5.3)."""

    hour: datetime
    source: str
    calls: int | None = None
    errors: int | None = None
    p50_ms: int | None = None
    p95_ms: int | None = None


class CredentialRow(_Row):
    """A row of ``state.db.credentials``: metadata only, with no field that can hold a value
    (LLD-health-v3 3, 5.7; HLTH-43). Unknown fields are refused."""

    model_config = ConfigDict(frozen=True, defer_build=True, extra="forbid")

    name: str
    service: str
    required_by: str
    fingerprint: str | None = None
    keychain_modified_at: datetime | None = None
    expires_at: datetime | None = None
    rotate_by: datetime | None = None
    last_validated_at: datetime | None = None
    last_result: str | None = None
    state: str
    last_used_at: datetime | None = None
    updated_at: datetime
    account: str | None = None


class NotificationRow(_Row):
    """A row of ``state.db.notifications`` with its acknowledged and snoozed state
    (LLD-health-v3 3, 5.8)."""

    notification_id: str
    ts: datetime
    kind: str
    severity: str
    subject: str
    body: str
    ui_path: str | None = None
    channels_json: str
    acknowledged_at: datetime | None = None
    snoozed_until: datetime | None = None
    dedupe_key: str


class MaintenanceRunRow(_Row):
    """A row of ``state.db.maintenance_runs``."""

    ts: datetime
    check_name: str
    ok: bool
    detail: str | None = None


class ReviewBatchRow(_Row):
    """A row of ``state.db.review_batches``. The batch is open while ``closed_at`` is null and
    ``now < closes_at`` (LLD-cache-v2 3.3)."""

    batch_id: str
    created_at: datetime
    notified_at: datetime | None = None
    closes_at: datetime
    closed_at: datetime | None = None
    item_count: int


class ReviewEventRow(_Row):
    """A row of ``state.db.review_events``, and the payload of an outbox row (LLD-cache-v2 3.5)."""

    ts: datetime
    doc_id: str
    batch_id: str | None = None
    from_state: str
    to_state: str
    decided_by: str | None = None
    channel: str | None = None


class DiskSampleRow(_Row):
    """A row of ``state.db.disk_samples``; a size that could not be read is null."""

    ts: datetime
    cache_bytes: int | None = None
    files_bytes: int | None = None
    index_bytes: int | None = None
    embeddings_bytes: int | None = None
    trash_bytes: int | None = None
    model_cache_bytes: int | None = None
    free_cache_vol: int | None = None
    free_archive_vol: int | None = None


class WorkCiteRow(_Row):
    """The ``cache.db.works`` columns that cite and integrity read (LLD-search-v3 3, 5.9, 5.10)."""

    work_id: str
    csl_json: str
    integrity_status: str
    integrity_checked_at: datetime | None = None


def _select(row: type[_Row], table: str) -> str:
    return f"SELECT {', '.join(row.columns())} FROM {table}"  # noqa: S608 (names are constants)


def _insert(row: type[_Row], table: str, verb: str = "INSERT") -> str:
    names = row.columns()
    marks = ", ".join("?" for _ in names)
    return f"{verb} INTO {table} ({', '.join(names)}) VALUES ({marks})"


_CALL_COLUMNS = list(CallRecord.model_fields)
_INSERT_CALL = (
    f"INSERT INTO calls ({', '.join(_CALL_COLUMNS)}) "  # noqa: S608 (names are model fields)
    f"VALUES ({', '.join('?' for _ in _CALL_COLUMNS)})"
)
_SELECT_CALL = f"SELECT {', '.join(_CALL_COLUMNS)} FROM calls"  # noqa: S608 (model fields)
# The start of the hour of a stored ``calls.ts``; stored times are UTC ISO text (_iso).
_CALL_HOUR = "substr(calls.ts, 1, 13) || ':00:00+00:00'"
_ROLLED_UP = (  # the call's (hour, source) has a call_rollups row
    "EXISTS (SELECT 1 FROM call_rollups r WHERE r.source = calls.source "
    "AND r.hour = substr(calls.ts, 1, 13) || ':00:00+00:00')"
)
_SELECT_UNROLLED = (
    f"SELECT DISTINCT {_CALL_HOUR} AS h, source FROM calls "  # noqa: S608 (constants)
    f"WHERE ts < ? AND NOT {_ROLLED_UP} ORDER BY h, source"
)
_PRUNE_CALLS = f"DELETE FROM calls WHERE ts < ? AND {_ROLLED_UP}"  # noqa: S608 (constants)
_NOT_PROBE = " AND op <> 'probe'"
# Documents in these states make their work part of the cache for ``ids="cache"``
# (LLD-search-v3 5.10 step 4).
CACHED_DOCUMENT_STATES = ("cached", "pinned", "expiring", "kept", "archived")
_SELECT_CACHED_WORKS = (
    "SELECT DISTINCT w.work_id FROM works w JOIN documents d ON d.work_id = w.work_id "  # noqa: S608
    f"WHERE d.state IN ({', '.join('?' for _ in CACHED_DOCUMENT_STATES)}) AND w.work_id > ? "
    "ORDER BY w.work_id LIMIT ?"
)


# SQLite decodes TEXT while it fetches, so one row of invalid UTF-8 would fail the whole page.
_SELECT_OUTBOX_BYTES = (
    "SELECT outbox_id, CAST(ts AS BLOB), CAST(kind AS BLOB), CAST(payload_json AS BLOB) "
    "FROM outbox WHERE outbox_id > ? ORDER BY outbox_id LIMIT ?"
)


def _outbox_row(row: Sequence[Any]) -> OutboxRow:
    outbox_id, *texts = row
    return OutboxRow.from_db([outbox_id, *(text.decode("utf-8") for text in texts)])


def _call(row: Iterable[Any]) -> CallRecord:
    return CallRecord.model_validate(dict(zip(_CALL_COLUMNS, row, strict=True)))


def _hour(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


class StateStore:
    """Typed access to ``state.db``: the M0 methods (LLD-platform-v3 3.1) and the M1 methods
    for searches, call rollups and daily counts, credentials and notifications."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._calls: list[CallRecord] = []

    def record_call(self, call: CallRecord) -> None:
        """Buffer one call record; ``flush`` writes the buffer."""
        self._calls.append(call)

    async def flush(self) -> list[CallRecord]:
        """Write the buffered calls in one transaction and return them.

        A failed write drops the batch and raises, so a broken store cannot grow the buffer.
        """
        batch, self._calls = self._calls, []
        if batch:
            rows = [tuple(_to_db(getattr(c, name)) for name in _CALL_COLUMNS) for c in batch]
            async with self.db.write() as conn:
                await conn.executemany(_INSERT_CALL, rows)
        return batch

    async def job_insert(self, job: JobRow) -> None:
        async with self.db.write() as conn:
            await _run(conn, _insert(JobRow, "jobs"), job.to_db())

    async def job_update(self, job_id: str, /, **fields: Any) -> JobRow:
        """Change the named columns of one job and return the new row."""
        return await self._update(JobRow, "jobs", "job_id", job_id, fields)

    async def job_get(self, job_id: str) -> JobRow | None:
        rows = await self._fetch(JobRow, "jobs", " WHERE job_id = ?", (job_id,))
        return rows[0] if rows else None

    async def job_list(self, state: JobState | None = None) -> list[JobRow]:
        if state is None:
            return await self._fetch(JobRow, "jobs", " ORDER BY created_at, job_id")
        return await self._fetch(
            JobRow, "jobs", " WHERE state = ? ORDER BY created_at, job_id", (state,)
        )

    async def schedule_get(self, job: str) -> ScheduleRow | None:
        rows = await self._fetch(ScheduleRow, "schedule_runs", " WHERE job = ?", (job,))
        return rows[0] if rows else None

    async def schedule_set(
        self, job: str, last_run_at: datetime | None, next_due_at: datetime
    ) -> None:
        row = ScheduleRow(job=job, last_run_at=last_run_at, next_due_at=next_due_at)
        async with self.db.write() as conn:
            await _run(
                conn, _insert(ScheduleRow, "schedule_runs", "INSERT OR REPLACE"), row.to_db()
            )

    async def source_health_get(self, source: str) -> SourceHealthRow | None:
        rows = await self._fetch(SourceHealthRow, "source_health", " WHERE source = ?", (source,))
        return rows[0] if rows else None

    async def source_health_list(self) -> list[SourceHealthRow]:
        return await self._fetch(SourceHealthRow, "source_health", " ORDER BY source")

    async def source_health_put(self, row: SourceHealthRow) -> None:
        async with self.db.write() as conn:
            await _run(
                conn, _insert(SourceHealthRow, "source_health", "INSERT OR REPLACE"), row.to_db()
            )

    # Maintenance runs: the memory of ``doctor --notify`` (LLD-health-v3 5.9)

    async def maintenance_run_put(self, row: MaintenanceRunRow) -> None:
        async with self.db.write() as conn:
            await _run(conn, _insert(MaintenanceRunRow, "maintenance_runs"), row.to_db())

    async def maintenance_run_latest(self, check_name: str) -> MaintenanceRunRow | None:
        """The row of ``check_name`` inserted last, whatever its ``ts`` says."""
        rows = await self._fetch(
            MaintenanceRunRow,
            "maintenance_runs",
            " WHERE check_name = ? ORDER BY rowid DESC LIMIT 1",
            (check_name,),
        )
        return rows[0] if rows else None

    # Searches (LLD-search-v3 5.11; SRCH-FR-9)

    async def search_put(self, row: SearchRow) -> None:
        """Write one search record. A repeated ``search_id`` is refused, never overwritten."""
        async with self.db.write() as conn:
            await _run(conn, _insert(SearchRow, "searches"), row.to_db())

    async def search_get(self, search_id: str) -> SearchRow | None:
        rows = await self._fetch(SearchRow, "searches", " WHERE search_id = ?", (search_id,))
        return rows[0] if rows else None

    # Reads of ``calls`` for health (LLD-health-v3 5.3 to 5.5)

    async def calls_recent(
        self, source: str, limit: int = 20, *, include_probes: bool = False
    ) -> list[CallRecord]:
        """The newest ``limit`` calls of ``source``, newest first; probes left out by default."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        where = " WHERE source = ?" + ("" if include_probes else _NOT_PROBE)
        return await self._read_calls(
            where + " ORDER BY ts DESC, rowid DESC LIMIT ?", (source, limit)
        )

    async def calls_window(
        self,
        source: str,
        since: datetime,
        until: datetime | None = None,
        *,
        include_probes: bool = False,
    ) -> list[CallRecord]:
        """The calls of ``source`` with ``since <= ts`` (and ``ts < until``), newest first.

        The 15-minute window of the state rules and the rolling 24 hours of the source
        detail both read through this (LLD-health-v3 5.5)."""
        where = " WHERE source = ? AND ts >= ?"
        params: list[Any] = [source, _iso(since)]
        if until is not None:
            where += " AND ts < ?"
            params.append(_iso(until))
        if not include_probes:
            where += _NOT_PROBE
        return await self._read_calls(where + " ORDER BY ts DESC, rowid DESC", params)

    async def call_last_success(
        self, source: str, since: datetime | None = None
    ) -> CallRecord | None:
        """The newest non-probe call of ``source`` with a 2xx status, the passive evidence that
        lets a probe be skipped (LLD-health-v3 5.4; HLTH-FR-4)."""
        where = " WHERE source = ? AND status BETWEEN 200 AND 299" + _NOT_PROBE
        params: list[Any] = [source]
        if since is not None:
            where += " AND ts >= ?"
            params.append(_iso(since))
        found = await self._read_calls(where + " ORDER BY ts DESC, rowid DESC LIMIT 1", params)
        return found[0] if found else None

    async def call_counts_since(self, since: datetime) -> dict[str, int]:
        """The number of calls per source with ``ts >= since``, probes included.

        With ``since`` at local midnight this rebuilds ``source_health.calls_today``, the count
        against ``sources.<id>.budget_cap`` (LLD-health-v3 3, 5.5; SRC-29)."""
        async with self.db.read() as conn:
            cursor = await conn.execute(
                "SELECT source, count(*) FROM calls WHERE ts >= ? GROUP BY source ORDER BY source",
                (_iso(since),),
            )
            found = await cursor.fetchall()
            await cursor.close()
        return {str(source): int(count) for source, count in found}

    async def _read_calls(self, where: str, params: Sequence[Any]) -> list[CallRecord]:
        async with self.db.read() as conn:
            cursor = await conn.execute(_SELECT_CALL + where, params)
            found = await cursor.fetchall()
            await cursor.close()
        return [_call(r) for r in found]

    # Call rollups and pruning (LLD-health-v3 5.3; HLTH-FR-1)

    async def calls_unrolled(self, before: datetime) -> list[tuple[datetime, str]]:
        """Every ``(hour, source)`` that has calls before the hour of ``before`` and no
        ``call_rollups`` row, oldest first: the work of one ``health_rollup`` run."""
        async with self.db.read() as conn:
            cursor = await conn.execute(_SELECT_UNROLLED, (_iso(_hour(before)),))
            found = await cursor.fetchall()
            await cursor.close()
        return [(datetime.fromisoformat(h), str(source)) for h, source in found]

    async def call_rollup_put(self, rows: Iterable[CallRollupRow]) -> None:
        """Write rollup rows with ``INSERT OR REPLACE``, so a repeated hour is harmless."""
        values = [_rollup_hour(row).to_db() for row in rows]
        if values:
            async with self.db.write() as conn:
                await conn.executemany(
                    _insert(CallRollupRow, "call_rollups", "INSERT OR REPLACE"), values
                )

    async def call_rollup_list(
        self, since: datetime, until: datetime | None = None, *, source: str | None = None
    ) -> list[CallRollupRow]:
        """Rollup rows with ``since <= hour`` (and ``hour < until``), oldest first."""
        where = " WHERE hour >= ?"
        params: list[Any] = [_iso(since)]
        if until is not None:
            where += " AND hour < ?"
            params.append(_iso(until))
        if source is not None:
            where += " AND source = ?"
            params.append(source)
        return await self._fetch(
            CallRollupRow, "call_rollups", where + " ORDER BY hour, source", params
        )

    async def prune_telemetry(
        self, calls_before: datetime, rollups_before: datetime
    ) -> tuple[int, int]:
        """Delete ``calls`` older than ``calls_before`` whose hour is rolled up, and
        ``call_rollups`` older than ``rollups_before``; return both counts. A call in an hour
        that is not rolled up yet is kept (LLD-health-v3 5.3)."""
        async with self.db.write() as conn:
            cursor = await conn.execute(_PRUNE_CALLS, (_iso(calls_before),))
            calls = cursor.rowcount
            await cursor.close()
            cursor = await conn.execute(
                "DELETE FROM call_rollups WHERE hour < ?", (_iso(rollups_before),)
            )
            rollups = cursor.rowcount
            await cursor.close()
        return calls, rollups

    # Credentials: metadata rows only (LLD-health-v3 5.7; HLTH-43)

    async def credential_put(self, row: CredentialRow) -> None:
        async with self.db.write() as conn:
            await _run(
                conn, _insert(CredentialRow, "credentials", "INSERT OR REPLACE"), row.to_db()
            )

    async def credential_get(self, name: str) -> CredentialRow | None:
        rows = await self._fetch(CredentialRow, "credentials", " WHERE name = ?", (name,))
        return rows[0] if rows else None

    async def credential_list(self) -> list[CredentialRow]:
        return await self._fetch(CredentialRow, "credentials", " ORDER BY name")

    async def credential_update(self, name: str, /, **fields: Any) -> CredentialRow:
        """Change the named metadata columns of one credential and return the new row."""
        return await self._update(CredentialRow, "credentials", "name", name, fields)

    # Notifications (LLD-health-v3 5.8; HLTH-FR-30 to HLTH-FR-35)

    async def notification_put(self, row: NotificationRow) -> None:
        """Store one notification. A repeated ``notification_id`` is refused."""
        async with self.db.write() as conn:
            await _run(conn, _insert(NotificationRow, "notifications"), row.to_db())

    async def notification_get(self, notification_id: str) -> NotificationRow | None:
        rows = await self._fetch(
            NotificationRow, "notifications", " WHERE notification_id = ?", (notification_id,)
        )
        return rows[0] if rows else None

    async def notification_by_dedupe_key(self, dedupe_key: str) -> NotificationRow | None:
        """The first stored notification with ``dedupe_key``: ``emit`` stops when one exists."""
        rows = await self._fetch(
            NotificationRow,
            "notifications",
            " WHERE dedupe_key = ? ORDER BY ts, notification_id LIMIT 1",
            (dedupe_key,),
        )
        return rows[0] if rows else None

    async def notification_list(
        self, since: datetime | None = None, *, held: bool | None = None
    ) -> list[NotificationRow]:
        """Notifications oldest first, optionally from ``since`` and by the ``held`` flag of
        ``channels_json``."""
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("ts >= ?")
            params.append(_iso(since))
        if held is not None:
            clauses.append("coalesce(json_extract(channels_json, '$.held'), 0) = ?")
            params.append(int(held))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return await self._fetch(
            NotificationRow, "notifications", where + " ORDER BY ts, notification_id", params
        )

    async def notification_acknowledge(self, notification_id: str, at: datetime) -> NotificationRow:
        """Set ``acknowledged_at``; a missing id raises ``KeyError``."""
        return await self.notification_update(notification_id, acknowledged_at=at)

    async def notification_snooze(self, notification_id: str, until: datetime) -> NotificationRow:
        """Set ``snoozed_until``; a missing id raises ``KeyError``. The service bounds the days."""
        return await self.notification_update(notification_id, snoozed_until=until)

    async def notification_update(self, notification_id: str, /, **fields: Any) -> NotificationRow:
        """Change the named columns of one notification (for example ``channels_json`` once
        the digest has delivered a held row) and return the new row."""
        return await self._update(
            NotificationRow, "notifications", "notification_id", notification_id, fields
        )

    # Review batches, review events and disk samples (LLD-cache-v2 3.3, 3.5)

    async def review_batch_insert(self, row: ReviewBatchRow) -> None:
        """Store one batch. A repeated ``batch_id`` is refused."""
        async with self.db.write() as conn:
            await _run(conn, _insert(ReviewBatchRow, "review_batches"), row.to_db())

    async def review_batch_get(self, batch_id: str) -> ReviewBatchRow | None:
        rows = await self._fetch(
            ReviewBatchRow, "review_batches", " WHERE batch_id = ?", (batch_id,)
        )
        return rows[0] if rows else None

    async def review_batch_newest_open(self, now: datetime) -> ReviewBatchRow | None:
        rows = await self._fetch(
            ReviewBatchRow,
            "review_batches",
            " WHERE closed_at IS NULL AND closes_at > ?"
            " ORDER BY created_at DESC, batch_id DESC LIMIT 1",
            (_iso(now),),
        )
        return rows[0] if rows else None

    async def review_batches_due(self, now: datetime) -> list[ReviewBatchRow]:
        """Batches past ``closes_at`` that are not closed yet, the earliest due first."""
        return await self._fetch(
            ReviewBatchRow,
            "review_batches",
            " WHERE closed_at IS NULL AND closes_at <= ? ORDER BY closes_at, batch_id",
            (_iso(now),),
        )

    async def review_batch_set_closed(self, batch_id: str, at: datetime) -> ReviewBatchRow:
        """Set ``closed_at`` and return the row. A closed batch keeps its first time; a missing
        id raises ``KeyError``."""
        async with self.db.write() as conn:
            await _run(
                conn,
                "UPDATE review_batches SET closed_at = ? WHERE batch_id = ? AND closed_at IS NULL",
                (_iso(at), batch_id),
            )
        row = await self.review_batch_get(batch_id)
        if row is None:
            raise KeyError(batch_id)
        return row

    async def review_events_add(self, rows: Iterable[ReviewEventRow]) -> None:
        """Insert events in one transaction; a repeated ``(ts, doc_id, to_state)`` is ignored."""
        values = [row.to_db() for row in rows]
        if values:
            async with self.db.write() as conn:
                await conn.executemany(
                    _insert(ReviewEventRow, "review_events", "INSERT OR IGNORE"), values
                )

    async def review_event_list(self, doc_id: str) -> list[ReviewEventRow]:
        """The events of one document, oldest first."""
        return await self._fetch(
            ReviewEventRow, "review_events", " WHERE doc_id = ? ORDER BY ts, rowid", (doc_id,)
        )

    async def disk_sample_insert(
        self, row: DiskSampleRow, *, marker: MaintenanceRunRow | None = None
    ) -> None:
        """Insert one sample and, in the same transaction, its ``maintenance_runs`` marker."""
        async with self.db.write() as conn:
            await _run(conn, _insert(DiskSampleRow, "disk_samples"), row.to_db())
            if marker is not None:
                await _run(conn, _insert(MaintenanceRunRow, "maintenance_runs"), marker.to_db())

    async def disk_sample_latest(self) -> DiskSampleRow | None:
        rows = await self._fetch(DiskSampleRow, "disk_samples", " ORDER BY ts DESC LIMIT 1")
        return rows[0] if rows else None

    async def disk_samples_prune(self, now: datetime) -> int:
        """Delete samples older than 90 days and return how many there were."""
        async with self.db.write() as conn:
            cursor = await conn.execute(
                "DELETE FROM disk_samples WHERE ts < ?", (_iso(now - DISK_SAMPLE_RETENTION),)
            )
            pruned = cursor.rowcount
            await cursor.close()
        return pruned

    async def _update[R: _Row](
        self, row: type[R], table: str, key: str, value: str, fields: dict[str, Any]
    ) -> R:
        unknown = sorted(set(fields) - (set(row.columns()) - {key}))
        if unknown:
            raise ValueError(f"not an updatable {table} column: {', '.join(unknown)}")
        select = _select(row, table) + f" WHERE {key} = ?"
        async with self.db.write() as conn:
            cursor = await conn.execute(select, (value,))
            found = await cursor.fetchone()
            await cursor.close()
            if found is None:
                raise KeyError(value)
            updated = row.model_validate({**row.from_db(found).model_dump(), **fields})
            if fields:
                assignments = ", ".join(f"{name} = ?" for name in fields)
                values = [_to_db(getattr(updated, name)) for name in fields]
                await _run(
                    conn,
                    f"UPDATE {table} SET {assignments} WHERE {key} = ?",  # noqa: S608 (checked)
                    (*values, value),
                )
        return updated

    async def _fetch[R: _Row](
        self, row: type[R], table: str, where: str, params: Sequence[Any] = ()
    ) -> list[R]:
        return await _fetch_rows(self.db, row, table, where, params)


class CacheStore:
    """Typed access to ``cache.db``: the outbox and the ``works`` columns that cite and
    integrity use; M2 adds the ``services/*`` repositories."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def outbox_drain(self, limit: int) -> list[OutboxRow]:
        """The oldest outbox rows, up to ``limit``. Rows stay until ``outbox_delete``, so the
        drainer copies them to ``state.db.review_events`` before they are removed."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        return await _fetch_rows(
            self.db, OutboxRow, "outbox", " ORDER BY outbox_id LIMIT ?", (limit,)
        )

    async def outbox_page(self, after: int, limit: int) -> list[tuple[int, OutboxRow | None]]:
        """Up to ``limit`` rows with an id above ``after``, in order; a row whose columns do not
        parse comes as its id and ``None``, so it cannot hide the rows behind it."""
        async with self.db.read() as conn:
            cursor = await conn.execute(
                _SELECT_OUTBOX_BYTES,
                (after, limit),
            )
            found = await cursor.fetchall()
            await cursor.close()
        return [(int(r[0]), _parsed(_outbox_row, r)) for r in found]

    async def outbox_delete(self, outbox_ids: Iterable[int]) -> None:
        ids = [(int(i),) for i in outbox_ids]
        if ids:
            async with self.db.write() as conn:
                await conn.executemany("DELETE FROM outbox WHERE outbox_id = ?", ids)

    # The ``works`` columns of cite and integrity (LLD-search-v3 3, 5.9, 5.10). M1 creates no
    # ``works`` rows (the cache component does in M2), so with an empty cache these find nothing.

    async def work_get(self, work_id: str) -> WorkCiteRow | None:
        """A work's ``csl_json`` and integrity columns by ``work_id``."""
        rows = await _fetch_rows(self.db, WorkCiteRow, "works", " WHERE work_id = ?", (work_id,))
        return rows[0] if rows else None

    async def work_by_identifier(self, scheme: str, value: str) -> WorkCiteRow | None:
        """The work an ``identifiers`` row points at; ``scheme`` and ``value`` are normalized
        (``core.ids.parse_any``). Archived and discarded works are found the same way."""
        columns = ", ".join(f"w.{name}" for name in WorkCiteRow.columns())
        async with self.db.read() as conn:
            cursor = await conn.execute(
                f"SELECT {columns} FROM identifiers i JOIN works w "  # noqa: S608 (constants)
                "ON w.work_id = i.work_id WHERE i.scheme = ? AND i.value = ?",
                (scheme, value),
            )
            found = await cursor.fetchone()
            await cursor.close()
        return None if found is None else WorkCiteRow.from_db(found)

    async def work_integrity_set(
        self, work_id: str, status: str, checked_at: datetime
    ) -> str | None:
        """Write ``integrity_status`` and ``integrity_checked_at`` of one work and return the
        status it had before, or ``None`` when there is no such row (nothing is written)."""
        checked = _iso(checked_at)
        async with self.db.write() as conn:
            cursor = await conn.execute(
                "SELECT integrity_status FROM works WHERE work_id = ?", (work_id,)
            )
            found = await cursor.fetchone()
            await cursor.close()
            if found is None:
                return None
            await _run(
                conn,
                "UPDATE works SET integrity_status = ?, integrity_checked_at = ? WHERE work_id = ?",
                (status, checked, work_id),
            )
        return str(found[0])

    async def cached_work_ids(self, after: str | None = None, limit: int = 50) -> list[str]:
        """Ids of works with a document in a cached state, ascending and after ``after``: one
        page of ``check_integrity`` with ``ids="cache"``, resumable from the last id."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        async with self.db.read() as conn:
            cursor = await conn.execute(
                _SELECT_CACHED_WORKS, (*CACHED_DOCUMENT_STATES, after or "", limit)
            )
            found = await cursor.fetchall()
            await cursor.close()
        return [str(r[0]) for r in found]


class OutboxDrain:
    """Moves ``cache.db.outbox`` rows to ``state.db.review_events`` (LLD-cache-v2 3.5).

    Each page is copied and committed before its rows are deleted, and the copy ignores events
    that are already there, so a crash between the two is repaired by the next drain. A
    malformed row stays in the outbox for a person to look at and is logged once by its id."""

    def __init__(self, cache: CacheStore, state: StateStore) -> None:
        self._cache, self._state = cache, state
        self._reported: set[int] = set()

    # @spec CACHE-30
    async def drain(self) -> None:
        after = 0
        malformed: set[int] = set()
        while page := await self._cache.outbox_page(after, OUTBOX_PAGE):
            events: dict[int, ReviewEventRow] = {}
            for outbox_id, row in page:
                event = None if row is None else _parsed(_review_event, row)
                if event is not None:
                    events[outbox_id] = event
                    continue
                malformed.add(outbox_id)
                if outbox_id not in self._reported:
                    self._reported.add(outbox_id)
                    _log.warning(
                        "outbox.malformed_row: %d", outbox_id, extra={"operation": "outbox_drain"}
                    )
            await self._state.review_events_add(events.values())
            await self._cache.outbox_delete(events)
            after = page[-1][0]
        # SQLite may give the id of a removed row to a new one, which must be reported again.
        self._reported = malformed


def _review_event(row: OutboxRow) -> ReviewEventRow:
    """The event of a ``transition`` or ``decision`` row; both payloads have its columns. A
    decision must say who decided."""
    if row.kind not in ("transition", "decision"):
        raise ValueError("unknown outbox kind")
    event = ReviewEventRow.model_validate_json(row.payload_json)
    if row.kind == "decision" and not (event.decided_by or "").strip():
        raise ValueError("a decision without decided_by")
    return event


def _parsed[T, R](parse: Callable[[T], R], value: T) -> R | None:
    try:
        return parse(value)
    except (ValueError, OverflowError):  # a time at the edge of the calendar overflows in UTC
        return None


def _rollup_hour(row: CallRollupRow) -> CallRollupRow:
    if row.hour != _hour(row.hour):
        raise ValueError("a rollup hour starts at minute 0")
    return row


async def _fetch_rows[R: _Row](
    db: Database, row: type[R], table: str, where: str, params: Sequence[Any] = ()
) -> list[R]:
    async with db.read() as conn:
        cursor = await conn.execute(_select(row, table) + where, params)
        found = await cursor.fetchall()
        await cursor.close()
    return [row.from_db(r) for r in found]
