"""The shared HTTP client: retries, host policy, byte cap, user agent and telemetry.

LLD-platform-v2 4.4, 5.3 and 6.1. Every upstream is an ``httpx.MockTransport`` and every
wait goes through ``FakeSleeper``, so nothing touches the network or sleeps for real.
"""

from __future__ import annotations

import dataclasses
import gzip
import zlib
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import timedelta
from email.utils import format_datetime
from typing import Any, cast

import anyio
import httpx
import pytest

from research_mcp.core.context import correlation_id
from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import CallRecord
from research_mcp.core.specs import AuthSpec, RateSpec, SourcePolicy
from research_mcp.platform.http import HttpClient, build_user_agent, parse_event_stream
from research_mcp.platform.secrets import Secret, SecretRef
from research_mcp.testing.clock import FakeClock, FakeSleeper

Handler = Callable[[httpx.Request], httpx.Response]

CROSSREF = SourcePolicy(
    source="crossref",
    hosts=frozenset({"api.crossref.org"}),
    auth=None,
    rate=RateSpec(rps=1000.0, burst=1000, concurrency=8),
    timeout_s=10.0,
    max_bytes=1_000_000,
)
URL = "https://api.crossref.org/works"


class Policies:
    def __init__(self, *policies: SourcePolicy) -> None:
        self._policies = {policy.source: policy for policy in policies}

    def policy(self, source: str) -> SourcePolicy:
        return self._policies[source]


class Credentials:
    def __init__(self, secrets: dict[str, Secret] | None = None) -> None:
        self._secrets = secrets or {}

    def secret_for(self, source: str) -> Secret | None:
        return self._secrets.get(source)


class Sink:
    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    def record(self, call: CallRecord) -> None:
        self.records.append(call)


class Harness:
    def __init__(
        self,
        handler: Handler,
        *policies: SourcePolicy,
        contact: str | None = "owner@uni.edu",
        credentials: Credentials | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.sleeper = FakeSleeper(self.clock)
        self.sink = Sink()
        self.requests: list[httpx.Request] = []

        def recording(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.client = HttpClient(
            Policies(*(policies or (CROSSREF,))),
            credentials or Credentials(),
            self.sink,
            self.clock,
            self.sleeper,
            contact,
            transport=WireTransport(recording),
        )


class WireTransport(httpx.MockTransport):
    """``httpx.MockTransport`` whose bodies arrive unread, as a network transport's do."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        if not response.is_stream_consumed:
            return response
        raw = b"".join(cast(Iterable[bytes], response.stream))
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=Wire(raw),
            extensions=response.extensions,
        )


def replies(*responses: httpx.Response | Exception) -> Handler:
    """A handler that answers each request with the next response, or raises it."""
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return handler


def ok(body: str = '{"ok": true}', **headers: str) -> httpx.Response:
    return httpx.Response(200, text=body, headers={"Content-Type": "application/json", **headers})


async def fails(harness: Harness, url: str = URL, source: str = "crossref") -> HttpError:
    with pytest.raises(HttpError) as caught:
        await harness.client.get_json(url, source=source)
    return caught.value


# PLAT-35


async def test_retry_after_and_rate_limited() -> None:
    """@spec PLAT-35: 429 waits Retry-After; over 60 s fails at once; 3 429s are rate_limited."""
    harness = Harness(replies(httpx.Response(429, headers={"Retry-After": "2"}), ok()))
    assert await harness.client.get_json(URL, source="crossref") == {"ok": True}
    assert harness.sleeper.sleeps == [2.0]

    harness = Harness(replies(httpx.Response(429, headers={"Retry-After": "120"})))
    error = await fails(harness)
    assert error.code is ErrorCode.RATE_LIMITED
    assert error.retry_after_ms == 120_000
    assert error.status == 429
    assert len(harness.requests) == 1
    assert harness.sleeper.sleeps == []

    harness = Harness(
        replies(
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(429, headers={"Retry-After": "3"}),
        )
    )
    error = await fails(harness)
    assert error.code is ErrorCode.RATE_LIMITED
    assert error.retry_after_ms == 3000
    assert len(harness.requests) == 3
    assert harness.sleeper.sleeps == [1.0, 2.0]


async def test_retry_after_as_http_date() -> None:
    """@spec PLAT-35: a Retry-After date is waited for relative to the injected clock."""
    clock = FakeClock()
    when = format_datetime(clock.now() + timedelta(seconds=5), usegmt=True)
    harness = Harness(replies(httpx.Response(429, headers={"Retry-After": when}), ok()))
    await harness.client.get_json(URL, source="crossref")
    assert harness.sleeper.sleeps == [5.0]


@pytest.mark.parametrize(
    "value",
    ["Sat, 01 Jan 2000 00:00:05 -0000", "9" * 400, "Mon, 99 Xyz 2000 99:99:99 GMT"],
)
async def test_hostile_retry_after_still_gives_rate_limited(value: str) -> None:
    """@spec PLAT-35: an odd Retry-After (zone -0000, huge, malformed) still maps to a code."""
    harness = Harness(replies(*[httpx.Response(429, headers={"Retry-After": value})] * 3))
    error = await fails(harness)
    assert error.code is ErrorCode.RATE_LIMITED
    assert len(harness.sink.records) == len(harness.requests)


@pytest.mark.parametrize(("status", "code"), [(429, "rate_limited"), (503, "upstream_error")])
@pytest.mark.parametrize("raw", [b"\xb2", b"1\xb2", "٣".encode()])
async def test_non_ascii_digit_retry_after_still_gives_a_code(
    status: int, code: str, raw: bytes
) -> None:
    """@spec PLAT-35: a Retry-After of digits float() rejects (``²``, ``٣``) still maps to a code.

    Regression: ``str.isdigit`` accepted ``²`` and the client raised a bare ``ValueError``.
    """
    reply = httpx.Response(status, headers=[(b"Retry-After", raw)])
    harness = Harness(replies(*[reply] * 3))
    error = await fails(harness)
    assert error.code.value == code
    assert error.retry_after_ms is None
    # The header is ignored, so the client backs off with jitter and tries all three times.
    assert len(harness.requests) == 3


async def test_non_ascii_digit_content_length_is_ignored() -> None:
    """@spec PLAT-38: a Content-Length of a non-ASCII digit does not break the byte cap check."""
    reply = httpx.Response(200, content=b'{"ok": true}', headers=[(b"Content-Length", b"\xb2")])
    harness = Harness(replies(reply))
    assert await harness.client.get_json(URL, source="crossref") == {"ok": True}


async def test_long_retry_after_sets_rl_reset_on_the_record() -> None:
    """@spec PLAT-35: a call failed for a long Retry-After records the end of the cool-off."""
    harness = Harness(replies(httpx.Response(429, headers={"Retry-After": "600"})))
    await fails(harness)
    (record,) = harness.sink.records
    assert record.error_code == "rate_limited"
    assert record.rl_reset == "2000-01-01T00:10:00Z"


async def test_429_without_retry_after_backs_off_with_jitter() -> None:
    """@spec PLAT-35: without Retry-After a 429 waits a jittered exponential delay."""
    harness = Harness(replies(httpx.Response(429), httpx.Response(429), httpx.Response(429)))
    error = await fails(harness)
    assert error.code is ErrorCode.RATE_LIMITED
    assert error.retry_after_ms is None
    first, second = harness.sleeper.sleeps
    assert 0.0 <= first <= 0.5
    assert 0.0 <= second <= 1.0


async def test_error_classifier_runs_before_generic_mapping() -> None:
    """@spec PLAT-35: a source's classifier turns an "Insufficient budget" 429 into its own code."""

    def classify(status: int, body: bytes) -> tuple[ErrorCode, str | None] | None:
        if status == 429 and b"Insufficient budget" in body:
            return ErrorCode.BUDGET_EXHAUSTED, "daily budget"
        return None

    openalex = SourcePolicy(
        source="openalex",
        hosts=frozenset({"api.openalex.org"}),
        auth=None,
        rate=RateSpec(rps=1000.0, burst=1000),
        timeout_s=10.0,
        max_bytes=1_000_000,
        error_classifier=classify,
    )
    harness = Harness(replies(httpx.Response(429, text="Insufficient budget")), openalex)
    error = await fails(harness, "https://api.openalex.org/works", "openalex")
    assert error.code is ErrorCode.BUDGET_EXHAUSTED
    assert error.detail == "daily budget"
    assert len(harness.requests) == 1
    assert harness.sink.records[0].error_code == "budget_exhausted"


# PLAT-36


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_retries_5xx_and_policy_block(status: int) -> None:
    """@spec PLAT-36: 5xx and connection errors get 3 jittered attempts; other hosts are blocked."""
    harness = Harness(replies(*(httpx.Response(status) for _ in range(3))))
    error = await fails(harness)
    assert error.code is ErrorCode.UPSTREAM_ERROR
    assert error.status == status
    assert len(harness.requests) == 3
    first, second = harness.sleeper.sleeps
    assert 0.0 <= first <= 0.5
    assert 0.0 <= second <= 1.0

    harness = Harness(replies(httpx.Response(status), ok()))
    assert await harness.client.get_json(URL, source="crossref") == {"ok": True}
    assert len(harness.requests) == 2

    request = httpx.Request("GET", URL)
    harness = Harness(replies(*(httpx.ConnectError("refused", request=request),) * 3))
    error = await fails(harness)
    assert error.code is ErrorCode.UPSTREAM_ERROR
    assert error.status is None
    assert len(harness.requests) == 3

    harness = Harness(replies(ok()))
    for url in (
        "https://evil.example.net/works",
        "https://api.crossref.org.evil.example.net/works",
        "file:///etc/passwd",
    ):
        error = await fails(harness, url)
        assert error.code is ErrorCode.BLOCKED_BY_POLICY
    assert harness.requests == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, ErrorCode.UPSTREAM_ERROR),
        (401, ErrorCode.AUTH_FAILED),
        (403, ErrorCode.AUTH_FAILED),
        (404, ErrorCode.NOT_FOUND),
        (410, ErrorCode.UPSTREAM_ERROR),
        (422, ErrorCode.UPSTREAM_ERROR),
        (302, ErrorCode.UPSTREAM_ERROR),
    ],
)
async def test_other_statuses_are_not_retried(status: int, code: ErrorCode) -> None:
    """@spec PLAT-36: 4xx other than 429 are mapped once and never retried."""
    harness = Harness(replies(httpx.Response(status, headers={"Location": "https://x.test/"})))
    error = await fails(harness)
    assert error.code is code
    assert error.status == status
    assert len(harness.requests) == 1
    assert harness.sleeper.sleeps == []


async def test_timeout_is_upstream_timeout() -> None:
    """@spec PLAT-36: a timeout fails with upstream_timeout."""
    request = httpx.Request("GET", URL)
    harness = Harness(replies(httpx.ReadTimeout("slow", request=request)))
    error = await fails(harness)
    assert error.code is ErrorCode.UPSTREAM_TIMEOUT


class DripStream(httpx.AsyncByteStream):
    """A body that arrives one byte at a time, each well inside any per-read timeout."""

    def __init__(self) -> None:
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            self.pulled += 1
            yield b"x"
            await anyio.sleep(0.01)


async def test_dripping_body_hits_the_overall_deadline() -> None:
    """@spec PLAT-36: a body that never finishes fails with upstream_timeout at timeout_s."""
    quick = dataclasses.replace(CROSSREF, timeout_s=0.2)
    stream = DripStream()
    harness = Harness(lambda request: httpx.Response(200, stream=stream), quick)
    # The outer bound makes a missing deadline fail the test instead of hanging it.
    with anyio.fail_after(5):
        error = await fails(harness)
    assert error.code is ErrorCode.UPSTREAM_TIMEOUT
    assert stream.pulled > 1
    assert len(harness.requests) == 1
    (record,) = harness.sink.records
    assert record.error_code == ErrorCode.UPSTREAM_TIMEOUT.value


def test_proxy_environment_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """@spec SEC-8: proxy variables never route keyed source calls through a third party."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    clock = FakeClock()
    client = HttpClient(Policies(CROSSREF), Credentials(), Sink(), clock, FakeSleeper(clock), None)
    inner = client._client  # noqa: SLF001 - the setting under test has no public accessor
    assert inner.trust_env is False
    assert inner._mounts == {}  # noqa: SLF001


async def test_invalid_json_is_upstream_error() -> None:
    """@spec PLAT-36: a 200 whose body is not JSON fails with upstream_error."""
    harness = Harness(replies(ok("<html>not json</html>")))
    error = await fails(harness)
    assert error.code is ErrorCode.UPSTREAM_ERROR


# PLAT-38


class CountingStream(httpx.AsyncByteStream):
    def __init__(self, chunks: int, size: int) -> None:
        self.chunks = chunks
        self.size = size
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.chunks):
            self.pulled += 1
            yield b"x" * self.size


async def test_byte_cap_aborts_before_full_body() -> None:
    """@spec PLAT-38: a streamed body past the byte cap aborts with too_large before it ends."""
    stream = CountingStream(chunks=100, size=500)
    harness = Harness(lambda request: httpx.Response(200, stream=stream))
    with pytest.raises(HttpError) as caught:
        await harness.client.get_text(URL, source="crossref", max_bytes=1000)
    assert caught.value.code is ErrorCode.TOO_LARGE
    assert stream.pulled < stream.chunks
    assert len(harness.requests) == 1

    declared = CountingStream(chunks=100, size=500)
    harness = Harness(
        lambda request: httpx.Response(200, headers={"Content-Length": "50000"}, stream=declared)
    )
    with pytest.raises(HttpError) as caught:
        await harness.client.get_text(URL, source="crossref", max_bytes=1000)
    assert caught.value.code is ErrorCode.TOO_LARGE
    assert declared.pulled == 0


async def test_byte_cap_defaults_to_the_policy() -> None:
    """@spec PLAT-38: without max_bytes the policy's cap applies."""
    small = SourcePolicy(
        source="crossref",
        hosts=CROSSREF.hosts,
        auth=None,
        rate=CROSSREF.rate,
        timeout_s=10.0,
        max_bytes=10,
    )
    harness = Harness(replies(ok('{"much": "longer than ten bytes"}')), small)
    error = await fails(harness)
    assert error.code is ErrorCode.TOO_LARGE


def gzipped(body: bytes, layers: int = 1) -> bytes:
    for _ in range(layers):
        body = gzip.compress(body, compresslevel=9)
    return body


class Wire(httpx.AsyncByteStream):
    """A body as a network transport hands it over: raw and not yet read.

    ``httpx.Response(content=...)`` reads and decodes its body when it is built, which
    would hide what the client does with an encoded body.
    """

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body


def encoded(raw: bytes, encoding: str) -> httpx.Response:
    return httpx.Response(200, stream=Wire(raw), headers={"Content-Encoding": encoding})


class InflationMeter:
    """Wraps ``zlib.decompressobj`` and keeps the largest output of any one call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.largest = 0
        real = zlib.decompressobj
        meter = self

        class Metered:
            def __init__(self, *args: Any) -> None:
                self._inner = real(*args)

            def decompress(self, data: bytes, max_length: int = 0) -> bytes:
                return meter.saw(self._inner.decompress(data, max_length))

            def flush(self, *args: int) -> bytes:
                return meter.saw(self._inner.flush(*args))

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        monkeypatch.setattr(zlib, "decompressobj", Metered)

    def saw(self, out: bytes) -> bytes:
        self.largest = max(self.largest, len(out))
        return out


async def test_byte_cap_counts_decoded_bytes_of_a_nested_gzip_bomb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """@spec PLAT-38: a nested-gzip bomb fails too_large without inflating past the cap."""
    bomb = gzipped(b"\0" * 64_000_000, layers=2)
    assert len(bomb) < 2_000
    harness = Harness(replies(encoded(bomb, "gzip, gzip")))
    meter = InflationMeter(monkeypatch)
    with pytest.raises(HttpError) as caught:
        await harness.client.get_text(URL, source="crossref", max_bytes=1_000_000)
    assert caught.value.code is ErrorCode.TOO_LARGE
    assert 0 < meter.largest <= 1_000_001
    assert harness.requests[0].headers["Accept-Encoding"] == "gzip, deflate"


async def test_gzip_and_deflate_bodies_are_decoded_and_unknown_codings_refused() -> None:
    """@spec PLAT-38: gzip and deflate bodies under the cap decode; other codings fail."""
    body = b'{"ok": true}'
    for encoding, raw in (
        ("gzip", gzipped(body)),
        ("gzip, gzip", gzipped(body, layers=2)),
        ("deflate", zlib.compress(body)),
        ("identity", body),
    ):
        harness = Harness(replies(encoded(raw, encoding)))
        assert await harness.client.get_json(URL, source="crossref") == {"ok": True}, encoding

    for encoding, raw in (("br", b"\x0b\x05\x80"), ("gzip", b"not gzip at all")):
        harness = Harness(replies(encoded(raw, encoding)))
        error = await fails(harness)
        assert error.code is ErrorCode.UPSTREAM_ERROR, encoding
        assert len(harness.requests) == 1


# PLAT-39 and PLAT-11


async def test_user_agent_and_call_record_per_attempt() -> None:
    """@spec PLAT-39: every request carries the contact user agent; every attempt is recorded."""
    harness = Harness(
        replies(
            httpx.Response(503),
            ok(**{"X-RateLimit-Remaining": "5", "X-RateLimit-Limit": "10"}),
        )
    )
    token = correlation_id.set("corr-1")
    try:
        await harness.client.get_json(URL, source="crossref", params={"query": "x"})
    finally:
        correlation_id.reset(token)

    agents = [request.headers["User-Agent"] for request in harness.requests]
    assert agents == ["research-mcp/3.0 (+mailto:owner@uni.edu)"] * 2

    first, second = harness.sink.records
    assert (first.attempt, second.attempt) == (1, 2)
    assert (first.status, second.status) == (503, 200)
    assert (first.error_code, second.error_code) == ("upstream_error", None)
    assert {first.source, second.source} == {"crossref"}
    assert {first.correlation_id, second.correlation_id} == {"corr-1"}
    assert first.op == second.op == "get_json"
    assert second.bytes == len(b'{"ok": true}')
    assert second.rl_remaining == "5/10"
    assert first.rl_remaining is None


async def test_failed_attempts_without_a_response_are_recorded() -> None:
    """@spec PLAT-39: connection errors and timeouts still produce one record per attempt."""
    request = httpx.Request("GET", URL)
    harness = Harness(
        replies(httpx.ConnectError("refused", request=request), httpx.ReadTimeout("slow"))
    )
    await fails(harness)
    first, second = harness.sink.records
    assert (first.status, first.error_code, first.attempt) == (None, "upstream_error", 1)
    assert (second.status, second.error_code, second.attempt) == (None, "upstream_timeout", 2)


async def test_github_token_expiry_header_is_recorded() -> None:
    """@spec PLAT-39: the credential expiry header is copied to the call record."""
    expiry = "2026-12-01 10:00:00 UTC"
    harness = Harness(replies(ok(**{"github-authentication-token-expiration": expiry})))
    await harness.client.get_json(URL, source="crossref")
    assert harness.sink.records[0].cred_expires_at == expiry


def test_build_user_agent() -> None:
    """@spec PLAT-39: the user agent names the major and minor version and the contact."""
    assert build_user_agent("3.0.0", "owner@uni.edu") == "research-mcp/3.0 (+mailto:owner@uni.edu)"
    assert build_user_agent("3.12.7", "a@b.org") == "research-mcp/3.12 (+mailto:a@b.org)"


async def test_user_agent_without_contact() -> None:
    """@spec PLAT-11: with contact.email unset the user agent has no mailto and no invented one."""
    assert build_user_agent("3.0.0", None) == "research-mcp/3.0"
    harness = Harness(replies(ok()), contact=None)
    await harness.client.get_json(URL, source="crossref")
    assert harness.requests[0].headers["User-Agent"] == "research-mcp/3.0"


# Placement (SEC-9; the scoping and leak checks are in tests/security/test_scoped_credentials.py)

KEY = Secret(SecretRef("keychain", "TEST_KEY", "research-mcp/TEST_KEY"), "k-test-0123456789")


def keyed(placement: str, param: str) -> SourcePolicy:
    return SourcePolicy(
        source="keyed",
        hosts=frozenset({"api.keyed.test"}),
        auth=AuthSpec(
            secrets=("TEST_KEY",),
            required=True,
            placement=placement,  # type: ignore[arg-type]
            param=param,
            origins=("https://api.keyed.test",),
            signup_url="https://keyed.test/signup",
        ),
        rate=RateSpec(rps=1000.0, burst=1000),
        timeout_s=10.0,
        max_bytes=1_000_000,
    )


@pytest.mark.parametrize(
    ("placement", "param", "header", "query"),
    [
        ("header", "x-goog-api-key", ("x-goog-api-key", "k-test-0123456789"), None),
        ("bearer", "", ("authorization", "Bearer k-test-0123456789"), None),
        ("query", "api_key", None, ("api_key", "k-test-0123456789")),
    ],
)
async def test_credential_placement(
    placement: str, param: str, header: tuple[str, str] | None, query: tuple[str, str] | None
) -> None:
    """@spec SEC-9: the credential goes in the header, bearer or query slot the spec names."""
    harness = Harness(
        replies(ok()), keyed(placement, param), credentials=Credentials({"keyed": KEY})
    )
    await harness.client.get_json("https://api.keyed.test/v1", source="keyed", params={"q": "a"})
    (request,) = harness.requests
    if header is not None:
        assert request.headers[header[0]] == header[1]
        assert "k-test" not in str(request.url)
    if query is not None:
        assert request.url.params[query[0]] == query[1]
        assert request.url.params["q"] == "a"
        assert "authorization" not in request.headers


async def test_post_json_sends_body_and_parses_reply() -> None:
    """@spec PLAT-39: post_json goes through the same path and carries the user agent."""
    harness = Harness(replies(ok('{"id": 7}')))
    assert await harness.client.post_json(URL, source="crossref", json={"a": [1]}) == {"id": 7}
    (request,) = harness.requests
    assert request.method == "POST"
    assert request.content == b'{"a":[1]}'
    assert request.headers["User-Agent"].startswith("research-mcp/3.0")
    assert harness.sink.records[0].op == "post_json"


async def test_get_text_returns_text_response() -> None:
    """@spec PLAT-39: get_text returns the final URL, status, content type and decoded text."""
    harness = Harness(
        replies(
            httpx.Response(
                200,
                content="hé".encode("latin-1"),
                headers={"Content-Type": "text/plain; charset=latin-1"},
            )
        )
    )
    response = await harness.client.get_text(URL, source="crossref")
    assert response.text == "hé"
    assert response.status == 200
    assert response.content_type == "text/plain; charset=latin-1"
    assert response.url == URL


# The Google sign-in on the Vertex origin (LLD-platform-v3 4.2)

VERTEX_ORIGIN = "https://discoveryengine.googleapis.com"
VERTEX = SourcePolicy(
    source="vertex_v1_docs",
    hosts=frozenset({"discoveryengine.googleapis.com", "storage.googleapis.com"}),
    auth=AuthSpec(
        secrets=("GOOGLE_SIGNIN",),
        required=True,
        placement="bearer",
        param="",
        origins=(VERTEX_ORIGIN,),
        signup_url="https://cloud.google.com/sdk/gcloud/reference/auth/application-default",
    ),
    rate=RateSpec(rps=1000.0, burst=1000),
    timeout_s=10.0,
    max_bytes=1_000_000,
)
ENGINE = (
    VERTEX_ORIGIN + "/v1/projects/owner-project/locations/global/collections/"
    "default_collection/engines/v1-docs"
)
SIGNIN = Secret(SecretRef.parse("gcloud_adc:GOOGLE_SIGNIN"), "ya29.test-access-token-0f3b9c")


async def test_google_signin_goes_to_vertex_with_user_project_header() -> None:
    """The Vertex origin gets the sign-in as a bearer plus X-Goog-User-Project."""
    harness = Harness(
        replies(ok(), ok()), VERTEX, credentials=Credentials({"vertex_v1_docs": SIGNIN})
    )
    await harness.client.post_json(
        ENGINE + "/servingConfigs/default_search:search",
        source="vertex_v1_docs",
        json={"query": "q", "pageSize": 10},
        headers={"X-Goog-User-Project": "other-project"},
    )
    await harness.client.get_json(ENGINE, source="vertex_v1_docs")
    assert len(harness.requests) == 2
    for request in harness.requests:
        assert request.headers["authorization"] == "Bearer ya29.test-access-token-0f3b9c"
        # The project is the one in the request path, never a caller's header.
        assert request.headers.get_list("x-goog-user-project") == ["owner-project"]


async def test_google_signin_and_user_project_go_nowhere_else() -> None:
    """Another host of the policy gets neither the token nor the project."""
    harness = Harness(replies(ok()), VERTEX, credentials=Credentials({"vertex_v1_docs": SIGNIN}))
    await harness.client.get_json(
        "https://storage.googleapis.com/v1/projects/owner-project/x", source="vertex_v1_docs"
    )
    (request,) = harness.requests
    assert "authorization" not in request.headers
    assert "x-goog-user-project" not in request.headers


async def test_user_project_header_needs_the_google_signin_and_a_project() -> None:
    """A Keychain secret on the Vertex origin, or a path without a project, adds no header."""
    keyed_harness = Harness(replies(ok()), VERTEX, credentials=Credentials({"vertex_v1_docs": KEY}))
    await keyed_harness.client.get_json(ENGINE, source="vertex_v1_docs")
    signed_in = Harness(replies(ok()), VERTEX, credentials=Credentials({"vertex_v1_docs": SIGNIN}))
    await signed_in.client.get_json(VERTEX_ORIGIN + "/v1/operations", source="vertex_v1_docs")
    for request in (*keyed_harness.requests, *signed_in.requests):
        assert "x-goog-user-project" not in request.headers
    assert signed_in.requests[0].headers["authorization"].startswith("Bearer ya29.")


# SRC-22: the MCP exchange (streamable HTTP)

MCP_BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}


async def test_post_mcp_reads_an_event_stream_and_the_session_header() -> None:
    """@spec SRC-22: ``post_mcp`` reads ``text/event-stream`` replies and ``Mcp-Session-Id``."""
    body = (
        ": a comment\r\n"
        'event: ping\r\ndata: {"ignored": true}\r\n\r\n'
        'id: 7\r\nretry: 100\r\nevent: message\r\ndata: {"jsonrpc": "2.0",\r\n'
        'data:  "id": 1, "result": {}}\r\n\r\n'
        'data: {"jsonrpc": "2.0", "method": "notifications/x"}\n\n'
    )
    harness = Harness(
        replies(
            httpx.Response(
                200,
                text=body,
                headers={"Content-Type": "text/event-stream", "Mcp-Session-Id": "abc-1"},
            )
        )
    )
    reply = await harness.client.post_mcp(URL, source="crossref", json=MCP_BODY)
    assert reply.status == 200
    assert reply.session_id == "abc-1"
    assert reply.messages == [
        {"jsonrpc": "2.0", "id": 1, "result": {}},
        {"jsonrpc": "2.0", "method": "notifications/x"},
    ]
    request = harness.requests[0]
    assert request.method == "POST"
    assert request.headers["accept"] == "application/json, text/event-stream"
    assert request.headers["content-type"] == "application/json"
    assert harness.sink.records[0].op == "post_mcp"


async def test_post_mcp_reads_json_single_batch_and_empty_replies() -> None:
    """@spec SRC-22: A JSON reply is one message or a batch; a 202 without body is none."""
    harness = Harness(
        replies(
            ok('{"jsonrpc": "2.0", "id": 1, "result": {}}'),
            ok(
                '[{"jsonrpc": "2.0", "id": 1, "result": {}},'
                ' {"jsonrpc": "2.0", "id": 2, "result": {}}]'
            ),
            httpx.Response(202),
        )
    )
    single = await harness.client.post_mcp(URL, source="crossref", json=MCP_BODY)
    batch = await harness.client.post_mcp(URL, source="crossref", json=MCP_BODY)
    empty = await harness.client.post_mcp(URL, source="crossref", json=MCP_BODY)
    assert len(single.messages) == 1 and single.session_id is None
    assert len(batch.messages) == 2
    assert (empty.status, empty.messages) == (202, [])


@pytest.mark.parametrize(
    ("response", "detail"),
    [
        (httpx.Response(200, text="<html>", headers={"Content-Type": "text/html"}), "content type"),
        (
            httpx.Response(
                200, text="data: {nope\n\n", headers={"Content-Type": "text/event-stream"}
            ),
            "malformed_body",
        ),
        (
            httpx.Response(
                200, content=b"data: \xff\n\n", headers={"Content-Type": "text/event-stream"}
            ),
            "malformed_body",
        ),
        (ok("{}", **{"Mcp-Session-Id": "bad id"}), "session id"),
        (ok("{}", **{"Mcp-Session-Id": "x" * 1025}), "session id"),
    ],
)
async def test_post_mcp_refuses_bad_replies(response: httpx.Response, detail: str) -> None:
    """@spec SRC-22: A wrong type, broken event, bad UTF-8 or bad session id fails."""
    harness = Harness(replies(response))
    with pytest.raises(HttpError) as caught:
        await harness.client.post_mcp(URL, source="crossref", json=MCP_BODY)
    assert (caught.value.code, caught.value.detail) == (ErrorCode.UPSTREAM_ERROR, detail)


async def test_post_mcp_keeps_policy_retries_and_the_byte_cap() -> None:
    """@spec SRC-22: ``post_mcp`` is blocked off-policy, retried on 5xx and capped."""
    harness = Harness(replies(httpx.Response(503), ok('{"jsonrpc": "2.0", "id": 1, "result": {}}')))
    reply = await harness.client.post_mcp(URL, source="crossref", json=MCP_BODY)
    assert reply.messages and len(harness.requests) == 2

    with pytest.raises(HttpError) as blocked:
        await harness.client.post_mcp("https://elsewhere.example.net/", source="crossref", json={})
    assert blocked.value.code is ErrorCode.BLOCKED_BY_POLICY

    big = Harness(
        replies(
            httpx.Response(200, content=b" " * 2048, headers={"Content-Type": "text/event-stream"})
        )
    )
    with pytest.raises(HttpError) as capped:
        await big.client.post_mcp(URL, source="crossref", json={}, max_bytes=1024)
    assert capped.value.code is ErrorCode.TOO_LARGE


def test_parse_event_stream_handles_bom_cr_and_unterminated_events() -> None:
    """@spec SRC-22: Line ends are CRLF, LF or CR; an event never dispatched is dropped."""
    assert parse_event_stream(b"\xef\xbb\xbfdata: 1\r\rdata: 2\r\n\r\ndata: 3") == [1, 2]
    assert parse_event_stream(b"data:3\n\ndata\n\n") == [3]
    assert parse_event_stream(b"") == []
    # One line end closes the data line, not the event: the event is never dispatched.
    for end in (b"\n", b"\r", b"\r\n"):
        assert parse_event_stream(b"data: 4" + end) == []
