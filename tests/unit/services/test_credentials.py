"""The credential service: states, rotate_by, fix text, the Google sign-in and metadata only.

Every secret here is a fake generated for these tests. The Keychain is ``FakeProvider`` and
the Google sign-in is ``GoogleAdcProvider`` over a fake loader, so nothing reads a real
credential and nothing touches the network.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from google.auth import exceptions

from research_mcp.platform.google_adc import GoogleAdcProvider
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
    CredentialRow,
    Database,
    Migrator,
    StateStore,
)
from research_mcp.services.credentials import (
    GOOGLE_SIGNIN,
    CredentialFacts,
    CredentialService,
    default_rotate_by,
    derive_state,
)
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import CredentialSettings, Settings, SourceSettings
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock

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
}
ADC_TOKEN = "ya29.test-access-token-0f3b9c"
ACCOUNT = "owner@example.com"


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


class FakeCredentials:
    def __init__(self, expiry: datetime | None, error: Exception | None = None) -> None:
        self.token: str | None = ADC_TOKEN if error is None else None
        self.expiry = expiry.replace(tzinfo=None) if expiry else None
        self.account = ACCOUNT
        self.error = error
        self.refreshes = 0

    def refresh(self, request: Any) -> None:
        self.refreshes += 1
        if self.error is not None:
            raise self.error
        self.token = ADC_TOKEN
        self.expiry = (NOW + timedelta(hours=1)).replace(tzinfo=None)


class Router:
    """Keychain references go to ``FakeProvider``, ``gcloud_adc`` to ``GoogleAdcProvider``."""

    def __init__(self, keychain: FakeProvider, google: GoogleAdcProvider) -> None:
        self.keychain, self.google = keychain, google

    def _pick(self, ref: SecretRef) -> Any:
        return self.google if ref.backend == "gcloud_adc" else self.keychain

    def get(self, ref: SecretRef) -> tuple[SecretState, Secret | None]:
        result: tuple[SecretState, Secret | None] = self._pick(ref).get(ref)
        return result

    def metadata(self, ref: SecretRef) -> SecretMeta | None:
        meta: SecretMeta | None = self._pick(ref).metadata(ref)
        return meta

    def set(self, ref: SecretRef, value: str) -> None:
        self._pick(ref).set(ref, value)


def adc(creds: FakeCredentials | Exception | None, clock: FakeClock) -> GoogleAdcProvider:
    def load() -> tuple[Any, str | None]:
        if creds is None:
            raise exceptions.DefaultCredentialsError("no sign-in")
        if isinstance(creds, Exception):
            raise creds
        return creds, "owner-project"

    return GoogleAdcProvider(load, clock=clock)


class Harness:
    def __init__(
        self,
        store: StateStore,
        *,
        items: dict[str, str] | None = None,
        google: FakeCredentials | Exception | None = None,
        modified: dict[str, datetime] | None = None,
        credentials: dict[str, CredentialSettings] | None = None,
    ) -> None:
        self.clock = FakeClock(NOW)
        self.keychain = FakeProvider(VALUES if items is None else items, modified=modified or {})
        self.provider = Router(self.keychain, adc(google, self.clock))
        # Web sources are off until configured; enable them so their credentials notify.
        web = {s: SourceSettings(enabled=True) for s in ("serpapi", "brave_search", "google_pse")}
        self.settings = OfflineSettings(credentials=credentials or {}, sources=web)
        self.registry = SourceRegistry(
            self.settings, lambda spec: None, has_credential=lambda n: True, modules=MODULES
        )
        names = {n for s in self.registry.all() if s.spec.auth for n in s.spec.auth.secrets}
        refs = {n: SecretRef("keychain", n, f"research-mcp/{n}") for n in names}
        refs["DAEMON_TOKEN"] = SecretRef.parse(self.settings.server.token)
        refs[GOOGLE_SIGNIN] = SecretRef("gcloud_adc", GOOGLE_SIGNIN, "")
        self.cache = SecretCache(self.provider, refs)
        self.cache.load()
        self.events: list[HealthEvent] = []
        self.reloads = 0
        self.probed: list[list[str]] = []
        self.store = store
        self.service = self.build()

    def build(self) -> CredentialService:
        async def reload() -> list[str]:
            # As ``app.reload_credentials`` does: reload, then the port ``on_reload``.
            self.reloads += 1
            changed = self.cache.reload()
            await service.on_reload(changed)
            return changed

        async def emit(event: HealthEvent) -> None:
            self.events.append(event)

        async def run_probes(sources: list[str]) -> None:
            self.probed.append(sources)

        service = CredentialService(
            self.store,
            self.cache,
            self.provider,
            self.registry,
            self.clock,
            self.settings,
            reload,
            emit,
            run_probes,
        )
        return service


@pytest.fixture
async def state_db(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield db
    await db.close()


@pytest.fixture
def store(state_db: Database) -> StateStore:
    return StateStore(state_db)


async def test_locked_keychain_gives_one_notification(store: StateStore) -> None:
    """@spec HLTH-13: a locked Keychain gives every credential keychain_locked, one event."""
    h = Harness(store, google=FakeCredentials(NOW + timedelta(hours=1)))
    for name in VALUES:
        h.keychain.states[name] = SecretState.LOCKED
    h.cache.load()
    await h.service.sync()
    h.clock.advance(3600)
    await h.service.sync()
    rows = await store.credential_list()
    assert {r.name for r in rows} == set(h.service.names)
    assert {r.state for r in rows} == {"keychain_locked"}
    assert GOOGLE_SIGNIN in {r.name for r in rows}
    assert [e.kind for e in h.events] == ["keychain_locked"]
    key = h.events[0].dedupe_key
    assert key == "keychain_locked:20261027T120000Z"

    # A restart in the same episode rebuilds the same key, so NotifyService dedupes it.
    h.events.clear()
    restarted = h.build()
    await restarted.sync()
    assert [e.dedupe_key for e in h.events] == [key]

    # Unlocked: the cache is reloaded and every state is derived again.
    h.keychain.states.clear()
    h.clock.advance(3600)
    await restarted.sync()
    assert h.reloads == 1
    states = {r.name: r.state for r in await store.credential_list()}
    assert "keychain_locked" not in states.values()
    assert states["GITHUB_TOKEN"] == "unknown_expiry"


async def test_locked_daemon_token_alone_locks_every_credential(store: StateStore) -> None:
    """@spec HLTH-13: the hourly direct read of DAEMON_TOKEN detects the lock."""
    h = Harness(store, google=FakeCredentials(NOW + timedelta(hours=1)))
    h.keychain.states["DAEMON_TOKEN"] = SecretState.LOCKED
    await h.service.sync()
    assert {r.state for r in await store.credential_list()} == {"keychain_locked"}
    assert len(h.events) == 1


def facts(**kw: Any) -> CredentialFacts:
    base: dict[str, Any] = {
        "name": "SERPAPI_API_KEY",
        "secret_state": SecretState.OK,
        "last_result": "ok",
        "expires_at": NOW + timedelta(days=90),
        "rotate_by": None,
        "quota": (),
        "now": NOW,
    }
    return CredentialFacts(**(base | kw))


@pytest.mark.parametrize(
    ("fixture", "state", "days"),
    [
        (facts(), "ok", 90),
        (facts(expires_at=NOW + timedelta(days=13)), "expiring_soon", 13),
        (facts(expires_at=None, rotate_by=NOW + timedelta(days=2, hours=1)), "expiring_soon", 3),
        (facts(last_result="auth_failed"), "invalid", None),
        (facts(last_result="API_KEY_INVALID"), "invalid", None),
        (facts(secret_state=SecretState.MISSING), "missing", None),
        (facts(secret_state=SecretState.ERROR), "missing", None),
        (facts(secret_state=SecretState.LOCKED), "keychain_locked", None),
        (facts(quota=("40/500",)), "quota_low", None),
        (facts(quota=("0",)), "quota_low", None),
        (facts(quota=("75/500", "3")), "ok", 90),
        (facts(expires_at=None, rotate_by=NOW + timedelta(days=100)), "unknown_expiry", 100),
        (facts(expires_at=None), "unknown_expiry", None),
        # Most severe first: invalid beats expiring, expiring beats quota_low.
        (facts(last_result="auth_failed", expires_at=NOW + timedelta(days=1)), "invalid", None),
        (facts(expires_at=NOW + timedelta(days=5), quota=("1/100",)), "expiring_soon", 5),
    ],
)
def test_credential_states_from_fixtures(fixture: CredentialFacts, state: str, days: Any) -> None:
    """@spec HLTH-20: ok, expiring_soon, invalid, missing, quota_low and unknown_expiry."""
    view = derive_state(fixture)
    assert (view.state, view.days_left) == (state, days)


async def test_service_derives_states_from_provider_and_results(store: StateStore) -> None:
    """@spec HLTH-20: the service derives each state from the Keychain and the results."""
    items = {k: v for k, v in VALUES.items() if k != "BRAVE_SEARCH_API_KEY"}
    h = Harness(store, items=items, google=FakeCredentials(NOW + timedelta(hours=1)))
    await h.service.sync()
    await h.service.on_auth_result("SERPAPI_API_KEY", "auth_failed", ok=False)
    await h.service.on_expiry_header("GITHUB_TOKEN", NOW + timedelta(days=10))
    await h.service.on_quota("google_pse", "5/100")
    states = {r.name: r.state for r in await store.credential_list()}
    assert states == {
        "BRAVE_SEARCH_API_KEY": "missing",
        "GITHUB_TOKEN": "expiring_soon",
        "GOOGLE_DEVKNOWLEDGE_API_KEY": "quota_low",
        "GOOGLE_SIGNIN": "ok",
        "SERPAPI_API_KEY": "invalid",
    }
    assert h.service.evaluate("GITHUB_TOKEN").days_left == 10
    # A later success clears invalid.
    await h.service.on_auth_result("SERPAPI_API_KEY", None, ok=True)
    assert h.service.evaluate("SERPAPI_API_KEY").state == "unknown_expiry"
    assert {e.kind for e in h.events} == {
        "credential_invalid",
        "credential_expiring",
        "quota_low",
    }


async def test_rotate_by_default_and_override(store: StateStore) -> None:
    """@spec HLTH-22: rotate_by is 180 days after the Keychain change unless overridden."""
    changed = NOW - timedelta(days=30)
    override = datetime(2027, 1, 15, tzinfo=UTC)
    h = Harness(
        store,
        modified={"SERPAPI_API_KEY": changed, "BRAVE_SEARCH_API_KEY": changed},
        credentials={"BRAVE_SEARCH_API_KEY": CredentialSettings(rotate_by=override)},
        google=FakeCredentials(NOW + timedelta(hours=1)),
    )
    await h.service.sync()
    serp = await store.credential_get("SERPAPI_API_KEY")
    brave = await store.credential_get("BRAVE_SEARCH_API_KEY")
    assert serp is not None and brave is not None
    assert serp.keychain_modified_at == changed
    assert serp.rotate_by == changed + timedelta(days=180)
    assert serp.state == "unknown_expiry"
    assert brave.rotate_by == override
    # A provider expiry replaces the default: the key does expire.
    await h.service.on_expiry_header("SERPAPI_API_KEY", NOW + timedelta(days=60))
    serp = await store.credential_get("SERPAPI_API_KEY")
    assert serp is not None and serp.rotate_by is None and serp.state == "ok"
    assert default_rotate_by(changed, None, None) == changed + timedelta(days=180)
    assert default_rotate_by(None, None, None) is None


async def test_fix_text_names_item_page_and_value_free_command(store: StateStore) -> None:
    """@spec HLTH-23: fix text names the item, the provider page and a value-free command."""
    h = Harness(store, google=FakeCredentials(NOW + timedelta(hours=1)))
    fix = h.service.fix_text("SERPAPI_API_KEY")
    assert fix.item == "research-mcp/SERPAPI_API_KEY"
    assert fix.page == "https://serpapi.com/users/sign_up"
    assert fix.command == (
        'security add-generic-password -U -s research-mcp/SERPAPI_API_KEY -a "$USER" -w'
    )
    for name in VALUES:
        if name == "DAEMON_TOKEN":
            continue
        text = h.service.fix_text(name).text
        assert f"research-mcp/{name}" in text
        assert text.rstrip("`").endswith("-w")
        assert all(value not in text for value in VALUES.values())
    assert "https://github.com/settings/tokens" in h.service.fix_text("GITHUB_TOKEN").text


@pytest.mark.parametrize(
    ("google", "detail", "state", "reason"),
    [
        (None, None, "missing", None),
        (
            FakeCredentials(NOW, exceptions.RefreshError("invalid_grant")),
            None,
            "invalid",
            "refresh_refused",
        ),
        (
            FakeCredentials(NOW + timedelta(hours=1)),
            "SERVICE_DISABLED",
            "invalid",
            "SERVICE_DISABLED",
        ),
        (
            FakeCredentials(NOW + timedelta(hours=1)),
            "PERMISSION_DENIED",
            "invalid",
            "PERMISSION_DENIED",
        ),
    ],
)
async def test_google_signin_states_and_metadata_only(
    store: StateStore, google: Any, detail: str | None, state: str, reason: str | None
) -> None:
    """@spec HLTH-24: no sign-in is missing; a refused refresh, SERVICE_DISABLED and
    PERMISSION_DENIED are invalid with their reason; the fix is the gcloud login."""
    h = Harness(store, google=google)
    await h.service.sync()
    if detail is not None:
        await h.service.on_auth_result(GOOGLE_SIGNIN, detail, ok=False)
    row = await store.credential_get(GOOGLE_SIGNIN)
    assert row is not None
    assert (row.state, row.last_result) == (state, reason)
    assert row.service == "gcloud_adc"
    assert row.fingerprint is None and row.keychain_modified_at is None
    fix = h.service.fix_text(GOOGLE_SIGNIN)
    assert fix.command == "gcloud auth application-default login"
    assert fix.item is None
    assert ADC_TOKEN not in repr(row)


async def test_google_signin_account_stored_in_credentials_account(store: StateStore) -> None:
    """@spec HLTH-24: only the account email and token expiry are kept, and token renewal
    never raises expiring_soon."""
    creds = FakeCredentials(NOW + timedelta(minutes=2))
    h = Harness(store, google=creds)
    await h.service.sync()
    # Validation refreshes the token (free): it had under five minutes left.
    assert creds.refreshes >= 1
    row = await store.credential_get(GOOGLE_SIGNIN)
    assert row is not None
    assert row.account == ACCOUNT
    assert row.expires_at == NOW + timedelta(hours=1)
    assert row.state == "ok"
    assert not [e for e in h.events if e.kind == "credential_expiring"]
    # An expiry minutes away still is not expiring_soon: the token renews itself.
    await h.service.on_expiry_header(GOOGLE_SIGNIN, NOW + timedelta(minutes=1))
    assert h.service.evaluate(GOOGLE_SIGNIN).state == "ok"
    assert not h.events


async def test_credentials_store_metadata_only(store: StateStore, state_db: Database) -> None:
    """@spec HLTH-43: the credentials table and row hold HLTH-FR-20 metadata only; no
    column, field, log line or event carries a value."""
    h = Harness(
        store,
        modified={n: NOW - timedelta(days=200) for n in VALUES},
        google=FakeCredentials(NOW + timedelta(hours=1)),
    )
    await h.service.sync()
    await h.service.on_auth_result("GITHUB_TOKEN", "auth_failed", ok=False)
    await h.service.on_reload(["SERPAPI_API_KEY"])
    metadata = {
        "name", "service", "required_by", "fingerprint", "keychain_modified_at", "expires_at",
        "rotate_by", "last_validated_at", "last_result", "state", "last_used_at", "updated_at",
        "account",
    }  # fmt: skip
    assert set(CredentialRow.model_fields) == metadata
    path = state_db.path if hasattr(state_db, "path") else None
    rows = await store.credential_list()
    assert rows
    dumped = " ".join(repr(r) for r in rows) + " ".join(repr(e) for e in h.events)
    for value in [*VALUES.values(), ADC_TOKEN]:
        assert value not in dumped
    for row in rows:
        if row.fingerprint is not None:
            assert (
                row.fingerprint
                == Secret(SecretRef.parse(f"env:{row.name}"), VALUES[row.name]).fingerprint
            )
    if isinstance(path, Path):
        conn = sqlite3.connect(path)
        try:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(credentials)")}
        finally:
            conn.close()
        assert columns == metadata
    with pytest.raises(ValueError):
        CredentialRow(
            name="X", service="s", required_by="[]", state="ok", updated_at=NOW, value="v"
        )  # type: ignore[call-arg]


async def test_reload_records_new_fingerprint_and_probes(
    store: StateStore, caplog: pytest.LogCaptureFixture
) -> None:
    """@spec HLTH-43: a reload stores and logs the new fingerprint, never the value, clears
    the last result and probes the sources that use the credential."""
    caplog.set_level(logging.DEBUG)
    h = Harness(store, google=FakeCredentials(NOW + timedelta(hours=1)))
    await h.service.sync()
    await h.service.on_auth_result("SERPAPI_API_KEY", "auth_failed", ok=False)
    before = await store.credential_get("SERPAPI_API_KEY")
    assert before is not None and before.state == "invalid"
    rotated = "serp-test-key-rotated-0b1c"
    h.keychain.items["SERPAPI_API_KEY"] = rotated
    changed = h.cache.reload()
    assert changed == ["SERPAPI_API_KEY"]
    await h.service.on_reload(changed)
    after = await store.credential_get("SERPAPI_API_KEY")
    assert after is not None
    assert after.fingerprint != before.fingerprint
    assert after.last_result is None and after.state == "unknown_expiry"
    assert h.probed == [["serpapi"]]
    assert after.fingerprint is not None and after.fingerprint in caplog.text
    assert rotated not in caplog.text and VALUES["SERPAPI_API_KEY"] not in caplog.text


async def test_google_signin_sync_validates_by_refreshing(store: StateStore) -> None:
    """@spec HLTH-24: sync validates the sign-in by a token refresh, so a refused refresh
    shows as invalid even while the cache still holds the earlier token."""
    creds = FakeCredentials(NOW + timedelta(hours=1))
    h = Harness(store, google=creds)
    await h.service.sync()
    assert h.service.evaluate(GOOGLE_SIGNIN).state == "ok"
    creds.error = exceptions.RefreshError("invalid_grant")
    h.clock.advance(3600)
    await h.service.sync()
    row = await store.credential_get(GOOGLE_SIGNIN)
    assert row is not None and (row.state, row.last_result) == ("invalid", "refresh_refused")


async def test_concurrent_updates_are_not_lost(store: StateStore) -> None:
    """@spec HLTH-20: an authentication failure that arrives while sync awaits the
    Keychain is kept, and a stored row takes the registry's current required_by."""
    stale = CredentialRow(
        name="SERPAPI_API_KEY",
        service="research-mcp/SERPAPI_API_KEY",
        required_by='["gone"]',
        state="ok",
        updated_at=NOW - timedelta(days=1),
    )
    await store.credential_put(stale)
    h = Harness(store, google=FakeCredentials(NOW + timedelta(hours=1)))
    await asyncio.gather(
        h.service.sync(), h.service.on_auth_result("SERPAPI_API_KEY", "auth_failed", ok=False)
    )
    row = await store.credential_get("SERPAPI_API_KEY")
    assert row is not None
    assert (row.state, row.last_result) == ("invalid", "auth_failed")
    assert row.required_by == '["serpapi"]'


async def test_lock_seen_by_the_reload_keeps_the_episode(store: StateStore) -> None:
    """@spec HLTH-13: if the recovery reload finds the Keychain locked again, every
    credential stays keychain_locked and no second notification is sent."""
    h = Harness(store, google=FakeCredentials(NOW + timedelta(hours=1)))
    h.keychain.states["DAEMON_TOKEN"] = SecretState.LOCKED
    await h.service.sync()
    assert len(h.events) == 1
    reads = 0
    original = h.keychain.get

    def flaky(ref: SecretRef) -> tuple[SecretState, Secret | None]:
        # The direct read works; the reload right after finds the daemon token locked.
        nonlocal reads
        if ref.name == "DAEMON_TOKEN":
            reads += 1
            if reads > 1:
                return SecretState.LOCKED, None
            return original(ref)
        return original(ref)

    h.keychain.states.clear()
    h.keychain.get = flaky  # type: ignore[method-assign]
    h.clock.advance(3600)
    await h.service.sync()
    assert {r.state for r in await store.credential_list()} == {"keychain_locked"}
    assert len(h.events) == 1
