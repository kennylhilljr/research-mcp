"""The shared HTTP client: host policy, scoped credentials, rate limits, retries, byte cap
and call telemetry (LLD-platform-v2 2.2, 4.4, 5.3 and 6.1).

``post_mcp`` is the one exchange the upstream MCP client (``platform/mcp_client.py``) needs:
a JSON-RPC POST whose reply is ``application/json`` or ``text/event-stream`` and whose
``Mcp-Session-Id`` header names the session (MCP streamable HTTP; LLD-sources-v3 5.6). It
goes through the same policy, rate limit, byte cap, retries and telemetry as every call.

Adapters reach the network only through ``HttpPort``. ``HttpClient`` is its one
implementation; the daemon builds one and shares it, so the per-source rate limits in its
``RateRegistry`` hold across every client of the daemon.

Nothing here puts a URL, an upstream body or exception text into an ``HttpError`` or a log
record: errors carry a code, a status and at most a fixed detail, and the log gets the
source, operation, status, error code and attempt (SEC-9, SEC-10).
"""

from __future__ import annotations

import json as _json
import logging
import math
import random
import re
import time
import zlib
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Protocol, cast

import anyio
import httpx

from research_mcp.core.context import correlation_id
from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import AuthUse, CallRecord, Clock, JsonValue, Sleeper, TextResponse
from research_mcp.core.specs import SourcePolicy
from research_mcp.platform.ratelimit import RateRegistry
from research_mcp.platform.secrets import Secret
from research_mcp.version import __version__

MAX_ATTEMPTS = 3
MAX_RETRY_AFTER_S = 60.0
BACKOFF_BASE_S = 0.5
MAX_CONNECTIONS = 50
MAX_CONNECTIONS_PER_HOST = 8
RETRIED_5XX = frozenset({500, 502, 503, 504})
CRED_EXPIRY_HEADER = "github-authentication-token-expiration"
# The Google sign-in goes only to the Vertex origin, with the project that pays for the call.
VERTEX_ORIGIN = "https://discoveryengine.googleapis.com"
USER_PROJECT_HEADER = "X-Goog-User-Project"
# The codings ``capped_body`` can inflate under a cap; nothing else is asked for.
ACCEPT_ENCODING = "gzip, deflate"
# MCP streamable HTTP: the session header and the reply types a client accepts.
MCP_SESSION_HEADER = "Mcp-Session-Id"
MCP_ACCEPT = "application/json, text/event-stream"

_WBITS = {"gzip": 16 + zlib.MAX_WBITS, "x-gzip": 16 + zlib.MAX_WBITS, "deflate": zlib.MAX_WBITS}
# Longer waits are reported as one day; they fail at once either way (MAX_RETRY_AFTER_S).
_MAX_WAIT_S = 86_400.0
_DEFAULT_PORTS = {"http": 80, "https": 443}
# A Vertex path is /<version>/projects/<project>/...; the project id comes from settings.
_PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9.:-]{0,99}")
_VERTEX = httpx.URL(VERTEX_ORIGIN)
# A session id is visible ASCII (MCP streamable HTTP); the length bound is a design value.
_SESSION_ID = re.compile(r"[\x21-\x7e]{1,1024}")
# Event stream lines end in CRLF, LF or CR, and nothing else (str.splitlines splits more).
_EVENT_LINE = re.compile(r"\r\n|\r|\n")
_log = logging.getLogger(__name__)


class PolicyResolver(Protocol):
    def policy(self, source: str) -> SourcePolicy: ...


class CredentialResolver(Protocol):
    def secret_for(self, source: str) -> Secret | None: ...


class CallSink(Protocol):
    def record(self, call: CallRecord) -> None: ...


class HttpPort(Protocol):
    async def get_json(
        self,
        url: str,
        *,
        source: str,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> JsonValue: ...

    async def post_json(
        self,
        url: str,
        *,
        source: str,
        json: JsonValue,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> JsonValue: ...

    async def get_text(
        self,
        url: str,
        *,
        source: str,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> TextResponse: ...


# @spec PLAT-39, PLAT-11
def build_user_agent(version: str, contact_email: str | None) -> str:
    """``research-mcp/<major>.<minor> (+mailto:<contact>)``; no mailto part without a contact."""
    major, minor = version.split(".")[:2]
    base = f"research-mcp/{major}.{minor}"
    return f"{base} (+mailto:{contact_email})" if contact_email else base


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    scheme = url.scheme.lower()
    return scheme, url.host.lower(), url.port or _DEFAULT_PORTS.get(scheme)


def _vertex_project(url: httpx.URL) -> str | None:
    """The project in a Vertex request path, which the instance settings put there."""
    parts = url.path.split("/")
    if len(parts) > 3 and parts[2] == "projects" and _PROJECT_ID.fullmatch(parts[3]):
        return parts[3]
    return None


def _is_ascii_number(value: str) -> bool:
    # str.isdigit also accepts digits such as "²" that float and int reject.
    return value.isascii() and value.isdigit()


def status_code(status: int) -> ErrorCode:
    """The code for a non-2xx status that no source classifier claimed (6.1)."""
    if status == 429:
        return ErrorCode.RATE_LIMITED
    if status in (401, 403):
        return ErrorCode.AUTH_FAILED
    if status == 404:
        return ErrorCode.NOT_FOUND
    return ErrorCode.UPSTREAM_ERROR


def _retry_after_s(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta seconds or an HTTP date).

    The header comes from upstream, so any value it holds gives a number or ``None``.
    """
    if value is None:
        return None
    value = value.strip()
    if _is_ascii_number(value):
        return min(float(value), _MAX_WAIT_S)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
        return None
    if when.tzinfo is None:
        # A "-0000" zone parses to a naive datetime; RFC 5322 reads it as UTC.
        when = when.replace(tzinfo=UTC)
    return min(max(0.0, (when - now).total_seconds()), _MAX_WAIT_S)


def _rl_remaining(headers: httpx.Headers) -> str | None:
    left = headers.get("x-ratelimit-remaining") or headers.get("ratelimit-remaining")
    limit = headers.get("x-ratelimit-limit") or headers.get("ratelimit-limit")
    if left is None:
        return None
    return f"{left}/{limit}" if limit is not None else left


class _Inflater:
    """Undoes each ``Content-Encoding`` layer with every layer's output held to the cap."""

    def __init__(self, content_encoding: str, cap: int, status: int) -> None:
        names = [name.strip().lower() for name in content_encoding.split(",")]
        names = [name for name in names if name and name != "identity"]
        if any(name not in _WBITS for name in names):
            raise HttpError(ErrorCode.UPSTREAM_ERROR, status=status, detail="content encoding")
        # The encoding applied last is the first one to undo.
        self._layers = [zlib.decompressobj(_WBITS[name]) for name in reversed(names)]
        self._sizes = [0] * len(self._layers)
        self._cap = cap
        self._status = status

    def feed(self, data: bytes) -> bytes:
        for index in range(len(self._layers)):
            data = self._step(index, data)
        return data

    def flush(self) -> bytes:
        data = b""
        for index, layer in enumerate(self._layers):
            data = self._step(index, data)
            data += self._count(index, layer.flush())
        return data

    def _step(self, index: int, data: bytes) -> bytes:
        # max_length stops inflation one byte past the cap, so a bomb never grows further.
        room = self._cap + 1 - self._sizes[index]
        try:
            out = self._layers[index].decompress(data, room)
        except zlib.error:
            raise HttpError(ErrorCode.UPSTREAM_ERROR, status=self._status) from None
        return self._count(index, out)

    def _count(self, index: int, out: bytes) -> bytes:
        self._sizes[index] += len(out)
        if self._sizes[index] > self._cap:
            raise HttpError(ErrorCode.TOO_LARGE, status=self._status)
        return out


# @spec PLAT-38
async def capped_body(response: httpx.Response, cap: int) -> AsyncGenerator[bytes]:
    """The decoded body in chunks; ``too_large`` once the raw or decoded size passes ``cap``.

    httpx's own decoders inflate a whole chunk at once, so a few hundred bytes of nested
    gzip grow to gigabytes before a count of decoded chunks sees them. This reads the raw
    bytes and inflates under ``_Inflater``; an encoding other than gzip or deflate fails
    with ``upstream_error``.
    """
    status = response.status_code
    declared = response.headers.get("content-length", "")
    if _is_ascii_number(declared) and int(declared) > cap:
        raise HttpError(ErrorCode.TOO_LARGE, status=status)
    inflater = _Inflater(response.headers.get("content-encoding", ""), cap, status)
    raw = 0
    async for chunk in response.aiter_raw():
        raw += len(chunk)
        if raw > cap:
            raise HttpError(ErrorCode.TOO_LARGE, status=status)
        yield inflater.feed(chunk)
    yield inflater.flush()


@dataclass(frozen=True)
class McpReply:
    """One MCP exchange: the status, the session the server named and its JSON-RPC messages."""

    status: int
    session_id: str | None
    messages: list[JsonValue]


def _media_type(headers: httpx.Headers) -> str:
    value: str = headers.get("content-type", "")
    return value.split(";")[0].strip().lower()


# @spec SRC-22
def parse_event_stream(content: bytes) -> list[JsonValue]:
    """The JSON messages of a ``text/event-stream`` body (the HTML event stream format).

    Each event's ``data`` lines are joined with newlines and parsed as JSON. Events whose
    type is not ``message``, comments, ``id`` and ``retry`` fields, events with empty data
    and an event the stream ends before dispatching (no blank line after it) are skipped,
    as the format says. A body that is not UTF-8 or an event that is not JSON is
    ``upstream_error``.
    """
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise HttpError(ErrorCode.UPSTREAM_ERROR, detail="malformed_body") from None
    text = text.removeprefix("\ufeff")
    messages: list[JsonValue] = []
    data: list[str] = []
    event = ""
    # The last piece follows the last line end: empty, or a line the stream cut off.
    # Neither is a blank line, so neither dispatches; what is pending at the end is dropped.
    for line in _EVENT_LINE.split(text)[:-1]:
        if line == "":
            if "".join(data) and event in ("", "message"):
                try:
                    messages.append(cast(JsonValue, _json.loads("\n".join(data))))
                except ValueError:
                    raise HttpError(ErrorCode.UPSTREAM_ERROR, detail="malformed_body") from None
            data, event = [], ""
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "data":
            data.append(value)
        elif name == "event":
            event = value
    return messages


def _mcp_messages(result: _Attempt) -> list[JsonValue]:
    """The JSON-RPC messages of a 2xx MCP reply: none, one, a batch, or an event stream."""
    media = _media_type(result.headers)
    if media == "text/event-stream":
        return parse_event_stream(result.content)
    if not result.content.strip():
        return []
    if media != "application/json":
        raise HttpError(ErrorCode.UPSTREAM_ERROR, status=result.status, detail="content type")
    try:
        body = cast(JsonValue, _json.loads(result.content))
    except ValueError:
        raise HttpError(ErrorCode.UPSTREAM_ERROR, status=result.status) from None
    return list(body) if isinstance(body, list) else [body]


def _session_id(headers: httpx.Headers) -> str | None:
    value: str | None = headers.get(MCP_SESSION_HEADER)
    if value is None:
        return None
    if not _SESSION_ID.fullmatch(value):
        raise HttpError(ErrorCode.UPSTREAM_ERROR, detail="session id")
    return value


@dataclass
class _Attempt:
    """What one attempt produced; ``error`` is ``None`` for a 2xx response."""

    status: int | None = None
    headers: httpx.Headers = field(default_factory=httpx.Headers)
    content: bytes = b""
    encoding: str | None = None
    error: HttpError | None = None
    retry: bool = False
    delay_s: float | None = None
    exception: str | None = None


class HttpClient:
    """The one ``HttpPort`` implementation (LLD-platform-v2 2.2)."""

    def __init__(
        self,
        policies: PolicyResolver,
        credentials: CredentialResolver,
        sink: CallSink,
        clock: Clock,
        sleeper: Sleeper,
        contact_email: str | None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._policies = policies
        self._credentials = credentials
        self._sink = sink
        self._clock = clock
        self._sleeper = sleeper
        self._user_agent = build_user_agent(__version__, contact_email)
        self._rates = RateRegistry(clock, sleeper)
        self._host_gates: dict[str, anyio.Semaphore] = {}
        self._client = httpx.AsyncClient(
            http2=True,
            limits=httpx.Limits(max_connections=MAX_CONNECTIONS),
            follow_redirects=False,
            transport=transport,
            # Proxy, netrc and CA settings come from settings, never from the environment:
            # source calls carry API keys (the downloader's transport does the same).
            trust_env=False,
        )

    async def __aenter__(self) -> HttpClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_json(
        self,
        url: str,
        *,
        source: str,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> JsonValue:
        result, _ = await self._request(
            "GET", "get_json", url, source, params, headers, None, max_bytes, auth
        )
        return self._parse_json(result)

    async def post_json(
        self,
        url: str,
        *,
        source: str,
        json: JsonValue,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> JsonValue:
        result, _ = await self._request(
            "POST", "post_json", url, source, params, headers, json, max_bytes, auth
        )
        return self._parse_json(result)

    async def get_text(
        self,
        url: str,
        *,
        source: str,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> TextResponse:
        result, public_url = await self._request(
            "GET", "get_text", url, source, params, headers, None, max_bytes, auth
        )
        try:
            text = result.content.decode(result.encoding or "utf-8", errors="replace")
        except LookupError:
            text = result.content.decode("utf-8", errors="replace")
        return TextResponse(
            url=public_url,
            status=result.status or 0,
            content_type=result.headers.get("content-type", ""),
            text=text,
        )

    # @spec SRC-22
    async def post_mcp(
        self,
        url: str,
        *,
        source: str,
        json: JsonValue,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        auth: AuthUse = AuthUse.SPEC,
    ) -> McpReply:
        """POST one JSON-RPC message to an MCP endpoint and read every reply message.

        The reply is read whole under the byte cap and the source's deadline, so the server
        must close the event stream after its response, as MCP streamable HTTP says it
        should. The ``Mcp-Session-Id`` the server sends is returned, never logged.
        """
        send_headers = {"Accept": MCP_ACCEPT, **(headers or {})}
        result, _ = await self._request(
            "POST", "post_mcp", url, source, None, send_headers, json, max_bytes, auth
        )
        return McpReply(
            status=result.status or 0,
            session_id=_session_id(result.headers),
            messages=_mcp_messages(result),
        )

    @staticmethod
    def _parse_json(result: _Attempt) -> JsonValue:
        try:
            return cast(JsonValue, _json.loads(result.content))
        except ValueError:
            raise HttpError(ErrorCode.UPSTREAM_ERROR, status=result.status) from None

    # @spec PLAT-35, PLAT-36, PLAT-38, PLAT-39, SEC-10
    async def _request(
        self,
        method: str,
        op: str,
        url: str,
        source: str,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str] | None,
        json: JsonValue | None,
        max_bytes: int | None,
        auth: AuthUse,
    ) -> tuple[_Attempt, str]:
        """Send with up to three attempts; return the 2xx result and the URL without secrets."""
        policy = self._policies.policy(source)
        target = self._checked_url(policy, op, url, params)
        public_url = str(target)
        send_headers = httpx.Headers(headers or {})
        send_headers["User-Agent"] = self._user_agent
        send_headers["Accept-Encoding"] = ACCEPT_ENCODING
        target = self._attach(policy, source, target, send_headers, auth)
        request = self._client.build_request(
            method,
            target,
            headers=send_headers,
            json=json if method == "POST" else None,
            timeout=policy.timeout_s,
        )
        cap = max_bytes if max_bytes is not None else policy.max_bytes
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result = await self._attempt(request, policy, op, cap, attempt)
            if result.error is None:
                return result, public_url
            if not result.retry or attempt == MAX_ATTEMPTS:
                _log.warning(
                    "upstream call failed",
                    extra={
                        "source": source,
                        "operation": op,
                        "status": result.status,
                        "error_code": result.error.code.value,
                        "attempt": attempt,
                        "exception": result.exception,
                    },
                )
                raise result.error
            delay = result.delay_s
            if delay is None:
                # Full jitter: uniform over [0, base * 2^(attempt - 1)]; not a security use.
                delay = random.uniform(0.0, BACKOFF_BASE_S * 2 ** (attempt - 1))  # noqa: S311
            await self._sleeper.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def _checked_url(
        self, policy: SourcePolicy, op: str, url: str, params: Mapping[str, str] | None
    ) -> httpx.URL:
        """The request URL with the caller's params, or ``blocked_by_policy`` (PLAT-36)."""
        try:
            target = httpx.URL(url)
            if params:
                target = target.copy_merge_params(dict(params))
        except (httpx.InvalidURL, TypeError, ValueError):
            target = None
        if (
            target is None
            or target.scheme not in _DEFAULT_PORTS
            or target.host.lower() not in policy.hosts
        ):
            _log.warning(
                "request blocked by host policy",
                extra={
                    "source": policy.source,
                    "operation": op,
                    "error_code": ErrorCode.BLOCKED_BY_POLICY.value,
                },
            )
            raise HttpError(ErrorCode.BLOCKED_BY_POLICY)
        return target

    # @spec SEC-8, SEC-9
    def _attach(
        self,
        policy: SourcePolicy,
        source: str,
        target: httpx.URL,
        headers: httpx.Headers,
        auth: AuthUse,
    ) -> httpx.URL:
        """Attach the source's secret only for a request to one of its spec origins."""
        spec = policy.auth
        if auth is AuthUse.NONE or spec is None:
            return target
        if _origin(target) not in {_origin(httpx.URL(origin)) for origin in spec.origins}:
            return target
        secret = self._credentials.secret_for(source)
        if secret is None:
            return target
        if spec.placement == "header":
            headers[spec.param] = secret.reveal()
        elif spec.placement == "bearer":
            headers["Authorization"] = f"Bearer {secret.reveal()}"
            if secret.ref.backend == "gcloud_adc" and _origin(target) == _origin(_VERTEX):
                project = _vertex_project(target)
                if project is not None:
                    headers[USER_PROJECT_HEADER] = project
        else:
            # Query placement only where the API offers nothing else; the URL is never logged.
            target = target.copy_merge_params({spec.param: secret.reveal()})
        return target

    def _host_gate(self, host: str) -> anyio.Semaphore:
        gate = self._host_gates.get(host)
        if gate is None:
            gate = anyio.Semaphore(MAX_CONNECTIONS_PER_HOST)
            self._host_gates[host] = gate
        return gate

    async def _attempt(
        self, request: httpx.Request, policy: SourcePolicy, op: str, cap: int, attempt: int
    ) -> _Attempt:
        async with self._rates.slot(policy.source, policy.rate), self._host_gate(request.url.host):
            ts = self._clock.now()
            started = time.perf_counter()
            result = await self._send(request, cap, policy.timeout_s)
            latency_ms = int((time.perf_counter() - started) * 1000)
        if result.error is None and result.status is not None and not 200 <= result.status < 300:
            self._classify(policy, result, ts)
        self._record(policy.source, op, attempt, ts, latency_ms, result)
        return result

    async def _send(self, request: httpx.Request, cap: int, timeout_s: float) -> _Attempt:
        """One exchange, streamed under the byte cap and one overall deadline.

        httpx's timeouts are per phase, so a server that drips bytes could hold the rate
        slot and the host gate indefinitely; ``fail_after`` bounds the whole exchange.
        Transport failures become codes.
        """
        result = _Attempt()
        try:
            with anyio.fail_after(timeout_s):
                response = await self._client.send(request, stream=True)
                try:
                    result.status = response.status_code
                    result.headers = response.headers
                    result.encoding = response.charset_encoding
                    body = [chunk async for chunk in capped_body(response, cap)]
                    result.content = b"".join(body)
                finally:
                    # Shielded: after the deadline the scope is cancelled, and the
                    # connection must still be released.
                    with anyio.CancelScope(shield=True):
                        await response.aclose()
        except HttpError as exc:
            result.error = exc
        except TimeoutError as exc:
            result.error = HttpError(ErrorCode.UPSTREAM_TIMEOUT)
            result.exception = type(exc).__name__
        except httpx.TimeoutException as exc:
            result.error = HttpError(ErrorCode.UPSTREAM_TIMEOUT)
            result.exception = type(exc).__name__
        except httpx.TransportError as exc:
            result.error = HttpError(ErrorCode.UPSTREAM_ERROR)
            result.retry = True
            result.exception = type(exc).__name__
        except httpx.HTTPError as exc:
            result.error = HttpError(ErrorCode.UPSTREAM_ERROR, status=result.status)
            result.exception = type(exc).__name__
        return result

    def _classify(self, policy: SourcePolicy, result: _Attempt, now: datetime) -> None:
        """Map a non-2xx status to a code, whether to retry and how long to wait (6.1)."""
        status = cast(int, result.status)
        if policy.error_classifier is not None:
            hit = policy.error_classifier(status, result.content)
            if hit is not None:
                result.error = HttpError(hit[0], status=status, detail=hit[1])
                return
        wait = _retry_after_s(result.headers.get("retry-after"), now)
        wait_ms = None if wait is None else math.ceil(wait * 1000)
        too_long = wait is not None and wait > MAX_RETRY_AFTER_S
        code = status_code(status)
        if code is ErrorCode.RATE_LIMITED:
            result.error = HttpError(code, status=status, retry_after_ms=wait_ms)
        else:
            result.error = HttpError(code, status=status)
            if status not in RETRIED_5XX:
                return
        result.retry = not too_long
        result.delay_s = wait

    def _record(
        self,
        source: str,
        op: str,
        attempt: int,
        ts: datetime,
        latency_ms: int,
        result: _Attempt,
    ) -> None:
        code = None if result.error is None else result.error.code
        rl_reset = result.headers.get("x-ratelimit-reset") or result.headers.get("ratelimit-reset")
        if code in (ErrorCode.RATE_LIMITED, ErrorCode.BUDGET_EXHAUSTED):
            wait = _retry_after_s(result.headers.get("retry-after"), ts)
            if wait is not None:
                until = ts + timedelta(seconds=wait)
                rl_reset = until.isoformat(timespec="seconds").replace("+00:00", "Z")
        self._sink.record(
            CallRecord(
                ts=ts,
                source=source,
                op=op,
                status=result.status,
                error_code=None if code is None else code.value,
                latency_ms=latency_ms,
                bytes=len(result.content),
                rl_remaining=_rl_remaining(result.headers),
                rl_reset=rl_reset,
                cred_expires_at=result.headers.get(CRED_EXPIRY_HEADER),
                correlation_id=correlation_id.get(),
                attempt=attempt,
            )
        )
