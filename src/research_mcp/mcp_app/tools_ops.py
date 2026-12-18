"""The ops surface: the ``ops_status`` tool and the status shapes behind it (LLD-health-v3
2.1, 2.2, 5.10; the health status contract v1).

``StatusService`` builds ``StatusReport`` (``/api/status``) and ``OpsSummary``
(``ops_status`` and ``research://status``) from the same data: the registry, the health,
credential and notify services, and ``state.db``. Neither calls an upstream or the
Keychain. ``StatusReport`` carries credential metadata and fingerprints; ``OpsSummary``
carries no secret and no fingerprint (HLTH-42). Both leave the process through a
redaction: ``@tool_boundary`` for the tool, the response path for ``/api/status`` and the
resource function for ``research://status``.

[inferred] The contract places ``status_report()`` and ``ops_summary()`` on
``HealthService``; the health unit (M1-25) did not add them and ``services/health.py`` is
outside M1-28's scope, so they live here, next to their only callers.

This module does not use postponed annotations: the SDK reads the tool signature through
``@tool_boundary``'s wrapper and resolves it in its own globals.
"""

import json
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from research_mcp.core.envelope import ToolResult
from research_mcp.core.models import Clock
from research_mcp.mcp_app.server import Services, tool_boundary
from research_mcp.platform.jobs import JobService
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import SecretCache
from research_mcp.platform.stores import NotificationRow, SourceHealthRow, StateStore
from research_mcp.services.credentials import GOOGLE_SIGNIN, CredentialService
from research_mcp.services.health import HealthService, SourceDetail
from research_mcp.services.notify import NotifyService
from research_mcp.settings import Settings
from research_mcp.sources.registry import SourceRegistry
from research_mcp.version import __version__

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

LOCAL_PREFIX = "local_"
MAX_NOTIFICATIONS = 20
MAX_ATTENTION = 20
FAILED_JOBS_WINDOW = timedelta(hours=24)  # contract assumption: `failed` counts 24 hours
_SOURCE_FINE = frozenset({"ok", "disabled", "unconfigured"})
_CREDENTIAL_FINE = frozenset({"ok", "unknown_expiry"})
_QUOTA_STATES = frozenset({"quota_low", "budget_exhausted"})
_ARCHIVE_STATES = {"ok": "ok", "degraded": "fallback", "down": "unavailable"}


class _Shape(BaseModel):
    model_config = ConfigDict(frozen=True, defer_build=True)


class ReadyChecks(_Shape):
    """The three checks of ``/readyz`` (LLD-health-v3 5.10)."""

    stores: bool
    scheduler: bool
    keychain: bool


class SourceStatus(_Shape):
    """``SourceDetail`` of the contract (HLTH-FR-11)."""

    id: str
    title: str
    group: str
    state: str
    until: datetime | None = None
    reset_at: datetime | None = None
    days: int | None = None
    reason: str | None = None
    fix_hint: str | None = None
    last_probe_at: datetime | None = None
    last_probe_ok: bool | None = None
    calls_24h: int = 0
    error_rate: float = 0.0
    p50_ms: int | None = None
    p95_ms: int | None = None
    last_error: dict[str, Any] | None = None
    quota: dict[str, str | None] | None = None
    budget: dict[str, Any] | None = None
    credentials: list[dict[str, str]] = Field(default_factory=list)


class LocalTargetDetail(_Shape):
    id: str
    state: str
    reason: str | None = None
    fix_hint: str | None = None
    last_probe_at: datetime | None = None


class CredentialFix(_Shape):
    keychain_item: str | None
    key_page: str | None
    command: str
    console_url: str | None = None


class CredentialDetail(_Shape):
    """Metadata only: no field can hold a value (HLTH-FR-20)."""

    name: str
    service: str
    required_by: list[str]
    state: str
    days: int | None = None
    fingerprint: str | None = None
    keychain_modified_at: datetime | None = None
    expires_at: datetime | None = None
    rotate_by: datetime | None = None
    last_validated_at: datetime | None = None
    last_used_at: datetime | None = None
    last_result: str | None = None
    account: str | None = None
    fix: CredentialFix


class QuotaDetail(_Shape):
    source: str
    remaining: str | None = None
    limit: str | None = None
    reset: str | None = None
    calls_today: int | None = None
    budget_cap: int | None = None


class JobCounts(_Shape):
    pending: int = 0
    running: int = 0
    failed: int = 0


class CacheStats(_Shape):
    """Filled by the cache component (M2); null until then."""

    documents: int | None = None
    files_bytes: int | None = None
    index_bytes: int | None = None


class ArchiveStatus(_Shape):
    target: str
    state: Literal["ok", "fallback", "unavailable", "unknown"]


class NotificationItem(_Shape):
    notification_id: str
    ts: datetime
    kind: str
    severity: str
    subject: str
    body: str
    ui_path: str | None = None
    acknowledged_at: datetime | None = None
    snoozed_until: datetime | None = None


class StatusReport(_Shape):
    """``GET /api/status`` (contract v1)."""

    generated_at: datetime
    version: str
    ready: ReadyChecks
    sources: list[SourceStatus]
    local_targets: list[LocalTargetDetail]
    credentials: list[CredentialDetail]
    quotas: list[QuotaDetail]
    jobs: JobCounts
    cache: CacheStats
    disk: dict[str, Any] | None = None
    archive: ArchiveStatus
    notifications: list[NotificationItem]
    banner: list[NotificationItem]


class AttentionItem(_Shape):
    kind: Literal["source", "local_target", "credential"]
    subject: str
    state: str
    since: datetime | None = None
    fix_hint: str | None = None


class QuotaLow(_Shape):
    source: str
    remaining: str | None = None
    limit: str | None = None
    reset: str | None = None


class OpsSummary(_Shape):
    """``ops_status`` and ``research://status``: no secret and no fingerprint (HLTH-42)."""

    generated_at: datetime
    version: str
    ready: bool
    source_counts: dict[str, int]
    attention: list[AttentionItem]
    credential_counts: dict[str, int]
    quotas_low: list[QuotaLow]
    unacknowledged: int


@dataclass(frozen=True)
class _Snapshot:
    """What both shapes are built from, read once per request."""

    now: datetime
    ready: ReadyChecks
    sources: list[SourceStatus]
    rows: dict[str, SourceHealthRow]
    credentials: list[CredentialDetail]
    notifications: list[NotificationRow]


def _item(row: NotificationRow) -> NotificationItem:
    return NotificationItem.model_validate(row.model_dump())


def _dismissed(row: NotificationRow, now: datetime) -> bool:
    snoozed = row.snoozed_until is not None and row.snoozed_until > now
    return row.acknowledged_at is not None or snoozed


class StatusService:
    """Builds ``StatusReport`` and ``OpsSummary`` (LLD-health-v3 5.10)."""

    def __init__(
        self,
        *,
        settings: Settings,
        registry: SourceRegistry,
        health: HealthService,
        credentials: CredentialService,
        notify: NotifyService,
        state: StateStore,
        jobs: JobService,
        ready: Callable[[], Awaitable[ReadyChecks]],
        clock: Clock,
        secrets: SecretCache | None = None,
    ) -> None:
        self._settings, self._registry = settings, registry
        self._health, self._credentials, self._notify = health, credentials, notify
        self._state, self._jobs, self._ready, self._clock = state, jobs, ready, clock
        self._secrets = secrets

    async def _snapshot(self) -> _Snapshot:
        sources = [
            SourceStatus.model_validate(_detail_dict(await self._health.detail(s.spec.id)))
            for s in self._registry.all()
        ]
        rows = {r.source: r for r in await self._state.source_health_list()}
        return _Snapshot(
            now=self._clock.now(),
            ready=await self._ready(),
            sources=sources,
            rows=rows,
            credentials=[self._credential(name) for name in self._credentials.names],
            notifications=await self._state.notification_list(),
        )

    def _credential(self, name: str) -> CredentialDetail:
        row = self._credentials.row(name)
        view = self._credentials.evaluate(name)
        fix = self._credentials.fix_text(name)
        service = "gcloud_adc" if name == GOOGLE_SIGNIN else f"research-mcp/{name}"
        return CredentialDetail(
            name=name,
            service=row.service if row is not None else service,
            required_by=self._credentials.sources_for(name),
            state=view.state,
            days=view.days_left,
            fingerprint=None if row is None else row.fingerprint,
            keychain_modified_at=None if row is None else row.keychain_modified_at,
            expires_at=None if row is None else row.expires_at,
            rotate_by=None if row is None else row.rotate_by,
            last_validated_at=None if row is None else row.last_validated_at,
            last_used_at=None if row is None else row.last_used_at,
            last_result=None if row is None else row.last_result,
            account=None if row is None else row.account,
            fix=CredentialFix(keychain_item=fix.item, key_page=fix.page, command=fix.command),
        )

    def _needed(self, credential: CredentialDetail) -> bool:
        """A credential is the owner's concern when an enabled source uses it; a missing one
        only when an enabled source requires it. [assumption] The contract lists every
        credential not ``ok`` or ``unknown_expiry`` in ``attention``; optional keys of
        disabled sources would fill its 20 slots, so ``attention`` keeps the needed ones and
        ``credential_counts`` still counts all."""
        for source in credential.required_by:
            registered = self._registry.get(source)
            [view] = self._registry.view(source)
            if registered is None or not view.enabled:
                continue
            auth = registered.spec.auth
            if credential.state != "missing" or (auth is not None and auth.required):
                return True
        return False

    async def status_report(self) -> StatusReport:
        snap = await self._snapshot()
        local = [
            LocalTargetDetail(
                id=row.source.removeprefix(LOCAL_PREFIX),
                state=row.state,
                reason=row.reason,
                fix_hint=row.fix_hint,
                last_probe_at=row.last_probe_at,
            )
            for source, row in sorted(snap.rows.items())
            if source.startswith(LOCAL_PREFIX)
        ]
        archive_row = snap.rows.get(f"{LOCAL_PREFIX}archive")
        archive_state = _ARCHIVE_STATES.get(archive_row.state if archive_row else "", "unknown")
        newest = snap.notifications[::-1][:MAX_NOTIFICATIONS]
        return StatusReport(
            generated_at=snap.now,
            version=__version__,
            ready=snap.ready,
            sources=snap.sources,
            local_targets=local,
            credentials=snap.credentials,
            quotas=[q for s in snap.sources if (q := _quota(s)) is not None],
            jobs=await self._job_counts(snap.now),
            cache=CacheStats(),
            disk=None,
            archive=ArchiveStatus(target=self._settings.archive.target, state=archive_state),  # type: ignore[arg-type]
            notifications=[_item(r) for r in newest],
            banner=[_item(r) for r in await self._notify.banners()],
        )

    # @spec HLTH-42
    async def ops_summary(self) -> OpsSummary:
        snap = await self._snapshot()
        attention: list[AttentionItem] = []
        for source in snap.sources:
            if source.state not in _SOURCE_FINE:
                row = snap.rows.get(source.id)
                attention.append(
                    AttentionItem(
                        kind="source",
                        subject=source.id,
                        state=source.state,
                        since=None if row is None else row.updated_at,
                        fix_hint=source.fix_hint,
                    )
                )
        for name, row in sorted(snap.rows.items()):
            if name.startswith(LOCAL_PREFIX) and row.state not in _SOURCE_FINE:
                attention.append(
                    AttentionItem(
                        kind="local_target",
                        subject=name.removeprefix(LOCAL_PREFIX),
                        state=row.state,
                        since=row.updated_at,
                        fix_hint=row.fix_hint,
                    )
                )
        for cred in snap.credentials:
            if cred.state not in _CREDENTIAL_FINE and self._needed(cred):
                stored = self._credentials.row(cred.name)
                attention.append(
                    AttentionItem(
                        kind="credential",
                        subject=cred.name,
                        state=cred.state,
                        since=None if stored is None else stored.updated_at,
                        fix_hint=self._credentials.fix_text(cred.name).text,
                    )
                )
        return OpsSummary(
            generated_at=snap.now,
            version=__version__,
            ready=all(snap.ready.model_dump().values()),
            source_counts=_counts(s.state for s in snap.sources),
            attention=attention[:MAX_ATTENTION],
            credential_counts=_counts(c.state for c in snap.credentials),
            quotas_low=[
                QuotaLow(source=q.source, remaining=q.remaining, limit=q.limit, reset=q.reset)
                for s in snap.sources
                if s.state in _QUOTA_STATES and (q := _quota(s, always=True)) is not None
            ],
            unacknowledged=sum(not _dismissed(r, snap.now) for r in snap.notifications),
        )

    async def _job_counts(self, now: datetime) -> JobCounts:
        jobs = await self._jobs.list()
        since = now - FAILED_JOBS_WINDOW
        return JobCounts(
            pending=sum(j.state == "pending" for j in jobs),
            running=sum(j.state == "running" for j in jobs),
            failed=sum(j.state == "failed" and j.updated_at >= since for j in jobs),
        )


def redacted_json(shape: BaseModel, redactor: Redactor) -> str:
    """``shape`` as JSON text with every string value redacted. The keys stay as they are:
    redacting the serialized text would let a secret pattern swallow a key name."""

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return redactor.redact(value)
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    return json.dumps(walk(shape.model_dump(mode="json")))


def _detail_dict(detail: SourceDetail) -> dict[str, Any]:
    return {name: getattr(detail, name) for name in SourceStatus.model_fields}


def _counts(states: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(states).items()))


def _quota(source: SourceStatus, *, always: bool = False) -> QuotaDetail | None:
    quota, budget = source.quota or {}, source.budget or {}
    if not (quota or budget or always):
        return None
    return QuotaDetail(
        source=source.id,
        remaining=quota.get("remaining"),
        limit=quota.get("limit"),
        reset=quota.get("reset") or _iso(budget.get("reset_at")),
        calls_today=budget.get("calls_today"),
        budget_cap=budget.get("cap"),
    )


def _iso(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return None if value is None else str(value)


def _required(services: Services) -> StatusService:
    from research_mcp.core.errors import ErrorCode, ToolError

    if services.status is None:
        raise ToolError(ErrorCode.UNCONFIGURED, "This tool is not configured")
    return services.status


def register(mcp: "MCPServer[Any]", services: Services) -> None:
    from mcp.types import ToolAnnotations

    boundary = tool_boundary(services)
    annotations = ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )

    # @spec HLTH-42
    @mcp.tool(annotations=annotations)
    @boundary
    async def ops_status() -> ToolResult[OpsSummary]:
        """Daemon health at a glance: readiness, source and credential state counts, what
        needs attention with its fix, low quotas and unacknowledged notifications. Holds no
        secret and no fingerprint."""
        return ToolResult(data=await _required(services).ops_summary())
