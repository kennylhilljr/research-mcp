"""Credential states, validation, fix text and the reload port (LLD-health-v3 5.7).

``CredentialService`` keeps one ``credentials`` row per name a source declares, plus the
Google sign-in. A row holds metadata only: fingerprint, Keychain modification date,
expiry, ``rotate_by``, the last validation result and the state (HLTH-FR-20; HLTH-43).
No value passes through this module: fingerprints come from ``Secret.fingerprint`` and
dates from ``SecretProvider.metadata``, which never reads a value (SEC-3).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import anyio

from research_mcp.core.models import Clock, ProbeResult
from research_mcp.platform.secrets import SecretCache, SecretProvider, SecretRef, SecretState
from research_mcp.platform.stores import CredentialRow, StateStore
from research_mcp.services.health_eval import (
    QUOTA_LOW_PCT,
    CredentialState,
    CredentialStateView,
    HealthEvent,
)
from research_mcp.settings import Settings
from research_mcp.sources.base import SourceSpec
from research_mcp.sources.registry import RegisteredSource, SourceRegistry

_log = logging.getLogger(__name__)

GOOGLE_SIGNIN = "GOOGLE_SIGNIN"
GCLOUD_ADC_SERVICE = "gcloud_adc"
DAEMON_TOKEN = "DAEMON_TOKEN"  # noqa: S105 - the Keychain item name, not a value
ROTATE_AFTER = timedelta(days=180)
EXPIRING_DAYS = 14
CRITICAL_DAYS = 3
MILESTONES = (1, 3, 7, 14)
METERED_PROBE_INTERVAL = timedelta(hours=24)
DIRECT_READ_INTERVAL = timedelta(hours=1)
URGENT_IF_USED_WITHIN = timedelta(hours=1)
# Codes that mean the provider refused the credential (LLD-health-v3 5.7).
INVALID_CODES = frozenset(
    {"auth_failed", "API_KEY_INVALID", "SERVICE_DISABLED", "PERMISSION_DENIED", "invalid_grant"}
)
REFRESH_REFUSED = "refresh_refused"
ADC_LOGIN = "gcloud auth application-default login"
UI_PATH = "/ui/credentials"

Validation = Literal["free", "metered", "none"]
Severity = Literal["info", "warning", "critical"]


@dataclass(frozen=True)
class FixText:
    """What the owner does to fix a credential; it never holds a value (HLTH-FR-24)."""

    name: str
    item: str | None
    page: str | None
    command: str
    engine: str | None = None

    @property
    def text(self) -> str:
        parts = []
        if self.item is not None:
            parts.append(f"Keychain item `{self.item}`.")
        if self.page:
            parts.append(f"Provider page: {self.page}")
        if self.engine:
            parts.append(f"Grant the account search access on the engine {self.engine}.")
        parts.append(f"Run: `{self.command}`")
        return " ".join(parts)


@dataclass(frozen=True)
class CredentialFacts:
    """The inputs of ``derive_state``; dates are UTC. ``quota`` holds the quota text of
    each source that uses the credential (``<left>/<limit>`` or ``<left>``)."""

    name: str
    secret_state: SecretState
    last_result: str | None
    expires_at: datetime | None
    rotate_by: datetime | None
    quota: Sequence[str]
    now: datetime


def quota_pct(text: str | None) -> float | None:
    """Percent left from ``<left>/<limit>``; ``<left>`` alone is 0% only at zero
    [assumption: with no limit the share is unknown, but nothing left is below 10%].

    Brave sends one number per window (``1, 2000``: per second, per month); the last,
    the longest window, is the period allowance [assumption]."""
    if not text:
        return None
    left, sep, limit = text.strip().partition("/")
    left, limit = left.rsplit(",", 1)[-1], limit.rsplit(",", 1)[-1]
    try:
        left_n = int(left)
        if not sep:
            return 0.0 if left_n <= 0 else None
        limit_n = int(limit)
    except ValueError:
        return None
    return None if limit_n <= 0 else max(0.0, 100.0 * left_n / limit_n)


def days_left(expiry: datetime, now: datetime) -> int:
    return max(0, math.ceil((expiry - now) / timedelta(days=1)))


def milestone(days: int) -> int | None:
    """The smallest of 14, 7, 3, 1 at least ``days``; None beyond 14 days (5.7)."""
    return next((m for m in MILESTONES if m >= days), None)


# @spec HLTH-20, HLTH-24
def derive_state(facts: CredentialFacts) -> CredentialStateView:
    """The credential state table of LLD-health-v3 5.7, most severe first.

    The Google sign-in renews its own token, so its stored expiry never gives
    ``expiring_soon`` and the missing provider expiry never gives ``unknown_expiry``.
    A Keychain read that fails with ``error`` reads as ``missing`` [assumption: the value
    cannot be used and the fix, storing the item again, is the same].
    """
    name, state = facts.name, facts.secret_state
    google = name == GOOGLE_SIGNIN
    if state is SecretState.LOCKED:
        return CredentialStateView(name, "keychain_locked")
    if state in (SecretState.MISSING, SecretState.ERROR):
        return CredentialStateView(name, "missing")
    if state is SecretState.INVALID or facts.last_result in INVALID_CODES:
        return CredentialStateView(name, "invalid")
    expiry = None if google else (facts.expires_at or facts.rotate_by)
    if expiry is not None and (left := days_left(expiry, facts.now)) <= EXPIRING_DAYS:
        return CredentialStateView(name, "expiring_soon", left)
    pcts = [p for p in (quota_pct(q) for q in facts.quota) if p is not None]
    if pcts and min(pcts) < QUOTA_LOW_PCT:
        return CredentialStateView(name, "quota_low")
    if not google and facts.expires_at is None:
        rotate_left = None if facts.rotate_by is None else days_left(facts.rotate_by, facts.now)
        return CredentialStateView(name, "unknown_expiry", rotate_left)
    return CredentialStateView(name, "ok", None if expiry is None else days_left(expiry, facts.now))


# @spec HLTH-22
def default_rotate_by(
    modified_at: datetime | None, expires_at: datetime | None, override: datetime | None
) -> datetime | None:
    """``credentials.<NAME>.rotate_by`` if set, else 180 days after the Keychain change for
    a key with no provider expiry (HLTH-FR-22)."""
    if override is not None:
        return override
    if expires_at is not None or modified_at is None:
        return None
    return modified_at + ROTATE_AFTER


def validation_kind(spec: SourceSpec) -> Validation:
    """How a source validates its credential: free (account or metadata endpoint, rate-limit
    endpoint, header), metered (a billed probe), or none (LLD-health-v3 5.7)."""
    if spec.auth is None or spec.auth.validation == "none":
        return "none"
    return "metered" if spec.probe.cost == "metered" else "free"


# @spec HLTH-25
def metered_probe_due(spec: SourceSpec, last_probe_at: datetime | None, now: datetime) -> bool:
    """A metered probe (Brave, Programmable Search) runs at most once per 24 hours; a free
    method runs at its cadence (HLTH-INV-4)."""
    if validation_kind(spec) != "metered" or last_probe_at is None:
        return True
    return now - last_probe_at >= METERED_PROBE_INTERVAL


def github_rate_limit_quota(payload: Any) -> str | None:
    """``<left>/<limit>`` from a ``GET /rate_limit`` reply (``resources.core``), or None."""
    try:
        core = payload["resources"]["core"]
        left, limit = core["remaining"], core["limit"]
    except (KeyError, TypeError):
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (left, limit)):
        return None
    return f"{left}/{limit}"


def parse_expiry_header(text: str | None) -> datetime | None:
    """``CallRecord.cred_expires_at`` as a UTC time: GitHub writes
    ``2026-11-09 12:00:00 UTC`` (sometimes with an offset); ISO 8601 is also read."""
    if not text or not text.strip():
        return None
    value = text.strip().removesuffix(" UTC").replace("Z", "+00:00")
    for parse in (
        datetime.fromisoformat,
        lambda v: datetime.strptime(v, "%Y-%m-%d %H:%M:%S %z"),
    ):
        try:
            when = parse(value)
        except ValueError:
            continue
        return when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)
    return None


def _compact(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _engine_name(instance: object) -> str | None:
    """The Vertex engine resource the sign-in needs access to, from the instance settings.

    The sources LLD gives the instance no console URL, and a console link needs a query
    (``?project=``), which fix text must not carry (LLD-health-v3 5.7); the resource name
    tells the owner which engine to grant [assumption]."""
    parts = [getattr(instance, k, None) for k in ("project", "location", "engine_id")]
    if not all(isinstance(p, str) and p for p in parts):
        return None
    project, location, engine = parts
    return (
        f"projects/{project}/locations/{location}/collections/default_collection/engines/{engine}"
    )


def _ref(name: str) -> SecretRef:
    if name == GOOGLE_SIGNIN:
        return SecretRef("gcloud_adc", name, "")
    return SecretRef("keychain", name, f"research-mcp/{name}")


class CredentialService:
    """One row per credential; states, validation results, events and fix text."""

    def __init__(
        self,
        store: StateStore,
        secrets: SecretCache,
        provider: SecretProvider,
        registry: SourceRegistry,
        clock: Clock,
        settings: Settings,
        reload: Callable[[], Awaitable[list[str]]],
        emit: Callable[[HealthEvent], Awaitable[None]],
        run_probes: Callable[[list[str]], Awaitable[None]],
    ) -> None:
        self._store, self._secrets, self._provider = store, secrets, provider
        self._registry, self._clock, self._settings = registry, clock, settings
        self._reload, self._emit, self._run_probes = reload, emit, run_probes
        self._users: dict[str, list[RegisteredSource]] = {GOOGLE_SIGNIN: []}
        for source in registry.all():
            for name in source.spec.auth.secrets if source.spec.auth else ():
                self._users.setdefault(name, []).append(source)
        self._rows: dict[str, CredentialRow] = {}
        self._quota: dict[str, str] = {}
        self._emitted: set[str] = set()
        self._locked_since: datetime | None = None
        self._direct_read_at: datetime | None = None
        self._adc_state: SecretState | None = None
        # Every mutation holds this, so no awaited provider call or store write lets
        # another update be overwritten by a stale row.
        self._mutex = anyio.Lock()
        self._loaded = False

    @property
    def names(self) -> list[str]:
        return sorted(self._users)

    def sources_for(self, name: str) -> list[str]:
        return [s.spec.id for s in self._users.get(name, [])]

    def enabled_sources_for(self, name: str) -> list[str]:
        """The enabled sources that use ``name``; a credential raises events only for
        these (7, feature flags)."""
        return [s.spec.id for s in self._enabled_users(name)]

    def row(self, name: str) -> CredentialRow | None:
        return self._rows.get(name)

    async def _load(self) -> None:
        if self._loaded:
            return
        self._rows = {
            r.name: r for r in await self._store.credential_list() if r.name in self._users
        }
        for health in await self._store.source_health_list():
            if health.quota_remaining:
                self._quota.setdefault(health.source, health.quota_remaining)
        locked = [r.updated_at for r in self._rows.values() if r.state == "keychain_locked"]
        if locked and len(locked) == len(self._users):
            self._locked_since = min(locked)  # the same episode after a restart: same key
        self._loaded = True

    # @spec HLTH-13
    async def sync(self) -> None:
        """Job ``credential_sync``: re-read metadata, derive every state, emit changes.

        A locked Keychain gives every credential ``keychain_locked`` and one event for the
        episode; no per-credential event is raised while it holds. On recovery the cache is
        reloaded so the daemon has the values again (LLD-health-v3 5.7).
        """
        async with self._mutex:
            await self._load()
            now = self._clock.now()
            locked, recovered = await self._keychain_locked(now)
            if locked:
                await self._mark_locked(now)
                return
        if recovered:
            # Outside the lock: the app's reload callback calls ``on_reload``, which takes it.
            await self._reload()
        async with self._mutex:
            if recovered and self._cache_locked():
                await self._mark_locked(now)
                return
            self._locked_since = None
            for name in self.names:
                await self._refresh(name, now)

    def _cache_locked(self) -> bool:
        names = [n for n in self._users if n != GOOGLE_SIGNIN] + [DAEMON_TOKEN]
        return any(self._secrets.state(n) is SecretState.LOCKED for n in names)

    async def _keychain_locked(self, now: datetime) -> tuple[bool, bool]:
        """``(locked, recovered)`` from one direct read of ``DAEMON_TOKEN`` an hour (every
        sync while locked) and the cache states for the rest. ``recovered`` means the
        direct read works again after a lock, so the cache must be reloaded to give the
        daemon its values (LLD-health-v3 5.7)."""
        cached = self._cache_locked()
        due = self._direct_read_at is None or now - self._direct_read_at >= DIRECT_READ_INTERVAL
        if not (due or cached or self._locked_since is not None):
            return False, False
        self._direct_read_at = now
        token_ref = SecretRef.parse(self._settings.server.token)
        state, _ = await anyio.to_thread.run_sync(self._provider.get, token_ref)
        if state is SecretState.LOCKED:
            return True, False
        return False, cached or self._locked_since is not None

    async def _mark_locked(self, now: datetime) -> None:
        since = self._locked_since or now
        for name in self.names:
            await self._put(name, self._base(name, now), "keychain_locked", since)
        self._locked_since = since
        # Once per process; after a restart the same episode keeps its key, so
        # ``NotifyService`` stores and sends it at most once (HLTH-30).
        await self._send(
            HealthEvent(
                kind="keychain_locked",
                subject="The Keychain is locked",
                severity="critical",
                ui_path=UI_PATH,
                dedupe_key=f"keychain_locked:{_compact(since)}",
                body="No credential can be read. Unlock the login Keychain.",
            )
        )

    def _base(self, name: str, now: datetime) -> CredentialRow:
        required_by = json.dumps(self.sources_for(name))
        row = self._rows.get(name)
        if row is not None:
            # The registry's current map wins over a row stored before a settings change.
            return row.model_copy(update={"required_by": required_by})
        return CredentialRow(
            name=name,
            service=GCLOUD_ADC_SERVICE if name == GOOGLE_SIGNIN else f"research-mcp/{name}",
            required_by=required_by,
            state="missing",
            updated_at=now,
        )

    async def _refresh(self, name: str, now: datetime, **extra: Any) -> None:
        fields: dict[str, Any]
        if name == GOOGLE_SIGNIN:
            # Validated by refreshing the token (free); the token itself is dropped here.
            self._adc_state, _ = await anyio.to_thread.run_sync(self._provider.get, _ref(name))
            meta = await anyio.to_thread.run_sync(self._provider.metadata, _ref(name))
            # Account email and token expiry only: no token and no token fingerprint, which
            # changes at every renewal (HLTH-INV-5).
            fields = {
                "account": None if meta is None else meta.account,
                "expires_at": None if meta is None else meta.expires_at,
            }
            if self._adc_state is SecretState.INVALID:
                fields["last_result"] = REFRESH_REFUSED
            elif self._base(name, now).last_result == REFRESH_REFUSED:
                fields["last_result"] = None
        else:
            meta = await anyio.to_thread.run_sync(self._provider.metadata, _ref(name))
            secret = self._secrets.get(name)
            fields = {
                "fingerprint": None if secret is None else secret.fingerprint,
                "keychain_modified_at": None if meta is None else meta.modified_at,
            }
        # The row is read after the provider calls, so it is the latest one.
        row = self._base(name, now).model_copy(update={**extra, **fields})
        await self._settle(row, now)

    def _override(self, name: str) -> datetime | None:
        cfg = self._settings.credentials.get(name)
        return None if cfg is None else cfg.rotate_by

    def _secret_state(self, name: str) -> SecretState:
        if name == GOOGLE_SIGNIN and self._adc_state is not None:
            return self._adc_state
        return self._secrets.state(name)

    def _facts(self, row: CredentialRow, now: datetime) -> CredentialFacts:
        quota = [q for s in self.sources_for(row.name) if (q := self._quota.get(s))]
        return CredentialFacts(
            row.name,
            self._secret_state(row.name),
            row.last_result,
            row.expires_at,
            row.rotate_by,
            quota,
            now,
        )

    async def _settle(self, row: CredentialRow, now: datetime) -> None:
        """Recompute ``rotate_by`` and the state, store the row, emit what changed."""
        if row.name != GOOGLE_SIGNIN:
            rotate = default_rotate_by(
                row.keychain_modified_at, row.expires_at, self._override(row.name)
            )
            row = row.model_copy(update={"rotate_by": rotate})
        if self._locked_since is not None:
            await self._put(row.name, row, "keychain_locked", self._locked_since)
            return
        view = derive_state(self._facts(row, now))
        previous = self._rows.get(row.name)
        changed = previous is None or previous.state != view.state
        since = now if changed else row.updated_at
        stored = await self._put(row.name, row, view.state, since)
        await self._events(stored, view, changed)

    # @spec HLTH-43
    async def _put(
        self, name: str, row: CredentialRow, state: CredentialState, since: datetime
    ) -> CredentialRow:
        """Store one row; ``CredentialRow`` refuses any field beyond the metadata."""
        updated = row.model_copy(update={"state": state, "updated_at": since})
        if self._rows.get(name) != updated:
            await self._store.credential_put(updated)
        self._rows[name] = updated
        return updated

    def _enabled_users(self, name: str) -> list[RegisteredSource]:
        def on(s: RegisteredSource) -> bool:
            flag = s.settings.enabled
            return s.spec.enabled_by_default if flag is None else flag

        return [s for s in self._users.get(name, []) if on(s)]

    async def _events(self, row: CredentialRow, view: CredentialStateView, changed: bool) -> None:
        name = row.name
        if not self._enabled_users(name):
            return  # a credential no enabled source uses raises nothing (7, feature flags)
        since = _compact(row.updated_at)
        fix = self.fix_text(name)
        if view.state == "invalid" and changed:
            used = row.last_used_at
            urgent = used is not None and self._clock.now() - used <= URGENT_IF_USED_WITHIN
            reason = row.last_result or "invalid"
            await self._send(
                HealthEvent(
                    "credential_invalid",
                    f"Credential {name} is invalid ({reason})",
                    "critical",
                    UI_PATH,
                    f"credential_invalid:{name}:{since}",
                    body=fix.text,
                    urgent=urgent,
                )
            )
        elif view.state == "expiring_soon" and view.days_left is not None:
            mark = milestone(view.days_left)
            expiry = row.expires_at or row.rotate_by
            if mark is None or expiry is None:
                return
            severity: Severity = "critical" if view.days_left <= CRITICAL_DAYS else "warning"
            await self._send(
                HealthEvent(
                    "credential_expiring",
                    f"Credential {name} expires in {view.days_left} days",
                    severity,
                    UI_PATH,
                    f"credential_expiring:{name}:{expiry.date().isoformat()}:{mark}",
                    body=fix.text,
                )
            )
        elif view.state == "quota_low" and changed:
            for source in self.enabled_sources_for(name):
                pct = quota_pct(self._quota.get(source))
                if pct is None or pct >= QUOTA_LOW_PCT:
                    continue
                await self._send(
                    HealthEvent(
                        "quota_low",
                        f"Quota of {source} is at {pct:.0f}%",
                        "warning",
                        f"/ui/sources/{source}",
                        f"quota_low:{source}:{since}",
                    )
                )

    async def _send(self, event: HealthEvent) -> None:
        if event.dedupe_key in self._emitted:
            return
        self._emitted.add(event.dedupe_key)
        await self._emit(event)

    async def _change(self, name: str, **fields: Any) -> None:
        if name not in self._users:
            return
        await self._load()
        now = self._clock.now()
        await self._settle(self._base(name, now).model_copy(update=fields), now)

    async def on_reload(self, changed: list[str]) -> None:
        """The port ``credentials_changed``: store the new fingerprints, clear the last
        result and probe the sources that use them (LLD-health-v3 5.7; HLTH-FR-23)."""
        names = [n for n in changed if n in self._users]
        async with self._mutex:
            await self._load()
            now = self._clock.now()
            for name in names:
                await self._refresh(name, now, last_result=None)
                fingerprint = self._rows[name].fingerprint
                _log.info("credential reloaded", extra={"credential": name, "fp": fingerprint})
        # Outside the lock: the probes report back through on_probe and on_auth_result.
        sources = sorted({s for n in names for s in self.sources_for(n)})
        if sources:
            await self._run_probes(sources)

    # @spec HLTH-21
    async def on_expiry_header(self, name: str, expires_at: datetime) -> None:
        """A provider expiry, for example GitHub's token expiration header on any call."""
        async with self._mutex:
            await self._expiry(name, expires_at)

    async def _expiry(self, name: str, expires_at: datetime) -> None:
        await self._change(name, expires_at=expires_at.astimezone(UTC))

    # @spec HLTH-33
    async def on_auth_result(self, name: str, detail_code: str | None, ok: bool) -> None:
        """A probe or call with the credential: success validates it, an authentication
        failure makes it ``invalid`` with the code kept; other failures say nothing.
        It does not record use; ``on_used`` does (LLD-health-v3 5.3)."""
        async with self._mutex:
            await self._auth(name, detail_code, ok)

    async def _auth(self, name: str, detail_code: str | None, ok: bool) -> None:
        # Never touches last_used_at: a probe is not use (HLTH-FR-33), and a real call
        # has already set it through on_used, which HealthService._apply_calls calls
        # first (LLD-health-v3 5.3).
        if ok:
            await self._change(name, last_validated_at=self._clock.now(), last_result="ok")
        elif detail_code in INVALID_CODES:
            await self._change(name, last_result=detail_code)

    # @spec HLTH-1, HLTH-33
    async def on_used(self, name: str, at: datetime) -> None:
        """A real call attached the credential, whatever its outcome (429, timeout, 5xx
        included): ``last_used_at`` follows it and never moves back (LLD-health-v3 5.3).

        A credential the cache holds no value for was not attached, so it is not marked
        (an optional key that is not set, for example)."""
        if self._secrets.get(name) is None:
            return
        async with self._mutex:
            await self._load()
            row = self._rows.get(name)
            if row is not None and row.last_used_at is not None and row.last_used_at >= at:
                return
            await self._change(name, last_used_at=at.astimezone(UTC))

    # @spec HLTH-21, HLTH-25
    async def on_quota(self, source: str, remaining: str | None) -> None:
        """A quota reading (GitHub ``/rate_limit``, the SerpAPI account endpoint, Brave's
        rate-limit headers); the source's ``quota_remaining`` follows it."""
        async with self._mutex:
            await self._quota_reading(source, remaining)

    async def _quota_reading(self, source: str, remaining: str | None) -> None:
        if not remaining:
            return
        await self._load()
        self._quota[source] = remaining
        health = await self._store.source_health_get(source)
        if health is not None and health.quota_remaining != remaining:
            await self._store.source_health_put(
                health.model_copy(update={"quota_remaining": remaining})
            )
        for name, users in self._users.items():
            if any(s.spec.id == source for s in users):
                await self._change(name)

    # @spec HLTH-25, HLTH-33
    async def on_probe(self, source: str, result: ProbeResult) -> None:
        """Apply a source probe to the credentials it attaches: validity, expiry, quota.

        Free methods (SerpAPI ``account.json``, the Vertex engine metadata, GitHub
        ``/rate_limit``) arrive here like any probe; no billed query is spent for them."""
        registered = self._registry.get(source)
        if registered is None or registered.spec.auth is None:
            return
        async with self._mutex:
            await self._quota_reading(source, result.quota_remaining)
            for name in registered.spec.auth.secrets:
                if result.credential_expires_at is not None:
                    await self._expiry(name, result.credential_expires_at)
                await self._auth(name, result.detail_code, result.ok)

    def evaluate(self, name: str) -> CredentialStateView:
        """The stored state with its day count, for ``EvalInputs.required_credentials``."""
        row = self._rows.get(name)
        if row is None:
            return CredentialStateView(name, "missing")
        if row.state == "keychain_locked":
            return CredentialStateView(name, "keychain_locked")
        return derive_state(self._facts(row, self._clock.now()))

    def views(self, names: Iterable[str]) -> Mapping[str, CredentialStateView]:
        return {name: self.evaluate(name) for name in names}

    # @spec HLTH-23, HLTH-24
    def fix_text(self, name: str) -> FixText:
        """The Keychain item, the provider key page and a ``security`` command with no
        value; for the Google sign-in, the ``gcloud`` login and, for a permission problem,
        the engine the account needs access to."""
        users = self._users.get(name, [])
        page = next((s.spec.auth.signup_url for s in users if s.spec.auth), None)
        if name == GOOGLE_SIGNIN:
            row = self._rows.get(name)
            engines = None
            if row is not None and row.last_result == "PERMISSION_DENIED":
                engines = ", ".join(e for s in users if (e := _engine_name(s.instance))) or None
            return FixText(name, None, page, ADC_LOGIN, engines)
        item = f"research-mcp/{name}"
        command = f'security add-generic-password -U -s {item} -a "$USER" -w'
        return FixText(name, item, page, command)
