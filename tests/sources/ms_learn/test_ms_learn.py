"""Tests for the Microsoft Learn adapter (LLD-sources-v3 5.6; PRD-sources-v5 SRC-20,
SRC-22, catalog row 32).

The generic checks run for ``ms_learn`` in ``tests/sources/test_conformance.py``, over an
``McpClient`` and the harness's ``HttpClient``. This file covers the tool arguments, the
chunk-to-page mapping, the fetch reply for a missing page and the upstream MCP path.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.ms_learn import ADAPTER, GET_TOOL, SEARCH_TOOL, SERVER, SPEC
from research_mcp.sources.registry import RegisteredSource
from research_mcp.testing.adapters import McpServerFake, tool_result

PAGE = "https://learn.microsoft.com/en-us/azure/storage/blobs/versioning-overview"


def _registered(adapter_cls: Any = ADAPTER) -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=adapter_cls, settings=SourceSettings(), instance=None
    )


def test_spec_is_an_unauthenticated_vendor_docs_source() -> None:
    """@spec SRC-20: Microsoft Learn is free, in ``vendor_docs``, on one MCP host."""
    assert SPEC.group == "vendor_docs"
    assert SPEC.auth is None
    assert SPEC.hosts == frozenset({"learn.microsoft.com"})
    assert SERVER == "https://learn.microsoft.com/api/mcp"
    assert (SEARCH_TOOL, GET_TOOL) == ("microsoft_docs_search", "microsoft_docs_fetch")


async def test_search_goes_through_the_mcp_port(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-22: Search is a tools/call over the shared client, with telemetry."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="blob versioning", limit=10))

    assert harness.mcp_server.calls == [(SEARCH_TOOL, {"query": "blob versioning"})]
    assert {request.url.host for request in harness.requests} == SPEC.hosts
    assert {str(request.url) for request in harness.requests} == {SERVER}
    assert [record.op for record in harness.sink.records] == ["post_mcp"] * 3
    assert {record.source for record in harness.sink.records} == {"ms_learn"}
    # Three chunks from two pages: chunks of one page collapse to its first chunk.
    assert [record.ids[0].value for record in page.records] == [
        normalize_url("https://learn.microsoft.com/azure/storage/blobs/versioning-overview"),
        normalize_url("https://learn.microsoft.com/azure/storage/blobs/versioning-enable"),
    ]
    assert page.records[0].title == "Blob versioning"
    assert page.records[0].abstract is not None
    assert page.records[0].work_type == "documentation"


async def test_search_reads_the_text_when_there_is_no_structured_content(
    harness_for: Any,
) -> None:
    """@spec SRC-20: Without ``structuredContent`` the JSON in the text item is mapped."""
    chunks = {"results": [{"title": "T", "content": "c", "contentUrl": PAGE}]}
    harness = harness_for(_registered())
    harness.respond = McpServerFake(
        {SEARCH_TOOL: lambda arguments: tool_result(json.dumps(chunks))}
    ).handle
    page = await harness.adapter.search(SearchRequest(query="x", limit=1))
    assert [record.title for record in page.records] == ["T"]


async def test_get_maps_the_page_and_a_missing_page_is_none(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: Fetch maps the page heading; the could-not-retrieve sentence is None."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("url", PAGE))
    assert record is not None
    assert harness.mcp_server.calls == [(GET_TOOL, {"url": PAGE})]
    assert record.title == "Blob versioning"
    assert record.ids == [Identifier("url", normalize_url(PAGE))]

    sentence = (
        "The provided URL points to a page that could not be retrieved "
        "(possibly a 404 or network error)."
    )
    missing = harness_for(source)
    missing.respond = McpServerFake({GET_TOOL: lambda arguments: tool_result(sentence)}).handle
    assert await missing.adapter.get(Identifier("url", PAGE + "-nope")) is None


class OffHost(ADAPTER):  # type: ignore[misc, valid-type]
    server = "https://learn.microsoft.example.net/api/mcp"


async def test_a_server_outside_the_spec_hosts_is_blocked(harness_for: Any) -> None:
    """@spec SRC-22: An endpoint whose host is not in ``spec.hosts`` is ``blocked_by_policy``."""
    harness = harness_for(_registered(OffHost))
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(Identifier("url", PAGE))
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert harness.requests == []
