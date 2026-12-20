"""The credential service over the real HTTP client and adapters, with a mock upstream.

GitHub's expiry header and ``/rate_limit`` reply update the credential (HLTH-21), and the
metered web sources are validated through their free endpoints (HLTH-25). Every request
goes to an ``httpx.MockTransport``; every secret is a fake made for these tests.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from research_mcp.core.models import CallRecord
from research_mcp.platform.google_adc import GoogleAdcProvider
from research_mcp.platform.http import HttpClient
from research_mcp.platform.secrets import (
    FakeProvider,
    Secret,
    SecretCache,
    SecretMeta,
    SecretRef,
    SecretState,
)
from research_mcp.platform.stores import (
    STATE_MIGRATIONS,
    Database,
    Migrator,
    SourceHealthRow,
    StateStore,
)
from research_mcp.services.credentials import (
    GOOGLE_SIGNIN,
    CredentialService,
    github_rate_limit_quota,
    metered_probe_due,
    parse_expiry_header,
    validation_kind,
)
from research_mcp.services.health import HealthService
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import SourceAdapter, SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock, FakeSleeper

NOW = datetime(2026, 10, 27, 12, tzinfo=UTC)
MODULES = [
    f"research_mcp.sources.{m}"
    for m in ("github", "serpapi", "brave_search", "google_pse", "vertex_search")
]
# Generated for these tests; not real credentials.
VALUES = {
    "DAEMON_TOKEN": "daemon-test-token-5c1e",
    "GITHUB_TOKEN": "ghp_testtoken0000000000000000000000a1b2",
    "SERPAPI_API_KEY": "serp-test-key-9f8e7d",
    "BRAVE_SEARCH_API_KEY": "brave-test-key-44aa",
    "GOOGLE_DEVKNOWLEDGE_API_KEY": "AIzaTestKey000000000000000000000000",
    "GOOGLE_SIGNIN": "ya29.test-access-token-0f3b9c",
}
VERTEX = {"instance_of": "vertex_search", "project": "demo-project", "engine_id": "docs-engine"}


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


class SignIn:
    """A Google sign-in as ``google-auth`` would hold it; the token is a test value."""

    token: str | None = VALUES["GOOGLE_SIGNIN"]
    expiry: datetime | None = (NOW + timedelta(hours=1)).replace(tzinfo=None)
    account = "owner@example.com"

    def refresh(self, request: Any) -> None:
        return None


class Router:
    """Keychain references go to ``FakeProvider``, ``gcloud_adc`` to ``GoogleAdcProvider``."""

    def __init__(self, keychain: FakeProvider, clock: FakeClock) -> None:
        self.keychain = keychain
        self.google = GoogleAdcProvider(lambda: (SignIn(), "demo-project"), clock=clock)

    def get(self, ref: SecretRef) -> tuple[SecretState, Secret | None]:
        if ref.backend == "gcloud_adc":
            return self.google.get(ref)
        return self.keychain.get(ref)

    def metadata(self, ref: SecretRef) -> SecretMeta | None:
        if ref.backend == "gcloud_adc":
            return self.google.metadata(ref)
        return self.keychain.metadata(ref)

    def set(self, ref: SecretRef, value: str) -> None:
        self.keychain.set(ref, value)


class Sink:
    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    def record(self, call: CallRecord) -> None:
        self.records.append(call)


Handler = Callable[[httpx.Request], httpx.Response]


class Upstream:
    """Routes each request by host and path to a scripted reply and records it."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Handler] = {}
        self.requests: list[httpx.Request] = []

    def on(self, host: str, path: str, handler: Handler) -> None:
        self.routes[(host, path)] = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.url.host, request.url.path))
        return handler(request) if handler else httpx.Response(404, stream=WireBody(b"{}"))


class WireBody(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def reply(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> Handler:
    return lambda request: httpx.Response(
        status,
        stream=WireBody(json.dumps(body).encode()),
        headers={"content-type": "application/json", **(headers or {})},
    )


class Harness:
    def __init__(self, store: StateStore) -> None:
        self.clock = FakeClock(NOW)
        self.settings = OfflineSettings(
            sources={
                "serpapi": SourceSettings(enabled=True),
                "brave_search": SourceSettings(enabled=True),
                "google_pse": SourceSettings(enabled=True, cx="0123456789abcdef0:test"),
                "vertex_docs": SourceSettings(**VERTEX),
            }
        )
        self.upstream = Upstream()
        self.sink = Sink()
        self.registry = SourceRegistry(
            self.settings,
            self._context,
            has_credential=lambda n: True,
            has_extra=lambda e: True,
            clock=self.clock,
            modules=MODULES,
        )
        names = {n for s in self.registry.all() if s.spec.auth for n in s.spec.auth.secrets}
        by_source = {s.spec.id: s.spec.auth.secrets[0] for s in self.registry.all() if s.spec.auth}
        refs = {n: SecretRef("keychain", n, f"research-mcp/{n}") for n in names}
        refs["DAEMON_TOKEN"] = SecretRef.parse(self.settings.server.token)
        refs[GOOGLE_SIGNIN] = SecretRef("gcloud_adc", GOOGLE_SIGNIN, "")
        self.provider = Router(FakeProvider(VALUES), self.clock)
        self.cache = SecretCache(self.provider, refs, by_source)
        self.cache.load()
        self.http = HttpClient(
            self.registry,
            self.cache,
            self.sink,
            self.clock,
            FakeSleeper(self.clock),
            None,
            transport=httpx.MockTransport(self.upstream),
        )
        self.events: list[HealthEvent] = []
        self.store = store

        async def reload() -> list[str]:
            return self.cache.reload()

        async def emit(event: HealthEvent) -> None:
            self.events.append(event)

        async def run_probes(sources: list[str]) -> None:
            return None

        self.service = CredentialService(
            store,
            self.cache,
            self.provider,
            self.registry,
            self.clock,
            self.settings,
            reload,
            emit,
            run_probes,
        )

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

    def adapter(self, source: str) -> Any:
        registered = self.registry.get(source)
        assert registered is not None
        adapter: SourceAdapter = registered.adapter_cls(
            registered.spec, self._context(registered.spec)
        )
        return adapter

    def spec(self, source: str) -> SourceSpec:
        registered = self.registry.get(source)
        assert registered is not None
        return registered.spec


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[StateStore]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield StateStore(db)
    await db.close()


async def test_github_expiry_header_and_rate_limit_update(store: StateStore) -> None:
    """@spec HLTH-21: GitHub's expiry header on a call and the /rate_limit reply update
    expires_at and the quota."""
    h = Harness(store)
    await h.service.sync()
    await store.source_health_put(SourceHealthRow(source="github", state="ok", updated_at=NOW))
    expiry = NOW + timedelta(days=13)
    # The probe calls the free /rate_limit (LLD-health-v3 5.7), which carries the header too.
    h.upstream.on(
        "api.github.com",
        "/rate_limit",
        reply(
            {"resources": {"core": {"limit": 5000, "remaining": 4200, "reset": 1}}},
            headers={"github-authentication-token-expiration": "2026-11-09 12:00:00 UTC"},
        ),
    )
    result = await h.adapter("github").probe()
    assert result.ok and result.shape_ok
    assert result.quota_remaining == "4200/5000"
    assert h.upstream.requests[-1].url.path == "/rate_limit"
    [record] = [r for r in h.sink.records if r.source == "github"]
    # What HealthService.on_calls forwards (LLD-health-v3 5.3).
    when = parse_expiry_header(record.cred_expires_at)
    assert when == expiry
    await h.service.on_expiry_header("GITHUB_TOKEN", when)
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.expires_at == expiry
    view = h.service.evaluate("GITHUB_TOKEN")
    assert (view.state, view.days_left) == ("expiring_soon", 13)
    [event] = [e for e in h.events if e.kind == "credential_expiring"]
    assert event.dedupe_key == "credential_expiring:GITHUB_TOKEN:2026-11-09:14"
    assert event.severity == "warning"

    # /rate_limit is free: the quota follows it, on the source row too.
    payload = await h.http.get_json("https://api.github.com/rate_limit", source="github")
    assert h.upstream.requests[-1].headers["authorization"].startswith("Bearer ")
    quota = github_rate_limit_quota(payload)
    assert quota == "4200/5000"
    await h.service.on_quota("github", quota)
    health = await store.source_health_get("github")
    assert health is not None and health.quota_remaining == "4200/5000"
    assert health.updated_at == NOW  # a quota reading is not a state change

    # A renewed token moves the expiry; a low quota then shows once the expiry is far.
    await h.service.on_expiry_header("GITHUB_TOKEN", NOW + timedelta(days=90))
    await h.service.on_quota("github", "120/5000")
    assert h.service.evaluate("GITHUB_TOKEN").state == "quota_low"
    assert [e.dedupe_key for e in h.events if e.kind == "quota_low"] == [
        "quota_low:github:20261027T120000Z"
    ]

    # The probe's own reading reaches the quota through on_probe (HealthService.run_probes).
    await h.service.on_probe("github", result)
    health = await store.source_health_get("github")
    assert health is not None and health.quota_remaining == "4200/5000"


def test_expiry_header_formats() -> None:
    """@spec HLTH-21: the header's text forms parse to UTC; nonsense is ignored."""
    assert parse_expiry_header("2026-11-09 12:00:00 UTC") == datetime(2026, 11, 9, 12, tzinfo=UTC)
    assert parse_expiry_header("2026-11-09 07:00:00 -0500") == datetime(2026, 11, 9, 12, tzinfo=UTC)
    assert parse_expiry_header("2026-11-09T12:00:00Z") == datetime(2026, 11, 9, 12, tzinfo=UTC)
    assert parse_expiry_header("soon") is None
    assert parse_expiry_header(None) is None
    assert github_rate_limit_quota({"resources": {}}) is None
    assert github_rate_limit_quota({"resources": {"core": {"limit": True, "remaining": 1}}}) is None


async def test_metered_validation_uses_free_methods(store: StateStore) -> None:
    """@spec HLTH-25: SerpAPI and Vertex validate through free endpoints (account.json,
    engine metadata); Brave and Programmable Search probe at most once per 24 h."""
    h = Harness(store)
    await h.service.sync()
    assert validation_kind(h.spec("serpapi")) == "free"
    assert validation_kind(h.spec("vertex_docs")) == "free"
    assert validation_kind(h.spec("brave_search")) == "metered"
    assert validation_kind(h.spec("google_pse")) == "metered"

    # SerpAPI: the account endpoint, never search.json; searches left set the quota.
    h.upstream.on("serpapi.com", "/account.json", reply({"total_searches_left": 0}))
    await h.service.on_probe("serpapi", await h.adapter("serpapi").probe())
    assert [r.url.path for r in h.upstream.requests] == ["/account.json"]
    assert h.service.evaluate("SERPAPI_API_KEY").state == "quota_low"
    h.upstream.on("serpapi.com", "/account.json", reply({"error": "Invalid API key."}, 401))
    await h.service.on_probe("serpapi", await h.adapter("serpapi").probe())
    row = await store.credential_get("SERPAPI_API_KEY")
    assert row is not None and (row.state, row.last_result) == ("invalid", "auth_failed")
    h.upstream.on("serpapi.com", "/account.json", reply({"total_searches_left": 240}))
    await h.service.on_probe("serpapi", await h.adapter("serpapi").probe())
    row = await store.credential_get("SERPAPI_API_KEY")
    assert row is not None and row.last_result == "ok" and row.last_validated_at is not None

    # Vertex: GET the engine resource (no query cost) validates the sign-in.
    engine = (
        "/v1/projects/demo-project/locations/global/collections/default_collection"
        "/engines/docs-engine"
    )
    name = engine.removeprefix("/v1/")
    h.upstream.on("discoveryengine.googleapis.com", engine, reply({"name": name}))
    result = await h.adapter("vertex_docs").probe()
    assert result.ok and result.shape_ok
    await h.service.on_probe("vertex_docs", result)
    assert h.upstream.requests[-1].method == "GET"
    assert h.upstream.requests[-1].url.path == engine
    signin = await store.credential_get(GOOGLE_SIGNIN)
    assert signin is not None and signin.last_result == "ok"
    await h.service.on_auth_result(GOOGLE_SIGNIN, "PERMISSION_DENIED", ok=False)
    signin = await store.credential_get(GOOGLE_SIGNIN)
    assert signin is not None and (signin.state, signin.last_result) == (
        "invalid",
        "PERMISSION_DENIED",
    )
    fix = h.service.fix_text(GOOGLE_SIGNIN)
    assert fix.command == "gcloud auth application-default login"
    assert fix.engine == name
    assert "?" not in fix.text
    searches = [r for r in h.upstream.requests if "search" in r.url.path.rsplit("/", 1)[-1]]
    assert searches == []

    # Metered probes run at most once per 24 hours; free ones at their cadence.
    last = NOW - timedelta(hours=23)
    for source in ("brave_search", "google_pse"):
        assert not metered_probe_due(h.spec(source), last, NOW)
        assert metered_probe_due(h.spec(source), NOW - timedelta(hours=24), NOW)
        assert metered_probe_due(h.spec(source), None, NOW)
    assert metered_probe_due(h.spec("serpapi"), last, NOW)


async def test_brave_rate_limit_headers_update_quota(store: StateStore) -> None:
    """@spec HLTH-25: Brave's rate-limit headers on a call update the quota."""
    h = Harness(store)
    await h.service.sync()
    h.upstream.on(
        "api.search.brave.com",
        "/res/v1/web/search",
        reply(
            {"web": {"results": [{"url": "https://example.org/", "title": "t"}]}},
            headers={"x-ratelimit-limit": "1, 2000", "x-ratelimit-remaining": "0, 150"},
        ),
    )
    result = await h.adapter("brave_search").probe()
    assert result.ok
    [record] = [r for r in h.sink.records if r.source == "brave_search"]
    assert record.rl_remaining == "0, 150/1, 2000"
    await h.service.on_quota("brave_search", record.rl_remaining)
    # 150 of the monthly 2000 left is 7.5%, below 10%.
    assert h.service.evaluate("BRAVE_SEARCH_API_KEY").state == "quota_low"
    await h.service.on_quota("brave_search", "0, 1500/1, 2000")
    assert h.service.evaluate("BRAVE_SEARCH_API_KEY").state == "unknown_expiry"


def health_for(h: Harness) -> HealthService:
    """The health service over the same store, registry and credential service."""

    async def emit(event: HealthEvent) -> None:
        h.events.append(event)

    return HealthService(h.store, h.registry, h.service, h.clock, h.settings, emit)


async def test_metered_probes_run_at_most_once_per_24h(store: StateStore) -> None:
    """@spec HLTH-25: the health service runs the Brave and Programmable Search probes,
    which are billed queries, at most once per 24 hours."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()
    hosts = {"brave_search": "api.search.brave.com", "google_pse": "www.googleapis.com"}

    def sent(source: str) -> int:
        return sum(r.url.host == hosts[source] for r in h.upstream.requests)

    for source in ("brave_search", "google_pse"):
        assert await health.run_probe(source) == "probed"
        assert sent(source) == 1
    h.clock.advance(23 * 3600)
    for source in ("brave_search", "google_pse"):
        assert await health.run_probe(source) == "skipped_metered"
        assert await health.run_probe(source, force=True) == "skipped_metered"  # reload too
        assert sent(source) == 1
    h.clock.advance(3600)
    for source in ("brave_search", "google_pse"):
        assert await health.run_probe(source) == "probed"
        assert sent(source) == 2


async def test_brave_headers_update_quota_through_on_calls(store: StateStore) -> None:
    """@spec HLTH-25: Brave's rate-limit headers on a real call reach the source quota and
    the credential state through HealthService.on_calls."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()
    h.upstream.on(
        "api.search.brave.com",
        "/res/v1/web/search",
        reply(
            {"web": {"results": [{"url": "https://example.org/", "title": "t"}]}},
            headers={"x-ratelimit-limit": "1, 2000", "x-ratelimit-remaining": "0, 150"},
        ),
    )
    assert (await h.adapter("brave_search").probe()).ok
    await health.on_calls(h.sink.records)
    row = await store.source_health_get("brave_search")
    assert row is not None and row.quota_remaining == "0, 150/1, 2000"
    assert h.service.evaluate("BRAVE_SEARCH_API_KEY").state == "quota_low"
    detail = await health.detail("brave_search")
    assert detail.quota is not None and detail.quota["remaining"] == "0, 150"
    assert detail.credentials == [{"name": "BRAVE_SEARCH_API_KEY", "state": "quota_low"}]


async def test_on_calls_forwards_github_expiry_header(store: StateStore) -> None:
    """@spec HLTH-21: HealthService.on_calls forwards GitHub's token expiration header to
    CredentialService.on_expiry_header."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()
    h.upstream.on(
        "api.github.com",
        "/rate_limit",
        reply(
            {"resources": {"core": {"limit": 5000, "remaining": 4200, "reset": 1}}},
            headers={"github-authentication-token-expiration": "2026-11-09 12:00:00 UTC"},
        ),
    )
    assert (await h.adapter("github").probe()).ok
    await health.on_calls(h.sink.records)
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.expires_at == datetime(2026, 11, 9, 12, tzinfo=UTC)
    assert row.last_validated_at is not None  # the 2xx call validated the token
    view = h.service.evaluate("GITHUB_TOKEN")
    assert (view.state, view.days_left) == ("expiring_soon", 13)


async def test_newest_call_in_a_batch_decides_validity(store: StateStore) -> None:
    """@spec HLTH-21: when one flushed batch holds a 401 and then a 2xx with the same
    credential (the key was fixed in between), the credential ends valid."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()

    def call(status: int, code: str | None, seconds: int) -> CallRecord:
        return CallRecord(
            ts=NOW + timedelta(seconds=seconds),
            source="github",
            op="get_json",
            status=status,
            error_code=code,
            latency_ms=20,
            bytes=2,
            rl_remaining=None,
            rl_reset=None,
            cred_expires_at=None,
            correlation_id=None,
            attempt=1,
        )

    await health.on_calls([call(401, "auth_failed", 0), call(200, None, 1)])
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.last_result == "ok" and row.state != "invalid"
    await health.on_calls([call(200, None, 2), call(401, "auth_failed", 3)])
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and (row.state, row.last_result) == ("invalid", "auth_failed")


def _github_call(
    status: int | None, code: str | None, seconds: int, op: str = "get_json"
) -> CallRecord:
    return CallRecord(
        ts=NOW + timedelta(seconds=seconds),
        source="github",
        op=op,
        status=status,
        error_code=code,
        latency_ms=20,
        bytes=0,
        rl_remaining=None,
        rl_reset=None,
        cred_expires_at=None,
        correlation_id=None,
        attempt=1,
    )


async def test_any_real_call_records_last_used(store: StateStore) -> None:
    """@spec HLTH-1, HLTH-33: every real call of a source sets ``last_used_at`` of the
    credential it attaches, including a 429, a timeout and a 5xx (LLD-health-v3 5.3); a
    probe record in the batch does not, and a later batch with an older call never moves
    it back."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()

    async def used() -> datetime | None:
        row = await store.credential_get("GITHUB_TOKEN")
        assert row is not None
        return row.last_used_at

    assert await used() is None
    await health.on_calls([_github_call(429, "rate_limited", 5)])
    assert await used() == NOW + timedelta(seconds=5)
    await health.on_calls([_github_call(None, "timeout", 10), _github_call(503, "http_5xx", 20)])
    assert await used() == NOW + timedelta(seconds=20)
    await health.on_calls([_github_call(500, "http_5xx", 30, op="probe")])
    assert await used() == NOW + timedelta(seconds=20)
    await health.on_calls([_github_call(429, "rate_limited", 15)])
    assert await used() == NOW + timedelta(seconds=20)
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.last_result is None and row.last_validated_at is None


async def test_unset_credential_is_not_marked_used(
    store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec HLTH-1, HLTH-33: a call that could not attach the credential (no value cached) leaves
    ``last_used_at`` unset."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()
    real_get = h.cache.get
    monkeypatch.setattr(h.cache, "get", lambda n: None if n == "GITHUB_TOKEN" else real_get(n))
    await health.on_calls([_github_call(429, "rate_limited", 5)])
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.last_used_at is None


async def test_probe_does_not_mark_credential_used(store: StateStore) -> None:
    """@spec HLTH-33: a probe is not use, so a probe that finds a credential invalid
    leaves ``last_used_at`` unset and its notice is not urgent; a later good probe
    validates it without marking it used."""
    h = Harness(store)
    await h.service.sync()
    h.upstream.on("serpapi.com", "/account.json", reply({"error": "Invalid API key."}, 401))
    await h.service.on_probe("serpapi", await h.adapter("serpapi").probe())
    row = await store.credential_get("SERPAPI_API_KEY")
    assert row is not None and row.state == "invalid" and row.last_used_at is None
    [event] = [e for e in h.events if e.kind == "credential_invalid"]
    assert event.dedupe_key.startswith("credential_invalid:SERPAPI_API_KEY:")
    assert event.urgent is False
    h.upstream.on("serpapi.com", "/account.json", reply({"total_searches_left": 240}))
    await h.service.on_probe("serpapi", await h.adapter("serpapi").probe())
    row = await store.credential_get("SERPAPI_API_KEY")
    assert row is not None and row.last_result == "ok"
    assert row.last_validated_at is not None and row.last_used_at is None


async def _invalid_after_real_use(store: StateStore, after_seconds: int) -> HealthEvent:
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()
    await health.on_calls([_github_call(200, None, 0)])
    h.clock.advance(after_seconds)
    await h.service.on_auth_result("GITHUB_TOKEN", "auth_failed", ok=False)
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.last_used_at == NOW
    [event] = [e for e in h.events if e.dedupe_key.startswith("credential_invalid:GITHUB_TOKEN:")]
    return event


async def test_invalid_after_recent_real_use_is_urgent(store: StateStore) -> None:
    """@spec HLTH-33: a credential a real call used within the hour is urgent when it
    turns invalid."""
    event = await _invalid_after_real_use(store, 30 * 60)
    assert event.urgent is True


async def test_invalid_after_stale_real_use_is_not_urgent(store: StateStore) -> None:
    """@spec HLTH-33: a credential last used by a real call more than an hour ago is not
    urgent when a probe-path result turns it invalid."""
    event = await _invalid_after_real_use(store, 2 * 3600)
    assert event.urgent is False


async def test_real_call_rejected_is_urgent(store: StateStore) -> None:
    """@spec HLTH-33: a real call rejected for authentication marks the credential used
    and invalid, and the notice is urgent."""
    h = Harness(store)
    await h.service.sync()
    health = health_for(h)
    await health.load()
    await health.on_calls([_github_call(401, "auth_failed", 5)])
    row = await store.credential_get("GITHUB_TOKEN")
    assert row is not None and row.state == "invalid"
    assert row.last_used_at == NOW + timedelta(seconds=5)
    [event] = [e for e in h.events if e.dedupe_key.startswith("credential_invalid:GITHUB_TOKEN:")]
    assert event.urgent is True
