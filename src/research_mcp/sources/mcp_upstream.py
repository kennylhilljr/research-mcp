"""The base of the upstream MCP adapters, AWS Knowledge and Microsoft Learn.

LLD-sources-v3 5.6. An upstream MCP adapter calls ``ctx.mcp.call_tool`` (the
``McpUpstreamPort``) instead of ``ctx.http``; the platform's MCP client runs every call
through the shared HTTP client, so host policy, rate limits, telemetry and redaction apply
(SRC-FR-10; SRC-22). A subclass names its endpoint and tools and maps the tool results;
the base does the calls, the paging, the probe and the error discipline. Like every
adapter it only translates: no HTTP library, no sleeping, no retries, no secrets.

Both servers answer with documentation pages, so a record's identifier is the page's
normalized ``url`` and its abstract is the excerpt the tool returned.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    CitationPage,
    FulltextCandidate,
    JsonValue,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.sources.base import SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"
WORK_TYPE = "documentation"
# An abstract longer than this is cut; the full page belongs to fetch, not to a record.
MAX_ABSTRACT = 2000
_MALFORMED = (KeyError, TypeError, ValueError)


def tool_text(payload: JsonValue) -> str:
    """The text of the first ``text`` item of a ``tools/call`` result."""
    content: Any = payload["content"] if isinstance(payload, dict) else None
    if not isinstance(content, list):
        raise ValueError("tool result has no content list")
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            text = item["text"]
            if not isinstance(text, str):
                raise TypeError("tool text is not a string")
            return text
    raise ValueError("tool result has no text item")


def tool_json(payload: JsonValue) -> Any:
    """``structuredContent`` when the server sent an object, else the JSON in the text."""
    if isinstance(payload, dict):
        structured = payload.get("structuredContent")
        if isinstance(structured, dict):
            return structured
    return json.loads(tool_text(payload))


def markdown_title(text: str) -> str | None:
    """The first level-one Markdown heading of a page, or None."""
    for line in text.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()
    return None


def excerpt(text: str | None) -> str | None:
    if not text:
        return None
    return text if len(text) <= MAX_ABSTRACT else text[:MAX_ABSTRACT].rstrip() + "..."


class UpstreamMcpAdapter:
    """Base for ``aws_knowledge`` and ``ms_learn`` (LLD-sources-v3 5.6)."""

    server: str  # the MCP endpoint URL; its host is in spec.hosts
    search_tool: str
    get_tool: str
    probe_url: str  # a page the probe reads with ``get_tool``

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    # Per adapter: the tool arguments and the result mappings.

    def search_arguments(self, req: SearchRequest, limit: int) -> dict[str, JsonValue]:
        raise NotImplementedError

    def get_arguments(self, url: str) -> dict[str, JsonValue]:
        raise NotImplementedError

    def map_search(self, payload: JsonValue) -> list[WorkRecord]:
        raise NotImplementedError

    def map_get(self, payload: JsonValue, *, url: str) -> WorkRecord | None:
        """The page record, or None when the server says the page does not exist.

        ``url`` is the requested page: Microsoft Learn's fetch reply does not repeat it.
        """
        raise NotImplementedError

    # Shared.

    def record(self, url: str, title: str, abstract: str | None) -> WorkRecord:
        ident = normalize_url(url)
        return WorkRecord(
            ids=[Identifier("url", ident)],
            title=title,
            work_type=WORK_TYPE,
            abstract=excerpt(abstract),
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=ident,
                adapter_version=ADAPTER_VERSION,
                retrieved_at=self.ctx.clock.now(),
            ),
        )

    async def call(self, tool: str, arguments: Mapping[str, JsonValue]) -> JsonValue:
        if self.ctx.mcp is None:
            # The daemon wires the MCP port (M1-28); without it the source cannot be reached.
            raise HttpError(ErrorCode.UNCONFIGURED, detail="no mcp client")
        return await self.ctx.mcp.call_tool(self.server, tool, arguments, source=self.spec.id)

    # @spec SRC-22
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        payload = await self.call(self.search_tool, self.search_arguments(req, limit))
        unique: dict[str, WorkRecord] = {}
        for record in self.map_search(payload):
            unique.setdefault(record.ids[0].value, record)
        records = list(unique.values())[:limit]
        # Neither server pages: one call is the whole answer.
        return SearchPage(records=records, total=len(records), next_cursor=None)

    # @spec SRC-22
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        if ident.scheme != "url":
            return None
        payload = await self.call(self.get_tool, self.get_arguments(ident.value))
        return self.map_get(payload, url=ident.value)

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(work.oa_locations)
        ]

    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        return CitationPage(ids=[])

    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        return []

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        """Read ``probe_url``; ``shape_ok`` when the reply maps to a page record."""
        started = self.ctx.clock.now()
        try:
            payload = await self.call(self.get_tool, self.get_arguments(self.probe_url))
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            shape_ok = self.map_get(payload, url=self.probe_url) is not None
        except (*_MALFORMED, HttpError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )
