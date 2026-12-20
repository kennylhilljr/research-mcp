"""The health service over a real ``state.db``, the real HTTP client and the fake adapter.

Every request goes to an ``httpx.MockTransport``; the network is never used.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import random
import sqlite3
import time as systime
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from research_mcp.core.errors import HttpError
from research_mcp.core.models import ProbeResult, SearchRequest
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.platform.http import HttpClient
from research_mcp.platform.scheduler import PROBE_JITTER, Scheduler, probe_job
from research_mcp.platform.secrets import FakeProvider, SecretCache
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    CredentialRow,
    Database,
    Migrator,
    SourceHealthRow,
    StateStore,
)
from research_mcp.services.credentials import CredentialService
from research_mcp.services.health import (
    SHAPE_REASON,
    DiskSample,
    HealthService,
    _months_ago,
    local_midnight,
)
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.adapters import FAKE_SPEC, FakeAdapter, WireBody
from research_mcp.testing.clock import FakeClock, FakeSleeper

NOW = datetime(2026, 10, 27, 12, 10, tzinfo=UTC)
HOST = "api.fake-source.org"
WORK = {"id": "F1", "title": "A fake work", "doi": "10.5555/Fake.1", "year": 2024}


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


Handler = Callable[[httpx.Request], httpx.Response]


def reply(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> Handler:
    return lambda request: httpx.Response(
        status,
        stream=WireBody(json.dumps(body).encode()),
        headers={"content-type": "application/json", **(headers or {})},
    )


class Upstream:
    def __init__(self) -> None:
        self.routes: dict[str, Handler] = {
            "/search": reply({"total": 1, "next": None, "results": [WORK]}),
            "/works/probe": reply(WORK),
        }
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get(request.url.path)
        return handler(request) if handler else reply({}, 404)(request)


class FakeArchive:
    def __init__(self) -> None:
        self.value: Literal["ok", "fallback", "unavailable", "unconfirmed"] = "ok"

    async def target_state(self) -> Literal["ok", "fallback", "unavailable", "unconfirmed"]:
        return self.value


class FakeDisk:
    def __init__(self) -> None:
        self.sample: DiskSample | None = None

    async def latest(self) -> DiskSample | None:
        return self.sample


class Harness:
    def __init__(
        self,
        store: StateStore,
        tmp: Path,
        *,
        spec: SourceSpec | None = None,
        budget_cap: int | None = None,
        archive: FakeArchive | None = None,
        disk: FakeDisk | None = None,
        has_module: Callable[[str], bool] = lambda m: False,
        extra: SourceSpec | None = None,
    ) -> None:
        self.clock = FakeClock(NOW)
        self.sleeper = FakeSleeper(self.clock)
        self.store = store
        self.spec = spec or FAKE_SPEC
        self.settings = OfflineSettings(
            sources={self.spec.id: SourceSettings(budget_cap=budget_cap)},
            paths={"state_dir": tmp / "state", "data_dir": tmp / "data", "model_cache_dir": tmp},
        )
        self.upstream = Upstream()
        self.events: list[HealthEvent] = []
        self.registry = SourceRegistry(
            self.settings,
            self._context,
            has_credential=lambda n: True,
            has_extra=lambda e: True,
            health=lambda s: self.health.state(s),
            calls_today=lambda s: self.health.calls_today(s),
            clock=self.clock,
            modules=[],
            extra_adapters=[(self.spec, FakeAdapter)] + ([(extra, FakeAdapter)] if extra else []),
        )
        self.cache = SecretCache(FakeProvider({}), {})
        self.http = HttpClient(
            self.registry,
            self.cache,
            self,  # the sink: forwards to HealthService.record
            self.clock,
            self.sleeper,
            None,
            transport=httpx.MockTransport(self.upstream),
        )

        async def emit(event: HealthEvent) -> None:
            self.events.append(event)

        async def reload() -> list[str]:
            return []

        async def run_probes(sources: list[str]) -> None:
            await self.health.run_probes(sources)

        self.credentials = CredentialService(
            store,
            self.cache,
            FakeProvider({}),
            self.registry,
            self.clock,
            self.settings,
            reload,
            emit,
            run_probes,
        )
        self.health = HealthService(
            store,
            self.registry,
            self.credentials,
            self.clock,
            self.settings,
            emit,
            archive=archive,
            disk=disk,
            has_module=has_module,
        )

    def record(self, call: Any) -> None:
        self.health.record(call)

    def _context(self, spec: SourceSpec) -> SourceContext:
        registered = self.registry.get(spec.id)
        assert registered is not None
        return SourceContext(
            http=self.http,
            mcp=None,
            settings=registered.settings,
            clock=self.clock,
            contact_email=None,
        )

    def adapter(self) -> FakeAdapter:
        registered = self.registry.get(self.spec.id)
        assert registered is not None
        return FakeAdapter(registered.spec, self._context(registered.spec))

    async def search(self) -> None:
        with contextlib.suppress(HttpError):
            await self.adapter().search(SearchRequest(query="q"))

    async def flush(self) -> None:
        """What the daemon's flush loop does: write the batch, then ``on_calls``."""
        await self.health.on_calls(await self.store.flush())


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[StateStore]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield StateStore(db)
    await db.close()


async def test_telemetry_rows_rollups_and_pruning(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-1: every call writes a telemetry row; health_rollup writes one row per
    source and completed hour (calls, errors, p50, p95), repeats harmlessly, and prunes
    calls after 30 days and rollups after 13 months."""
    h = Harness(store, tmp_path)
    await h.health.load()
    for _ in range(3):
        await h.search()
    h.upstream.routes["/search"] = reply({"error": "gone"}, 400)
    await h.search()
    await h.flush()
    rows = await store.calls_recent("fake", 10)
    assert len(rows) == 4
    assert {r.op for r in rows} == {"get_json"}
    assert [r.error_code for r in rows].count(None) == 3

    assert await h.health.health_rollup() == 0  # the hour is not complete yet
    h.clock.advance(3600)
    assert await h.health.health_rollup() == 1
    [rollup] = await store.call_rollup_list(NOW - timedelta(days=1))
    assert rollup.hour == NOW.replace(minute=0)
    assert (rollup.source, rollup.calls, rollup.errors) == ("fake", 4, 1)
    assert rollup.p50_ms is not None and rollup.p95_ms is not None
    assert await h.health.health_rollup() == 0  # a repeat writes nothing new

    # 31 days later the raw rows go; the rollup stays for 13 months.
    h.clock.advance(31 * 86_400)
    await h.health.health_rollup()
    assert await store.calls_window("fake", NOW - timedelta(days=1), include_probes=True) == []
    assert len(await store.call_rollup_list(NOW - timedelta(days=1))) == 1
    h.clock.advance(360 * 86_400)
    await h.health.health_rollup()
    assert len(await store.call_rollup_list(NOW - timedelta(days=1))) == 1
    h.clock.advance(40 * 86_400)
    await h.health.health_rollup()
    assert await store.call_rollup_list(NOW - timedelta(days=1)) == []


async def test_rollup_runs_hourly_at_minute_five(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-1: the scheduler runs health_rollup at minute 5 of every hour, and the
    baseline p95 comes from at least 24 hourly rollups."""
    h = Harness(store, tmp_path)
    runs: list[datetime] = []

    async def rollup() -> None:
        runs.append(h.clock.now())
        await h.health.health_rollup()

    scheduler = Scheduler(store, h.clock, tz=UTC)
    scheduler.add_rollup(rollup)
    assert await scheduler.tick() == []  # 12:10: first sight, due at 13:05
    row = await store.schedule_get("health_rollup")
    assert row is not None and row.next_due_at == NOW.replace(hour=13, minute=5)
    h.clock.advance(55 * 60)  # 13:05
    assert await scheduler.tick() == ["health_rollup"]
    h.clock.advance(30 * 60)
    assert await scheduler.tick() == []
    h.clock.advance(30 * 60)  # 14:05
    assert await scheduler.tick() == ["health_rollup"]
    assert [r.strftime("%H:%M") for r in runs] == ["13:05", "14:05"]

    # One call per hour for a day gives 24 rollups and a baseline.
    for _ in range(25):
        await h.search()
        await h.flush()
        h.clock.advance(3600)
    await h.health.health_rollup()
    health = await store.source_health_get("fake")
    assert health is not None and health.baseline_p95_ms is not None


async def test_probes_at_cadence_with_jitter_through_the_limiter(
    store: StateStore, tmp_path: Path
) -> None:
    """@spec HLTH-2: a probe:<source> job runs at the probe cadence plus 0 to 10% jitter,
    through the same rate limiter as real calls, recorded as op=probe; a recent
    successful real call skips the probe and reschedules it."""
    spec = dataclasses.replace(FAKE_SPEC, rate=RateSpec(rps=1.0, burst=1, concurrency=1))
    h = Harness(store, tmp_path, spec=spec)
    await h.health.load()
    assert h.health.probe_schedule() == [("fake", 3600)]
    seed = 7
    scheduler = Scheduler(store, h.clock, tz=UTC, rng=random.Random(seed))  # noqa: S311
    outcomes: list[str] = []

    async def probe() -> None:
        outcomes.append(await h.health.run_probe("fake"))

    scheduler.add_probe("fake", 3600, probe)
    assert await scheduler.tick() == ["probe:fake"]
    assert outcomes == ["probed"]
    row = await store.schedule_get(probe_job("fake"))
    expected = NOW + timedelta(seconds=3600 * (1 + random.Random(seed).uniform(0, PROBE_JITTER)))  # noqa: S311
    assert row is not None and row.next_due_at == expected
    assert NOW + timedelta(seconds=3600) < row.next_due_at <= NOW + timedelta(seconds=3960)
    await h.flush()
    [probe_row] = await store.calls_recent("fake", 5, include_probes=True)
    assert probe_row.op == "probe"
    assert await store.calls_recent("fake", 5) == []  # probes are not passive evidence

    # Same limiter: a real call right before the probe makes the probe wait for a token.
    await h.search()
    sleeps = len(h.sleeper.sleeps)
    assert await h.health.run_probe("fake", force=True) == "probed"
    assert len(h.sleeper.sleeps) > sleeps

    # Passive evidence: the successful real call inside the cadence skips the probe.
    probes = sum(r.url.path == "/works/probe" for r in h.upstream.requests)
    await h.flush()
    h.clock.advance(3000)
    assert await h.health.run_probe("fake") == "skipped_passive"
    assert sum(r.url.path == "/works/probe" for r in h.upstream.requests) == probes
    h.clock.advance(3600)  # the real call is older than the cadence now
    assert await h.health.run_probe("fake") == "probed"


async def test_disabled_source_has_no_probe_schedule(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-2: only enabled, configured sources get a probe due time."""
    h = Harness(store, tmp_path)
    h.settings.sources["fake"] = SourceSettings(enabled=False)
    h.registry = SourceRegistry(
        h.settings,
        h._context,
        has_credential=lambda n: True,
        clock=h.clock,
        modules=[],
        extra_adapters=[(FAKE_SPEC, FakeAdapter)],
    )
    service = HealthService(store, h.registry, h.credentials, h.clock, h.settings, h.events.append)  # type: ignore[arg-type]
    assert service.probe_schedule() == []


async def test_changed_shape_marks_the_source_down(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-3: a probe answered 200 with a changed shape fails and marks the source
    down at once; a single failed status does not."""
    h = Harness(store, tmp_path)
    await h.health.load()
    h.upstream.routes["/works/probe"] = reply({"error": "busy"}, 503)
    await h.health.run_probe("fake", force=True)
    row = await store.source_health_get("fake")
    assert row is not None and row.state == "ok" and row.consecutive_failures == 1

    h.upstream.routes["/works/probe"] = reply({"items": [{"name": "renamed"}]})
    await h.health.run_probe("fake", force=True)
    row = await store.source_health_get("fake")
    assert row is not None
    assert (row.state, row.reason, row.last_probe_ok) == ("down", SHAPE_REASON, False)
    assert h.health.state("fake") == "down"
    [event] = [e for e in h.events if e.kind == "source_down"]
    since = row.updated_at.strftime("%Y%m%dT%H%M%SZ")  # the time the down state began
    assert event.dedupe_key == f"source_down:fake:{since}"

    # After a restart the shape failure still holds until a good probe.
    restarted = Harness(store, tmp_path)
    await restarted.health.load()
    assert (await restarted.health.evaluate("fake")).state == "down"
    assert (
        await restarted.health.apply_probe(
            "fake", ProbeResult(ok=True, latency_ms=3, shape_ok=True)
        )
    ).state == "ok"


async def test_local_targets_cache_archive_disk(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-4: the cache db, archive folder and disk are probed and written as
    source_health rows; the archive and disk raise their events."""
    archive, disk = FakeArchive(), FakeDisk()
    h = Harness(store, tmp_path, archive=archive, disk=disk)
    await h.health.load()
    result = await h.health.probe_local_targets()
    assert result["local_cache_db"].state == "down"  # no cache.db yet
    assert result["local_disk"].state == "unconfigured"  # no sample yet

    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    cache = Database(data / "cache.db")
    await cache.open(Migrator(CACHE_MIGRATIONS))
    await cache.close()
    gib = 1024**3
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=100 * gib, free_archive_vol=None)
    result = await h.health.probe_local_targets()
    assert {k: v.state for k, v in result.items()} == {
        "local_cache_db": "ok",
        "local_embeddings": "unconfigured",
        "local_archive": "ok",
        "local_disk": "ok",
    }
    rows = {r.source: r for r in await store.source_health_list()}
    assert rows["local_cache_db"].state == "ok" and rows["local_cache_db"].last_probe_ok

    archive.value = "fallback"
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=10 * gib, free_archive_vol=None)
    result = await h.health.probe_local_targets()
    assert (result["local_archive"].state, result["local_disk"].state) == ("degraded", "degraded")
    archive.value = "unavailable"
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=2 * gib, free_archive_vol=None)
    result = await h.health.probe_local_targets()
    assert (result["local_archive"].state, result["local_disk"].state) == ("down", "down")
    kinds = [e.kind for e in h.events]
    # One notice per episode: degraded to down is the same disk warning.
    assert kinds.count("disk_warning") == 1 and kinds.count("archive_unavailable") == 1

    # A schema newer than the code is down.
    with sqlite3.connect(data / "cache.db") as conn:
        conn.execute("PRAGMA user_version = 999")
    assert (await h.health.probe_local_targets())["local_cache_db"].state == "down"

    # Without the M2 services the archive and disk targets are unconfigured.
    bare = Harness(store, tmp_path)
    result = await bare.health.probe_local_targets()
    assert (result["local_archive"].state, result["local_disk"].state) == (
        "unconfigured",
        "unconfigured",
    )


async def test_embeddings_local_target(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-44: the embeddings target is unconfigured without the extra, down when
    the extra is installed but the model folder is empty, and ok with model files."""
    models = tmp_path / "models"
    h = Harness(store, tmp_path, has_module=lambda m: False)
    h.settings.paths.model_cache_dir = models
    assert (await h.health.probe_local_targets())["local_embeddings"].state == "unconfigured"
    h = Harness(store, tmp_path, has_module=lambda m: m == "fastembed")
    h.settings.paths.model_cache_dir = models
    assert (await h.health.probe_local_targets())["local_embeddings"].state == "down"
    (models / "model").mkdir(parents=True)
    (models / "model" / "model.onnx").write_bytes(b"weights")
    assert (await h.health.probe_local_targets())["local_embeddings"].state == "ok"
    row = await store.source_health_get("local_embeddings")
    assert row is not None and row.state == "ok"


async def test_source_detail_has_every_field(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-11: the source detail exposes state, reason, fix hint, last probe time
    and result, calls in 24 h, error rate, p50 and p95, the last error, quota remaining and
    reset, budget, and credential badges."""
    h = Harness(store, tmp_path, budget_cap=50)
    await h.health.load()
    await h.health.run_probe("fake", force=True)
    h.upstream.routes["/search"] = reply(
        {"total": 1, "next": None, "results": [WORK]},
        headers={
            "x-ratelimit-remaining": "40",
            "x-ratelimit-limit": "100",
            "x-ratelimit-reset": "1800",
        },
    )
    for _ in range(3):
        await h.search()
    h.upstream.routes["/search"] = reply({"error": "bad"}, 400)
    await h.search()
    await h.flush()
    detail = await h.health.detail("fake")
    assert (detail.id, detail.title, detail.group) == ("fake", "Fake source", "scholarly")
    assert detail.state == "ok" and detail.reason is None and detail.fix_hint is None
    assert detail.last_probe_at == NOW and detail.last_probe_ok is True
    assert detail.calls_24h == 4  # probes are not counted as calls
    assert detail.error_rate == 0.25
    assert detail.p50_ms is not None and detail.p95_ms is not None
    assert detail.last_error is not None and detail.last_error["code"] == "upstream_error"
    assert detail.quota == {"remaining": "40", "limit": "100", "reset": "1800"}
    assert detail.budget is not None and detail.budget["cap"] == 50
    assert detail.budget["calls_today"] == 5  # the probe counts against the cap
    assert detail.credentials == []
    assert {f.name for f in dataclasses.fields(detail)} >= {
        "until",
        "reset_at",
        "days",
        "quota",
        "budget",
        "credentials",
    }


async def test_health_evaluate_clears_cooloffs_and_writes_changes(
    store: StateStore, tmp_path: Path
) -> None:
    """@spec HLTH-12: the health_evaluate job re-runs evaluate_source for every source,
    writes the state change when a cool-off ends and emits events for changes."""
    h = Harness(store, tmp_path)
    await h.health.load()
    h.upstream.routes["/search"] = reply({}, 429, headers={"retry-after": "120"})
    await h.search()
    await h.flush()
    row = await store.source_health_get("fake")
    assert row is not None and row.state == "rate_limited"
    assert h.health.state("fake") == "rate_limited"
    h.clock.advance(121)
    assert h.health.state("fake") is None  # read time: the cool-off has passed
    await h.health.health_evaluate()
    row = await store.source_health_get("fake")
    assert row is not None and row.state != "rate_limited"
    assert row.updated_at == NOW + timedelta(seconds=121)


def test_retention_and_day_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """@spec HLTH-1: the rollup cutoff is exactly 13 calendar months back, and the daily
    count starts at the real local midnight, also on a DST change day."""
    assert _months_ago(datetime(2027, 12, 31, 5, tzinfo=UTC), 13) == datetime(
        2026, 11, 30, 5, tzinfo=UTC
    )
    assert _months_ago(datetime(2027, 10, 31, tzinfo=UTC), 13) == datetime(2026, 9, 30, tzinfo=UTC)
    assert _months_ago(datetime(2028, 1, 31, tzinfo=UTC), 13) == datetime(2026, 12, 31, tzinfo=UTC)
    # Pin a zone with DST; 2026-03-08 and 2026-11-01 are its change days.
    monkeypatch.setenv("TZ", "America/New_York")
    systime.tzset()
    try:
        spring = local_midnight(datetime(2026, 3, 8, 20, tzinfo=UTC))
        fall = local_midnight(datetime(2026, 11, 1, 20, tzinfo=UTC))
        assert spring == datetime(2026, 3, 8, 5, tzinfo=UTC)  # midnight EST (UTC-5)
        assert fall == datetime(2026, 11, 1, 4, tzinfo=UTC)  # midnight EDT (UTC-4)
    finally:
        monkeypatch.undo()
        systime.tzset()


def _compact(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


async def test_active_keys_follow_source_and_local_states(
    store: StateStore, tmp_path: Path
) -> None:
    """@spec HLTH-32: active_keys() holds the key of every source_down, disk_warning and
    archive_unavailable notice while its state holds, and drops it once the state is ok."""
    archive, disk = FakeArchive(), FakeDisk()
    h = Harness(store, tmp_path, archive=archive, disk=disk)
    await h.health.load()
    h.upstream.routes["/works/probe"] = reply({"error": "busy"}, 503)
    await h.health.run_probe("fake", force=True)
    h.upstream.routes["/works/probe"] = reply({"items": [{"name": "renamed"}]})
    await h.health.run_probe("fake", force=True)
    gib = 1024**3
    archive.value = "unavailable"
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=2 * gib, free_archive_vol=None)
    await h.health.probe_local_targets()
    kinds = {"source_down", "disk_warning", "archive_unavailable"}
    emitted = {e.dedupe_key for e in h.events if e.kind in kinds}
    assert len(emitted) == 3
    assert emitted <= await h.health.active_keys()
    # Disabled after a restart, before its next evaluation: the stored down row raises nothing.
    off = Harness(store, tmp_path, spec=dataclasses.replace(FAKE_SPEC, enabled_by_default=False))
    assert not any(k.startswith("source_down:") for k in await off.health.active_keys())

    await h.health.apply_probe("fake", ProbeResult(ok=True, latency_ms=3, shape_ok=True))
    archive.value = "ok"
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=100 * gib, free_archive_vol=None)
    await h.health.probe_local_targets()
    assert not emitted & await h.health.active_keys()


async def test_active_keys_keep_the_disk_warning_from_degraded_to_down(
    store: StateStore, tmp_path: Path
) -> None:
    """@spec HLTH-32: a disk that goes from degraded to down stays in one warning episode:
    no second notice, the first notice stays active until the disk is ok, and a later
    episode gets a new key."""
    disk = FakeDisk()
    h = Harness(store, tmp_path, disk=disk)
    await h.health.load()
    gib = 1024**3
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=10 * gib, free_archive_vol=None)
    assert (await h.health.probe_local_targets())["local_disk"].state == "degraded"
    [first] = [e.dedupe_key for e in h.events if e.kind == "disk_warning"]
    assert first == f"disk_warning:{_compact(NOW)}"

    h.clock.advance(900)
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=2 * gib, free_archive_vol=None)
    assert (await h.health.probe_local_targets())["local_disk"].state == "down"
    assert [e.dedupe_key for e in h.events if e.kind == "disk_warning"] == [first]
    assert first in await h.health.active_keys()

    h.clock.advance(900)
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=10 * gib, free_archive_vol=None)
    assert (await h.health.probe_local_targets())["local_disk"].state == "degraded"
    assert first in await h.health.active_keys()

    h.clock.advance(900)
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=100 * gib, free_archive_vol=None)
    assert (await h.health.probe_local_targets())["local_disk"].state == "ok"
    assert not any(k.startswith("disk_warning:") for k in await h.health.active_keys())

    h.clock.advance(900)
    disk.sample = DiskSample(cache_bytes=gib, free_cache_vol=2 * gib, free_archive_vol=None)
    await h.health.probe_local_targets()
    keys = [e.dedupe_key for e in h.events if e.kind == "disk_warning"]
    assert len(keys) == 2 and keys[1] != first and keys[1] in await h.health.active_keys()


async def test_active_keys_deprecated_milestones(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-32: a deprecated source's key follows the current milestone, also before
    the next evaluation, and goes away when the source is no longer deprecated."""
    spec = dataclasses.replace(FAKE_SPEC, shutdown_on=NOW.date() + timedelta(days=20))
    h = Harness(store, tmp_path, spec=spec)
    await h.health.load()
    await h.health.evaluate("fake")
    [event] = [e for e in h.events if e.kind == "source_deprecated"]
    assert event.dedupe_key == f"source_deprecated:fake:{spec.shutdown_on}:30"
    assert event.dedupe_key in await h.health.active_keys()

    h.clock.advance(15 * 86_400)
    keys = await h.health.active_keys()
    assert f"source_deprecated:fake:{spec.shutdown_on}:7" in keys
    assert event.dedupe_key not in keys

    row = await store.source_health_get("fake")
    assert row is not None
    await store.source_health_put(row.model_copy(update={"state": "ok"}))
    assert not any(k.startswith("source_deprecated:") for k in await h.health.active_keys())


async def test_active_keys_from_credential_rows(store: StateStore, tmp_path: Path) -> None:
    """@spec HLTH-32: credential notices (invalid, expiring, quota low, Keychain locked)
    are active while the credential row holds the state; a quota key needs the source's
    own quota to be low. A row of a credential that no enabled source uses gives no key,
    as the emitters raise nothing for it."""
    auth = AuthSpec(
        secrets=("FAKE_API_KEY", "INVALID_KEY", "EXPIRING_KEY", "LOCKED_KEY", "OK_KEY"),
        required=False,
        placement="header",
        param="x-api-key",
        origins=("https://api.fake-source.org",),
        signup_url="",
    )
    h = Harness(store, tmp_path, spec=dataclasses.replace(FAKE_SPEC, auth=auth))
    assert h.credentials.sources_for("FAKE_API_KEY") == ["fake"]
    c = _compact(NOW)
    expiry = NOW + timedelta(days=5)

    async def put(name: str, state: str, **extra: Any) -> None:
        await store.credential_put(
            CredentialRow(
                name=name,
                service=f"research-mcp/{name}",
                required_by="[]",
                state=state,
                updated_at=NOW,
                **extra,
            )
        )

    async def quota(remaining: str) -> None:
        await store.source_health_put(
            SourceHealthRow(source="fake", state="ok", updated_at=NOW, quota_remaining=remaining)
        )

    await put("INVALID_KEY", "invalid")
    await put("EXPIRING_KEY", "expiring_soon", expires_at=expiry)
    await put("LOCKED_KEY", "keychain_locked")
    await put("OK_KEY", "ok")
    await put("FAKE_API_KEY", "quota_low")
    await put("STALE_KEY", "invalid")  # no source uses it any more
    await quota("5/100")
    held = {
        f"credential_invalid:INVALID_KEY:{c}",
        f"credential_expiring:EXPIRING_KEY:{expiry.date().isoformat()}:7",
        f"keychain_locked:{c}",
    }
    assert await h.health.active_keys() == held | {f"quota_low:fake:{c}"}

    await quota("90/100")
    assert await h.health.active_keys() == held

    # A disabled source sharing a credential with an enabled one gets no quota key.
    shared = dataclasses.replace(FAKE_SPEC, id="fake_off", auth=auth, enabled_by_default=False)
    mixed = Harness(store, tmp_path, spec=dataclasses.replace(FAKE_SPEC, auth=auth), extra=shared)
    assert mixed.credentials.sources_for("FAKE_API_KEY") == ["fake", "fake_off"]
    await store.source_health_put(
        SourceHealthRow(source="fake_off", state="ok", updated_at=NOW, quota_remaining="5/100")
    )
    assert await mixed.health.active_keys() == held

    off = dataclasses.replace(FAKE_SPEC, auth=auth, enabled_by_default=False)
    disabled = Harness(store, tmp_path, spec=off)
    assert await disabled.health.active_keys() == {f"keychain_locked:{c}"}

    for name in ("INVALID_KEY", "EXPIRING_KEY", "LOCKED_KEY", "FAKE_API_KEY"):
        await put(name, "ok")
    assert await h.health.active_keys() == set()
