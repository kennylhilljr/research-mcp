"""The composition root: ``build_app(settings)`` and the auth gate (LLD-platform-v2 2.3, 4.5, 5.2).

Building the app creates nothing. Its lifespan creates every component in dependency order
(secrets, stores, the HTTP client, sources and services, the MCP session manager, jobs,
the scheduler) and closes them in reverse. The M1 wires live here too (M1 plan v6 2.1):
the health, credential and notify services, the registry's ``health`` and ``calls_today``
ports, the call sink feeding ``HealthService.on_calls``, the ``notify_webhook`` policy, the
upstream MCP client, the Google sign-in routing and the M1 scheduler jobs. One
deny-by-default ``AuthGate`` stands in front of every mount: the Host and Origin check on
every path, then the credential the path's request class needs (LLD-security-v2 4.3 E3,
5.2). The UI mounts arrive with the UI component; until then every ``/ui`` path is
refused, because no UI session can exist.
"""

from __future__ import annotations

import getpass
import logging
import math
import secrets as stdlib_secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import httpx
from pydantic import JsonValue
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from research_mcp.core.models import CallRecord, Clock, Sleeper
from research_mcp.core.specs import SourcePolicy
from research_mcp.core.timeutil import SystemClock
from research_mcp.mcp_app.server import Services, build_mcp, mcp_http_app
from research_mcp.mcp_app.tools_ops import ReadyChecks, StatusService, redacted_json
from research_mcp.platform import auth
from research_mcp.platform.google_adc import GoogleAdcProvider
from research_mcp.platform.http import HttpClient
from research_mcp.platform.jobs import JobContext, JobKind, JobService
from research_mcp.platform.logging import rotate_stderr_log
from research_mcp.platform.mcp_client import McpClient
from research_mcp.platform.redact import Redactor
from research_mcp.platform.scheduler import Daily, Every, Scheduler
from research_mcp.platform.secrets import (
    KeychainProvider,
    Secret,
    SecretCache,
    SecretMeta,
    SecretProvider,
    SecretRef,
    SecretState,
)
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    CacheStore,
    Database,
    Migrator,
    OutboxDrain,
    SearchRow,
    StateStore,
)
from research_mcp.services.backup import BackupService
from research_mcp.services.citations import CitationsService
from research_mcp.services.cite import CiteService
from research_mcp.services.credentials import GOOGLE_SIGNIN, CredentialService
from research_mcp.services.federation import FederationService, store_recorder
from research_mcp.services.health import HealthService
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.integrity import IntegrityService
from research_mcp.services.lifecycle import CollectionsRepo
from research_mcp.services.notify import (
    WEBHOOK_SOURCE,
    WEBHOOK_TOKEN,
    NotifierPort,
    NotifyService,
    webhook_policy,
)
from research_mcp.services.works import WorksService
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import SourceAdapter, SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.version import __version__

if TYPE_CHECKING:
    from research_mcp.shim import LaunchctlPort

_log = logging.getLogger(__name__)

FLUSH_S = 1.0
OUTBOX_DRAIN_S = 5  # LLD-cache-v2 3.5; the scheduler ticks only every 60 s
LOG_ROTATE_S = 15 * 60
READY_TICK_MAX = timedelta(minutes=3)
STDERR_LOG = "daemon.err.log"
HEALTH_EVALUATE_S = 60  # LLD-health-v3 7
LOCAL_TARGETS_S = 15 * 60  # LLD-health-v3 7
CREDENTIAL_SYNC_S = 60 * 60  # hourly and at start (LLD-health-v3 7)
DIGEST_AT = time(8, 0)  # local time (LLD-platform-v3 5.5)
BACKUP_AT = time(3, 30)  # local time (LLD-cache-v2 5.11)
_UNREADABLE = (SecretState.LOCKED, SecretState.ERROR)
_NOT_PROBED = frozenset({"disabled", "unconfigured"})

CredentialsChanged = Callable[[list[str]], Awaitable[None]]


async def _nothing_changed(names: list[str]) -> None:
    """The default ``credentials_changed`` port; the health component replaces it."""


@dataclass
class Runtime:
    """Everything the lifespan created; ``None`` until it runs."""

    settings: Settings
    redactor: Redactor
    clock: Clock
    refs: dict[str, SecretRef] = field(default_factory=dict)
    secrets: SecretCache | None = None
    state: StateStore | None = None
    cache: CacheStore | None = None
    http: HttpClient | None = None
    registry: SourceRegistry | None = None
    services: Services | None = None
    mcp_asgi: ASGIApp | None = None
    jobs: JobService | None = None
    scheduler: Scheduler | None = None
    health: HealthService | None = None
    credentials: CredentialService | None = None
    notify: NotifyService | None = None
    status: StatusService | None = None
    credentials_changed: CredentialsChanged = _nothing_changed


class _StoreSink:
    """The HTTP client's ``CallSink``: buffered in ``StateStore``, flushed every second.

    Once the health service exists the record goes through ``HealthService.record``, which
    marks probe calls ``op = "probe"`` before buffering them (LLD-health-v3 5.4)."""

    def __init__(self, state: StateStore) -> None:
        self._state = state
        self.health: HealthService | None = None

    def record(self, call: CallRecord) -> None:
        if self.health is not None:
            self.health.record(call)
        else:
            self._state.record_call(call)


class ProviderRouter:
    """A ``SecretProvider`` that sends ``gcloud_adc`` references to the Google sign-in
    provider and every other reference to the Keychain provider (LLD-platform-v3 4.2)."""

    def __init__(self, keychain: SecretProvider, google: SecretProvider) -> None:
        self._keychain, self._google = keychain, google

    def _for(self, ref: SecretRef) -> SecretProvider:
        return self._google if ref.backend == "gcloud_adc" else self._keychain

    def get(self, ref: SecretRef) -> tuple[SecretState, Secret | None]:
        return self._for(ref).get(ref)

    def metadata(self, ref: SecretRef) -> SecretMeta | None:
        return self._for(ref).metadata(ref)

    def set(self, ref: SecretRef, value: str) -> None:
        self._for(ref).set(ref, value)


class _Policies:
    """The HTTP client's ``PolicyResolver``: the registry, plus the ``notify_webhook``
    pseudo-source built from ``notify.webhook_url`` (LLD-health-v3 5.8)."""

    def __init__(self, registry: SourceRegistry, webhook: SourcePolicy | None) -> None:
        self._registry, self._webhook = registry, webhook

    def policy(self, source: str) -> SourcePolicy:
        if source == WEBHOOK_SOURCE and self._webhook is not None:
            return self._webhook
        return self._registry.policy(source)


def _webhook(settings: Settings, *, log: bool = False) -> SourcePolicy | None:
    url = settings.notify.webhook_url
    if url is None:
        return None
    try:
        return webhook_policy(url)
    except ValueError:  # the message is fixed text; the URL is never logged
        if log:
            _log.warning("notify.webhook_disabled", extra={"code": "bad_url"})
        return None


class _SearchWriter:
    """Writes ``searches`` rows off the request path (LLD-search-v4 5.11).

    ``submit`` queues a row without waiting, so a slow or failing store cannot delay or fail
    a search. The queue is unbounded: a failed write returns at once, so it only grows while
    writes are slower than searches. ``run`` writes the queue in the daemon's task group and
    finishes the write in progress when cancelled; ``drain`` writes what is left at
    shutdown, before the stores close. A failed write is a warning; a row submitted after
    shutdown is dropped with one.
    """

    def __init__(self, state: StateStore) -> None:
        self._state = state
        self._send, self._receive = anyio.create_memory_object_stream[SearchRow](math.inf)

    async def submit(self, row: SearchRow) -> None:
        try:
            self._send.send_nowait(row)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            _log.warning("searches.dropped", extra={"operation": "search_put"})

    async def run(self) -> None:
        async for row in self._receive:
            with anyio.CancelScope(shield=True):
                await self._write(row)

    async def drain(self) -> None:
        self._send.close()
        while True:
            try:
                row = self._receive.receive_nowait()
            except (anyio.WouldBlock, anyio.EndOfStream, anyio.ClosedResourceError):
                break
            await self._write(row)
        self._receive.close()

    async def _write(self, row: SearchRow) -> None:
        try:
            await self._state.search_put(row)
        except Exception:  # noqa: BLE001 - a lost search record is a warning, never a crash
            _log.warning("searches.write_failed", extra={"operation": "search_put"})


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host else host


class AuthGate:
    """One deny-by-default gate in front of every mount (LLD-security-v2 E3, 5.2).

    Order: Host and Origin, then the request class. ``/healthz`` and ``/readyz`` need no
    credential; ``/mcp`` and ``/api`` need the bearer token, read from ``SecretCache`` on
    each request so a reload changes which token is valid; ``/ui`` needs a UI session or
    the login token, which do not exist before the UI component; any other path needs the
    bearer token and then gets the router's 404.
    """

    def __init__(self, app: ASGIApp, runtime: Runtime) -> None:
        self.app = app
        self.runtime = runtime
        server = runtime.settings.server
        hosts = {f"127.0.0.1:{server.port}", f"localhost:{server.port}"}
        hosts.add(f"{_bracket(server.host)}:{server.port}")
        self.hosts = frozenset(hosts)
        self.origins = frozenset(f"http://{host}" for host in hosts)

    # @spec SEC-11, SEC-12
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        host = headers.get("host", "").lower()
        if host not in self.hosts or (origin is not None and origin.lower() not in self.origins):
            await _refuse(403, "forbidden")(scope, receive, send)
            return
        path: str = scope["path"]
        if path in ("/healthz", "/readyz"):
            await self.app(scope, receive, send)
            return
        if path == "/ui" or path.startswith("/ui/") or not self._bearer_ok(headers):
            await _refuse(401, "unauthorized")(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _bearer_ok(self, headers: Headers) -> bool:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        cache = self.runtime.secrets
        if scheme.lower() != "bearer" or cache is None:
            return False
        return auth.token_matches(token.strip(), cache.get(auth.DAEMON_TOKEN))


def _refuse(status: int, error: str) -> Response:
    extra = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": error}, status_code=status, headers=extra)


def secret_refs(
    settings: Settings, registry: SourceRegistry
) -> tuple[dict[str, SecretRef], dict[str, str]]:
    """The daemon token, every Keychain item a source declares and, when the webhook is
    set, ``NOTIFY_WEBHOOK_TOKEN``, from validated settings.

    ``GOOGLE_SIGNIN`` is a ``gcloud_adc`` reference (LLD-platform-v3 4.2), routed to the
    Google sign-in provider. It is read only while a source that uses it is enabled, so a
    daemon with every Google source off never opens gcloud's files.
    """
    refs = {auth.DAEMON_TOKEN: SecretRef.parse(settings.server.token)}
    sources: dict[str, str] = {}
    for source in registry.all():
        spec_auth = source.spec.auth
        if spec_auth is None:
            continue
        enabled = registry.view(source.spec.id)[0].enabled
        names = [n for n in spec_auth.secrets if n != GOOGLE_SIGNIN or enabled]
        for name in names:
            if name == GOOGLE_SIGNIN:
                refs.setdefault(name, SecretRef("gcloud_adc", name, ""))
            else:
                refs.setdefault(name, SecretRef("keychain", name, f"research-mcp/{name}"))
        if names:
            sources[source.spec.id] = names[0]
    if _webhook(settings) is not None:
        refs.setdefault(
            WEBHOOK_TOKEN, SecretRef("keychain", WEBHOOK_TOKEN, f"research-mcp/{WEBHOOK_TOKEN}")
        )
        sources[WEBHOOK_SOURCE] = WEBHOOK_TOKEN
    return refs, sources


class _AnyioSleeper:
    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


# @spec PLAT-70, PLAT-75
def build_app(
    settings: Settings,
    *,
    secrets: SecretProvider | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock | None = None,
    sleeper: Sleeper | None = None,
    adapters: Iterable[tuple[SourceSpec, type[SourceAdapter]]] | None = None,
    launchctl: LaunchctlPort | None = None,
    redactor: Redactor | None = None,
    google_adc: SecretProvider | None = None,
    notifier: NotifierPort | None = None,
    drain_sleeper: Sleeper | None = None,
) -> Starlette:
    """The daemon's Starlette app. The keyword arguments are the test seams.

    The daemon passes only ``redactor`` (the one its logging uses) and so gets the real
    Keychain, Google sign-in, network, clock, notifier and discovered adapters.
    ``launchctl`` is the ``LaunchctlPort`` seam (``FakeLaunchctl`` in tests). ``google_adc``
    serves ``gcloud_adc`` references; with a ``secrets`` seam and no ``google_adc`` the
    seam serves them too, so a test never reads the real sign-in. ``notifier`` is the macOS
    channel (``FakeNotifier`` in tests). ``drain_sleeper`` paces the outbox loop; it is apart
    from ``sleeper``, the HTTP client's, because a fake that returns at once suits a retry but
    makes an endless loop spin. No signal handler is installed here.
    """
    runtime = Runtime(settings, redactor or Redactor(), clock or SystemClock())
    reload_lock = anyio.Lock()

    # @spec SEC-4
    async def reload_credentials() -> list[str]:
        """Re-read the secrets; register and report the names whose fingerprint changed."""
        async with reload_lock:
            cache = runtime.secrets
            if cache is None:
                return []
            changed = await anyio.to_thread.run_sync(cache.reload)
            for name in changed:
                runtime.redactor.register(cache.get(name))
            await runtime.credentials_changed(changed)
            _log.info("credentials.reloaded: %s", ", ".join(changed) or "none")
            return changed

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            keychain = secrets or KeychainProvider(getpass.getuser())
            google = google_adc or secrets or GoogleAdcProvider(clock=runtime.clock)
            await _start(
                runtime,
                stack,
                provider=ProviderRouter(keychain, google),
                transport=transport,
                sleeper=sleeper or _AnyioSleeper(),
                adapters=adapters,
                reload=reload_credentials,
                notifier=notifier,
                drain_sleeper=drain_sleeper or _AnyioSleeper(),
            )
            yield

    async def mcp_endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        target = runtime.mcp_asgi
        if target is None:
            await _refuse(503, "starting")(scope, receive, send)
            return
        await target(scope, receive, send)

    app = Starlette(
        routes=[
            Route("/healthz", _healthz, methods=["GET"]),
            Route("/readyz", _readyz_for(runtime), methods=["GET"]),
            Route("/api/status", _status_for(runtime), methods=["GET"]),
            Mount("/mcp", app=mcp_endpoint),
        ],
        middleware=[Middleware(AuthGate, runtime=runtime)],
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.reload_credentials = reload_credentials
    app.state.launchctl = launchctl
    return app


async def _start(
    runtime: Runtime,
    stack: AsyncExitStack,
    *,
    provider: SecretProvider,
    transport: httpx.AsyncBaseTransport | None,
    sleeper: Sleeper,
    adapters: Iterable[tuple[SourceSpec, type[SourceAdapter]]] | None,
    reload: Callable[[], Awaitable[list[str]]],
    notifier: NotifierPort | None,
    drain_sleeper: Sleeper,
) -> None:
    """Create every component in order; ``stack`` closes them in reverse."""
    settings, clock = runtime.settings, runtime.clock
    mcp_client: McpClient | None = None

    def context(spec: SourceSpec) -> SourceContext:
        if runtime.http is None:  # adapters are built on first selection, after the client
            raise RuntimeError("the HTTP client is not open")
        return SourceContext(
            http=runtime.http,
            mcp=mcp_client,
            settings=settings.sources.get(spec.id) or SourceSettings(),
            clock=clock,
            contact_email=settings.contact.email,
        )

    def has_credential(name: str) -> bool:
        return runtime.secrets is not None and runtime.secrets.get(name) is not None

    # The registry is built before the health service, which needs it; these ports read
    # the health service once it exists (SRC-28, SRC-29).
    def health_state(source: str) -> str | None:
        return None if runtime.health is None else runtime.health.state(source)

    def calls_today(source: str) -> int:
        return 0 if runtime.health is None else runtime.health.calls_today(source)

    registry = SourceRegistry(
        settings,
        context,
        has_credential=has_credential,
        health=health_state,
        calls_today=calls_today,
        clock=clock,
        modules=None if adapters is None else [],
        extra_adapters=adapters or (),
    )
    refs, by_source = secret_refs(settings, registry)
    cache = SecretCache(provider, refs, by_source)
    await anyio.to_thread.run_sync(cache.load)
    for name in refs:
        runtime.redactor.register(cache.get(name))
    runtime.refs, runtime.secrets = refs, cache

    paths = settings.paths
    state = StateStore(await _open(stack, Path(paths.state_dir) / "state.db", STATE_MIGRATIONS))
    store = CacheStore(await _open(stack, Path(paths.data_dir) / "cache.db", CACHE_MIGRATIONS))
    runtime.state, runtime.cache = state, store

    sink = _StoreSink(state)
    policies = _Policies(registry, _webhook(settings, log=True))
    http = HttpClient(policies, cache, sink, clock, sleeper, settings.contact.email, transport)
    stack.push_async_callback(http.aclose)
    runtime.http, runtime.registry = http, registry
    mcp_client = McpClient(http)

    async def active_keys() -> set[str]:
        # The health service is built after the notify service; read it at call time.
        return set() if runtime.health is None else await runtime.health.active_keys()

    notify = NotifyService(
        state,
        clock,
        runtime.redactor,
        http=http,
        notifier=notifier,
        macos=settings.notify.macos,
        webhook_url=settings.notify.webhook_url,
        quiet_hours=settings.notify.quiet_hours,
        active_keys=active_keys,
    )

    async def run_probes(sources: list[str]) -> None:
        if runtime.health is not None:
            await runtime.health.run_probes(sources)

    async def emit(event: HealthEvent) -> None:
        await notify.emit(event)

    credentials = CredentialService(
        state, cache, provider, registry, clock, settings, reload, emit, run_probes
    )
    health = HealthService(state, registry, credentials, clock, settings, emit)
    await health.load()
    sink.health = health
    runtime.notify, runtime.credentials, runtime.health = notify, credentials, health
    runtime.credentials_changed = credentials.on_reload

    token = cache.get(auth.DAEMON_TOKEN)
    # Without a daemon token no request passes the gate, so a random key loses nothing.
    key = auth.cursor_key(token) if token is not None else stdlib_secrets.token_bytes(32)
    searches = _SearchWriter(state)
    works = WorksService(registry, settings)
    # The integrity service registers its ``integrity_recheck`` handler on the job service,
    # so the job service exists before the services; it starts after the MCP session
    # manager, as before, and so stops before it.
    jobs = JobService(state, clock)
    backup = BackupService(state, settings, clock)
    services = Services(
        settings=settings,
        registry=registry,
        federation=FederationService(
            registry, settings, key, record_search=store_recorder(searches.submit, clock)
        ),
        works=works,
        redactor=runtime.redactor,
        citations=CitationsService(registry, settings, key),
        cite=CiteService(
            store,
            http,
            works.get_work,
            collection_members=CollectionsRepo(store.db).members,
            collections_enabled=settings.cache.collections_enabled,
            doi_negotiation=settings.cite.doi_negotiation,
            deadline_s=settings.federation.deadline_s,
        ),
        integrity=IntegrityService(registry, settings, clock, cache=store, works=works, jobs=jobs),
        status=StatusService(
            settings=settings,
            registry=registry,
            health=health,
            credentials=credentials,
            notify=notify,
            state=state,
            jobs=jobs,
            ready=_ready_for(runtime),
            clock=clock,
            secrets=cache,
        ),
    )
    runtime.status = services.status
    mcp = build_mcp(services)
    mcp_asgi = mcp_http_app(mcp)
    await stack.enter_async_context(mcp.session_manager.run())
    runtime.services, runtime.mcp_asgi = services, mcp_asgi
    stack.callback(setattr, runtime, "mcp_asgi", None)

    runtime.jobs = await stack.enter_async_context(jobs)

    scheduler = Scheduler(state, clock)
    stderr_log = Path(paths.log_dir) / STDERR_LOG

    async def log_rotate() -> None:
        await anyio.to_thread.run_sync(rotate_stderr_log, stderr_log)

    # Every 15 minutes and once at start (LLD-platform-v3 5.10): the scheduler's first tick,
    # which ``tasks.start`` awaits below, runs it whatever its stored due time.
    scheduler.add("log_rotate", Every(LOG_ROTATE_S, at_start=True), log_rotate)
    _add_m1_jobs(scheduler, health, credentials, notify)
    _add_backup(scheduler, jobs, backup)
    runtime.scheduler = scheduler

    # After the loops stop, before the stores close.
    stack.push_async_callback(_flush, state, health)
    stack.push_async_callback(searches.drain)
    tasks = await stack.enter_async_context(anyio.create_task_group())
    stack.callback(tasks.cancel_scope.cancel)
    await tasks.start(scheduler.run)
    # The probes are added after the first tick, which ``tasks.start`` awaits, so a start
    # never waits on upstream calls; the next tick runs every probe that is due.
    _add_probes(scheduler, registry, health)
    tasks.start_soon(_flush_every_second, state, health)
    tasks.start_soon(searches.run)
    tasks.start_soon(_drain_outbox, OutboxDrain(store, state), drain_sleeper)


def _add_m1_jobs(
    scheduler: Scheduler,
    health: HealthService,
    credentials: CredentialService,
    notify: NotifyService,
) -> None:
    """The M1 scheduler jobs (LLD-health-v3 7; LLD-platform-v3 5.5; M1 plan v6 2.2)."""

    async def rollup() -> None:
        await health.health_rollup()

    async def local_targets() -> None:
        await health.probe_local_targets()

    async def digest() -> None:
        await notify.digest()

    scheduler.add("credential_sync", Every(CREDENTIAL_SYNC_S, at_start=True), credentials.sync)
    scheduler.add("health_evaluate", Every(HEALTH_EVALUATE_S), health.health_evaluate)
    scheduler.add_rollup(rollup)
    scheduler.add("local_targets", Every(LOCAL_TARGETS_S), local_targets)
    scheduler.add("digest", Daily(DIGEST_AT), digest)


def _add_backup(scheduler: Scheduler, jobs: JobService, backup: BackupService) -> None:
    """The nightly backup (LLD-cache-v2 5.11). The scheduler calls the service directly;
    the job kind is the confirmed "back up now" of the UI and the CLI."""

    async def nightly() -> None:
        await backup.backup_state()

    async def confirmed(job: JobContext) -> JsonValue:
        return {"date": (await backup.backup_state()).name}

    scheduler.add("backup_state", Daily(BACKUP_AT), nightly)
    jobs.register(JobKind.BACKUP_STATE, confirmed)


def _add_probes(scheduler: Scheduler, registry: SourceRegistry, health: HealthService) -> None:
    """One ``probe:<source>`` job per enabled source (LLD-health-v3 5.4). The job probes
    only while the source is configured, so a source whose key arrives with a reload gets
    its cadence without a restart (enabling a source needs one: settings are read at
    start)."""

    def job(source: str) -> Callable[[], Awaitable[None]]:
        async def probe() -> None:
            [view] = registry.view(source)
            if view.enabled and view.state not in _NOT_PROBED:
                await health.run_probe(source)

        return probe

    for registered in registry.all():
        [view] = registry.view(registered.spec.id)
        if view.enabled:
            source = registered.spec.id
            scheduler.add_probe(source, registered.spec.probe.cadence_s, job(source))


async def _open(stack: AsyncExitStack, path: Path, migrations: Path) -> Database:
    db = Database(path)
    await db.open(Migrator(migrations))
    stack.push_async_callback(db.close)
    return db


async def _flush(state: StateStore, health: HealthService | None = None) -> None:
    """Write the buffered calls, then hand the batch to ``HealthService.on_calls``
    (LLD-health-v3 5.3)."""
    try:
        batch = await state.flush()
    except Exception:  # noqa: BLE001 - telemetry loss is a warning, never a crash
        _log.warning("calls.flush_failed", extra={"operation": "flush"})
        return
    if health is None or not batch:
        return
    try:
        await health.on_calls(batch)
    except Exception:  # noqa: BLE001 - a failed evaluation is a warning, never a crash
        _log.warning("health.on_calls_failed", extra={"operation": "on_calls"})


async def _flush_every_second(state: StateStore, health: HealthService | None = None) -> None:
    while True:
        await anyio.sleep(FLUSH_S)
        await _flush(state, health)


async def _drain_outbox(drain: OutboxDrain, sleeper: Sleeper) -> None:
    while True:
        await sleeper.sleep(OUTBOX_DRAIN_S)
        try:
            await drain.drain()
        except Exception:  # noqa: BLE001 - the rows stay in the outbox for the next drain
            _log.warning("outbox.drain_failed", extra={"operation": "outbox_drain"})


async def _healthz(request: Request) -> Response:
    return JSONResponse({"status": "ok", "version": __version__})


def _ready_for(runtime: Runtime) -> Callable[[], Awaitable[ReadyChecks]]:
    async def ready() -> ReadyChecks:
        """The three readiness checks of ``/readyz`` (LLD-health-v3 5.10)."""
        return ReadyChecks(
            stores=await _stores_ok(runtime),
            scheduler=_scheduler_ok(runtime),
            keychain=_keychain_ok(runtime),
        )

    return ready


def _readyz_for(runtime: Runtime) -> Callable[[Request], Awaitable[Response]]:
    ready = _ready_for(runtime)

    async def readyz(request: Request) -> Response:
        """200 when the stores answer, the scheduler ticked recently and the Keychain reads."""
        checks = (await ready()).model_dump()
        if all(checks.values()):
            return JSONResponse({"status": "ok", "checks": checks})
        failed = [name for name, ok in checks.items() if not ok]
        return JSONResponse({"status": "not_ready", "failed": failed}, status_code=503)

    return readyz


async def _stores_ok(runtime: Runtime) -> bool:
    if runtime.state is None or runtime.cache is None:
        return False
    try:
        await runtime.state.schedule_get("log_rotate")
        await runtime.cache.outbox_page(0, 1)  # answers even if the row is malformed
    except Exception:  # noqa: BLE001 - any failure means not ready
        return False
    return True


def _scheduler_ok(runtime: Runtime) -> bool:
    scheduler = runtime.scheduler
    if scheduler is None or not scheduler.running or scheduler.last_tick is None:
        return False
    return runtime.clock.now() - scheduler.last_tick < READY_TICK_MAX


def _keychain_ok(runtime: Runtime) -> bool:
    """The states cached at start and by each reload; no new Keychain call per request."""
    cache = runtime.secrets
    if cache is None:
        return False
    return all(cache.state(name) not in _UNREADABLE for name in runtime.refs)


def _status_for(runtime: Runtime) -> Callable[[Request], Awaitable[Response]]:
    # @spec HLTH-42
    async def status(request: Request) -> Response:
        """The ``StatusReport``, every string redacted on the response path (LLD-health-v3
        5.10). It holds credential metadata and fingerprints, never a value."""
        service = runtime.status
        if service is None or runtime.jobs is None:
            return _refuse(503, "starting")
        report = await service.status_report()
        text = redacted_json(report, runtime.redactor)
        return Response(text, media_type="application/json")

    return status
