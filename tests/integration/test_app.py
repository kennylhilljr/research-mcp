"""The composition root and the daemon (LLD-platform-v2 2.3, 4.5, 5.2, 5.10)."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from starlette.applications import Starlette

from research_mcp import daemon
from research_mcp.app import STDERR_LOG, _flush, build_app
from research_mcp.core.ids import Identifier
from research_mcp.core.models import (
    CallRecord,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.platform.logging import MAX_BYTES
from research_mcp.platform.mcp_client import McpClient
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import FakeProvider, SecretState
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import ServerSettings, Settings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.testing.adapters import wire_response
from research_mcp.testing.clock import FakeClock, FakeSleeper
from research_mcp.testing.launchctl import FakeLaunchctl
from research_mcp.testing.notifier import FakeNotifier
from research_mcp.version import __version__

NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
TOKEN = "daemon-token-0123456789abcdefghijklmnopqrstuv"
BASE = "http://127.0.0.1:7319"
MCP_HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def offline_settings(tmp_path: Path, **overrides: Any) -> Settings:
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        },
        **overrides,
    )
    settings.paths.create_directories()
    return settings


SLOW_SPEC_ARGS: dict[str, Any] = {
    "title": "Slow source",
    "group": "scholarly",
    "capabilities": frozenset({Capability.SEARCH, Capability.GET}),
    "id_schemes": frozenset({"doi"}),
    "hosts": frozenset({"api.slow.org"}),
    "auth": None,
    "rate": RateSpec(rps=5.0),
}


class SlowAdapter:
    """A source that takes a second to answer, without blocking the loop."""

    delay = 1.0

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec

    async def search(self, req: SearchRequest) -> SearchPage:
        await anyio.sleep(self.delay)
        record = WorkRecord(
            ids=[Identifier("doi", "10.5555/slow.1")],
            title="A slow work",
            provenance=Provenance(
                source=self.spec.id, upstream_id="s1", adapter_version="1", retrieved_at=NOW
            ),
        )
        return SearchPage(records=[record])

    async def get(self, ident: Identifier) -> WorkRecord | None:
        return None


def make_app(
    settings: Settings, provider: FakeProvider | None = None, **kwargs: Any
) -> tuple[Starlette, FakeProvider]:
    provider = provider or FakeProvider({"DAEMON_TOKEN": TOKEN})
    kwargs.setdefault("adapters", [])
    kwargs.setdefault("clock", FakeClock(NOW))
    kwargs.setdefault("sleeper", FakeSleeper(kwargs["clock"]))
    kwargs.setdefault("notifier", FakeNotifier())
    return build_app(settings, secrets=provider, **kwargs), provider


@asynccontextmanager
async def running(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
    ):
        yield client


async def test_lifespan_opens_and_closes_everything(tmp_path: Path) -> None:
    """@spec PLAT-70: build_app opens every component in its lifespan and closes them all."""
    settings = offline_settings(tmp_path)
    app, provider = make_app(settings)
    runtime = app.state.runtime
    assert runtime.state is None  # nothing is created when the app is built

    async with running(app) as client:
        assert runtime.secrets.state("DAEMON_TOKEN") is SecretState.OK
        assert runtime.redactor.redact(f"saw {TOKEN}") == "saw [REDACTED]"
        assert await runtime.state.job_list() == []
        assert await runtime.cache.outbox_drain(1) == []
        assert runtime.scheduler.running and runtime.jobs is not None
        assert runtime.services.registry.all() == []
        response = await client.post(
            "/mcp/",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 200
        assert "search" in {tool["name"] for tool in response.json()["result"]["tools"]}
        state_db, cache_db = runtime.state.db, runtime.cache.db
        http = runtime.http

    assert not runtime.scheduler.running
    assert http._client.is_closed
    for db in (state_db, cache_db):
        with pytest.raises(RuntimeError, match="not open"):
            async with db.read():
                pass
    # The migrations ran: both files exist at the schema version the code ships.
    for path in (tmp_path / "state" / "state.db", tmp_path / "state" / "cache" / "cache.db"):
        with sqlite3.connect(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] >= 1
    assert provider.argv  # the token was read through the provider, once at start


@pytest.mark.parametrize("negotiate", [True, False])
async def test_cite_service_follows_the_doi_negotiation_setting(
    tmp_path: Path, negotiate: bool
) -> None:
    """@spec PLAT-8: build_app passes cite.doi_negotiation to CiteService (LLD-platform-v4 7.1)."""
    settings = offline_settings(tmp_path, cite={"doi_negotiation": negotiate})
    app, _ = make_app(settings)
    async with running(app):
        assert app.state.runtime.services.cite._negotiate_on is negotiate


async def test_healthz_and_readyz(tmp_path: Path) -> None:
    """@spec PLAT-70: /healthz and /readyz answer without a credential; readyz checks parts."""
    settings = offline_settings(tmp_path)
    clock = FakeClock(NOW)
    app, provider = make_app(settings, clock=clock)
    async with running(app) as client:
        health = await client.get("/healthz")
        assert (health.status_code, health.json()) == (
            200,
            {"status": "ok", "version": __version__},
        )
        ready = await client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ok",
            "checks": {"stores": True, "scheduler": True, "keychain": True},
        }

        provider.states["DAEMON_TOKEN"] = SecretState.LOCKED
        await app.state.reload_credentials()
        clock.advance(181)  # the scheduler's last tick is now over 3 minutes old
        ready = await client.get("/readyz")
        assert ready.status_code == 503
        assert ready.json() == {"status": "not_ready", "failed": ["scheduler", "keychain"]}
        await app.state.runtime.state.db.close()
        assert "stores" in (await client.get("/readyz")).json()["failed"]


async def test_launchctl_and_redactor_seams(tmp_path: Path) -> None:
    """@spec PLAT-70: build_app takes a LaunchctlPort and the daemon's Redactor as seams."""
    settings = offline_settings(tmp_path)
    launchctl = FakeLaunchctl()
    redactor = Redactor()
    app, _ = make_app(settings, launchctl=launchctl, redactor=redactor)
    assert app.state.launchctl is launchctl
    assert app.state.runtime.redactor is redactor
    async with running(app):
        # The lifespan registered the daemon token with the redactor the daemon passed.
        assert redactor.redact(f"saw {TOKEN}") == "saw [REDACTED]"
    assert launchctl.calls == []  # building and running the app asks nothing of launchd


async def test_log_rotate_runs_at_every_start(tmp_path: Path) -> None:
    """@spec PLAT-76: log_rotate runs once at each start, even when it is not yet due."""
    settings = offline_settings(tmp_path)
    clock = FakeClock(NOW)
    err_log = Path(settings.paths.log_dir) / STDERR_LOG

    def oversized() -> None:
        with err_log.open("ab") as handle:
            handle.truncate(MAX_BYTES)

    for start in range(2):
        oversized()
        app, _ = make_app(settings, clock=clock)
        async with running(app):
            row = await app.state.runtime.state.schedule_get("log_rotate")
            assert row is not None and row.last_run_at == clock.now()
            assert row.next_due_at == clock.now() + timedelta(minutes=15)
        assert err_log.stat().st_size == 0
        assert err_log.with_name(f"{STDERR_LOG}.{start + 1}").exists()
        clock.advance(60)  # restart a minute later, well inside the 15 minutes


# A control thread tick this late means the host was not running the process at all.
HOST_STALL = 0.05


def loop_blocking(
    ticks: list[tuple[float, float, float]], control: list[tuple[float, float]]
) -> float:
    """The longest time the event loop itself was blocked, in seconds.

    Each heartbeat tick is (start, end, CPU seconds the loop thread used). A tick's gap counts
    as blocking when the loop thread spent it computing, or when a control thread kept ticking
    through it. Time in which the control thread was stalled too is the host not scheduling the
    process (a busy machine), not the loop blocking, so it is not counted (issue #122).
    """
    worst = 0.0
    for start, end, cpu in ticks:
        stalled = sum(
            max(0.0, min(end, c_end) - max(start, c_start))
            for c_start, c_end in control
            if c_end - c_start > HOST_STALL
        )
        worst = max(worst, cpu, end - start - stalled)
    return worst


async def heartbeat_during_search(app: Starlette) -> tuple[float, float, httpx.Response]:
    """Run one search with a 10 ms loop heartbeat: (loop blocking, seconds watched, response)."""
    ticks: list[tuple[float, float, float]] = []
    control: list[tuple[float, float]] = []
    stop = threading.Event()

    def control_ticks() -> None:
        last = time.monotonic()
        while not stop.wait(0.01):
            now = time.monotonic()
            control.append((last, now))
            last = now

    watcher = threading.Thread(target=control_ticks, daemon=True)
    watcher.start()
    try:
        async with running(app) as client, anyio.create_task_group() as tasks:

            async def heartbeat() -> None:
                last, last_cpu = time.monotonic(), time.thread_time()
                while True:
                    await anyio.sleep(0.01)
                    now, cpu = time.monotonic(), time.thread_time()
                    ticks.append((last, now, cpu - last_cpu))
                    last, last_cpu = now, cpu

            tasks.start_soon(heartbeat)
            call = {"name": "search", "arguments": {"query": "slow things"}}
            response = await client.post(
                "/mcp/",
                headers=MCP_HEADERS,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            )
            tasks.cancel_scope.cancel()
    finally:
        stop.set()
        watcher.join()
    watched = ticks[-1][1] - ticks[0][0] if ticks else 0.0
    return loop_blocking(ticks, control), watched, response


async def test_event_loop_heartbeat_under_slow_source(tmp_path: Path) -> None:
    """@spec PLAT-75: while a slow source runs, the loop's heartbeat gap stays under 200 ms."""
    settings = offline_settings(tmp_path)
    spec = SourceSpec(id="slow", **SLOW_SPEC_ARGS)
    app, _ = make_app(settings, adapters=[(spec, SlowAdapter)])
    blocked, watched, response = await heartbeat_during_search(app)

    body = json.loads(response.json()["result"]["content"][0]["text"])
    assert [work["title"]["content"] for work in body["data"]] == ["A slow work"]
    # The heartbeat watched the slow call (its last tick can land up to one 10 ms tick before
    # the response), and the loop never blocked for 200 ms.
    assert watched >= SlowAdapter.delay - 0.05 and blocked < 0.2, (watched, blocked)


class BlockingAdapter(SlowAdapter):
    """A source that wrongly blocks the loop for 600 ms, by sleeping or by computing."""

    delay = 0.0
    how = "sleep"

    async def search(self, req: SearchRequest) -> SearchPage:
        if self.how == "sleep":
            time.sleep(0.6)  # noqa: ASYNC251
        else:
            end = time.monotonic() + 0.6
            while time.monotonic() < end:
                pass
        return await super().search(req)


@pytest.mark.parametrize("how", ["sleep", "compute"])
async def test_event_loop_heartbeat_catches_a_blocking_source(tmp_path: Path, how: str) -> None:
    """@spec PLAT-75: the heartbeat check fails a source that blocks the loop for 600 ms."""
    settings = offline_settings(tmp_path)
    spec = SourceSpec(id="slow", **SLOW_SPEC_ARGS)
    adapter = type("Blocking", (BlockingAdapter,), {"how": how})
    app, _ = make_app(settings, adapters=[(spec, adapter)])
    blocked, _, _ = await heartbeat_during_search(app)
    assert blocked >= 0.2


def test_loop_blocking_ignores_a_host_stall() -> None:
    """@spec PLAT-75: time the host did not run the process is not loop blocking (issue #122)."""
    # The loop's second tick arrives 500 ms late.
    ticks = [(0.0, 0.01, 0.001), (0.01, 0.51, 0.002), (0.51, 0.52, 0.001)]
    # The control thread was stalled over the same stretch: the host was busy.
    host_busy = [(0.0, 0.01), (0.01, 0.50), (0.50, 0.51), (0.51, 0.52)]
    assert loop_blocking(ticks, host_busy) < 0.2
    # The control thread kept ticking: the loop itself was blocked.
    host_free = [(i / 100, (i + 1) / 100) for i in range(52)]
    assert loop_blocking(ticks, host_free) == pytest.approx(0.5)
    # The loop thread computed through the stall: blocking, whatever the host did.
    assert loop_blocking([(0.01, 0.51, 0.45)], host_busy) == pytest.approx(0.45)


async def test_daemon_refuses_non_loopback_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """@spec PLAT-71: the daemon never binds a non-loopback address, even unvalidated."""
    for host in ("127.0.0.1", "::1", "127.5.6.7"):
        daemon.assert_loopback(host)
    for host in ("0.0.0.0", "10.0.0.2", "::", "example.org", "127.0.0.1%en0"):  # noqa: S104
        with pytest.raises(daemon.NotLoopbackError):
            daemon.assert_loopback(host)

    # A settings object built without validation still cannot reach uvicorn.
    bound: list[Any] = []

    async def no_bind(self: Any, *args: Any, **kwargs: Any) -> None:
        bound.append(self)

    monkeypatch.setattr("uvicorn.Server.serve", no_bind)
    settings = offline_settings(tmp_path)
    unchecked = settings.model_copy(
        update={"server": ServerSettings.model_construct(host="0.0.0.0", port=7319)}  # noqa: S104
    )
    app, _ = make_app(settings)
    with pytest.raises(daemon.NotLoopbackError):
        await daemon.serve(app, unchecked)
    assert bound == []

    # From the environment, validation stops the daemon before anything starts.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RESEARCH_MCP_SERVER__HOST", "192.0.2.10")
    monkeypatch.setattr(daemon, "build_app", lambda *a, **k: pytest.fail("built an app"))
    assert daemon.main() == 2
    err = capsys.readouterr().err
    assert "server.host" in err and "192.0.2.10" not in err
    assert bound == []


def fake_value(label: str) -> str:
    """A fake credential built at run time, so no key-like literal is committed."""
    return f"fake-{label}-{secrets.token_urlsafe(24)}"


def keyed_spec(id: str, secret: str, **overrides: Any) -> SourceSpec:
    host = f"api.{id.replace('_', '-')}.example.net"
    args: dict[str, Any] = {
        **SLOW_SPEC_ARGS,
        "title": f"Source {id}",
        "hosts": frozenset({host}),
        "auth": AuthSpec(
            secrets=(secret,),
            required=True,
            placement="bearer",
            param="",
            origins=(f"https://{host}",),
            signup_url=f"https://{host}/keys",
        ),
        **overrides,
    }
    return SourceSpec(id=id, **args)


class ContextAdapter:
    """Keeps its ``SourceContext`` so a test can see what the composition gave it."""

    built: list[SourceContext] = []

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        ContextAdapter.built.append(ctx)

    async def search(self, req: SearchRequest) -> SearchPage:
        return SearchPage(records=[])

    async def get(self, ident: Identifier) -> WorkRecord | None:
        return None


async def test_m1_scheduler_jobs_are_registered(tmp_path: Path) -> None:
    """@spec PLAT-70: build_app registers the M1 jobs: credential_sync at start,
    health_evaluate, health_rollup, the local targets, the digest and backup_state, then one
    probe:<source> per enabled, configured source after the first tick, so a start never
    waits on an upstream probe (M1 plan v6 2.2)."""
    settings = offline_settings(tmp_path)
    spec = SourceSpec(id="slow", **SLOW_SPEC_ARGS)
    clock = FakeClock(NOW)
    app, _ = make_app(settings, clock=clock, adapters=[(spec, SlowAdapter)])
    async with running(app):
        runtime = app.state.runtime
        state = runtime.state
        for job in ("credential_sync", "health_evaluate", "local_targets"):
            row = await state.schedule_get(job)
            assert row is not None and row.last_run_at == NOW, job
        for job in (
            "health_rollup",
            "digest",
            "backup_state",
        ):  # first sight: due at their next time
            row = await state.schedule_get(job)
            assert row is not None and row.last_run_at is None and row.next_due_at > NOW, job
        assert await state.schedule_get("probe:slow") is None
        assert "probe:slow" in await runtime.scheduler.tick()
        assert (await state.schedule_get("probe:slow")) is not None
        row = await state.source_health_get("slow")
        assert row is not None and row.last_probe_at == NOW
        # The credential and local-target jobs wrote their rows.
        assert {r.source for r in await state.source_health_list()} >= {
            "local_cache_db",
            "local_disk",
        }


async def test_backup_state_runs_daily_and_as_a_confirmed_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-49: the scheduler backs up at 03:30 local time without a job row, and the
    backup_state job kind runs the same service."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    config = tmp_path / "home" / ".config" / "research-mcp" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_bytes(b"[backup]\nkeep = 7\n")
    clock = FakeClock(NOW)
    app, _ = make_app(offline_settings(tmp_path), clock=clock)
    async with running(app):
        runtime = app.state.runtime
        row = await runtime.state.schedule_get("backup_state")
        local = row.next_due_at.astimezone()
        assert (local.hour, local.minute) == (3, 30)
        clock.advance((row.next_due_at - NOW).total_seconds())
        assert "backup_state" in await runtime.scheduler.tick()
        folder = tmp_path / "state" / "backups" / local.date().isoformat()
        assert {p.name for p in folder.iterdir()} == {"state.db", "cache.db", "config.toml"}
        assert await runtime.jobs.list() == []

        job_id = await runtime.jobs.submit("backup_state", {"confirmed_by": "cli"})
        job = await runtime.jobs.wait(job_id)
        assert (job.state, job.result) == ("succeeded", {"date": folder.name})


async def test_call_sink_feeds_health_and_the_registry_ports(tmp_path: Path) -> None:
    """@spec PLAT-70: the HTTP client's call records reach HealthService.on_calls after each
    flush, and the registry reads calls_today and the state from the health service, so
    the SRC-29 daily cap applies in the daemon."""
    settings = offline_settings(tmp_path, sources={"slow": {"budget_cap": 2}})
    spec = SourceSpec(id="slow", **SLOW_SPEC_ARGS)
    app, _ = make_app(settings, adapters=[(spec, SlowAdapter)])
    async with running(app):
        runtime = app.state.runtime
        for n in range(2):
            runtime.http._sink.record(
                CallRecord(
                    ts=NOW,
                    source="slow",
                    op="search",
                    status=200,
                    error_code=None,
                    latency_ms=10 + n,
                    bytes=100,
                    rl_remaining=None,
                    rl_reset=None,
                    cred_expires_at=None,
                    correlation_id=None,
                    attempt=1,
                )
            )
        await _flush(runtime.state, runtime.health)
        assert runtime.health.calls_today("slow") == 2
        [view] = runtime.registry.view("slow")
        assert view.calls_today == 2
        assert len(await runtime.state.calls_window("slow", NOW - timedelta(hours=1))) == 2
        [selected] = runtime.registry.select(None, Capability.SEARCH, explicit=["slow"])
        assert selected.skip is not None  # the cap is spent: the registry skips the source


async def test_reload_port_mcp_client_and_google_signin_routing(tmp_path: Path) -> None:
    """@spec PLAT-70: credentials_changed is CredentialService.on_reload, each adapter's
    SourceContext carries the McpClient over the shared HTTP client, and GOOGLE_SIGNIN is a
    gcloud_adc reference served by the Google sign-in provider while a source using it is
    enabled; a disabled one is never read."""
    settings = offline_settings(tmp_path, sources={"vertex_off": {"enabled": False}})
    google = FakeProvider()
    adapters = [
        (keyed_spec("vertex_on", "GOOGLE_SIGNIN"), ContextAdapter),
        (keyed_spec("keyed", "KEYED_KEY"), ContextAdapter),
    ]
    ContextAdapter.built = []
    provider = FakeProvider({"DAEMON_TOKEN": TOKEN, "KEYED_KEY": fake_value("one")})
    app, _ = make_app(settings, provider, adapters=adapters, google_adc=google)
    async with running(app):
        runtime = app.state.runtime
        assert runtime.credentials_changed == runtime.credentials.on_reload
        ref = runtime.refs["GOOGLE_SIGNIN"]
        assert (ref.backend, ref.name) == ("gcloud_adc", "GOOGLE_SIGNIN")
        assert runtime.refs["KEYED_KEY"].backend == "keychain"
        assert not any("GOOGLE_SIGNIN" in " ".join(argv) for argv in provider.argv)
        runtime.registry.select(None, Capability.SEARCH, explicit=["keyed"])
        assert ContextAdapter.built and isinstance(ContextAdapter.built[0].mcp, McpClient)

        before = runtime.credentials.row("KEYED_KEY")
        provider.items["KEYED_KEY"] = fake_value("two")
        assert "KEYED_KEY" in await app.state.reload_credentials()
        after = runtime.credentials.row("KEYED_KEY")
        assert after is not None and after.fingerprint is not None
        assert before is None or before.fingerprint != after.fingerprint

    off_app, off_provider = make_app(
        offline_settings(tmp_path / "off", sources={"vertex_on": {"enabled": False}}),
        adapters=[(keyed_spec("vertex_on", "GOOGLE_SIGNIN"), ContextAdapter)],
        google_adc=FakeProvider(),
    )
    async with running(off_app):
        assert "GOOGLE_SIGNIN" not in off_app.state.runtime.refs


async def test_notify_webhook_goes_through_the_http_client_with_its_token(
    tmp_path: Path,
) -> None:
    """@spec PLAT-70: with notify.webhook_url set, NotifyService posts through the shared
    HttpClient under the notify_webhook policy, with NOTIFY_WEBHOOK_TOKEN as the bearer
    header and never in the URL (LLD-health-v3 5.8)."""
    hook_token = fake_value("hook")
    settings = offline_settings(
        tmp_path,
        notify={
            "webhook_url": "https://hooks.example.net/inbox",
            "macos": False,
            "quiet_hours": "00:00-00:00",
        },
    )
    seen: list[httpx.Request] = []

    def hooks(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return wire_response(200, b"{}", {"Content-Type": "application/json"})

    provider = FakeProvider({"DAEMON_TOKEN": TOKEN, "NOTIFY_WEBHOOK_TOKEN": hook_token})
    app, _ = make_app(settings, provider, transport=httpx.MockTransport(hooks))
    async with running(app):
        runtime = app.state.runtime
        event = HealthEvent("source_down", "Source x is down", "critical", "/ui/", "k:1")
        row = await runtime.notify.emit(event)

    assert row is not None
    [request] = seen
    assert request.method == "POST"
    assert request.url.host == "hooks.example.net" and hook_token not in str(request.url)
    assert request.headers["authorization"] == f"Bearer {hook_token}"
    assert json.loads(request.content)["type"] == "source_down"


async def test_banners_follow_health_active_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec PLAT-70: the composition passes HealthService.active_keys to NotifyService, so
    the UI banner shows a stored notice only while its condition holds (LLD-health-v3 5.8)."""
    settings = offline_settings(tmp_path, notify={"macos": False, "quiet_hours": "00:00-00:00"})
    app, _ = make_app(settings)
    async with running(app):
        runtime = app.state.runtime
        key = "source_down:gone:20000101T000000Z"
        row = await runtime.notify.emit(
            HealthEvent("source_down", "Gone is down", "critical", "/ui/", key)
        )
        assert row is not None
        assert await runtime.notify.banners() == []  # no state matches the key

        async def fake_keys() -> set[str]:
            return {key}

        monkeypatch.setattr(runtime.health, "active_keys", fake_keys)
        assert [r.dedupe_key for r in await runtime.notify.banners()] == [key]


async def test_probe_job_exists_for_a_source_configured_after_start(tmp_path: Path) -> None:
    """@spec PLAT-70: an enabled source that is unconfigured at start (its key is missing)
    still gets its probe:<source> job, which skips while the source is unconfigured, so a
    key added later through a reload gets the probe cadence without a restart."""
    settings = offline_settings(tmp_path)
    ContextAdapter.built = []
    app, provider = make_app(
        settings, adapters=[(keyed_spec("keyed", "KEYED_KEY"), ContextAdapter)]
    )
    async with running(app):
        runtime = app.state.runtime
        assert runtime.registry.view("keyed")[0].state == "unconfigured"
        assert "probe:keyed" in await runtime.scheduler.tick()
        row = await runtime.state.source_health_get("keyed")
        assert row is None or row.last_probe_at is None  # skipped while unconfigured

        provider.items["KEYED_KEY"] = fake_value("one")
        await app.state.reload_credentials()
        assert runtime.registry.view("keyed")[0].state != "unconfigured"
        assert await runtime.state.schedule_get("probe:keyed") is not None
