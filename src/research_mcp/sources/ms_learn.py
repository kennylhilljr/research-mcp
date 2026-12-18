"""The Microsoft Learn adapter: Microsoft documentation through its upstream MCP server.

LLD-sources-v3 5.6; PRD-sources-v5 catalog row 32. The server is
``https://learn.microsoft.com/api/mcp`` (streamable HTTP with event-stream replies, no
credential). Search calls ``microsoft_docs_search`` (``query``), which returns up to ten
page chunks ``{"results": [{"title", "content", "contentUrl"}]}`` in ``structuredContent``
and as JSON text; chunks of one page share a URL and collapse to one record. Get calls
``microsoft_docs_fetch`` (``url``), which returns the page as Markdown text, or a sentence
saying the page could not be retrieved.
"""

from __future__ import annotations

import functools
from typing import Any

from research_mcp.core.models import JsonValue, SearchRequest, WorkRecord
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceSpec
from research_mcp.sources.mcp_upstream import (
    UpstreamMcpAdapter,
    markdown_title,
    tool_json,
    tool_text,
)

_HOST = "learn.microsoft.com"
SERVER = f"https://{_HOST}/api/mcp"
SEARCH_TOOL = "microsoft_docs_search"
GET_TOOL = "microsoft_docs_fetch"
LIVE_QUERY = "Azure Blob Storage versioning"
LIVE_GET_ID = "https://learn.microsoft.com/en-us/azure/storage/blobs/versioning-overview"


# @spec SRC-20, SRC-22
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3; see sources/github.py).
    return SourceSpec(
        id="ms_learn",
        title="Microsoft Learn",
        group="vendor_docs",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # Microsoft publishes no number for this free server. One call a second, a burst
        # of three, is a polite default [assumption].
        rate=RateSpec(rps=1.0, burst=3, concurrency=2),
        timeout_s=20.0,
        # The search tool returns at most ten chunks and takes no limit.
        max_page_size=10,
        max_bytes=2_000_000,
        docs_url="https://learn.microsoft.com/en-us/training/support/mcp",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class MsLearnAdapter(UpstreamMcpAdapter):
    """Translates the Microsoft Learn MCP tools; it sleeps, retries and reads secrets never."""

    server = SERVER
    search_tool = SEARCH_TOOL
    get_tool = GET_TOOL
    probe_url = LIVE_GET_ID

    def search_arguments(self, req: SearchRequest, limit: int) -> dict[str, JsonValue]:
        return {"query": req.query}

    def get_arguments(self, url: str) -> dict[str, JsonValue]:
        return {"url": url}

    def map_search(self, payload: JsonValue) -> list[WorkRecord]:
        results: Any = tool_json(payload)["results"]
        if not isinstance(results, list):
            raise TypeError("results is not a list")
        return [
            self.record(item["contentUrl"], item["title"], item.get("content")) for item in results
        ]

    def map_get(self, payload: JsonValue, *, url: str) -> WorkRecord | None:
        text = tool_text(payload)
        title = markdown_title(text)
        if title is None:
            # The server answers a page it cannot retrieve with a sentence, not an error.
            return None
        return self.record(url, title, text)


ADAPTER = MsLearnAdapter
