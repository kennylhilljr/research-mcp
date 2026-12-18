"""The notify service: once-only notices, quiet hours, the daily digest, acknowledge and
snooze, the banner feed, and the macOS and webhook channels (LLD-health-v3 2.4 to 2.6, 4,
5.8).

``HealthService`` and ``CredentialService`` hand every ``HealthEvent`` to
``NotifyService.emit``. Each notice is stored once in ``state.db.notifications`` under its
dedupe key, so a repeated state never notifies twice (HLTH-30). Subject and body are
redacted and stripped of URL queries before any channel sees them (HLTH-34). Inside quiet
hours a notice is stored as held and the 08:00 digest delivers it, unless it is
``install_critical`` or ``urgent`` (HLTH-33).

The macOS channel runs ``terminal-notifier`` (or ``osascript`` when it is absent or fails)
through a ``NotifierPort``; the argv is a list and no login token is in it (HLTH-32). The
webhook is an ``HttpClient`` call for the pseudo-source ``notify_webhook``; its bearer token
comes from Keychain ``NOTIFY_WEBHOOK_TOKEN`` through the client, never the URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import shlex
import shutil
import sys
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict
from ulid import ULID

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import Clock
from research_mcp.core.specs import AuthSpec, RateSpec, SourcePolicy
from research_mcp.platform.http import HttpPort
from research_mcp.platform.redact import Redactor
from research_mcp.platform.stores import (
    CredentialRow,
    NotificationRow,
    SourceHealthRow,
    StateStore,
)
from research_mcp.services.health_eval import EventKind, HealthEvent

WEBHOOK_SOURCE = "notify_webhook"
WEBHOOK_TOKEN = "NOTIFY_WEBHOOK_TOKEN"  # noqa: S105 (a Keychain item name, not a value)
WEBHOOK_TIMEOUT_S = 5.0
WEBHOOK_MAX_BYTES = 65_536
TITLE = "Research MCP"
DEFAULT_UI_PATH = "/ui/"
DIGEST_UI_PATH = "/ui/status"
DIGEST_MAX_LINES = 20
SNOOZE_MIN_DAYS = 1
SNOOZE_MAX_DAYS = 30
NOTIFIER_TIMEOUT_S = 10.0
OSASCRIPT_LINES = (
    "on run argv",
    'display notification (item 2 of argv) with title "Research MCP" subtitle (item 1 of argv)',
    "end run",
)

# Section 4: a click-through path is under /ui/ with no query and no fragment.
_UI_PATH = re.compile(r"^/ui/[A-Za-z0-9/_.\-]*$")
# A URL is cut at its first ? or # (HLTH-FR-34). Each whitespace token is scanned once:
# at each ? or #, the span since the previous mark is a URL when it holds ``://`` or an
# opaque scheme such as ``mailto:``, or ends in a bare host name or address (with an
# optional port and path) that starts where a host name cannot continue (after ``=``,
# ``"``, ``(`` and so on). The query then runs to the end of the token; only a trailing
# run of closing marks and sentence punctuation is kept. Spans are disjoint and each host
# try stops at the first character that is not a host character, so the cost is linear.
_TOKEN = re.compile(r"\S+")
_MARK = re.compile(r"[?#]")
# Schemes written without ``//``; matched in any case, as scheme names are.
_OPAQUE_SCHEME = re.compile(r"(?<![A-Za-z0-9+.\-])(?i:mailto|tel|sms|magnet|urn|file|data):")
_HOST_START = re.compile(r"(?<![A-Za-z0-9.\-])[A-Za-z0-9\-]")
_BARE_URL = re.compile(
    r"(?:(?i:localhost)(?![A-Za-z0-9.\-])|[A-Za-z0-9\-]++(?:\.[A-Za-z0-9\-]++)++\.?)(?::\d++)?(?:/[^?#]*+)?"
)
_PAIRS = {"(": ")", "[": "]", "{": "}", "<": ">"}
_TRAILING = ")]}>\"'.,;:!"
_LOOPBACK_NAMES = frozenset({"localhost"})

# Unresolved items for the digest (5.8): states that are not a problem.
_SOURCE_FINE = frozenset({"ok", "disabled", "unconfigured"})
_CREDENTIAL_FINE = frozenset({"ok", "unknown_expiry"})
# The notice kinds whose dedupe key names a source or a local target, and the fixed keys
# of the two local targets that raise their own notice (5.8 trigger table).
_SOURCE_KINDS = ("source_down", "quota_low", "source_deprecated")
_LOCAL_KINDS = {"local_disk": "disk_warning", "local_archive": "archive_unavailable"}
_CREDENTIAL_KINDS = ("credential_invalid", "credential_expiring")

_log = logging.getLogger(__name__)

Channel = Literal["macos", "webhook"]
ActiveKeys = Callable[[], Awaitable[Collection[str]]]


class NotifierPort(Protocol):
    """Finds and runs the macOS notifier tools; ``testing.notifier.FakeNotifier`` in tests."""

    def which(self, name: str) -> str | None: ...

    async def run(self, argv: Sequence[str]) -> int: ...


class SystemNotifier:
    """Runs a notifier as a subprocess, without a shell and without blocking the loop."""

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    async def run(self, argv: Sequence[str]) -> int:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return 127
        try:
            return await asyncio.wait_for(proc.wait(), NOTIFIER_TIMEOUT_S)
        except TimeoutError:
            return -1
        finally:
            if proc.returncode is None:  # timed out or cancelled: never leave the child
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await asyncio.shield(proc.wait())


class WebhookPayload(BaseModel):
    """The webhook body ([contract v1](docs/contracts/health-status-and-webhook-v1.md))."""

    model_config = ConfigDict(defer_build=True)  # nothing is built at import

    type: EventKind
    severity: Literal["info", "warning", "critical"]
    install_critical: bool
    subject: str
    body: str
    ui_path: str | None
    ts: str


@dataclass(frozen=True)
class _Item:
    """One unresolved item of the digest and the key prefixes of its notices."""

    line: str
    prefixes: tuple[str, ...]
    since: datetime


def safe_ui_path(path: str | None) -> str:
    """``path`` when it matches the section 4 allow-list, else ``/ui/``."""
    if path is None or not _UI_PATH.fullmatch(path) or ".." in path.split("/"):
        return DEFAULT_UI_PATH
    return path


def strip_url_queries(text: str) -> str:
    """Cut every URL in ``text`` at its first ``?`` or ``#`` (HLTH-FR-34)."""
    return _TOKEN.sub(_cut_token, text)


def _is_url(span: str) -> bool:
    if "://" in span or _OPAQUE_SCHEME.search(span):
        return True
    for start in _HOST_START.finditer(span):
        found = _BARE_URL.match(span, start.start())
        if found is not None and found.end() == len(span):
            return True
    return False


def _cut_token(match: re.Match[str]) -> str:
    token = match.group(0)
    end = len(token.rstrip(_TRAILING))  # where the trailing closers and punctuation start
    begin = 0
    for mark in _MARK.finditer(token):
        at = mark.start()
        # A mark with nothing after it but closing marks ends a sentence: no query.
        if at > 0 and end > at + 1 and _is_url(token[begin:at]):
            return token[:at] + _kept(token[at:])
        begin = at + 1
    return token


def _kept(query: str) -> str:
    """The trailing closers and punctuation of ``query`` that do not close a mark opened
    inside it (``?k=[REDACTED])`` keeps only the ``)``)."""
    body = query.rstrip(_TRAILING)
    opened = {c: body.count(o) for o, c in _PAIRS.items()}
    kept = []
    for char in query[len(body) :]:
        if opened.get(char, 0) > 0:
            opened[char] -= 1
        else:
            kept.append(char)
    return "".join(kept)


def parse_quiet_hours(text: str) -> tuple[time, time] | None:
    """``"HH:MM-HH:MM"`` as a pair of local times; equal start and end is ``None`` (none)."""
    start_s, end_s = text.split("-", 1)
    start, end = time.fromisoformat(start_s), time.fromisoformat(end_s)
    return None if start == end else (start, end)


def in_quiet_hours(at: time, window: tuple[time, time] | None) -> bool:
    """Whether the local time ``at`` is inside ``window``, which may cross midnight."""
    if window is None:
        return False
    start, end = window
    if start < end:
        return start <= at < end
    return at >= start or at < end


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def webhook_policy(url: str) -> SourcePolicy:
    """The ``notify_webhook`` pseudo-source policy for ``url`` (5.8): its origin is the only
    host and the only bearer origin. ``https``, or ``http`` for a loopback host only; a URL
    with credentials, a query or a fragment is refused (section 4; owner decision,
    2026-10-22). Raises ``ValueError`` with a fixed message that never quotes the URL."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("notify.webhook_url is not a valid URL") from None
    if not host or parts.scheme not in {"http", "https"}:
        raise ValueError("notify.webhook_url must be an https URL")
    if parts.scheme == "http" and not _is_loopback(host):
        raise ValueError("notify.webhook_url may use http only for a loopback host")
    if "@" in parts.netloc or parts.query or parts.fragment or "?" in url or "#" in url:
        raise ValueError("notify.webhook_url must not carry credentials, a query or a fragment")
    netloc = f"[{host}]" if ":" in host else host
    origin = f"{parts.scheme}://{netloc}" + (f":{port}" if port is not None else "")
    return SourcePolicy(
        source=WEBHOOK_SOURCE,
        hosts=frozenset({host.lower()}),
        auth=AuthSpec(
            secrets=(WEBHOOK_TOKEN,),
            required=False,
            placement="bearer",
            param="",
            origins=(origin,),
            signup_url="",
            validation="none",
        ),
        rate=RateSpec(rps=1.0, burst=5, concurrency=1),
        timeout_s=WEBHOOK_TIMEOUT_S,
        max_bytes=WEBHOOK_MAX_BYTES,
    )


def terminal_notifier_argv(
    tool: str, subject: str, body: str, dedupe_key: str, ui_path: str | None, executable: Path
) -> list[str]:
    """The argv of LLD-health-v3 2.5. Subject and body are separate elements; the only
    shell string is ``-execute``, whose path is ``shlex.quote``d, and it carries no token:
    ``research-mcp ui`` mints the login token when the notice is clicked (UI-FR-2)."""
    command = f"{shlex.quote(str(executable))} ui --path {shlex.quote(safe_ui_path(ui_path))}"
    return [
        tool,
        "-title",
        TITLE,
        "-subtitle",
        subject,
        # terminal-notifier reads the message from stdin when it is empty.
        "-message",
        body or subject,
        "-group",
        f"research-mcp-{dedupe_key}",
        "-execute",
        command,
    ]


def osascript_argv(tool: str, subject: str, body: str) -> list[str]:
    """The fallback of 5.8: a fixed script with the text passed as arguments after ``--``,
    so neither a quote nor a leading dash in the text is read as script or an option."""
    argv = [tool]
    for line in OSASCRIPT_LINES:
        argv += ["-e", line]
    return [*argv, "--", subject, body]


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _channels(row: NotificationRow) -> dict[str, object]:
    try:
        value = json.loads(row.channels_json)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class NotifyService:
    """Stores and delivers ``HealthEvent``s (LLD-health-v3 5.8)."""

    def __init__(
        self,
        store: StateStore,
        clock: Clock,
        redactor: Redactor,
        *,
        http: HttpPort | None = None,
        notifier: NotifierPort | None = None,
        macos: bool = True,
        webhook_url: str | None = None,
        quiet_hours: str = "21:00-08:00",
        zone: tzinfo | None = None,
        executable: Path | None = None,
        active_keys: ActiveKeys | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._redactor = redactor
        self._http = http
        self._notifier = notifier or SystemNotifier()
        self._macos = macos
        self._webhook_url = webhook_url
        self._quiet = parse_quiet_hours(quiet_hours)
        self._zone = zone
        # ``sys.prefix`` is the venv root (cli.default_venv_root).
        self._executable = executable or Path(sys.prefix) / "bin" / "research-mcp"
        self._active_keys = active_keys
        # Keys being delivered now: the lock covers only the dedupe check and this set, so
        # a slow channel never blocks another notice (5.8 step 2).
        self._lock = asyncio.Lock()
        self._pending: set[str] = set()

    # Text and time

    def clean(self, text: str) -> str:
        """Redact once, then cut URL queries (5.8 step 1; HLTH-FR-34)."""
        return strip_url_queries(self._redactor.redact(text))

    def _local(self, when: datetime) -> datetime:
        return when.astimezone(self._zone) if self._zone is not None else when.astimezone()

    def quiet_now(self) -> bool:
        return in_quiet_hours(
            self._local(self._clock.now()).time().replace(tzinfo=None), self._quiet
        )

    # emit

    # @spec HLTH-30, HLTH-33, HLTH-34
    async def emit(self, event: HealthEvent) -> NotificationRow | None:
        """Redact, dedupe, hold in quiet hours or deliver, then store (5.8). Returns the
        stored row, or ``None`` when a notice with this dedupe key already exists. A channel
        failure is recorded in ``channels_json`` and never raises."""
        if not await self._reserve(event.dedupe_key):
            return None
        try:
            hold = self.quiet_now() and not (event.install_critical or event.urgent)
            return await self._store_and_deliver(event, hold=hold)
        finally:
            self._pending.discard(event.dedupe_key)

    async def _reserve(self, key: str) -> bool:
        """Claim ``key`` unless it is stored or being delivered."""
        async with self._lock:
            if key in self._pending:
                return False
            if await self._store.notification_by_dedupe_key(key) is not None:
                return False
            self._pending.add(key)
            return True

    async def _store_and_deliver(self, event: HealthEvent, *, hold: bool) -> NotificationRow:
        subject, body = self.clean(event.subject), self.clean(event.body)
        ui_path = safe_ui_path(event.ui_path) if event.ui_path is not None else None
        now = self._clock.now()
        delivered: list[Channel] = []
        failed: list[Channel] = []
        if not hold:
            clean = HealthEvent(
                event.kind,
                subject,
                event.severity,
                ui_path,
                event.dedupe_key,
                body=body,
                urgent=event.urgent,
                install_critical=event.install_critical,
            )
            for channel, ok in await self._deliver(clean, now):
                (delivered if ok else failed).append(channel)
        row = NotificationRow(
            notification_id=str(ULID()),
            ts=now,
            kind=event.kind,
            severity=event.severity,
            subject=subject,
            body=body,
            ui_path=ui_path,
            channels_json=json.dumps({"held": hold, "delivered": delivered, "failed": failed}),
            dedupe_key=event.dedupe_key,
        )
        await self._store.notification_put(row)
        return row

    async def _deliver(self, event: HealthEvent, now: datetime) -> list[tuple[Channel, bool]]:
        results: list[tuple[Channel, bool]] = []
        if self._macos:
            results.append(("macos", await self._send_macos(event)))
        if self._webhook_url:
            results.append(("webhook", await self._send_webhook(event, now)))
        return results

    # Channels

    # @spec HLTH-32
    async def _send_macos(self, event: HealthEvent) -> bool:
        """``terminal-notifier`` if found, else (or when it fails) ``osascript`` once."""
        try:
            tool = await asyncio.to_thread(self._notifier.which, "terminal-notifier")
            if tool is not None:
                argv = terminal_notifier_argv(
                    tool,
                    event.subject,
                    event.body,
                    event.dedupe_key,
                    event.ui_path,
                    self._executable,
                )
                code = await self._notifier.run(argv)
                if code == 0:
                    return True
                _log.warning("notify.macos_failed", extra={"tool": "terminal-notifier", "rc": code})
            found = await asyncio.to_thread(self._notifier.which, "osascript")
            osa = found or "/usr/bin/osascript"
            code = await self._notifier.run(osascript_argv(osa, event.subject, event.body))
            if code == 0:
                return True
            _log.warning("notify.macos_failed", extra={"tool": "osascript", "rc": code})
        except Exception as exc:  # noqa: BLE001 (a channel never raises into the caller, 5.8)
            _log.warning("notify.macos_failed", extra={"error": type(exc).__name__})
        return False

    def webhook_payload(self, event: HealthEvent, now: datetime) -> WebhookPayload:
        return WebhookPayload(
            type=event.kind,
            severity=event.severity,
            install_critical=event.install_critical,
            subject=event.subject,
            body=event.body,
            ui_path=safe_ui_path(event.ui_path) if event.ui_path is not None else None,
            ts=_iso(now),
        )

    # @spec HLTH-32
    async def _send_webhook(self, event: HealthEvent, now: datetime) -> bool:
        """POST the contract payload through ``HttpClient``; the client puts the Keychain
        token in the ``Authorization`` header for the webhook's origin only."""
        url = self._webhook_url
        if url is None or self._http is None:
            _log.warning("notify.webhook_failed", extra={"code": "not_wired"})
            return False
        try:
            webhook_policy(url)  # the scheme and host rule, before any byte is sent
        except ValueError:
            _log.warning("notify.webhook_failed", extra={"code": "bad_url"})
            return False
        try:
            payload = self.webhook_payload(event, now).model_dump(mode="json")
            await self._http.post_json(url, source=WEBHOOK_SOURCE, json=payload)
        except HttpError as exc:
            status = exc.status or 0
            if exc.code is ErrorCode.UPSTREAM_ERROR and 200 <= status < 300:
                return True  # any 2xx is success; the answer need not be JSON
            _log.warning(
                "notify.webhook_failed", extra={"code": exc.code.value, "status": exc.status}
            )
            return False
        except Exception as exc:  # noqa: BLE001 (a channel never raises into the caller, 5.8)
            _log.warning("notify.webhook_failed", extra={"error": type(exc).__name__})
            return False
        return True

    # Digest

    # @spec HLTH-31
    async def digest(self) -> NotificationRow | None:
        """The 08:00 job: one ``digest`` notice with the held notices and the unresolved
        items, minus acknowledged and snoozed ones, at most 20 lines. It is sent even inside
        quiet hours. Nothing is sent when nothing is held or unresolved, or when today's
        digest exists. Afterwards held rows are no longer held (5.8)."""
        now = self._clock.now()
        key = f"digest:{self._local(now).date().isoformat()}"
        if not await self._reserve(key):
            return None
        try:
            return await self._build_digest(key, now)
        finally:
            self._pending.discard(key)

    async def _build_digest(self, key: str, now: datetime) -> NotificationRow | None:
        rows = await self._store.notification_list()
        dismissed = [r for r in rows if self._dismissed(r, now)]
        held = [r for r in rows if _channels(r).get("held") is True]
        lines = [f"[{r.severity}] {r.subject}" for r in held if r not in dismissed]
        for item in await self._unresolved():
            covered = [
                r
                for r in (*dismissed, *held)
                if r.ts >= item.since and r.dedupe_key.startswith(item.prefixes)
            ]
            if not covered:
                lines.append(item.line)
        if not lines:
            await self._release(held)
            return None
        count = len(lines)
        if count > DIGEST_MAX_LINES:
            lines = [*lines[: DIGEST_MAX_LINES - 1], f"and {count - DIGEST_MAX_LINES + 1} more"]
        noun = "item" if count == 1 else "items"
        event = HealthEvent(
            "digest",
            f"Daily digest: {count} unresolved {noun}",
            "info",
            DIGEST_UI_PATH,
            key,
            body="\n".join(lines),
        )
        row = await self._store_and_deliver(event, hold=False)
        await self._release(held)
        return row

    async def _release(self, held: Sequence[NotificationRow]) -> None:
        for row in held:
            channels = {**_channels(row), "held": False}
            await self._store.notification_update(
                row.notification_id, channels_json=json.dumps(channels)
            )

    async def _unresolved(self) -> list[_Item]:
        items: list[_Item] = []
        for s in await self._store.source_health_list():
            if s.state not in _SOURCE_FINE:
                items.append(self._source_item(s))
        for c in await self._store.credential_list():
            if c.state not in _CREDENTIAL_FINE:
                items.append(self._credential_item(c))
        return items

    def _source_item(self, row: SourceHealthRow) -> _Item:
        reason = f": {row.reason}" if row.reason else ""
        local = _LOCAL_KINDS.get(row.source)
        prefixes = (f"{local}:",) if local else tuple(f"{k}:{row.source}:" for k in _SOURCE_KINDS)
        line = self.clean(f"[{row.state}] {row.source}{reason}")
        return _Item(line, prefixes, row.updated_at)

    def _credential_item(self, row: CredentialRow) -> _Item:
        prefixes = tuple(f"{k}:{row.name}:" for k in _CREDENTIAL_KINDS)
        if row.state == "keychain_locked":
            prefixes += ("keychain_locked:",)
        line = self.clean(f"[{row.state}] credential {row.name}")
        return _Item(line, prefixes, row.updated_at)

    # Acknowledge, snooze and the banner feed

    @staticmethod
    def _dismissed(row: NotificationRow, now: datetime) -> bool:
        snoozed = row.snoozed_until is not None and row.snoozed_until > now
        return row.acknowledged_at is not None or snoozed

    # @spec HLTH-35
    async def acknowledge(self, notification_id: str) -> NotificationRow:
        """Set ``acknowledged_at`` (a UI action); a missing id raises ``KeyError``."""
        return await self._store.notification_acknowledge(notification_id, self._clock.now())

    # @spec HLTH-35
    async def snooze(self, notification_id: str, days: int) -> NotificationRow:
        """Set ``snoozed_until = now + days`` for 1 to 30 days (a UI action)."""
        if isinstance(days, bool) or not SNOOZE_MIN_DAYS <= days <= SNOOZE_MAX_DAYS:
            raise ValueError("snooze takes 1 to 30 days")
        until = self._clock.now() + timedelta(days=days)
        return await self._store.notification_snooze(notification_id, until)

    # @spec HLTH-35
    async def banners(self) -> list[NotificationRow]:
        """Active, unacknowledged and unsnoozed notices, newest first. "Active" comes from
        ``active_keys`` (``HealthService.active_keys()``, 5.8); with no key source wired the
        feed is empty rather than showing resolved notices."""
        if self._active_keys is None:
            return []
        active = set(await self._active_keys())
        now = self._clock.now()
        rows = await self._store.notification_list()
        shown = [r for r in rows if r.dedupe_key in active and not self._dismissed(r, now)]
        return shown[::-1]


__all__ = [
    "WEBHOOK_SOURCE",
    "NotifierPort",
    "NotifyService",
    "SystemNotifier",
    "WebhookPayload",
    "in_quiet_hours",
    "osascript_argv",
    "parse_quiet_hours",
    "safe_ui_path",
    "strip_url_queries",
    "terminal_notifier_argv",
    "webhook_policy",
]
