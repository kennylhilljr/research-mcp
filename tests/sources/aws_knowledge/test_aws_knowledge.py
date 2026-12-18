"""Tests for the AWS Knowledge adapter (LLD-sources-v3 5.6; PRD-sources-v5 SRC-20, SRC-22,
catalog row 31).

The generic checks run for ``aws_knowledge`` in ``tests/sources/test_conformance.py``,
over an ``McpClient`` and the harness's ``HttpClient``. This file covers the tool
arguments, the result mapping and the upstream MCP path: every call goes through
``McpUpstreamPort`` over the shared client, so host policy and telemetry apply (SRC-22).
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.aws_knowledge import ADAPTER, GET_TOOL, SEARCH_TOOL, SERVER, SPEC
from research_mcp.sources.base import SourceContext
from research_mcp.sources.registry import RegisteredSource
from research_mcp.testing.adapters import McpServerFake, tool_result

PAGE = "https://docs.aws.amazon.com/AmazonS3/latest/userguide/Versioning.html"


def _registered(adapter_cls: Any = ADAPTER) -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=adapter_cls, settings=SourceSettings(), instance=None
    )


def _read_reply(**page: Any) -> Any:
    entry = {"status": "SUCCESS", "url": PAGE, "content": "", "redirected_url": None}
    entry.update(page)
    return tool_result(json.dumps({"content": {"result": [entry]}}))


def test_spec_is_an_unauthenticated_vendor_docs_source() -> None:
    """@spec SRC-20: AWS Knowledge is free, in ``vendor_docs``, on one MCP host."""
    assert SPEC.group == "vendor_docs"
    assert SPEC.auth is None
    assert SPEC.hosts == frozenset({"knowledge-mcp.global.api.aws"})
    assert SERVER == "https://knowledge-mcp.global.api.aws"
    assert (SEARCH_TOOL, GET_TOOL) == ("aws___search_documentation", "aws___read_documentation")


async def test_search_goes_through_the_mcp_port(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-22: Search is a tools/call over the shared client, with telemetry."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="S3 bucket versioning", limit=5))

    assert harness.mcp_server.calls == [
        (SEARCH_TOOL, {"search_phrase": "S3 bucket versioning", "limit": 5})
    ]
    assert {request.url.host for request in harness.requests} == SPEC.hosts
    assert [record.op for record in harness.sink.records] == ["post_mcp"] * 3
    assert {record.source for record in harness.sink.records} == {"aws_knowledge"}
    # The fixture has two pages and one agent skill, which is not a page.
    assert len(page.records) == 2
    first = page.records[0]
    assert first.ids == [
        Identifier(
            "url",
            normalize_url(
                "https://aws.amazon.com/blogs/storage/"
                "managing-resources-effectively-on-amazon-s3-using-aws-cloudformation/"
            ),
        )
    ]
    assert first.title.startswith("Managing resources effectively on Amazon S3")
    assert first.work_type == "documentation"
    assert first.abstract is not None and "Versioning" in first.abstract
    assert first.provenance.upstream_id == first.ids[0].value


async def test_search_limit_is_capped_by_the_page_size(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: The ``limit`` argument never exceeds ``max_page_size``."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=50))
    assert page.records == []
    assert harness.mcp_server.calls[0][1]["limit"] == SPEC.max_page_size


async def test_get_reads_the_page_and_maps_it(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Get maps the page heading to the title and starts the excerpt there."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("url", PAGE))

    assert record is not None
    assert harness.mcp_server.calls[0][0] == GET_TOOL
    assert harness.mcp_server.calls[0][1]["requests"][0]["url"] == PAGE
    assert record.title == "Retaining multiple versions of objects with S3 Versioning"
    assert record.ids == [Identifier("url", normalize_url(PAGE))]
    assert record.abstract is not None and record.abstract.startswith("# Retaining")


async def test_get_follows_a_redirect_and_handles_page_errors(harness_for: Any) -> None:
    """@spec SRC-20: A redirect names the record; a missing page is None; throttling is 429."""
    source = _registered()
    replies = {
        "redirected": _read_reply(
            content="# What is Amazon S3?\n\nText.",
            redirected_url="https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html",
        ),
        "missing": _read_reply(status="ERROR", error_code="not_found", content="gone"),
        "invalid": _read_reply(status="ERROR", error_code="invalid_url", content="no"),
        "throttled": _read_reply(status="ERROR", error_code="throttled", content="slow"),
        "broken": _read_reply(status="ERROR", error_code="downstream_error", content="x"),
    }
    results: dict[str, Any] = {}
    for name, reply in replies.items():
        harness = harness_for(source)
        harness.respond = McpServerFake({GET_TOOL: lambda arguments, r=reply: r}).handle
        try:
            results[name] = await harness.adapter.get(Identifier("url", PAGE))
        except HttpError as exc:
            results[name] = exc.code

    assert results["redirected"].ids[0].value.endswith("/userguide/Welcome.html")
    assert results["redirected"].title == "What is Amazon S3?"
    assert results["missing"] is None
    assert results["invalid"] is None
    assert results["throttled"] is ErrorCode.RATE_LIMITED
    assert results["broken"] is ErrorCode.UPSTREAM_ERROR


async def test_get_of_a_non_url_identifier_makes_no_call(harness_for: Any) -> None:
    """@spec SRC-20: Only ``url`` identifiers name an AWS page."""
    harness = harness_for(_registered())
    assert await harness.adapter.get(Identifier("doi", "10.5555/x")) is None
    assert harness.requests == []


class OffHost(ADAPTER):  # type: ignore[misc, valid-type]
    server = "https://knowledge-mcp.example.net/mcp"


async def test_a_server_outside_the_spec_hosts_is_blocked(harness_for: Any) -> None:
    """@spec SRC-22: An endpoint whose host is not in ``spec.hosts`` is ``blocked_by_policy``."""
    harness = harness_for(_registered(OffHost))
    with pytest.raises(HttpError) as caught:
        await harness.adapter.search(SearchRequest(query="x"))
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert harness.requests == []


async def test_without_an_mcp_port_the_source_is_unconfigured(harness_for: Any) -> None:
    """@spec SRC-22: No adapter opens its own client: without ``ctx.mcp`` it cannot call."""
    harness = harness_for(_registered())
    adapter = ADAPTER(SPEC, dataclasses.replace(harness.adapter.ctx, mcp=None))
    assert isinstance(adapter.ctx, SourceContext)
    with pytest.raises(HttpError) as caught:
        await adapter.search(SearchRequest(query="x"))
    assert caught.value.code is ErrorCode.UNCONFIGURED
    assert harness.requests == []
