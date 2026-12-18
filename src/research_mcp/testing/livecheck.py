"""The opt-in live check: one call per enabled source against the real upstream.

LLD-sources-v3 5.4 (SRC-FR-12; SRC-25). ``research-mcp sources check --live`` calls ``run``;
the live test (``pytest -m live``) drives the same function. Every call goes through a
``RecordingHttp`` wrapper around the shared ``HttpClient``, so host policy, rate limits,
retries and credentials work as in the daemon. The wrapper keeps the status, the
``Content-Type`` and ``Retry-After`` headers and the body of each response, never a request
header, and passes bodies and URLs through the ``Redactor`` before it holds them.

With ``refresh=True`` the recorded responses are written to
``tests/sources/<folder>/fixtures/_review/`` only (``<folder>`` is the source id, or the
instance kind for an instance, whose files go in a subfolder named for the instance). The
target path is built from the validated source id and a fixed file name, resolved, and
refused unless it lies under that ``_review`` folder; files in ``fixtures/`` itself are
never opened for writing. The owner reviews the files and moves them by hand.

This is an importable helper, not an adapter, so it may read the clock and write files.
"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import time
import zlib
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier, parse_any
from research_mcp.core.models import (
    AuthUse,
    CallRecord,
    Clock,
    JsonValue,
    SearchRequest,
    Sleeper,
    TextResponse,
)
from research_mcp.core.timeutil import SystemClock
from research_mcp.platform.http import MAX_CONNECTIONS, HttpClient, McpReply
from research_mcp.platform.mcp_client import McpClient
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import SecretCache, SecretProvider, SecretRef
from research_mcp.services.credentials import GOOGLE_SIGNIN
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import (
    ID_PATTERN,
    Capability,
    SourceAdapter,
    SourceContext,
    SourceSpec,
)
from research_mcp.sources.mcp_upstream import UpstreamMcpAdapter
from research_mcp.sources.registry import RegisteredSource, SourceRegistry

LIVE_QUERY = "research"  # a module's optional LIVE_QUERY replaces it
REVIEW_DIR = "_review"
SOURCES_TESTS = Path("tests") / "sources"
# The fixed file names the live check may write (LLD-sources-v3 3.4); nothing else.
REVIEW_NAMES = frozenset({"search_ok", "search_empty", "get_ok"})
REVIEW_SUFFIXES = frozenset({".json", ".xml"})
KEPT_HEADERS = frozenset({"content-type", "retry-after"})
# The most of one body the tap keeps. A larger body is not recorded (the line says so); a
# fixture is a sample, and the client's own cap still applies to the call.
TAP_LIMIT = 4 * 1024 * 1024


def kept_header(name: str) -> bool:
    """``Content-Type``, ``Retry-After`` and rate-limit headers (``X-RateLimit-*`` and so on)."""
    lowered = name.lower()
    return lowered in KEPT_HEADERS or "ratelimit" in lowered or "rate-limit" in lowered


class LiveCheckError(RuntimeError):
    """A refused live-check write; the message names the path, never a secret."""


@dataclass(frozen=True)
class Recording:
    """One recorded response: status, kept headers and the redacted body and URL."""

    status: int
    headers: dict[str, str]
    body: str
    url: str


@dataclass(frozen=True)
class LiveResult:
    """One line of the live check's report."""

    source: str
    state: str
    latency_ms: int | None = None
    shape_ok: bool | None = None
    written: tuple[Path, ...] = ()
    unrecorded: tuple[str, ...] = ()

    def line(self) -> str:
        parts = [f"{self.source}: {self.state}"]
        if self.latency_ms is not None:
            parts.append(f"{self.latency_ms} ms")
        if self.shape_ok is not None:
            parts.append(f"shape_ok={'yes' if self.shape_ok else 'no'}")
        if self.written:
            parts.append(f"wrote {len(self.written)} file(s) to {REVIEW_DIR}/")
        if self.unrecorded:
            parts.append(f"not recorded (too large or encoded): {', '.join(self.unrecorded)}")
        return ", ".join(parts)


@dataclass
class _NullSink:
    records: list[CallRecord] = field(default_factory=list)

    def record(self, call: CallRecord) -> None:
        self.records.append(call)


@dataclass
class Tapped:
    """The last response the transport saw: status, kept headers and the body as read."""

    status: int
    headers: dict[str, str]
    encoding: str = ""
    chunks: list[bytes] = field(default_factory=list)
    size: int = 0

    @property
    def truncated(self) -> bool:
        return self.size > TAP_LIMIT

    def body(self) -> bytes | None:
        """The decoded body, or ``None`` when it cannot be recorded faithfully."""
        if self.truncated:
            return None
        raw = b"".join(self.chunks)
        if self.encoding in {"", "identity"}:
            return raw
        if self.encoding in {"gzip", "x-gzip", "deflate"}:
            # wbits 47 accepts a gzip or a zlib header; raw deflate is the fallback.
            for wbits in (47, -15):
                inflated = _inflate(raw, wbits)
                if inflated is not None:
                    return inflated
        return None


def _inflate(raw: bytes, wbits: int) -> bytes | None:
    """Inflate at most ``TAP_LIMIT`` bytes; ``None`` if the body is larger or not valid."""
    try:
        inflater = zlib.decompressobj(wbits)
        out = inflater.decompress(raw, TAP_LIMIT + 1)
    except zlib.error:
        return None
    if len(out) > TAP_LIMIT or inflater.unconsumed_tail or not inflater.eof:
        return None
    return out


class _TeeStream(httpx.AsyncByteStream):
    """Passes the body through unchanged and keeps a copy of what the client reads."""

    def __init__(self, inner: httpx.AsyncByteStream, tapped: Tapped) -> None:
        self._inner = inner
        self._tapped = tapped

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            if not self._tapped.truncated:
                self._tapped.chunks.append(chunk)
            self._tapped.size += len(chunk)
            if self._tapped.truncated:
                self._tapped.chunks.clear()
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class TapTransport(httpx.AsyncBaseTransport):
    """Wraps the network transport and keeps the last response (never a request header).

    The body is copied as the ``HttpClient`` streams it, so its byte cap still stops an
    oversize body before it is read whole.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.last: Tapped | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Ask for an uncompressed body so the recording is the bytes the adapter parsed; a
        # gzip or deflate body that still arrives is inflated before it is kept.
        request.headers["Accept-Encoding"] = "identity"
        response = await self._inner.handle_async_request(request)
        tapped = Tapped(
            status=response.status_code,
            headers={k: v for k, v in response.headers.items() if kept_header(k)},
            encoding=response.headers.get("content-encoding", "").strip().lower(),
        )
        self.last = tapped
        stream = response.stream
        if not isinstance(stream, httpx.AsyncByteStream):
            raise TypeError("an async transport answered with a sync body")
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=_TeeStream(stream, tapped),
            extensions=response.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class RecordingHttp:
    """An ``HttpPort`` (and the MCP client's ``post_mcp``) that records what it returns.

    ``slot`` names the response being recorded (``search_ok``, ``get_ok``); while it is
    ``None`` nothing is kept. The response is the one the ``TapTransport`` saw last, with
    its real status, kept headers and body. The last response of a slot wins, so a call
    that first opens an MCP session keeps the ``tools/call`` reply. A failed call keeps
    nothing.
    """

    def __init__(self, inner: HttpClient, redactor: Redactor, tap: TapTransport | None) -> None:
        self._inner = inner
        self._redactor = redactor
        self._tap = tap
        self.slot: tuple[str, str] | None = None
        self.recordings: dict[tuple[str, str], Recording] = {}
        self.unrecorded: set[tuple[str, str]] = set()

    def _keep(
        self,
        source: str,
        url: str,
        body: str | None = None,
        *,
        status: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Keep the tapped response for the current slot; ``body`` replaces its body."""
        if self.slot is None or self.slot[0] != source:
            return
        tapped = self._tap.last if self._tap is not None else None
        kept = dict(headers if headers is not None else (tapped.headers if tapped else {}))
        if body is None:
            raw = tapped.body() if tapped is not None else None
            if raw is None:  # too large, or an encoding the tap cannot inflate
                self.recordings.pop(self.slot, None)
                self.unrecorded.add(self.slot)
                return
            body = raw.decode("utf-8", errors="replace")
        self.unrecorded.discard(self.slot)
        self.recordings[self.slot] = Recording(
            status=status if status is not None else (tapped.status if tapped else 200),
            headers={k: self._redactor.redact(v) for k, v in kept.items()},
            body=self._redactor.redact(body),
            url=self._redactor.redact(url),
        )

    @staticmethod
    def _json_text(value: JsonValue) -> str:
        return json.dumps(value, indent=2, ensure_ascii=False) + "\n"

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
        value = await self._inner.get_json(
            url, source=source, params=params, headers=headers, max_bytes=max_bytes, auth=auth
        )
        self._keep(source, url)
        return value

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
        value = await self._inner.post_json(
            url,
            source=source,
            json=json,
            params=params,
            headers=headers,
            max_bytes=max_bytes,
            auth=auth,
        )
        self._keep(source, url)
        return value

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
        response = await self._inner.get_text(
            url, source=source, params=params, headers=headers, max_bytes=max_bytes, auth=auth
        )
        self._keep(source, response.url)
        return response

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
        reply = await self._inner.post_mcp(
            url, source=source, json=json, headers=headers, max_bytes=max_bytes, auth=auth
        )
        # Only a tool call's JSON-RPC reply is a fixture (tests/sources/conftest.py replays
        # it); the session handshake is answered by the conformance MCP server fake.
        if isinstance(json, dict) and json.get("method") == "tools/call":
            answers = [m for m in reply.messages if isinstance(m, dict) and "id" in m]
            if answers:
                # The fixture of an upstream MCP adapter is the JSON-RPC reply message that
                # the conformance MCP server fake replays (tests/sources/conftest.py), so the
                # body is that message even when the server sent it inside an event stream.
                # Status and headers stay the upstream's.
                self._keep(source, url, self._json_text(answers[-1]), status=reply.status)
        return reply


def fixture_folder_name(spec: SourceSpec) -> str:
    """The fixtures folder of a source: its id, or its instance kind (LLD-sources-v3 3.4)."""
    return spec.instance_of or spec.id


def review_dir(root: Path, spec: SourceSpec) -> Path:
    """``tests/sources/<folder>/fixtures/_review`` (plus ``<id>/`` for an instance)."""
    for name in {spec.id, fixture_folder_name(spec)}:
        if not ID_PATTERN.fullmatch(name):
            raise LiveCheckError(f"refused: {name!r} is not a valid source id")
    folder = root / SOURCES_TESTS / fixture_folder_name(spec) / "fixtures" / REVIEW_DIR
    return folder / spec.id if spec.instance_of else folder


# @spec SRC-25
def review_path(root: Path, spec: SourceSpec, file_name: str) -> Path:
    """The resolved path for one refreshed fixture, refused unless it is under ``_review``.

    ``file_name`` must be one of the fixed names (``search_ok``, ``search_empty``,
    ``get_ok``) with a ``.json`` or ``.xml`` suffix. A symlink anywhere on the way that
    leads out of the ``_review`` folder is refused, because the check is on resolved paths.
    """
    stem, dot, suffix = file_name.partition(".")
    if stem not in REVIEW_NAMES or not dot or f".{suffix}" not in REVIEW_SUFFIXES:
        raise LiveCheckError(f"refused: {file_name!r} is not a live-check fixture name")
    review = review_dir(root, spec)
    sources_root = (root / SOURCES_TESTS).resolve()
    fixtures = (root / SOURCES_TESTS / fixture_folder_name(spec) / "fixtures").resolve()
    resolved_review = review.resolve()
    target = (review / file_name).resolve()
    inside = (
        resolved_review.is_relative_to(fixtures / REVIEW_DIR)
        and fixtures.is_relative_to(sources_root)
        and sources_root.is_relative_to(root.resolve())
        and target.parent == resolved_review
    )
    if not inside:
        raise LiveCheckError(f"refused: {target} is outside {fixtures / REVIEW_DIR}")
    return target


def _suffix_for(folder: Path, stem: str, recording: Recording) -> str:
    """The suffix of the existing fixture with this stem, else from the content type."""
    if folder.is_dir():
        for path in folder.iterdir():
            if (
                path.is_file()
                and path.name.split(".")[0] == stem
                and path.suffix in REVIEW_SUFFIXES
            ):
                return path.suffix
    content_type = recording.headers.get("Content-Type", "").lower()
    return ".xml" if "xml" in content_type or recording.body.lstrip().startswith("<") else ".json"


def write_review(root: Path, spec: SourceSpec, stem: str, recording: Recording) -> Path:
    """Write one recorded body as ``<stem><suffix>`` under ``_review`` and return the path."""
    fixtures = root / SOURCES_TESTS / fixture_folder_name(spec) / "fixtures"
    path = review_path(root, spec, stem + _suffix_for(fixtures, stem, recording))
    path.parent.mkdir(parents=True, exist_ok=True)
    # Re-check after mkdir: a folder created on the way must not have moved the target.
    if review_path(root, spec, path.name) != path:
        raise LiveCheckError(f"refused: {path} moved while it was created")
    # Write a new file and rename it over the target: an existing name (a hard link to a
    # committed fixture, say) is replaced as a directory entry, never written through.
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(recording.body)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return path


def _live_values(source: RegisteredSource) -> tuple[str, Identifier | None]:
    """The module's ``LIVE_QUERY`` and parsed ``LIVE_GET_ID`` (LLD-sources-v3 5.4 step 2)."""
    module = importlib.import_module(source.adapter_cls.__module__)
    query = getattr(module, "LIVE_QUERY", None)
    get_id = getattr(module, "LIVE_GET_ID", None)
    ident = parse_any(get_id) if isinstance(get_id, str) and get_id else None
    return (query if isinstance(query, str) and query else LIVE_QUERY), ident


def spends(spec: SourceSpec) -> bool:
    """A ``web`` source or a metered probe: called only when ``--id`` names it (5.4 step 1)."""
    return spec.group == "web" or spec.probe.cost == "metered"


def _error_state(exc: BaseException) -> str:
    if isinstance(exc, HttpError | ToolError):
        return f"error {exc.code}"
    return f"error {type(exc).__name__}"


async def _check_one(
    source: RegisteredSource,
    adapter: SourceAdapter,
    http: RecordingHttp,
    *,
    root: Path,
    refresh: bool,
) -> LiveResult:
    spec = source.spec
    sid = spec.id
    query, get_ident = _live_values(source)
    found: dict[str, Recording] = {}
    started = time.perf_counter()
    try:
        if Capability.SEARCH in spec.capabilities:
            http.slot = (sid, "search")
            page = await adapter.search(
                SearchRequest(query=query, limit=min(5, spec.max_page_size))
            )
            recording = http.recordings.pop((sid, "search"), None)
            if recording is not None:
                found["search_ok" if page.records else "search_empty"] = recording
        if get_ident is not None and Capability.GET in spec.capabilities:
            http.slot = (sid, "get")
            await adapter.get(get_ident)
            recording = http.recordings.pop((sid, "get"), None)
            if recording is not None:
                found["get_ok"] = recording
    except Exception as exc:  # noqa: BLE001 - one failing source must not stop the others
        return LiveResult(sid, _error_state(exc), _ms(started))
    finally:
        http.slot = None
    latency = _ms(started)
    try:
        shape_ok: bool | None = (await adapter.probe()).shape_ok
    except Exception:  # noqa: BLE001 - a probe that raises is a shape failure
        shape_ok = False
    written: list[Path] = []
    if refresh:
        for stem, recording in sorted(found.items()):
            written.append(write_review(root, spec, stem, recording))
    unrecorded = tuple(sorted(slot for source_id, slot in http.unrecorded if source_id == sid))
    return LiveResult(sid, "ok", latency, shape_ok, tuple(written), unrecorded)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _any_capability(spec: SourceSpec) -> Capability:
    return min(spec.capabilities, key=lambda c: c.value)


# @spec SRC-25
async def run(
    registry: SourceRegistry,
    http: RecordingHttp,
    *,
    root: Path,
    ids: Sequence[str] | None = None,
    refresh: bool = False,
    out: Callable[[str], None] = print,
) -> list[LiveResult]:
    """Call each enabled source once and print one line per source (LLD-sources-v3 5.4).

    Without ``ids`` every enabled source is called except those that spend (``spends``);
    those are listed as skipped. A source with a skip (disabled, unconfigured, budget) is
    never called. With ``refresh`` the recorded bodies go to ``_review/`` only.
    """
    named = list(dict.fromkeys(ids or ()))
    unknown = [sid for sid in named if registry.get(sid) is None]
    if unknown:
        raise ToolError(ErrorCode.INVALID_ARGUMENT, f"unknown source: {unknown[0]}")
    sources = [s for s in map(registry.get, named) if s is not None] if named else registry.all()
    results: list[LiveResult] = []
    for source in sources:
        spec = source.spec
        if not named and spends(spec):
            result = LiveResult(spec.id, "skipped (spends; name it with --id)")
        else:
            [selected] = registry.select(None, _any_capability(spec), explicit=[spec.id])
            if selected.skip is not None:
                result = LiveResult(spec.id, f"skipped ({selected.skip.state})")
            else:
                result = await _check_one(
                    source, selected.adapter, http, root=root, refresh=refresh
                )
        out(result.line())
        results.append(result)
    return results


class _AnyioSleeper:
    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


def secret_refs(registry: SourceRegistry) -> tuple[dict[str, SecretRef], dict[str, str]]:
    """Every credential a source declares, and each source's first one, as the daemon maps
    them (``app.secret_refs``).

    ``GOOGLE_SIGNIN`` is a ``gcloud_adc`` reference (LLD-platform-v3 4.2), read only while a
    source that uses it is enabled; every other name is a Keychain item.
    """
    refs: dict[str, SecretRef] = {}
    by_source: dict[str, str] = {}
    for source in registry.all():
        spec_auth = source.spec.auth
        if spec_auth is None:
            continue
        # The settings alone, as the registry decides it: no credential is read here.
        setting = source.settings.enabled
        enabled = source.spec.enabled_by_default if setting is None else setting
        names = [n for n in spec_auth.secrets if n != GOOGLE_SIGNIN or enabled]
        for name in names:
            if name == GOOGLE_SIGNIN:
                refs.setdefault(name, SecretRef("gcloud_adc", name, ""))
            else:
                refs.setdefault(name, SecretRef("keychain", name, f"research-mcp/{name}"))
        if names:
            by_source[source.spec.id] = names[0]
    return refs, by_source


@asynccontextmanager
async def open_live_check(
    settings: Settings,
    provider: SecretProvider,
    *,
    redactor: Redactor | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock | None = None,
    sleeper: Sleeper | None = None,
    modules: Iterable[str] | None = None,
    extra_adapters: Iterable[tuple[SourceSpec, type[SourceAdapter]]] = (),
) -> AsyncIterator[tuple[SourceRegistry, RecordingHttp]]:
    """The registry and a ``RecordingHttp`` over a fresh ``HttpClient``, as the daemon builds.

    Credentials are read once from ``provider`` and registered with the redactor; tests pass
    a ``FakeProvider``, a ``MockTransport`` and their own adapters.
    """
    redactor = redactor or Redactor()
    clock = clock or SystemClock()
    holder: dict[str, Any] = {}

    def context(spec: SourceSpec) -> SourceContext:
        recording: RecordingHttp = holder["http"]
        source = holder["registry"].get(spec.id)
        upstream = source is not None and issubclass(source.adapter_cls, UpstreamMcpAdapter)
        return SourceContext(
            http=recording,
            mcp=McpClient(recording) if upstream else None,
            settings=settings.sources.get(spec.id) or SourceSettings(),
            clock=clock,
            contact_email=settings.contact.email,
        )

    def has_credential(name: str) -> bool:
        return cache.get(name) is not None

    registry = SourceRegistry(
        settings,
        context,
        has_credential=has_credential,
        clock=clock,
        modules=modules,
        extra_adapters=extra_adapters,
    )
    refs, by_source = secret_refs(registry)
    cache = SecretCache(provider, refs, by_source)
    await anyio.to_thread.run_sync(cache.load)
    for name in refs:
        redactor.register(cache.get(name))
    # The client's own defaults (HTTP/2, the connection limit, no proxy from the environment)
    # apply to the network transport the tap wraps.
    tap = TapTransport(
        transport
        or httpx.AsyncHTTPTransport(
            http2=True, limits=httpx.Limits(max_connections=MAX_CONNECTIONS), trust_env=False
        )
    )
    client = HttpClient(
        registry,
        cache,
        _NullSink(),
        clock,
        sleeper or _AnyioSleeper(),
        settings.contact.email,
        tap,
    )
    holder["registry"], holder["http"] = registry, RecordingHttp(client, redactor, tap)
    try:
        yield registry, holder["http"]
    finally:
        await client.aclose()
