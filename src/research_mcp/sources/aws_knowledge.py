"""The AWS Knowledge adapter: AWS documentation through its upstream MCP server.

LLD-sources-v3 5.6; PRD-sources-v5 catalog row 31. The server is
``https://knowledge-mcp.global.api.aws`` (streamable HTTP, no credential). Search calls
``aws___search_documentation`` (``search_phrase``, ``limit``); get calls
``aws___read_documentation`` with one ``requests`` entry. Both tools answer with JSON in
the result text, ``{"content": {"result": [...]}}``. Search results that carry a
``skill_name`` instead of a ``url`` are the server's agent skills, not pages, and are
skipped.
"""

from __future__ import annotations

import functools
from typing import Any

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.models import JsonValue, SearchRequest, WorkRecord
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceSpec
from research_mcp.sources.mcp_upstream import UpstreamMcpAdapter, markdown_title, tool_json

_HOST = "knowledge-mcp.global.api.aws"
SERVER = f"https://{_HOST}"
SEARCH_TOOL = "aws___search_documentation"
GET_TOOL = "aws___read_documentation"
# Characters of a page the get call reads: enough for the table of contents, the title
# and an excerpt; the full page is fetch's business, not a record's.
READ_CHARS = 6000
# Page errors the server reports as data; a page that does not exist is None, not an error.
_MISSING = frozenset({"not_found", "invalid_url"})
LIVE_QUERY = "S3 bucket versioning"
LIVE_GET_ID = "https://docs.aws.amazon.com/AmazonS3/latest/userguide/Versioning.html"


# @spec SRC-20, SRC-22
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3; see sources/github.py).
    return SourceSpec(
        id="aws_knowledge",
        title="AWS Knowledge",
        group="vendor_docs",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # AWS publishes no number for this free server; it says only that it is rate
        # limited. One call a second, a burst of three, is a polite default [assumption].
        rate=RateSpec(rps=1.0, burst=3, concurrency=2),
        timeout_s=20.0,
        max_page_size=10,
        max_bytes=2_000_000,
        docs_url="https://awslabs.github.io/mcp/servers/aws-knowledge-mcp-server",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class AwsKnowledgeAdapter(UpstreamMcpAdapter):
    """Translates the AWS Knowledge MCP tools; it sleeps, retries and reads secrets never."""

    server = SERVER
    search_tool = SEARCH_TOOL
    get_tool = GET_TOOL
    probe_url = LIVE_GET_ID

    def search_arguments(self, req: SearchRequest, limit: int) -> dict[str, JsonValue]:
        return {"search_phrase": req.query, "limit": limit}

    def get_arguments(self, url: str) -> dict[str, JsonValue]:
        return {"requests": [{"url": url, "max_length": READ_CHARS}]}

    @staticmethod
    def _results(payload: JsonValue) -> list[Any]:
        results = tool_json(payload)["content"]["result"]
        if not isinstance(results, list):
            raise TypeError("result is not a list")
        return results

    def map_search(self, payload: JsonValue) -> list[WorkRecord]:
        records = []
        for item in self._results(payload):
            if "skill_name" in item and "url" not in item:
                continue
            records.append(self.record(item["url"], item["title"], item.get("context")))
        return records

    def map_get(self, payload: JsonValue, *, url: str) -> WorkRecord | None:
        results = self._results(payload)
        if not results:
            return None
        page = results[0]
        if page["status"] != "SUCCESS":
            code = page.get("error_code")
            if code in _MISSING:
                return None
            if code == "throttled":
                raise HttpError(ErrorCode.RATE_LIMITED, detail="throttled")
            raise HttpError(ErrorCode.UPSTREAM_ERROR, detail="page error")
        text = page["content"]
        if not isinstance(text, str):
            raise TypeError("page content is not text")
        location = page.get("redirected_url") or page["url"]
        # The reply opens with a table of contents; the excerpt starts at the page heading.
        heading = text.find("\n# ")
        body = text[heading + 1 :] if heading >= 0 else text
        return self.record(location, markdown_title(text) or location, body)


ADAPTER = AwsKnowledgeAdapter
