"""`research-mcp doctor`: installation checks that run without the daemon.

LLD-health-v3 2.3 and 5.9. The M0 skeleton runs ``daemon_alive``, ``keychain_readable``,
``contact_email`` and ``schema_versions``; M1 adds one ``credential:<NAME>`` per
credential, one ``probe:<source>`` per enabled source and local target,
``terminal_notifier`` and ``launchd_jobs`` (HLTH-FR-40); M2 adds ``backup_recent``. The
archive, disk and review checks arrive with their components. A settings validation error
does not abort the run; it becomes the ``contact_email`` or ``settings`` check.

``daemon_alive`` keeps its own ``httpx.AsyncClient`` for the loopback ``/healthz`` call;
the ``HttpClient`` and the registry serve only the ``probe:<source>`` checks (owner
decision, 2026-10-25). The checks write nothing: they read ``state.db`` and ``cache.db`` only
through ``read_schema_version`` and record no call telemetry. Only ``DoctorRunner.notify``
(``--notify``) writes, to ``state.db``: its memory row and the notice it sends.
"""

from __future__ import annotations

import getpass
import hashlib
import importlib.util
import logging
import shutil
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anyio
import httpx
from pydantic import ValidationError

from research_mcp.core.models import CallRecord, Clock, ProbeResult
from research_mcp.core.specs import SourcePolicy
from research_mcp.core.timeutil import SystemClock
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import (
    KeychainProvider,
    SecretCache,
    SecretProvider,
    SecretRef,
    SecretState,
)
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    Database,
    MaintenanceRunRow,
    Migrator,
    StateStore,
    read_schema_version,
)
from research_mcp.services.backup import backups_dir, nightly_folders
from research_mcp.services.credentials import (
    ADC_LOGIN,
    GOOGLE_SIGNIN,
    CredentialFacts,
    FixText,
    default_rotate_by,
    derive_state,
)
from research_mcp.services.health_eval import HealthEvent
from research_mcp.settings import Settings, SourceSettings

if TYPE_CHECKING:
    from research_mcp.services.notify import NotifierPort
    from research_mcp.shim import LaunchctlPort
    from research_mcp.sources.base import SourceAdapter, SourceSpec
    from research_mcp.sources.registry import RegisteredSource, SourceRegistry

CheckStatus = Literal["ok", "warning", "install_critical"]
Mode = Literal["full", "quick", "liveness"]

HEALTHZ_TIMEOUT_S = 3.0
PROBE_TIMEOUT_S = 15.0
PROBE_CONCURRENCY = 8
BACKUP_MAX_AGE_S = 48 * 60 * 60
DAEMON_LABEL = "local.research-mcpd"
LAUNCHD_LABELS = (DAEMON_LABEL, "local.research-mcp-doctor", "local.research-mcp-watchdog")
_CREDENTIAL_FINE = frozenset({"ok", "unknown_expiry"})
_NOT_PROBED = frozenset({"disabled", "unconfigured"})
_NOTICE_UI_PATH = "/ui/status"

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    """One row of a doctor run: ``{name, status, code, detail, fix}`` (LLD-health-v2 5.9)."""

    name: str
    status: CheckStatus
    code: str | None
    detail: str
    fix: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "code": self.code,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass(frozen=True)
class DoctorReport:
    checks: list[CheckResult]
    mode: Mode = "full"

    @property
    def install_critical(self) -> bool:
        return any(c.status == "install_critical" for c in self.checks)

    @property
    def ok(self) -> bool:
        """No check is ``warning`` or ``install_critical`` (contract ``DoctorReport``)."""
        return all(c.status == "ok" for c in self.checks)

    @property
    def exit_code(self) -> int:
        """0 when no check is ``install_critical``, otherwise 1 (LLD-health-v3 5.9)."""
        return 1 if self.install_critical else 0

    def to_json(self) -> dict[str, Any]:
        """The contract's ``DoctorReport``, plus the exit code."""
        return {
            "ok": self.ok,
            "install_critical": self.install_critical,
            "mode": self.mode,
            "exit_code": self.exit_code,
            "checks": [c.to_json() for c in self.checks],
        }


def _settings_check(exc: ValidationError) -> CheckResult:
    """A validation error becomes the ``contact_email`` or ``settings`` check, not an abort."""
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    name = (
        "contact_email"
        if any(tuple(e["loc"][:2]) == ("contact", "email") for e in errors)
        else "settings"
    )
    detail = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in errors)
    return CheckResult(
        name,
        "install_critical",
        "invalid_settings",
        detail,
        "Fix config.toml or the RESEARCH_MCP_ environment variables.",
    )


async def _daemon_alive(
    settings: Settings, transport: httpx.AsyncBaseTransport | None
) -> CheckResult:
    """``GET /healthz`` answers within 3 s (LLD-health-v2 5.9)."""
    url = f"http://{settings.server.host}:{settings.server.port}/healthz"
    ok = False
    try:
        async with httpx.AsyncClient(transport=transport, timeout=HEALTHZ_TIMEOUT_S) as client:
            response = await client.get(url)
        ok = response.status_code == 200
    except httpx.HTTPError:
        ok = False
    if ok:
        return CheckResult("daemon_alive", "ok", None, "The daemon answered /healthz.")
    return CheckResult(
        "daemon_alive",
        "install_critical",
        "daemon_unreachable",
        "The daemon did not answer /healthz within 3 seconds.",
        "Run `research-mcp install`, or `launchctl kickstart gui/$UID/local.research-mcpd`.",
    )


def _keychain_readable(settings: Settings, provider: SecretProvider) -> CheckResult:
    """The Keychain can be read and is not locked; at most a ``warning`` (LLD-health-v2 5.9)."""
    ref = SecretRef.parse(settings.server.token)
    state, _ = provider.get(ref)
    if state is SecretState.LOCKED:
        return CheckResult(
            "keychain_readable",
            "warning",
            "keychain_locked",
            "The login Keychain is locked.",
            "Unlock the login Keychain in Keychain Access.",
        )
    if state is SecretState.ERROR:
        return CheckResult(
            "keychain_readable",
            "warning",
            "keychain_error",
            "The Keychain could not be read.",
            "Unlock the login Keychain in Keychain Access.",
        )
    return CheckResult("keychain_readable", "ok", None, "The Keychain answered.")


def _contact_email(settings: Settings) -> CheckResult:
    """Unset is a ``warning``; a placeholder never reaches here (it fails settings validation)."""
    if settings.contact.email is None:
        return CheckResult(
            "contact_email",
            "warning",
            "contact_email_unset",
            "No contact email is configured.",
            "Set contact.email in config.toml.",
        )
    return CheckResult("contact_email", "ok", None, "A contact email is configured.")


def _db_unreadable(label: str) -> CheckResult:
    return CheckResult(
        "schema_versions",
        "install_critical",
        "db_unreadable",
        f"{label} could not be opened.",
        "Restore a backup, or reinstall.",
    )


async def _schema_check(label: str, path: Path, migrations: Path) -> CheckResult | None:
    """``None`` when ``label`` is at the current schema; a result otherwise.

    The store reads the version read-only with no migration; a corrupt file raises
    ``sqlite3.DatabaseError`` from the first ``PRAGMA`` and becomes ``db_unreadable``.
    """
    if not await anyio.to_thread.run_sync(path.exists):
        return CheckResult(
            "schema_versions",
            "install_critical",
            "db_unreadable",
            f"{label} does not exist yet.",
            "Run `research-mcp install` and start the daemon.",
        )
    try:
        version = await read_schema_version(path)
    except sqlite3.Error:
        return _db_unreadable(label)
    latest = Migrator(migrations).latest
    if version != latest:
        return CheckResult(
            "schema_versions",
            "install_critical",
            "migration_failed",
            f"{label} is at schema {version}, expected {latest}.",
            "Run `research-mcp upgrade`, or restart the daemon.",
        )
    return None


async def _schema_versions(settings: Settings) -> CheckResult:
    """``state.db`` and ``cache.db`` open for reading, at the newest migration (5.9)."""
    paths = settings.paths
    databases = (
        ("state.db", Path(paths.state_dir) / "state.db", STATE_MIGRATIONS),
        ("cache.db", Path(paths.data_dir) / "cache.db", CACHE_MIGRATIONS),
    )
    for label, path, migrations in databases:
        result = await _schema_check(label, path, migrations)
        if result is not None:
            return result
    return CheckResult(
        "schema_versions", "ok", None, "state.db and cache.db are at the current schema."
    )


# M1 checks (LLD-health-v3 5.9)


class _NoTelemetry:
    """Doctor's ``CallSink``: probe and webhook calls are not recorded."""

    def record(self, call: CallRecord) -> None:
        return None


class _Sleeper:
    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


def _users(registry: SourceRegistry) -> dict[str, list[RegisteredSource]]:
    users: dict[str, list[RegisteredSource]] = {}
    for source in registry.all():
        for name in source.spec.auth.secrets if source.spec.auth else ():
            users.setdefault(name, []).append(source)
    return users


def _enabled(registry: SourceRegistry, source: RegisteredSource) -> bool:
    return registry.view(source.spec.id)[0].enabled


def _fix(name: str, users: list[RegisteredSource]) -> FixText:
    """The value-free fix of ``CredentialService.fix_text`` (LLD-health-v3 5.7)."""
    page = next((s.spec.auth.signup_url for s in users if s.spec.auth), None)
    if name == GOOGLE_SIGNIN:
        return FixText(name, None, page, ADC_LOGIN)
    item = f"research-mcp/{name}"
    return FixText(name, item, page, f'security add-generic-password -U -s {item} -a "$USER" -w')


async def _credential_checks(
    settings: Settings,
    registry: SourceRegistry,
    cache: SecretCache,
    refs: dict[str, SecretRef],
    provider: SecretProvider,
    clock: Clock,
) -> list[CheckResult]:
    """One ``credential:<NAME>`` per credential a source declares: its state and fix text.
    At most a ``warning``; a missing credential that no enabled source requires is ok."""
    checks = []
    now = clock.now()
    for name, users in sorted(_users(registry).items()):
        enabled = [s for s in users if _enabled(registry, s)]
        required = any(s.spec.auth is not None and s.spec.auth.required for s in enabled)
        check = f"credential:{name}"
        ref = refs.get(name)
        if ref is None:  # the Google sign-in is read only while a source using it is on
            checks.append(CheckResult(check, "ok", None, "No enabled source uses it."))
            continue
        meta = await anyio.to_thread.run_sync(provider.metadata, ref)
        override = settings.credentials.get(name)
        expires_at = None if meta is None else meta.expires_at
        modified_at = None if meta is None else meta.modified_at
        facts = CredentialFacts(
            name=name,
            secret_state=cache.state(name),
            last_result=None,
            expires_at=expires_at,
            rotate_by=default_rotate_by(
                modified_at, expires_at, None if override is None else override.rotate_by
            ),
            quota=(),
            now=now,
        )
        view = derive_state(facts)
        if view.state in _CREDENTIAL_FINE:
            checks.append(CheckResult(check, "ok", None, f"{name} is set."))
        elif view.state == "missing" and not required:
            checks.append(CheckResult(check, "ok", None, f"{name} is not set; it is optional."))
        else:
            days = "" if view.days_left is None else f" ({view.days_left} days left)"
            checks.append(
                CheckResult(
                    check,
                    "warning",
                    view.state,
                    f"{name} is {view.state.replace('_', ' ')}{days}.",
                    _fix(name, users).text,
                )
            )
    return checks


def _result_hash(failing: list[CheckResult]) -> str:
    """``h`` of LLD-health-v3 5.9: it changes when a name, status or code does."""
    text = "\n".join(sorted(f"{c.name}:{c.status}:{c.code or ''}" for c in failing))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _notice(failing: list[CheckResult], dedupe_key: str) -> HealthEvent:
    """One notice for the failing checks. Its body carries names and codes only, never a
    check's ``detail`` or ``fix``, which can hold a path."""
    daemon_down = any(c.name == "daemon_alive" for c in failing)
    critical = daemon_down or any(c.status == "install_critical" for c in failing)
    count = f"{len(failing)} {'check needs' if len(failing) == 1 else 'checks need'} attention"
    return HealthEvent(
        "daemon_down" if daemon_down else "doctor_summary",
        "The research-mcp daemon is down" if daemon_down else f"Doctor: {count}",
        "critical" if critical else "warning",
        _NOTICE_UI_PATH,
        dedupe_key,
        body="\n".join(f"{c.name} ({c.code})" for c in failing),
        install_critical=critical,
    )


class _WebhookPolicy:
    """The ``PolicyResolver`` of the notice's ``HttpClient``: the webhook is its only source."""

    def __init__(self, policy: SourcePolicy) -> None:
        self._policy = policy

    def policy(self, source: str) -> SourcePolicy:
        return self._policy


def _probe_result(source: RegisteredSource, result: ProbeResult) -> CheckResult:
    name, title = f"probe:{source.spec.id}", source.spec.title
    if result.ok and result.shape_ok:
        return CheckResult(name, "ok", None, f"{title} answered its probe.")
    if result.ok:
        return CheckResult(
            name,
            "warning",
            "shape_changed",
            f"{title} returned an unexpected response format.",
            "Update research-mcp; the adapter may need a fix.",
        )
    return CheckResult(
        name,
        "warning",
        result.detail_code or "probe_failed",
        f"{title} failed its probe.",
        "Check the source's state with `research-mcp sources check`.",
    )


async def _probe(registry: SourceRegistry, source: RegisteredSource) -> CheckResult:
    name, title = f"probe:{source.spec.id}", source.spec.title
    try:
        # An explicit selection returns the adapter without a health skip, as the daemon's
        # probe does (HealthService._adapter).
        capability = sorted(source.spec.capabilities, key=str)[0]
        [selected] = registry.select(None, capability, explicit=[source.spec.id])
        with anyio.fail_after(PROBE_TIMEOUT_S):
            result = await selected.adapter.probe()
    except TimeoutError:
        return CheckResult(name, "warning", "timeout", f"{title} did not answer in time.")
    except Exception:  # noqa: BLE001 - a raising probe is a failed check, text not kept
        return CheckResult(name, "warning", "error", f"{title} could not be probed.")
    return _probe_result(source, result)


async def _source_probes(registry: SourceRegistry, *, quick: bool) -> list[CheckResult]:
    """One ``probe:<source>`` per enabled, configured source; ``quick`` skips metered
    probes (HLTH-INV-4). Probes run concurrently, each within ``PROBE_TIMEOUT_S``."""
    targets: list[RegisteredSource] = []
    for source in registry.all():
        [view] = registry.view(source.spec.id)
        if not view.enabled or view.state in _NOT_PROBED:
            continue
        if quick and source.spec.probe.cost == "metered":
            continue
        targets.append(source)
    results: dict[str, CheckResult] = {}
    limiter = anyio.CapacityLimiter(PROBE_CONCURRENCY)

    async def one(source: RegisteredSource) -> None:
        async with limiter:
            results[source.spec.id] = await _probe(registry, source)

    async with anyio.create_task_group() as tasks:
        for source in targets:
            tasks.start_soon(one, source)
    return [results[source.spec.id] for source in targets]


async def _local_probes(settings: Settings) -> list[CheckResult]:
    """The local targets doctor can read without the daemon: ``cache.db`` and the
    embedding model. The archive folder and the disk are their own M2 checks."""
    checks = []
    cache_db = Path(settings.paths.data_dir) / "cache.db"
    name = "probe:local_cache_db"
    try:
        exists = await anyio.Path(cache_db).is_file()
        version = await read_schema_version(cache_db) if exists else None
    except (sqlite3.Error, OSError):
        version = -1
    if version is None:
        checks.append(CheckResult(name, "warning", "down", "cache.db is missing."))
    elif version < 0 or version > Migrator(CACHE_MIGRATIONS).latest:
        checks.append(CheckResult(name, "warning", "down", "cache.db cannot be used."))
    else:
        checks.append(CheckResult(name, "ok", None, "cache.db opens."))
    checks.append(await anyio.to_thread.run_sync(_embeddings, Path(settings.paths.model_cache_dir)))
    return checks


def _embeddings(folder: Path) -> CheckResult:
    name = "probe:local_embeddings"
    try:
        installed = importlib.util.find_spec("fastembed") is not None
    except (ImportError, ValueError):
        installed = False
    if not installed:
        return CheckResult(name, "ok", None, "The optional embeddings extra is off.")
    if not folder.is_dir() or not any(p.is_file() for p in folder.rglob("*")):
        return CheckResult(
            name,
            "warning",
            "down",
            "The embedding model files are missing.",
            "Download the model again.",
        )
    return CheckResult(name, "ok", None, "The embedding model is present.")


# @spec HLTH-41
def _backup_recent(root: Path, now: datetime) -> CheckResult:
    """The newest nightly folder is less than 48 hours old; at most a ``warning``
    (LLD-cache-v2 5.11). Its age is its modification time: the name holds only a date."""
    name = "backup_recent"
    fix = "Keep the daemon running; it backs up at 03:30. If it does, read its log."
    try:
        folders = nightly_folders(root)
        made = folders[-1].stat().st_mtime if folders else None
    except OSError:
        return CheckResult(
            name, "warning", "backup_unreadable", "The backups folder could not be read.", fix
        )
    if made is None:
        return CheckResult(name, "warning", "backup_missing", "There is no nightly backup.", fix)
    if now.timestamp() - made >= BACKUP_MAX_AGE_S:
        return CheckResult(
            name,
            "warning",
            "backup_old",
            f"The newest nightly backup, {folders[-1].name}, is over 48 hours old.",
            fix,
        )
    return CheckResult(name, "ok", None, f"The newest nightly backup is {folders[-1].name}.")


def _terminal_notifier(settings: Settings, which: Callable[[str], str | None]) -> CheckResult:
    """terminal-notifier is installed; at most a ``warning`` (LLD-health-v3 5.8, 5.9)."""
    name = "terminal_notifier"
    if not settings.notify.macos:
        return CheckResult(name, "ok", None, "macOS notifications are off.")
    if which("terminal-notifier") is not None:
        return CheckResult(name, "ok", None, "terminal-notifier is installed.")
    return CheckResult(
        name,
        "warning",
        "terminal_notifier_missing",
        "terminal-notifier is not installed; notifications fall back to osascript and "
        "cannot be clicked through.",
        "Run `brew install terminal-notifier`.",
    )


async def _launchd_jobs(launchctl: LaunchctlPort, labels: Iterable[str]) -> CheckResult:
    """The daemon, doctor and watchdog jobs are loaded; a missing one is
    ``install_critical`` (LLD-health-v3 5.9)."""
    name = "launchd_jobs"
    try:
        missing = [label for label in labels if not await launchctl.is_loaded(label)]
    except Exception:  # noqa: BLE001 - launchctl failing is reported, its text is not kept
        return CheckResult(name, "warning", "launchctl_error", "launchctl could not be asked.")
    if missing:
        return CheckResult(
            name,
            "install_critical",
            "launchd_job_missing",
            f"Not loaded: {', '.join(missing)}.",
            "Run `research-mcp install`.",
        )
    return CheckResult(name, "ok", None, "The daemon, doctor and watchdog jobs are loaded.")


class DoctorRunner:
    """Runs the doctor checks without the daemon (LLD-health-v3 5.9).

    The keyword arguments are the test seams; omitted, ``run`` builds the real
    ``Settings``, a real ``KeychainProvider`` (with the Google sign-in provider for
    ``gcloud_adc``), the discovered adapters over the real network, ``shutil.which`` and
    ``SystemLaunchctl``. ``transport`` serves ``daemon_alive``; ``probe_transport`` serves
    the ``HttpClient`` of the source probes and of the webhook. With a ``provider`` seam it
    also serves the Google sign-in, so a test never reads the real one. ``notifier`` runs
    the macOS notification of ``notify``. ``run`` writes nothing; ``notify`` writes to
    ``state.db``.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        provider: SecretProvider | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        probe_transport: httpx.AsyncBaseTransport | None = None,
        adapters: Iterable[tuple[SourceSpec, type[SourceAdapter]]] | None = None,
        launchctl: LaunchctlPort | None = None,
        which: Callable[[str], str | None] | None = None,
        clock: Clock | None = None,
        notifier: NotifierPort | None = None,
    ) -> None:
        self._settings = settings
        self._provider = provider
        self._transport = transport
        self._probe_transport = probe_transport
        self._adapters = adapters
        self._launchctl = launchctl
        self._which = which or shutil.which
        self._clock = clock or SystemClock()
        self._notifier = notifier

    # @spec HLTH-40
    async def run(self, *, liveness: bool = False, quick: bool = False) -> DoctorReport:
        """``--liveness`` runs only ``daemon_alive`` and ``keychain_readable``. ``--quick``
        skips metered probes, so an upgrade spends no billed query (HLTH-INV-4)."""
        mode: Mode = "liveness" if liveness else "quick" if quick else "full"
        try:
            settings = self._settings or Settings()
        except ValidationError as exc:
            return DoctorReport([_settings_check(exc)], mode)

        provider = self._provider or KeychainProvider(getpass.getuser())
        checks = [
            await _daemon_alive(settings, self._transport),
            _keychain_readable(settings, provider),
        ]
        if liveness:
            return DoctorReport(checks, mode)
        checks.append(_contact_email(settings))
        checks.append(await _schema_versions(settings))
        checks.extend(await self._m1_checks(settings, provider, quick=quick))
        return DoctorReport(checks, mode)

    # @spec HLTH-41
    async def notify(self, report: DoctorReport) -> DoctorReport:
        """Send one notice when the failing result differs from the last one of this mode
        (LLD-health-v3 5.9; ``quick`` shares the memory of ``full``). Returns ``report``, with
        a ``doctor_notify`` warning added when the notice or the memory row cannot be written.
        """
        try:
            await self._notify(report)
        except Exception as exc:  # noqa: BLE001 - doctor reports the failure, it never crashes
            _log.warning("doctor.notify_failed", extra={"error": type(exc).__name__})
            warning = CheckResult(
                "doctor_notify",
                "warning",
                "notify_failed",
                "The doctor notification could not be recorded.",
                "Check state.db, or run `research-mcp upgrade`.",
            )
            return replace(report, checks=[*report.checks, warning])
        return report

    async def _notify(self, report: DoctorReport) -> None:
        settings = self._settings or Settings()
        path = Path(settings.paths.state_dir) / "state.db"
        migrator = Migrator(STATE_MIGRATIONS)
        # Never create or migrate state.db here: that is the daemon's and upgrade's work.
        if not await anyio.Path(path).is_file() or await read_schema_version(path) != (
            migrator.latest
        ):
            raise RuntimeError("state.db is missing or not at the current schema")
        database = Database(path, readers=1)
        await database.open(migrator)
        try:
            await self._notify_change(settings, StateStore(database), report)
        finally:
            await database.close()

    async def _notify_change(
        self, settings: Settings, store: StateStore, report: DoctorReport
    ) -> None:
        mode = "liveness" if report.mode == "liveness" else "full"
        check_name = f"doctor_notify:{mode}"
        failing = [c for c in report.checks if c.status != "ok"]
        digest = _result_hash(failing)
        if failing:
            last = await store.maintenance_run_latest(check_name)
            if last is not None and last.detail == digest:
                return
            await self._send(settings, store, _notice(failing, f"doctor:{mode}:{digest}"))
        row = MaintenanceRunRow(
            ts=self._clock.now(), check_name=check_name, ok=not failing, detail=digest
        )
        await store.maintenance_run_put(row)

    async def _send(self, settings: Settings, store: StateStore, event: HealthEvent) -> None:
        """``NotifyService.emit`` over ``state.db`` directly: the daemon may be dead."""
        from research_mcp.platform.http import HttpClient
        from research_mcp.services.notify import (
            WEBHOOK_SOURCE,
            WEBHOOK_TOKEN,
            NotifyService,
            webhook_policy,
        )

        redactor = Redactor()

        async def emit(http: HttpClient | None) -> None:
            await NotifyService(
                store,
                self._clock,
                redactor,
                http=http,
                notifier=self._notifier,
                macos=settings.notify.macos,
                webhook_url=settings.notify.webhook_url,
                quiet_hours=settings.notify.quiet_hours,
            ).emit(event)

        url = settings.notify.webhook_url
        if url is None:
            await emit(None)
            return
        provider = self._provider or KeychainProvider(getpass.getuser())
        ref = SecretRef("keychain", WEBHOOK_TOKEN, f"research-mcp/{WEBHOOK_TOKEN}")
        cache = SecretCache(provider, {WEBHOOK_TOKEN: ref}, {WEBHOOK_SOURCE: WEBHOOK_TOKEN})
        await anyio.to_thread.run_sync(cache.load)
        redactor.register(cache.get(WEBHOOK_TOKEN))
        async with HttpClient(
            _WebhookPolicy(webhook_policy(url)),
            cache,
            _NoTelemetry(),
            self._clock,
            _Sleeper(),
            settings.contact.email,
            self._probe_transport,
        ) as http:
            await emit(http)

    async def _m1_checks(
        self, settings: Settings, keychain: SecretProvider, *, quick: bool
    ) -> list[CheckResult]:
        from research_mcp.app import ProviderRouter, secret_refs
        from research_mcp.platform.google_adc import GoogleAdcProvider
        from research_mcp.platform.http import HttpClient
        from research_mcp.platform.mcp_client import McpClient
        from research_mcp.shim import SystemLaunchctl
        from research_mcp.sources.base import SourceContext
        from research_mcp.sources.registry import SourceRegistry

        clock = self._clock
        google = self._provider or GoogleAdcProvider(clock=clock)
        provider = ProviderRouter(keychain, google)
        holder: dict[str, Any] = {}

        def context(spec: SourceSpec) -> SourceContext:
            http = holder["http"]
            return SourceContext(
                http=http,
                mcp=McpClient(http),
                settings=settings.sources.get(spec.id) or SourceSettings(),
                clock=clock,
                contact_email=settings.contact.email,
            )

        def has_credential(name: str) -> bool:
            cache = holder.get("cache")
            return cache is not None and cache.get(name) is not None

        registry = SourceRegistry(
            settings,
            context,
            has_credential=has_credential,
            clock=clock,
            modules=None if self._adapters is None else [],
            extra_adapters=self._adapters or (),
        )
        refs, by_source = secret_refs(settings, registry)
        cache = SecretCache(provider, refs, by_source)
        await anyio.to_thread.run_sync(cache.load)
        holder["cache"] = cache
        checks = await _credential_checks(settings, registry, cache, refs, provider, clock)
        async with HttpClient(
            registry,
            cache,
            _NoTelemetry(),
            clock,
            _Sleeper(),
            settings.contact.email,
            self._probe_transport,
        ) as http:
            holder["http"] = http
            checks.extend(await _source_probes(registry, quick=quick))
        checks.extend(await _local_probes(settings))
        checks.append(
            await anyio.to_thread.run_sync(_backup_recent, backups_dir(settings), clock.now())
        )
        checks.append(_terminal_notifier(settings, self._which))
        launchctl = self._launchctl or SystemLaunchctl()
        checks.append(await _launchd_jobs(launchctl, LAUNCHD_LABELS))
        return checks
