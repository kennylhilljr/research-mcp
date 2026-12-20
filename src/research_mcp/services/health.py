"""The health service: telemetry, rollups, probes, local targets and source detail.

``HealthService`` reads the stores, calls the pure ``evaluate_source`` (``health_eval``) and
writes ``source_health`` (LLD-health-v3 5.3 to 5.6). It calls ``CredentialService`` for
expiry headers, quotas and authentication results; the credential service never holds a
``HealthService`` (M1-plan-v6 2.2). Job functions are exposed here and registered by the
composition in ``app.py``: ``run_probe`` per ``probe:<source>``, ``health_rollup``,
``health_evaluate`` and ``probe_local_targets``.
"""

from __future__ import annotations

import importlib.util
import math
import sqlite3
import statistics
import uuid
from calendar import monthrange
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import quote

import aiosqlite

from research_mcp.core.context import correlation_id
from research_mcp.core.models import CallRecord, Clock, ProbeResult
from research_mcp.platform.stores import (
    BUSY_TIMEOUT_MS,
    CACHE_MIGRATIONS,
    CallRollupRow,
    CredentialRow,
    Migrator,
    SourceHealthRow,
    StateStore,
)
from research_mcp.services.credentials import (
    GOOGLE_SIGNIN,
    INVALID_CODES,
    CredentialService,
    days_left,
    metered_probe_due,
    milestone,
    parse_expiry_header,
    quota_pct,
)
from research_mcp.services.health_eval import (
    QUOTA_LOW_PCT,
    CallSummary,
    EvalInputs,
    Evaluation,
    HealthEvent,
    cooloff_from_call,
    evaluate_source,
)
from research_mcp.settings import Settings
from research_mcp.sources.base import SourceAdapter
from research_mcp.sources.registry import RegisteredSource, SourceRegistry, next_local_midnight

PROBE = "probe"
WEBHOOK = "notify_webhook"  # its rows never count toward a source (LLD-health-v3 5.8)
CALLS_KEPT = timedelta(days=30)
ROLLUP_MONTHS = 13
BASELINE_DAYS = 7
BASELINE_MIN_ROWS = 24
LAST_CALLS = 20
WINDOW_15M = timedelta(minutes=15)
DETAIL_WINDOW = timedelta(hours=24)
DEPRECATION_MILESTONES = (7, 30, 60)
# health_eval's reason for a failed shape check; it marks the state after a restart.
SHAPE_REASON = "The last probe returned an unexpected response format."

LocalTarget = Literal["local_cache_db", "local_embeddings", "local_archive", "local_disk"]
LOCAL_TARGETS: tuple[LocalTarget, ...] = (
    "local_cache_db",
    "local_embeddings",
    "local_archive",
    "local_disk",
)
ProbeOutcome = Literal["probed", "skipped_passive", "skipped_metered", "skipped_budget", "none"]


class ArchivePort(Protocol):
    """The cache component's archive target check (CACHE-FR-45; M2)."""

    async def target_state(self) -> Literal["ok", "fallback", "unavailable", "unconfirmed"]: ...


@dataclass(frozen=True)
class DiskSample:
    cache_bytes: int | None
    free_cache_vol: int | None
    free_archive_vol: int | None


class DiskPort(Protocol):
    """The latest ``disk_samples`` row, written by ``DiskService`` (M2)."""

    async def latest(self) -> DiskSample | None: ...


@dataclass(frozen=True)
class SourceDetail:
    """Every field of HLTH-FR-11 for one source (contract ``SourceDetail``)."""

    id: str
    title: str
    group: str
    state: str
    until: datetime | None
    reset_at: datetime | None
    days: int | None
    reason: str | None
    fix_hint: str | None
    last_probe_at: datetime | None
    last_probe_ok: bool | None
    calls_24h: int
    error_rate: float
    p50_ms: int | None
    p95_ms: int | None
    last_error: dict[str, Any] | None
    quota: dict[str, str | None] | None
    budget: dict[str, Any] | None
    credentials: list[dict[str, str]] = field(default_factory=list)


def nearest_rank(values: Sequence[int], pct: float) -> int | None:
    """The nearest-rank percentile of ``values``; None when empty (LLD-health-v3 5.3)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def _is_error(call: CallRecord) -> bool:
    return call.error_code is not None and call.error_code != "not_found"


def _summary(call: CallRecord) -> CallSummary:
    return CallSummary(call.ts, call.status, call.error_code, call.latency_ms)


def _months_ago(when: datetime, months: int) -> datetime:
    month = when.month - 1 - months
    year, month = when.year + month // 12, month % 12 + 1
    return when.replace(year=year, month=month, day=min(when.day, monthrange(year, month)[1]))


def local_midnight(now: datetime) -> datetime:
    """The start of today in the system time zone, as a UTC time (right on DST days)."""
    return datetime.combine(now.astimezone().date(), time()).astimezone().astimezone(UTC)


async def _read_cache_db(path: Path) -> int:
    """Open ``cache.db`` read-only, run ``SELECT 1`` and return ``PRAGMA user_version``."""
    uri = f"file:{quote(str(path))}?mode=ro"
    async with aiosqlite.connect(uri, uri=True, isolation_level=None) as conn:
        await conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        async with conn.execute("SELECT 1") as cursor:
            if await cursor.fetchone() != (1,):
                raise sqlite3.DatabaseError("SELECT 1 failed")
        async with conn.execute("PRAGMA user_version") as cursor:
            row = await cursor.fetchone()
    return int(row[0]) if row else 0


def _split_quota(text: str | None) -> tuple[str | None, str | None]:
    if not text:
        return None, None
    left, sep, limit = text.partition("/")
    return left.strip() or None, (limit.strip() or None) if sep else None


_DISK_WARN = ("degraded", "down")


def _compact(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _same_disk_warning(source: str, old: str, new: str) -> bool:
    """A move of ``local_disk`` between ``degraded`` and ``down`` stays in the one warning
    episode, so its ``since`` (and the ``disk_warning`` key) is kept: one notice for the
    episode, shown until the disk is ``ok`` again (LLD-health-v3 5.8)."""
    return source == "local_disk" and old in _DISK_WARN and new in _DISK_WARN


class HealthService:
    """Source and local target health; one instance per daemon (or ``doctor`` run)."""

    def __init__(
        self,
        store: StateStore,
        registry: SourceRegistry,
        credentials: CredentialService,
        clock: Clock,
        settings: Settings,
        emit: Callable[[HealthEvent], Awaitable[None]],
        *,
        archive: ArchivePort | None = None,
        disk: DiskPort | None = None,
        has_module: Callable[[str], bool] | None = None,
    ) -> None:
        self._store, self._registry, self._credentials = store, registry, credentials
        self._clock, self._settings, self._emit = clock, settings, emit
        self._archive, self._disk = archive, disk
        self._has_module = has_module or (lambda m: importlib.util.find_spec(m) is not None)
        self._cache_db = Path(settings.paths.data_dir) / "cache.db"
        self._rows: dict[str, SourceHealthRow] = {}
        self._evals: dict[str, Evaluation] = {}
        self._shape_ok: dict[str, bool | None] = {}
        self._calls_today: dict[str, int] = {}
        self._day: date | None = None
        self._probe_ids: set[str] = set()
        self._unsaved: set[str] = set()  # rows built in memory, not yet in state.db
        self._emitted: set[str] = set()

    # Ports for the registry and the HTTP client

    def state(self, source: str) -> str | None:
        """The current state, for ``SourceRegistry(health=...)``. A cool-off whose time has
        passed reads as no state, so federation stops skipping at that time (HLTH-12)."""
        ev = self._evals.get(source)
        if ev is None:
            row = self._rows.get(source)
            return None if row is None else row.state
        end = ev.until or ev.reset
        if end is not None and end <= self._clock.now():
            return None
        return ev.state

    def calls_today(self, source: str) -> int:
        """Calls since local midnight, for ``SourceRegistry(calls_today=...)`` (SRC-29)."""
        self._roll_day()
        return self._calls_today.get(source, 0)

    def record(self, call: CallRecord) -> None:
        """A ``CallSink`` in front of ``StateStore.record_call``: a call made inside
        ``run_probe`` is stored with ``op = "probe"`` (LLD-health-v3 5.4)."""
        if call.correlation_id is not None and call.correlation_id in self._probe_ids:
            call = call.model_copy(update={"op": PROBE})
        self._store.record_call(call)

    def _roll_day(self) -> None:
        today = self._clock.now().astimezone().date()
        if self._day != today:
            self._day, self._calls_today = today, {}

    async def load(self) -> None:
        """Read ``source_health`` and rebuild ``calls_today`` from ``calls`` (at start)."""
        self._rows = {r.source: r for r in await self._store.source_health_list()}
        for row in self._rows.values():
            failed_shape = row.state == "down" and row.reason == SHAPE_REASON
            self._shape_ok[row.source] = False if failed_shape else None
        now = self._clock.now()
        self._day = now.astimezone().date()
        self._calls_today = await self._store.call_counts_since(local_midnight(now))

    # Telemetry (LLD-health-v3 5.3; HLTH-1)

    # @spec HLTH-1, HLTH-21, HLTH-25
    async def on_calls(self, batch: Sequence[CallRecord]) -> None:
        """A flushed batch of call records: counters, quota from rate-limit headers, the
        credential expiry header, cool-offs and authentication results, then evaluate."""
        self._roll_day()
        by_source: dict[str, list[CallRecord]] = {}
        for call in batch:
            if call.source == WEBHOOK or self._registry.get(call.source) is None:
                continue
            by_source.setdefault(call.source, []).append(call)
            self._calls_today[call.source] = self._calls_today.get(call.source, 0) + 1
        for source, calls in by_source.items():
            await self._apply_calls(source, sorted(calls, key=lambda c: c.ts))
            await self.evaluate(source)

    async def _apply_calls(self, source: str, calls: list[CallRecord]) -> None:
        row = await self._row(source)
        update: dict[str, Any] = {"calls_today": self._calls_today.get(source, 0)}
        rated = [c for c in calls if c.rl_remaining]
        if rated:
            update["quota_remaining"] = rated[-1].rl_remaining
            update["quota_reset"] = rated[-1].rl_reset
        for call in calls:
            cool = cooloff_from_call(call)
            if cool is not None:
                column = "rate_limited_until" if cool[0] == "rate_limited" else "budget_reset_at"
                current = update.get(column, getattr(row, column))
                update[column] = cool[1] if current is None else max(current, cool[1])
        await self._put(row.model_copy(update=update))
        if rated:
            await self._credentials.on_quota(source, rated[-1].rl_remaining)
        names = self._secrets(source)
        expiring = [c for c in calls if c.cred_expires_at]
        when = parse_expiry_header(expiring[-1].cred_expires_at) if expiring else None
        real = [c for c in calls if c.op != PROBE]
        for name in names:
            if real:
                # Every real call uses the credential, whatever its outcome (5.3).
                await self._credentials.on_used(name, real[-1].ts)
            if when is not None:
                await self._credentials.on_expiry_header(name, when)
            # The newest real call that says something about the credential decides.
            verdict = next(
                (
                    c
                    for c in reversed(calls)
                    if c.op != PROBE
                    and (c.error_code in INVALID_CODES or (c.status or 0) // 100 == 2)
                ),
                None,
            )
            if verdict is not None and verdict.error_code in INVALID_CODES:
                await self._credentials.on_auth_result(name, verdict.error_code, ok=False)
            elif verdict is not None:
                await self._credentials.on_auth_result(name, None, ok=True)

    # @spec HLTH-1
    async def health_rollup(self) -> int:
        """Job ``health_rollup`` (hourly at minute 5): roll up every completed hour not yet
        in ``call_rollups``, refresh each baseline, then prune. Returns the rows written."""
        now = self._clock.now()
        pending = await self._store.calls_unrolled(now)
        rows: list[CallRollupRow] = []
        for hour, source in pending:
            start = hour if hour.tzinfo else hour.replace(tzinfo=UTC)
            calls = await self._store.calls_window(
                source, start, start + timedelta(hours=1), include_probes=True
            )
            latencies = [c.latency_ms for c in calls]
            rows.append(
                CallRollupRow(
                    hour=start,
                    source=source,
                    calls=len(calls),
                    errors=sum(_is_error(c) for c in calls),
                    p50_ms=nearest_rank(latencies, 50),
                    p95_ms=nearest_rank(latencies, 95),
                )
            )
        await self._store.call_rollup_put(rows)
        await self._baselines(now)
        await self._store.prune_telemetry(now - CALLS_KEPT, _months_ago(now, ROLLUP_MONTHS))
        return len(rows)

    async def _baselines(self, now: datetime) -> None:
        """``baseline_p95_ms``: the median hourly p95 over the 7 days ending one hour ago;
        None with fewer than 24 rows (LLD-health-v3 5.5)."""
        end = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        rollups = await self._store.call_rollup_list(end - timedelta(days=BASELINE_DAYS), end)
        p95s: dict[str, list[int]] = {}
        for r in rollups:
            if r.p95_ms is not None:
                p95s.setdefault(r.source, []).append(r.p95_ms)
        for source in sorted(set(p95s) | {s for s in self._rows if not s.startswith("local_")}):
            if self._registry.get(source) is None:
                continue
            values = p95s.get(source, [])
            base = int(statistics.median(values)) if len(values) >= BASELINE_MIN_ROWS else None
            row = await self._row(source)
            if row.baseline_p95_ms != base:
                await self._put(row.model_copy(update={"baseline_p95_ms": base}))

    # Probes (LLD-health-v3 5.4; HLTH-2, HLTH-3)

    def probe_schedule(self) -> list[tuple[str, int]]:
        """``(source, cadence_s)`` of every enabled, configured source: what the composition
        passes to ``Scheduler.add_probe``."""
        out = []
        for source in self._registry.all():
            [view] = self._registry.view(source.spec.id)
            if view.enabled and view.state not in ("disabled", "unconfigured"):
                out.append((source.spec.id, source.spec.probe.cadence_s))
        return out

    # @spec HLTH-2, HLTH-3, HLTH-25
    async def run_probe(self, source: str, *, force: bool = False) -> ProbeOutcome:
        """Job ``probe:<source>``. Passive evidence first: a 2xx real call within the last
        cadence skips the probe (unless ``force``). A metered probe runs at most once per
        24 h and never while the budget is spent. The probe goes through the shared
        ``HttpClient``, so the same rate limiter applies, and is recorded as ``probe``."""
        registered = self._registry.get(source)
        if registered is None:
            return "none"
        spec, now = registered.spec, self._clock.now()
        row = await self._row(source)
        metered = spec.probe.cost == "metered"
        if not force:
            since = now - timedelta(seconds=spec.probe.cadence_s)
            if await self._store.call_last_success(source, since) is not None:
                return "skipped_passive"
        if metered and self.state(source) == "budget_exhausted":
            return "skipped_budget"
        if metered and not metered_probe_due(spec, row.last_probe_at, now):
            return "skipped_metered"
        result = await self._probe(registered)
        await self.apply_probe(source, result)
        return "probed"

    async def run_probes(self, sources: list[str]) -> None:
        """The ``run_probes`` port of ``CredentialService.on_reload``: probe now."""
        for source in sources:
            await self.run_probe(source, force=True)

    async def _probe(self, registered: RegisteredSource) -> ProbeResult:
        probe_id = f"probe-{uuid.uuid4().hex}"
        self._probe_ids.add(probe_id)
        token = correlation_id.set(probe_id)
        try:
            return await self._adapter(registered).probe()
        except Exception:  # noqa: BLE001 - a raising probe is a failed probe, text not kept
            return ProbeResult(ok=False, latency_ms=0, shape_ok=True, detail_code="error")
        finally:
            correlation_id.reset(token)
            self._probe_ids.discard(probe_id)

    def _adapter(self, registered: RegisteredSource) -> SourceAdapter:
        # An explicit selection returns the registry's adapter without a health skip.
        capability = sorted(registered.spec.capabilities, key=str)[0]
        [selected] = self._registry.select(None, capability, explicit=[registered.spec.id])
        return selected.adapter

    # @spec HLTH-3
    async def apply_probe(self, source: str, result: ProbeResult) -> Evaluation:
        """Store a probe result and re-evaluate. HTTP 200 with a changed shape
        (``ok`` and not ``shape_ok``) fails the probe and marks the source ``down`` at once."""
        row = await self._row(source)
        passed = result.ok and result.shape_ok
        self._shape_ok[source] = result.shape_ok if result.ok else None
        update: dict[str, Any] = {
            "last_probe_at": self._clock.now(),
            "last_probe_ok": passed,
            "consecutive_failures": 0 if passed else row.consecutive_failures + 1,
        }
        if result.quota_remaining:
            update["quota_remaining"] = result.quota_remaining
        if result.api_version:
            update["api_version_seen"] = result.api_version
        await self._put(row.model_copy(update=update))
        await self._credentials.on_probe(source, result)
        return await self.evaluate(source)

    # Evaluation (LLD-health-v3 5.5)

    async def evaluate(self, source: str) -> Evaluation:
        """Evaluate one registry source; write a state change and emit its events."""
        registered = self._registry.get(source)
        if registered is None:
            raise KeyError(source)
        inputs = await self._inputs(registered)
        return await self._settle(source, evaluate_source(inputs), registered)

    async def health_evaluate(self) -> None:
        """Job ``health_evaluate`` (every 60 s): re-evaluate every source, write changes
        and emit their events, so cool-offs clear on time (LLD-health-v3 5.5)."""
        for registered in self._registry.all():
            await self.evaluate(registered.spec.id)

    async def _inputs(self, registered: RegisteredSource) -> EvalInputs:
        spec, now = registered.spec, self._clock.now()
        row = await self._row(spec.id)
        [view] = self._registry.view(spec.id)
        required = self._credentials.views(self._required(spec.id))
        reason = view.reason if view.state == "unconfigured" else None
        if reason is None and any(v.state == "keychain_locked" for v in required.values()):
            reason = "keychain_locked"
        recent = await self._store.calls_recent(spec.id, LAST_CALLS)
        window = await self._store.calls_window(spec.id, now - WINDOW_15M)
        return EvalInputs(
            enabled=view.enabled,
            unconfigured_reason=reason,
            last_calls=[_summary(c) for c in recent],
            calls_15m=[_summary(c) for c in window],
            consecutive_failures=row.consecutive_failures,
            last_probe_shape_ok=self._shape_ok.get(spec.id),
            rate_limited_until=row.rate_limited_until,
            budget_reset_at=row.budget_reset_at,
            calls_today=self.calls_today(spec.id),
            budget_cap=registered.settings.budget_cap,
            baseline_p95_ms=row.baseline_p95_ms,
            quota_pct=quota_pct(row.quota_remaining),
            required_credentials=required,
            shutdown_on=spec.shutdown_on,
            now=now,
        )

    def _secrets(self, source: str) -> list[str]:
        return [n for n in self._credentials.names if source in self._credentials.sources_for(n)]

    def _required(self, source: str) -> list[str]:
        registered = self._registry.get(source)
        auth = registered.spec.auth if registered else None
        required = set(auth.secrets) if auth is not None and auth.required else set()
        return [n for n in self._secrets(source) if n in required or n == GOOGLE_SIGNIN]

    async def _settle(
        self, source: str, ev: Evaluation, registered: RegisteredSource | None
    ) -> Evaluation:
        row, now = await self._row(source), self._clock.now()
        self._evals[source] = ev
        changed = row.state != ev.state
        update: dict[str, Any] = {"state": ev.state, "reason": ev.reason, "fix_hint": ev.fix_hint}
        if changed and not _same_disk_warning(source, row.state, ev.state):
            update["updated_at"] = now
        if registered is not None:
            update["enabled"] = self._registry.view(source)[0].enabled
        new = row.model_copy(update=update)
        if new != row or source in self._unsaved:
            await self._put(new)
        await self._events(new, ev, row.state if changed else None, registered)
        return ev

    async def _events(
        self,
        row: SourceHealthRow,
        ev: Evaluation,
        old: str | None,
        registered: RegisteredSource | None,
    ) -> None:
        """Events of a state change (``old`` is the previous state; None when unchanged)
        and the deprecation milestones (LLD-health-v3 5.8)."""
        changed = old is not None
        since = _compact(row.updated_at)
        source = row.source
        if changed and ev.state == "down" and registered is not None:
            await self._send(
                HealthEvent(
                    "source_down",
                    f"{registered.spec.title} is down",
                    "critical",
                    f"/ui/sources/{source}",
                    f"source_down:{source}:{since}",
                    body=ev.reason or "",
                )
            )
        if ev.state == "deprecated" and registered is not None and ev.days is not None:
            shutdown = registered.spec.shutdown_on
            step = next((m for m in DEPRECATION_MILESTONES if m >= ev.days), None)
            if step is not None:
                await self._send(
                    HealthEvent(
                        "source_deprecated",
                        f"{registered.spec.title} shuts down in {ev.days} days",
                        "warning",
                        f"/ui/sources/{source}",
                        f"source_deprecated:{source}:{shutdown}:{step}",
                    )
                )
        if source == "local_disk" and changed and ev.state in _DISK_WARN and old not in _DISK_WARN:
            await self._send(
                HealthEvent(
                    "disk_warning",
                    "Disk space is low" if ev.state == "down" else "Disk use is high",
                    "critical" if ev.state == "down" else "warning",
                    "/ui/status",
                    f"disk_warning:{since}",
                    body=ev.reason or "",
                )
            )
        if source == "local_archive" and changed and ev.state == "down":
            await self._send(
                HealthEvent(
                    "archive_unavailable",
                    "The archive folder is unavailable",
                    "warning",
                    "/ui/status",
                    f"archive_unavailable:{since}",
                    body=ev.reason or "",
                )
            )

    # @spec HLTH-32
    async def active_keys(self) -> set[str]:
        """The dedupe keys of every notice whose condition still holds, rebuilt from
        ``source_health`` (sources and local targets) and ``credentials``. The UI banner
        shows a stored notice only while its key is in this set (HLTH-FR-32;
        LLD-health-v3 5.8, "Resolved and the banner"). Each key is the exact string the
        emitter built: ``_events`` here and ``CredentialService._events`` and
        ``_mark_locked``."""
        now = self._clock.now()
        health_rows = await self._store.source_health_list()
        quotas = {r.source: r.quota_remaining for r in health_rows}
        keys = {k for row in health_rows if (k := self._health_key(row, now)) is not None}
        for cred in await self._store.credential_list():
            keys.update(self._credential_keys(cred, now, quotas))
        return keys

    def _health_key(self, row: SourceHealthRow, now: datetime) -> str | None:
        since = _compact(row.updated_at)
        if row.source == "local_disk":
            return f"disk_warning:{since}" if row.state in _DISK_WARN else None
        if row.source == "local_archive":
            return f"archive_unavailable:{since}" if row.state == "down" else None
        registered = self._registry.get(row.source)
        if row.source.startswith("local_") or registered is None:
            return None  # source events are only sent for registered sources
        if not self._registry.view(row.source)[0].enabled:
            return None  # a disabled source raises nothing, even before its next evaluation
        if row.state == "down":
            return f"source_down:{row.source}:{since}"
        if row.state != "deprecated":
            return None
        days = registered.spec.deprecated_days(now.astimezone().date())
        if days is None:
            return None
        step = next((m for m in DEPRECATION_MILESTONES if m >= days), None)
        if step is None:
            return None
        return f"source_deprecated:{row.source}:{registered.spec.shutdown_on}:{step}"

    def _credential_keys(
        self, row: CredentialRow, now: datetime, quotas: dict[str, str | None]
    ) -> list[str]:
        since = _compact(row.updated_at)
        if row.name not in self._credentials.names:
            return []  # a stale row of a credential no source uses any more
        if row.state == "keychain_locked":
            return [f"keychain_locked:{since}"]
        users = self._credentials.enabled_sources_for(row.name)
        if not users:
            return []  # the emitters raise nothing for it either
        if row.state == "invalid":
            return [f"credential_invalid:{row.name}:{since}"]
        if row.state == "quota_low":
            return [
                f"quota_low:{source}:{since}"
                for source in users
                if (pct := quota_pct(quotas.get(source))) is not None and pct < QUOTA_LOW_PCT
            ]
        if row.state == "expiring_soon":
            expiry = row.expires_at or row.rotate_by
            mark = None if expiry is None else milestone(days_left(expiry, now))
            if expiry is not None and mark is not None:
                return [f"credential_expiring:{row.name}:{expiry.date().isoformat()}:{mark}"]
        return []

    async def _send(self, event: HealthEvent) -> None:
        if event.dedupe_key not in self._emitted:
            self._emitted.add(event.dedupe_key)
            await self._emit(event)

    async def _row(self, source: str) -> SourceHealthRow:
        row = self._rows.get(source)
        if row is None:
            stored = await self._store.source_health_get(source)
            row = stored or SourceHealthRow(source=source, state="ok", updated_at=self._clock.now())
            if stored is None:
                self._unsaved.add(source)
            self._rows[source] = row
        return row

    async def _put(self, row: SourceHealthRow) -> None:
        self._rows[row.source] = row
        await self._store.source_health_put(row)
        self._unsaved.discard(row.source)

    # Local targets (LLD-health-v3 5.6; HLTH-4, HLTH-44)

    # @spec HLTH-4, HLTH-44
    async def probe_local_targets(self) -> dict[str, Evaluation]:
        """Job of the local targets (every 15 minutes): the cache db, embeddings, the
        archive folder and the disk, each a ``source_health`` row."""
        results = {
            "local_cache_db": await self._probe_cache_db(),
            "local_embeddings": self._probe_embeddings(),
            "local_archive": await self._probe_archive(),
            "local_disk": await self._probe_disk(),
        }
        now = self._clock.now()
        for target, ev in results.items():
            row = await self._row(target)
            ok = ev.state == "ok"
            await self._put(row.model_copy(update={"last_probe_at": now, "last_probe_ok": ok}))
            await self._settle(target, ev, None)
        return results

    async def _probe_cache_db(self) -> Evaluation:
        if not self._cache_db.is_file():
            return Evaluation("down", "cache.db is missing.", "Start the daemon to create it.")
        try:
            version = await _read_cache_db(self._cache_db)
        except (sqlite3.Error, OSError):
            return Evaluation("down", "cache.db cannot be opened.", "Run `research-mcp doctor`.")
        if version > Migrator(CACHE_MIGRATIONS).latest:
            return Evaluation(
                "down", f"cache.db schema {version} is newer than this version.", "Upgrade."
            )
        return Evaluation("ok")

    def _probe_embeddings(self) -> Evaluation:
        try:
            installed = self._has_module("fastembed")
        except (ImportError, ValueError):
            installed = False
        if not installed:
            return Evaluation(
                "unconfigured",
                "The optional extra `embeddings` is not installed.",
                "Install the extra: `uv tool install 'research-mcp[embeddings]'`",
            )
        folder = Path(self._settings.paths.model_cache_dir)
        if not folder.is_dir() or not any(p.is_file() for p in folder.rglob("*")):
            return Evaluation(
                "down", "The embedding model files are missing.", "Download the model again."
            )
        return Evaluation("ok")

    async def _probe_archive(self) -> Evaluation:
        if self._archive is None:
            return Evaluation("unconfigured", "The archive target is not confirmed yet.")
        state = await self._archive.target_state()
        if state == "ok":
            return Evaluation("ok")
        if state == "fallback":
            return Evaluation("degraded", "The local fallback folder is in use.")
        if state == "unavailable":
            return Evaluation(
                "down", "The archive folder is unavailable.", "Check that Google Drive is mounted."
            )
        return Evaluation("unconfigured", "The archive target is not confirmed yet.")

    async def _probe_disk(self) -> Evaluation:
        sample = None if self._disk is None else await self._disk.latest()
        if sample is None:
            return Evaluation("unconfigured", "No disk sample yet.")
        disk = self._settings.disk
        free = [f for f in (sample.free_cache_vol, sample.free_archive_vol) if f is not None]
        if any(f < disk.free_crit_bytes for f in free):
            return Evaluation("down", "Free disk space is below the critical level.")
        if any(f < disk.free_warn_bytes for f in free):
            return Evaluation("degraded", "Free disk space is low.")
        if sample.cache_bytes is not None and sample.cache_bytes > disk.cache_warn_bytes:
            return Evaluation("degraded", "The cache is over its warning size.")
        return Evaluation("ok")

    # Source detail (LLD-health-v3 5.5; HLTH-11)

    # @spec HLTH-11
    async def detail(self, source: str) -> SourceDetail:
        """Every HLTH-FR-11 field; the call figures cover a rolling 24 hours of ``calls``."""
        registered = self._registry.get(source)
        if registered is None:
            raise KeyError(source)
        spec, now = registered.spec, self._clock.now()
        ev = self._evals.get(source) or await self.evaluate(source)
        row = await self._row(source)
        calls = await self._store.calls_window(source, now - DETAIL_WINDOW)
        latencies = [c.latency_ms for c in calls]
        errors = [c for c in calls if _is_error(c)]
        last = max(errors, key=lambda c: c.ts) if errors else None
        remaining, limit = _split_quota(row.quota_remaining)
        cap = registered.settings.budget_cap
        return SourceDetail(
            id=spec.id,
            title=spec.title,
            group=spec.group,
            state=ev.state,
            until=ev.until,
            reset_at=ev.reset,
            days=ev.days,
            reason=ev.reason,
            fix_hint=ev.fix_hint,
            last_probe_at=row.last_probe_at,
            last_probe_ok=row.last_probe_ok,
            calls_24h=len(calls),
            error_rate=len(errors) / len(calls) if calls else 0.0,
            p50_ms=nearest_rank(latencies, 50),
            p95_ms=nearest_rank(latencies, 95),
            last_error=None if last is None else {"code": last.error_code, "at": last.ts},
            quota=None
            if row.quota_remaining is None
            else {"remaining": remaining, "limit": limit, "reset": row.quota_reset},
            budget=None
            if cap is None
            else {
                "cap": cap,
                "calls_today": self.calls_today(source),
                "reset_at": next_local_midnight(now),
            },
            credentials=[
                {"name": v.name, "state": v.state}
                for v in self._credentials.views(self._secrets(source)).values()
            ],
        )
