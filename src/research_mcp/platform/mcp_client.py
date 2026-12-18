"""The upstream MCP client: ``McpUpstreamPort`` over the shared HTTP client.

LLD-sources-v3 2.1 and 5.6; LLD-platform-v3 4.4. AWS Knowledge and Microsoft Learn are
MCP servers reached over streamable HTTP. ``McpClient`` speaks just enough of the protocol
for their tools: ``initialize``, ``notifications/initialized`` and ``tools/call``, one
JSON-RPC message per POST. Every POST goes through ``HttpClient.post_mcp`` under the
calling source's policy, so host policy, rate limits, the byte cap, retries, telemetry and
credential scoping apply exactly as to any other source call, and no adapter opens its own
client (SRC-22).

The client keeps one session per server and source. When the server named a session and a
call gets 404, the session has expired: the client starts a new one and repeats the call
once. A JSON-RPC error or a tool result with ``isError`` becomes ``upstream_error`` with a
fixed detail; no upstream text reaches the ``HttpError`` (SEC-10).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import anyio

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import JsonValue
from research_mcp.platform.http import MCP_SESSION_HEADER, McpReply
from research_mcp.version import __version__

# The revision the client asks for, and every revision whose reply it can read.
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = frozenset({"2025-11-25", "2025-06-18", "2025-03-26"})
PROTOCOL_HEADER = "MCP-Protocol-Version"
CLIENT_NAME = "research-mcp"


class McpHttp(Protocol):
    """The part of ``HttpClient`` the MCP client uses."""

    async def post_mcp(
        self,
        url: str,
        *,
        source: str,
        json: JsonValue,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> McpReply: ...


@dataclass
class _Session:
    session_id: str | None = None
    version: str = PROTOCOL_VERSION
    ready: bool = False
    ids: Iterator[int] = field(default_factory=lambda: itertools.count(1))
    lock: anyio.Lock = field(default_factory=anyio.Lock)


def _malformed(detail: str = "malformed_body") -> HttpError:
    return HttpError(ErrorCode.UPSTREAM_ERROR, detail=detail)


def _response_for(reply: McpReply, request_id: int) -> Mapping[str, JsonValue]:
    """The JSON-RPC response to ``request_id``; other messages in the reply are skipped.

    The response must be a JSON-RPC 2.0 response with exactly one of ``result`` and
    ``error``; anything else with our id is ``upstream_error``.
    """
    for message in reply.messages:
        ident = message.get("id") if isinstance(message, dict) else None
        # bool is an int in Python, and True == 1: only a real integer id matches.
        if not isinstance(message, dict) or type(ident) is not int or ident != request_id:
            continue
        if message.get("jsonrpc") != "2.0" or ("result" in message) == ("error" in message):
            raise _malformed()
        if "error" in message:
            raise _malformed("mcp_error")
        return message
    raise _malformed()


def _offers_tools(result: JsonValue) -> bool:
    """An ``initialize`` result names the server and declares the ``tools`` capability."""
    if not isinstance(result, dict):
        return False
    capabilities = result.get("capabilities")
    info = result.get("serverInfo")
    return (
        isinstance(info, dict)
        and isinstance(info.get("name"), str)
        and isinstance(info.get("version"), str)
        and isinstance(capabilities, dict)
        and isinstance(capabilities.get("tools"), dict)
    )


# @spec SRC-22
class McpClient:
    """``McpUpstreamPort`` (LLD-sources-v3 2.1) over the shared ``HttpClient``."""

    def __init__(self, http: McpHttp) -> None:
        self._http = http
        self._sessions: dict[tuple[str, str], _Session] = {}

    # @spec SRC-22
    async def call_tool(
        self, server: str, tool: str, arguments: Mapping[str, JsonValue], *, source: str
    ) -> JsonValue:
        """Call ``tool`` on the MCP endpoint ``server`` as ``source``; return its result.

        The result is the ``tools/call`` result object (``content``, and
        ``structuredContent`` when the server sends it). A tool result with ``isError``
        is ``upstream_error`` with detail ``tool_error``.
        """
        params: JsonValue = {"name": tool, "arguments": dict(arguments)}
        for fresh in (False, True):
            session = await self._session(server, source, fresh=fresh)
            try:
                result = await self._request(server, source, session, "tools/call", params)
            except HttpError as exc:
                if exc.code is ErrorCode.NOT_FOUND and session.session_id and not fresh:
                    continue
                raise
            if not isinstance(result, dict):
                raise _malformed()
            if result.get("isError") is True:
                raise _malformed("tool_error")
            return result
        raise AssertionError("unreachable")  # pragma: no cover

    async def _session(self, server: str, source: str, *, fresh: bool) -> _Session:
        key = (server, source)
        session = self._sessions.get(key)
        if session is None or fresh:
            session = _Session()
            self._sessions[key] = session
        async with session.lock:
            if not session.ready:
                await self._initialize(server, source, session)
        return session

    async def _initialize(self, server: str, source: str, session: _Session) -> None:
        request_id = next(session.ids)
        reply = await self._http.post_mcp(
            server,
            source=source,
            json={
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": __version__},
                },
            },
        )
        result = _response_for(reply, request_id).get("result")
        version = result.get("protocolVersion") if isinstance(result, dict) else None
        if not isinstance(version, str) or version not in SUPPORTED_VERSIONS:
            raise _malformed("protocol version")
        if not _offers_tools(result):
            # The client uses only what the server negotiated (MCP lifecycle).
            raise _malformed("capabilities")
        session.session_id = reply.session_id
        session.version = version
        await self._http.post_mcp(
            server,
            source=source,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=self._headers(session),
        )
        session.ready = True

    async def _request(
        self, server: str, source: str, session: _Session, method: str, params: JsonValue
    ) -> JsonValue:
        request_id = next(session.ids)
        reply = await self._http.post_mcp(
            server,
            source=source,
            json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            headers=self._headers(session),
        )
        return _response_for(reply, request_id).get("result")

    @staticmethod
    def _headers(session: _Session) -> dict[str, str]:
        headers = {PROTOCOL_HEADER: session.version}
        if session.session_id is not None:
            headers[MCP_SESSION_HEADER] = session.session_id
        return headers
