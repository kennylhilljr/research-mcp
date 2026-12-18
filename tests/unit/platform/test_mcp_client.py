"""The upstream MCP client over the shared HTTP client (LLD-sources-v3 5.6; SRC-22).

Every upstream is ``McpServerFake`` from ``research_mcp.testing.adapters`` behind an
``httpx.MockTransport``, so each call is real HTTP traffic through ``HttpClient``: host
policy, rate limits, telemetry and credential scoping are the client's own, and nothing
reaches the network or sleeps for real.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import CallRecord
from research_mcp.core.specs import AuthSpec, RateSpec, SourcePolicy
from research_mcp.platform.http import HttpClient
from research_mcp.platform.mcp_client import PROTOCOL_VERSION, McpClient
from research_mcp.platform.secrets import Secret, SecretRef
from research_mcp.testing.adapters import McpServerFake, tool_result, wire_response
from research_mcp.testing.clock import FakeClock, FakeSleeper

SERVER = "https://mcp.example.org/mcp"
UPSTREAM = SourcePolicy(
    source="upstream",
    hosts=frozenset({"mcp.example.org"}),
    auth=None,
    rate=RateSpec(rps=1000.0, burst=1000, concurrency=4),
    timeout_s=10.0,
    max_bytes=100_000,
)


class Policies:
    def __init__(self, policy: SourcePolicy) -> None:
        self._policy = policy

    def policy(self, source: str) -> SourcePolicy:
        return self._policy


class Credentials:
    def __init__(self, secret: Secret | None = None) -> None:
        self._secret = secret

    def secret_for(self, source: str) -> Secret | None:
        return self._secret


class Sink:
    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    def record(self, call: CallRecord) -> None:
        self.records.append(call)


class Upstream:
    """An ``McpClient`` over an ``HttpClient`` whose transport is an MCP server fake."""

    def __init__(
        self,
        server: McpServerFake,
        policy: SourcePolicy = UPSTREAM,
        secret: Secret | None = None,
        handler: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        self.server = server
        self.clock = FakeClock()
        self.sleeper = FakeSleeper(self.clock)
        self.sink = Sink()
        self.requests: list[httpx.Request] = []
        answer = handler or server.handle

        def recording(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return answer(request)

        self.http = HttpClient(
            Policies(policy),
            Credentials(secret),
            self.sink,
            self.clock,
            self.sleeper,
            "owner@uni.edu",
            transport=httpx.MockTransport(recording),
        )
        self.client = McpClient(self.http)

    def methods(self) -> list[str]:
        return [McpServerFake.message(request).get("method", "") for request in self.requests]


def echo(arguments: dict[str, Any]) -> Any:
    return tool_result(f"echo {arguments.get('q')}")


@pytest.mark.parametrize("event_stream", [True, False])
async def test_call_tool_runs_the_handshake_then_the_call(event_stream: bool) -> None:
    """@spec SRC-22: A tool call is initialize, initialized and tools/call over HttpClient."""
    up = Upstream(McpServerFake({"echo": echo}, event_stream=event_stream))
    result = await up.client.call_tool(SERVER, "echo", {"q": "hi"}, source="upstream")

    assert result == tool_result("echo hi")
    assert up.methods() == ["initialize", "notifications/initialized", "tools/call"]
    assert up.server.calls == [("echo", {"q": "hi"})]
    first, *rest = up.requests
    assert "mcp-session-id" not in first.headers
    for request in up.requests:
        assert request.headers["accept"] == "application/json, text/event-stream"
        assert request.headers["user-agent"].startswith("research-mcp/")
    for request in rest:
        assert request.headers["mcp-session-id"] == "fake-session-1"
        assert request.headers["mcp-protocol-version"] == PROTOCOL_VERSION


async def test_session_is_reused_and_request_ids_increase() -> None:
    """@spec SRC-22: One session per server and source; later calls skip the handshake."""
    up = Upstream(McpServerFake({"echo": echo}))
    await up.client.call_tool(SERVER, "echo", {"q": "a"}, source="upstream")
    await up.client.call_tool(SERVER, "echo", {"q": "b"}, source="upstream")
    assert up.server.initialized == 1
    assert up.server.notified == 1
    ids = [McpServerFake.message(r).get("id") for r in up.requests]
    assert ids == [1, None, 2, 3]


async def test_an_expired_session_is_renewed_once() -> None:
    """@spec SRC-22: A 404 for a named session starts a new session and repeats the call."""
    up = Upstream(McpServerFake({"echo": echo}))
    await up.client.call_tool(SERVER, "echo", {"q": "a"}, source="upstream")
    up.server.expire()
    result = await up.client.call_tool(SERVER, "echo", {"q": "b"}, source="upstream")
    assert result == tool_result("echo b")
    assert up.server.initialized == 2
    assert up.requests[-1].headers["mcp-session-id"] == "fake-session-2"


async def test_a_session_that_keeps_failing_is_not_renewed_forever() -> None:
    """@spec SRC-22: A second 404 after renewing is ``not_found``, not a loop."""
    server = McpServerFake({"echo": echo})

    def handler(request: httpx.Request) -> httpx.Response:
        if McpServerFake.message(request).get("method") == "tools/call":
            return wire_response(404)
        return server.handle(request)

    up = Upstream(server, handler=handler)
    with pytest.raises(HttpError) as caught:
        await up.client.call_tool(SERVER, "echo", {}, source="upstream")
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert up.server.initialized == 2


async def test_a_server_without_sessions_sends_no_session_header() -> None:
    """@spec SRC-22: A stateless server names no session and the client sends none."""
    up = Upstream(McpServerFake({"echo": echo}, sessions=False))
    await up.client.call_tool(SERVER, "echo", {"q": "x"}, source="upstream")
    assert all("mcp-session-id" not in request.headers for request in up.requests)


async def test_a_host_outside_the_policy_is_blocked_and_calls_are_recorded() -> None:
    """@spec SRC-22: An off-policy host is ``blocked_by_policy``; each call has a CallRecord."""
    up = Upstream(McpServerFake({"echo": echo}))
    with pytest.raises(HttpError) as caught:
        await up.client.call_tool(
            "https://elsewhere.example.net/mcp", "echo", {}, source="upstream"
        )
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert up.requests == []

    await up.client.call_tool(SERVER, "echo", {"q": "x"}, source="upstream")
    assert len(up.sink.records) == 3
    assert {record.source for record in up.sink.records} == {"upstream"}
    assert {record.op for record in up.sink.records} == {"post_mcp"}
    assert [record.status for record in up.sink.records] == [200, 202, 200]


async def test_mcp_calls_take_the_source_rate_limit() -> None:
    """@spec SRC-22: Every MCP request takes a token from the source's bucket."""
    slow = SourcePolicy(
        source="upstream",
        hosts=UPSTREAM.hosts,
        auth=None,
        rate=RateSpec(rps=0.5, burst=1, concurrency=1),
        timeout_s=10.0,
        max_bytes=100_000,
    )
    up = Upstream(McpServerFake({"echo": echo}), policy=slow)
    await up.client.call_tool(SERVER, "echo", {"q": "x"}, source="upstream")
    # Three requests at one per two seconds with a burst of one: two waits of 2 s.
    assert up.sleeper.sleeps == [pytest.approx(2.0), pytest.approx(2.0)]


async def test_the_credential_goes_only_to_its_origin() -> None:
    """@spec SRC-22: A source credential is attached by HttpClient, only for its origin."""
    policy = SourcePolicy(
        source="upstream",
        hosts=UPSTREAM.hosts,
        auth=AuthSpec(
            secrets=("UPSTREAM_TOKEN",),
            required=True,
            placement="bearer",
            param="",
            origins=("https://mcp.example.org",),
            signup_url="https://example.org/signup",
        ),
        rate=UPSTREAM.rate,
        timeout_s=10.0,
        max_bytes=100_000,
    )
    secret = Secret(SecretRef("keychain", "UPSTREAM_TOKEN", "research-mcp/UPSTREAM_TOKEN"), "tok-1")
    up = Upstream(McpServerFake({"echo": echo}), policy=policy, secret=secret)
    await up.client.call_tool(SERVER, "echo", {}, source="upstream")
    assert {request.headers["authorization"] for request in up.requests} == {"Bearer tok-1"}


async def test_errors_carry_no_upstream_text(caplog: pytest.LogCaptureFixture) -> None:
    """@spec SRC-22: JSON-RPC and tool errors are ``upstream_error`` without upstream text."""
    secret_text = "upstream-detail-marker"

    def failing(arguments: dict[str, Any]) -> Any:
        return tool_result(f"failed with {secret_text}", error=True)

    up = Upstream(McpServerFake({"fails": failing}))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(HttpError) as tool_error:
        await up.client.call_tool(SERVER, "fails", {}, source="upstream")
    with pytest.raises(HttpError) as rpc_error:
        await up.client.call_tool(SERVER, f"missing {secret_text}", {}, source="upstream")

    assert (tool_error.value.code, tool_error.value.detail) == (
        ErrorCode.UPSTREAM_ERROR,
        "tool_error",
    )
    assert (rpc_error.value.code, rpc_error.value.detail) == (ErrorCode.UPSTREAM_ERROR, "mcp_error")
    for error in (tool_error.value, rpc_error.value):
        assert secret_text not in str(error)
        assert error.__cause__ is None
    assert secret_text not in caplog.text


@pytest.mark.parametrize("version", ["2024-11-05", "", None])
async def test_an_unsupported_protocol_version_is_refused(version: str | None) -> None:
    """@spec SRC-22: A server that answers with a revision the client cannot read fails."""
    up = Upstream(McpServerFake({"echo": echo}, protocol_version=version))  # type: ignore[arg-type]
    with pytest.raises(HttpError) as caught:
        await up.client.call_tool(SERVER, "echo", {}, source="upstream")
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR
    assert up.server.calls == []


INFO = {"name": "s", "version": "1"}
TOOLS = {"tools": {}}


@pytest.mark.parametrize(
    "result",
    [
        {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "serverInfo": INFO},
        {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}}},
        {"protocolVersion": PROTOCOL_VERSION, "serverInfo": INFO, "capabilities": []},
        {"protocolVersion": PROTOCOL_VERSION, "capabilities": TOOLS, "serverInfo": {}},
        {"protocolVersion": PROTOCOL_VERSION, "capabilities": TOOLS, "serverInfo": {"name": "s"}},
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": TOOLS,
            "serverInfo": {"name": 1, "version": "1"},
        },
    ],
)
async def test_a_server_that_offers_no_tools_is_refused(result: dict[str, Any]) -> None:
    """@spec SRC-22: The client calls tools only when a named server declared the capability."""
    server = McpServerFake({"echo": echo})

    def handler(request: httpx.Request) -> httpx.Response:
        rpc = McpServerFake.message(request)
        if rpc.get("method") == "initialize":
            return server.frame({"jsonrpc": "2.0", "id": rpc["id"], "result": result})
        return server.handle(request)

    up = Upstream(server, handler=handler)
    with pytest.raises(HttpError) as caught:
        await up.client.call_tool(SERVER, "echo", {}, source="upstream")
    assert (caught.value.code, caught.value.detail) == (ErrorCode.UPSTREAM_ERROR, "capabilities")
    assert up.server.calls == []


@pytest.mark.parametrize(
    "reply",
    [
        {"jsonrpc": "2.0", "id": 99, "result": {"content": []}},
        {"jsonrpc": "2.0", "id": True, "result": {"content": []}},
        {"jsonrpc": "2.0", "id": 2.0, "result": {"content": []}},
        {"jsonrpc": "1.0", "id": 2, "result": {"content": []}},
        {"id": 2, "result": {"content": []}},
        {"jsonrpc": "2.0", "id": 2, "result": {"content": []}, "error": {"code": 1}},
        {"jsonrpc": "2.0", "id": 2},
        {"jsonrpc": "2.0", "method": "notifications/message", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "result": ["not", "an", "object"]},
        ["not", "a", "message"],
    ],
)
async def test_a_reply_without_our_response_is_upstream_error(reply: Any) -> None:
    """@spec SRC-22: No response with the request's id, or a non-object result, fails."""
    server = McpServerFake(on_call=lambda request, request_id: server.frame(reply))
    up = Upstream(server)
    with pytest.raises(HttpError) as caught:
        await up.client.call_tool(SERVER, "echo", {}, source="upstream")
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR


async def test_messages_before_the_response_are_skipped() -> None:
    """@spec SRC-22: Notifications in the event stream before the response are skipped."""

    def reply(request: httpx.Request, request_id: Any) -> httpx.Response:
        note = '{"jsonrpc":"2.0","method":"notifications/progress","params":{}}'
        done = f'{{"jsonrpc":"2.0","id":{request_id},"result":{{"content":[]}}}}'
        body = f"event: message\ndata: {note}\n\nevent: message\ndata: {done}\n\n".encode()
        return wire_response(200, body, {"content-type": "text/event-stream"})

    up = Upstream(McpServerFake(on_call=reply))
    assert await up.client.call_tool(SERVER, "x", {}, source="upstream") == {"content": []}
