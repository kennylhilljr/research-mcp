"""Unit tests of the notify service: the macOS argv, the webhook, quiet hours, redaction,
acknowledge and snooze (LLD-health-v3 5.8). Every secret here is a fake made for the test;
the webhook goes to an ``httpx.MockTransport``."""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
import time as time_module
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import cast

import httpx
import pytest

from research_mcp.core.models import CallRecord
from research_mcp.core.specs import SourcePolicy
from research_mcp.platform.http import HttpClient
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import Secret, SecretRef
from research_mcp.platform.stores import STATE_MIGRATIONS, Database, Migrator, StateStore
from research_mcp.services import notify as notify_module
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.notify import (
    WEBHOOK_SOURCE,
    NotifyService,
    SystemNotifier,
    in_quiet_hours,
    osascript_argv,
    parse_quiet_hours,
    safe_ui_path,
    strip_url_queries,
    terminal_notifier_argv,
    webhook_policy,
)
from research_mcp.testing.clock import FakeClock, FakeSleeper
from research_mcp.testing.notifier import FakeNotifier

# 15:00 UTC is outside the default quiet hours; 03:00 UTC is inside (zone is UTC).
DAY = datetime(2026, 12, 1, 15, tzinfo=UTC)
NIGHT = datetime(2026, 12, 2, 3, tzinfo=UTC)
WEBHOOK = "https://inbox.example.org/hooks/research"
WEBHOOK_TOKEN_VALUE = "whk-test-token-7d1e0c"  # noqa: S105 (a fake made for this test)
LOGIN_TOKEN = "login-test-token-a9f3"  # noqa: S105 (a fake one-time login token)
EXE = Path("/opt/venv/bin/research-mcp")


def event(
    key: str = "source_down:crossref:20261201T150000Z",
    *,
    kind: str = "source_down",
    severity: str = "critical",
    subject: str = "Crossref is down",
    body: str = "Three probes failed.",
    ui_path: str | None = "/ui/sources/crossref",
    urgent: bool = False,
    install_critical: bool = False,
) -> HealthEvent:
    return HealthEvent(
        kind,  # type: ignore[arg-type]
        subject,
        severity,  # type: ignore[arg-type]
        ui_path,
        key,
        body=body,
        urgent=urgent,
        install_critical=install_critical,
    )


class Policies:
    def policy(self, source: str) -> SourcePolicy:
        assert source == WEBHOOK_SOURCE
        return webhook_policy(WEBHOOK)


class Creds:
    def secret_for(self, source: str) -> Secret | None:
        assert source == WEBHOOK_SOURCE
        return Secret(
            SecretRef.parse("keychain:research-mcp/NOTIFY_WEBHOOK_TOKEN"), WEBHOOK_TOKEN_VALUE
        )


class Sink:
    def __init__(self) -> None:
        self.calls: list[CallRecord] = []

    def record(self, call: CallRecord) -> None:
        self.calls.append(call)


class Wire(httpx.AsyncByteStream):
    """A body as a network transport hands it over: raw and not yet read."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body


class WireTransport(httpx.MockTransport):
    """``httpx.MockTransport`` whose bodies arrive unread, as a network transport's do."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        raw = b"".join(cast(Iterable[bytes], response.stream))
        return httpx.Response(response.status_code, headers=response.headers, stream=Wire(raw))


def webhook_client(
    clock: FakeClock, upstream: Callable[[httpx.Request], httpx.Response]
) -> HttpClient:
    return HttpClient(
        Policies(), Creds(), Sink(), clock, FakeSleeper(clock), None, WireTransport(upstream)
    )


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[StateStore]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield StateStore(db)
    await db.close()


def service(
    store: StateStore,
    clock: FakeClock,
    notifier: FakeNotifier | None = None,
    *,
    redactor: Redactor | None = None,
    http: HttpClient | None = None,
    webhook_url: str | None = None,
    macos: bool = True,
) -> NotifyService:
    return NotifyService(
        store,
        clock,
        redactor or Redactor(),
        http=http,
        notifier=notifier or FakeNotifier(),
        macos=macos,
        webhook_url=webhook_url,
        zone=UTC,
        executable=EXE,
    )


# HLTH-32: the macOS notifier and the webhook


def test_macos_argv_has_no_token() -> None:
    """@spec HLTH-32: the terminal-notifier argv is LLD 2.5's list, opens the UI through
    ``research-mcp ui --path`` and carries no login or webhook token; a path with a query
    is replaced by ``/ui/``."""
    argv = terminal_notifier_argv(
        "terminal-notifier",
        "Crossref is down",
        "Three probes failed.",
        "source_down:crossref:20261201T150000Z",
        "/ui/sources/crossref",
        EXE,
    )
    assert argv == [
        "terminal-notifier",
        "-title",
        "Research MCP",
        "-subtitle",
        "Crossref is down",
        "-message",
        "Three probes failed.",
        "-group",
        "research-mcp-source_down:crossref:20261201T150000Z",
        "-execute",
        "/opt/venv/bin/research-mcp ui --path /ui/sources/crossref",
    ]
    assert shlex.split(argv[-1]) == [str(EXE), "ui", "--path", "/ui/sources/crossref"]
    for path in (f"/ui/login?token={LOGIN_TOKEN}", "/ui/x#frag", "/api/status", "/ui/../api"):
        risky = terminal_notifier_argv("tn", "s", "b", "k", path, EXE)
        assert risky[-1] == "/opt/venv/bin/research-mcp ui --path /ui/"
        assert not any(LOGIN_TOKEN in a or "token" in a for a in risky)
    # A shell metacharacter in an allowed path stays quoted inside the -execute string.
    assert safe_ui_path("/ui/a;b") == "/ui/"
    assert safe_ui_path(None) == "/ui/"
    # An empty body would make terminal-notifier read stdin; the subject is used instead.
    assert terminal_notifier_argv("tn", "Subject", "", "k", None, EXE)[6] == "Subject"


async def test_macos_channel_runs_terminal_notifier(store: StateStore) -> None:
    """@spec HLTH-32: when terminal-notifier is installed the service runs only it, with
    the event's group and click-through path."""
    notifier = FakeNotifier()
    row = await service(store, FakeClock(DAY), notifier).emit(event())
    assert row is not None
    assert notifier.tools() == ["terminal-notifier"]
    assert "research-mcp-source_down:crossref:20261201T150000Z" in notifier.runs[0]
    assert json.loads(row.channels_json) == {"held": False, "delivered": ["macos"], "failed": []}


async def test_osascript_fallback(store: StateStore) -> None:
    """@spec HLTH-32: without terminal-notifier, or when it fails, the service runs the
    fixed osascript once, with the text as arguments after ``--`` and not in the script."""
    text = 'Quote " and -e do shell script "x"'
    argv = osascript_argv("/usr/bin/osascript", text, "-body")
    assert argv[:7] == [
        "/usr/bin/osascript",
        "-e",
        "on run argv",
        "-e",
        'display notification (item 2 of argv) with title "Research MCP" subtitle (item 1 of argv)',
        "-e",
        "end run",
    ]
    assert argv[7:] == ["--", text, "-body"]

    absent = FakeNotifier(installed=["osascript"])
    await service(store, FakeClock(DAY), absent).emit(event("k:absent"))
    assert absent.tools() == ["osascript"]

    failing = FakeNotifier(codes={"terminal-notifier": 1})
    await service(store, FakeClock(DAY), failing).emit(event("k:failing"))
    assert failing.tools() == ["terminal-notifier", "osascript"]

    both = FakeNotifier(codes={"terminal-notifier": 1, "osascript": 1})
    row = await service(store, FakeClock(DAY), both).emit(event("k:both"))
    assert row is not None
    assert json.loads(row.channels_json)["failed"] == ["macos"]


async def test_webhook_payload_and_header(store: StateStore) -> None:
    """@spec HLTH-32: the webhook gets the contract payload with the Keychain token in the
    Authorization header and never in the URL; ``http`` is refused unless the host is
    loopback."""
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    clock = FakeClock(DAY)
    http = webhook_client(clock, upstream)
    try:
        svc = service(store, clock, macos=False, http=http, webhook_url=WEBHOOK)
        row = await svc.emit(event(ui_path="/ui/sources/crossref?x=1"))
    finally:
        await http.aclose()
    assert row is not None
    assert json.loads(row.channels_json)["delivered"] == ["webhook"]
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == WEBHOOK
    assert WEBHOOK_TOKEN_VALUE not in str(request.url)
    assert request.headers["Authorization"] == f"Bearer {WEBHOOK_TOKEN_VALUE}"
    assert json.loads(request.content) == {
        "type": "source_down",
        "severity": "critical",
        "install_critical": False,
        "subject": "Crossref is down",
        "body": "Three probes failed.",
        "ui_path": "/ui/",
        "ts": "2026-12-01T15:00:00Z",
    }
    assert WEBHOOK_TOKEN_VALUE not in request.content.decode()

    policy = webhook_policy("http://127.0.0.1:8787/hook")
    assert policy.hosts == frozenset({"127.0.0.1"})
    assert policy.auth is not None
    assert policy.auth.origins == ("http://127.0.0.1:8787",)
    assert policy.auth.placement == "bearer"
    assert policy.timeout_s == 5.0
    webhook_policy("http://localhost/hook")
    webhook_policy("http://[::1]:9000/hook")
    for bad in (
        "http://inbox.example.org/hook",
        "ftp://inbox.example.org/hook",
        "https://user:pw@inbox.example.org/hook",
        f"https://inbox.example.org/hook?token={WEBHOOK_TOKEN_VALUE}",
        "https://inbox.example.org/hook#frag",
    ):
        with pytest.raises(ValueError) as caught:
            webhook_policy(bad)
        assert WEBHOOK_TOKEN_VALUE not in str(caught.value)
        assert "example.org" not in str(caught.value)


async def test_webhook_refused_or_failing_never_raises(store: StateStore) -> None:
    """@spec HLTH-32: an ``http`` webhook to a remote host is never called, and a failing
    webhook is recorded as failed; the notice is still stored."""
    calls: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    clock = FakeClock(DAY)
    http = webhook_client(clock, upstream)
    try:
        insecure = service(store, clock, macos=False, http=http, webhook_url="http://x.org/h")
        row = await insecure.emit(event("k:insecure"))
        assert row is not None
        assert json.loads(row.channels_json)["failed"] == ["webhook"]
        assert calls == []
        failing = service(store, clock, macos=False, http=http, webhook_url=WEBHOOK)
        row = await failing.emit(event("k:failing"))
    finally:
        await http.aclose()
    assert row is not None
    assert json.loads(row.channels_json)["failed"] == ["webhook"]
    assert len(calls) == 3  # the client's three attempts: at most 2 retries
    assert await store.notification_by_dedupe_key("k:failing") is not None


async def test_system_notifier_runs_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """@spec HLTH-32: the real notifier runs the argv as a list, reports the exit code, and
    kills a child that outlives the timeout."""
    runner = SystemNotifier()
    assert await runner.run([sys.executable, "-c", "raise SystemExit(3)"]) == 3
    assert await runner.run([sys.executable, "-c", "pass", "; exit 9"]) == 0
    assert await runner.run(["/nonexistent/terminal-notifier"]) == 127
    monkeypatch.setattr(notify_module, "NOTIFIER_TIMEOUT_S", 0.2)
    assert await runner.run([sys.executable, "-c", "import time; time.sleep(30)"]) == -1


# HLTH-33: quiet hours


def test_quiet_window_parsing() -> None:
    """@spec HLTH-33: quiet hours may cross midnight, and equal start and end means none."""
    window = parse_quiet_hours("21:00-08:00")
    assert window == (time(21), time(8))
    assert in_quiet_hours(time(23, 30), window)
    assert in_quiet_hours(time(7, 59), window)
    assert not in_quiet_hours(time(8), window)
    assert not in_quiet_hours(time(12), window)
    assert in_quiet_hours(time(13), parse_quiet_hours("12:00-14:00"))
    assert not in_quiet_hours(time(14), parse_quiet_hours("12:00-14:00"))
    assert parse_quiet_hours("08:00-08:00") is None
    assert not in_quiet_hours(time(3), None)


async def test_quiet_hours_hold_all_but_install_critical_urgent_and_recent_invalid(
    store: StateStore,
) -> None:
    """@spec HLTH-33: in quiet hours a notice is stored as held and sent nowhere, except an
    ``install_critical`` one and an ``urgent`` one (an invalid credential used in the last
    hour), which are delivered at once."""
    notifier = FakeNotifier()
    svc = service(store, FakeClock(NIGHT), notifier)
    held = await svc.emit(event("source_down:crossref:1"))
    stale_invalid = await svc.emit(
        event("credential_invalid:SERPAPI_API_KEY:1", kind="credential_invalid")
    )
    assert held is not None and stale_invalid is not None
    assert json.loads(held.channels_json) == {"held": True, "delivered": [], "failed": []}
    assert json.loads(stale_invalid.channels_json)["held"] is True
    assert notifier.runs == []

    recent_invalid = await svc.emit(
        event("credential_invalid:GITHUB_TOKEN:1", kind="credential_invalid", urgent=True)
    )
    daemon = await svc.emit(
        event("daemon_down:abc", kind="daemon_down", install_critical=True, ui_path=None)
    )
    assert recent_invalid is not None and daemon is not None
    assert json.loads(recent_invalid.channels_json)["delivered"] == ["macos"]
    assert json.loads(daemon.channels_json)["delivered"] == ["macos"]
    assert len(notifier.runs) == 2


async def test_expiry_critical_row_is_held_in_quiet_hours_and_in_digest(
    store: StateStore,
) -> None:
    """@spec HLTH-33: a credential ``critical`` by row severity (3 days left) is held in
    quiet hours like any other notice, and the morning digest carries it."""
    clock = FakeClock(NIGHT)
    notifier = FakeNotifier()
    svc = service(store, clock, notifier)
    row = await svc.emit(
        event(
            "credential_expiring:GITHUB_TOKEN:2026-12-05:3",
            kind="credential_expiring",
            subject="Credential GITHUB_TOKEN expires in 3 days",
        )
    )
    assert row is not None and row.severity == "critical"
    assert json.loads(row.channels_json)["held"] is True
    assert notifier.runs == []
    clock.advance(5 * 3600)  # 08:00, the digest job
    digest = await svc.digest()
    assert digest is not None
    assert "[critical] Credential GITHUB_TOKEN expires in 3 days" in digest.body
    assert len(notifier.runs) == 1
    released = await store.notification_get(row.notification_id)
    assert released is not None
    assert json.loads(released.channels_json)["held"] is False


# HLTH-34: no secret and no URL query in the text


async def test_text_has_no_secret_or_url_query(store: StateStore) -> None:
    """@spec HLTH-34: subject and body are redacted and every URL is cut at its query
    before any channel (macOS, webhook, store) sees them."""
    registered = "serp-test-key-9f8e7d"
    redactor = Redactor()
    redactor.register(Secret(SecretRef.parse("keychain:research-mcp/SERPAPI_API_KEY"), registered))
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    clock = FakeClock(DAY)
    http = webhook_client(clock, upstream)
    notifier = FakeNotifier()
    leaky = event(
        subject=f"Key {registered} failed at https://serpapi.com/search?api_key={registered}",
        body=(
            "See https://api.example.org/v1/items?token=abc#frag and "
            "www.example.org/path?q=1 with ghp_testtoken0000000000000000000000a1b2"
        ),
    )
    try:
        svc = NotifyService(
            store,
            clock,
            redactor,
            http=http,
            notifier=notifier,
            webhook_url=WEBHOOK,
            zone=UTC,
            executable=EXE,
        )
        row = await svc.emit(leaky)
    finally:
        await http.aclose()
    assert row is not None
    assert row.subject == "Key [REDACTED] failed at https://serpapi.com/search"
    assert row.body == (
        "See https://api.example.org/v1/items and www.example.org/path with [REDACTED]"
    )
    texts = [*notifier.runs[0], seen[0].content.decode()]
    for text in texts:
        assert registered not in text
        assert "ghp_" not in text
        assert "?" not in text
        assert "token=abc" not in text
    assert strip_url_queries("plain text? yes") == "plain text? yes"
    assert strip_url_queries("see api.example.org/v1?token=abc now") == (
        "see api.example.org/v1 now"
    )
    assert strip_url_queries("(at https://x.org/a?k=v).") == "(at https://x.org/a)."
    assert strip_url_queries("host.example.org:8080/p#frag") == "host.example.org:8080/p"
    assert strip_url_queries("example.com?token=abc") == "example.com"
    assert strip_url_queries("localhost:8765/ui/?t=1 and 127.0.0.1:8765/x?t=2") == (
        "localhost:8765/ui/ and 127.0.0.1:8765/x"
    )
    assert strip_url_queries("Is it down? Yes. Really?") == "Is it down? Yes. Really?"
    assert strip_url_queries('url="https://x.org/a?k=v"') == 'url="https://x.org/a"'
    for leaky, cut in (
        ("url=example.com/p?t=1", "url=example.com/p"),
        ('{"url":"example.com/p?t=1"}', '{"url":"example.com/p"}'),
        ("[link](example.com/p?t=1)", "[link](example.com/p)"),
        ("a,example.com/p?t=1", "a,example.com/p"),
        ("GET /search?u=https://x.org/p?token=abc", "GET /search?u=https://x.org/p"),
        ("see?https://x.org/p?token=abc", "see?https://x.org/p"),
        ("https://x.org/a?k=a)b=secret", "https://x.org/a"),
        ("https://x.org/a?k=v.", "https://x.org/a."),
        ("mailto:a@b.com?subject=x", "mailto:a@b.com"),
        ("MAILTO:bob?body=secret", "MAILTO:bob"),
        ("magnet:?xt=urn:btih:abc&tr=secret", "magnet:"),
        ("tel:+1555?x=secret", "tel:+1555"),
        ("Note: is it down?", "Note: is it down?"),
        ("example.com.?t=1", "example.com."),
        ("(https://x.org/a?k=[REDACTED])", "(https://x.org/a)"),
        ("(see https://x.org/a?)", "(see https://x.org/a?)"),
        ("Did you open report.pdf?", "Did you open report.pdf?"),
        ("LOCALHOST:8080/a?x=1", "LOCALHOST:8080/a"),
        ("localhost.example.com?token=abc", "localhost.example.com"),
        ("localhost-api.example.com/x?token=abc", "localhost-api.example.com/x"),
        ("https://x.org/a#token=abc", "https://x.org/a"),
        ("https://x.org/" + "a/" * 1100 + "?token=abc", "https://x.org/" + "a/" * 1100),
        ("x.org/" + "a/" * 1100 + "?token=abc", "x.org/" + "a/" * 1100),
        ("https://x.org/" + "a" * 2100 + "#token=abc", "https://x.org/" + "a" * 2100),
    ):
        assert strip_url_queries(leaky) == cut, leaky
    n = 100_000  # quadratic code takes minutes here; linear code well under 3 s
    hostile = (
        "a." * n + "?x=1",
        "a://" * n + "?x=1",
        "a,b?" * n,
        "a?)" * n,
        "http?" * n,
        "https://x.org/?" + ")" * n + "x",
        "https://x.org/?" + ")" * n,
    )
    for long_text in hostile:
        started = time_module.perf_counter()
        strip_url_queries(long_text)
        assert time_module.perf_counter() - started < 3.0, long_text[:8]  # linear time


async def test_concurrent_duplicates_store_and_send_once(store: StateStore) -> None:
    """@spec HLTH-30: the same event raised twice at once is delivered and stored once."""
    notifier = FakeNotifier()
    svc = service(store, FakeClock(DAY), notifier)
    rows = await asyncio.gather(svc.emit(event()), svc.emit(event()))
    assert sum(row is not None for row in rows) == 1
    assert len(notifier.runs) == 1
    assert len(await store.notification_list()) == 1


# HLTH-35: acknowledged and snoozed state


async def test_ack_and_snooze_persist(store: StateStore) -> None:
    """@spec HLTH-35: acknowledge and snooze are stored on the row, survive a new service
    over the same database, leave the banner and the digest, and snooze takes 1 to 30
    days."""
    clock = FakeClock(DAY)
    keys = {"source_down:crossref:1", "source_down:arxiv:1", "source_down:dblp:1"}

    async def active() -> set[str]:
        return keys

    svc = NotifyService(
        store, clock, Redactor(), notifier=FakeNotifier(), zone=UTC, active_keys=active
    )
    a = await svc.emit(event("source_down:crossref:1", subject="Crossref is down"))
    b = await svc.emit(event("source_down:arxiv:1", subject="arXiv is down"))
    c = await svc.emit(event("source_down:dblp:1", subject="dblp is down"))
    assert a is not None and b is not None and c is not None
    await svc.acknowledge(a.notification_id)
    await svc.snooze(b.notification_id, 3)
    for days in (0, 31, -1):
        with pytest.raises(ValueError):
            await svc.snooze(c.notification_id, days)
    with pytest.raises(KeyError):
        await svc.acknowledge("missing")

    again = NotifyService(
        store, clock, Redactor(), notifier=FakeNotifier(), zone=UTC, active_keys=active
    )
    stored_a = await store.notification_get(a.notification_id)
    stored_b = await store.notification_get(b.notification_id)
    assert stored_a is not None and stored_a.acknowledged_at == DAY
    assert stored_b is not None and stored_b.snoozed_until == DAY + timedelta(days=3)
    assert [r.dedupe_key for r in await again.banners()] == ["source_down:dblp:1"]

    # Nothing is held and no state row is unresolved, so there is no digest.
    assert await again.digest() is None
    clock.advance(4 * 86400)  # the snooze ends; the acknowledgement stays
    assert [r.dedupe_key for r in await again.banners()] == [
        "source_down:dblp:1",
        "source_down:arxiv:1",
    ]
    keys.discard("source_down:dblp:1")  # resolved: no longer active
    assert [r.dedupe_key for r in await again.banners()] == ["source_down:arxiv:1"]


async def test_banners_empty_without_active_keys(store: StateStore) -> None:
    """@spec HLTH-35: with no ``active_keys`` source wired the banner feed is empty."""
    svc = service(store, FakeClock(DAY))
    await svc.emit(event())
    assert await svc.banners() == []
