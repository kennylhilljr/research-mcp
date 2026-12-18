"""Tests for the Semantic Scholar adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 4).

The generic checks (search, empty page, 429, 5xx, malformed, oversize, host policy, probe)
run for every registered adapter in ``tests/sources/test_conformance.py``. This file covers
what the catalog row adds: the optional key in the ``x-api-key`` header, interactive search
on ``/paper/search`` (never the bulk endpoint), identifier mapping, and both directions of
``citations``.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.registry import RegisteredSource
from research_mcp.sources.semantic_scholar import ADAPTER, SPEC

PAPER_ID = "3b1d2c7e5a9f04c6d8e1b2a3f4c5d6e7f8091a2b"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def _reply(status: int, payload: Any) -> httpx.Response:
    """A JSON response whose body arrives unread, as from the network."""
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        stream=httpx.ByteStream(json.dumps(payload).encode()),
    )


def _json(body: Any) -> Any:
    return lambda request: _reply(200, body)


# @spec SRC-20
async def test_semantic_scholar_searches_interactively_with_an_optional_key(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: Semantic Scholar searches /paper/search with the key as x-api-key."""
    source = _registered()
    assert source.spec.capabilities == frozenset(
        {Capability.SEARCH, Capability.GET, Capability.CITATIONS}
    )
    assert source.spec.auth is not None
    assert source.spec.auth.required is False
    assert source.spec.auth.secrets == ("SEMANTIC_SCHOLAR_API_KEY",)
    assert source.spec.auth.origins == ("https://api.semanticscholar.org",)

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    request_in = SearchRequest(
        query="open access", limit=500, filters=SearchFilters(year_from=2015, oa_only=True)
    )
    page = await harness.adapter.search(request_in)

    request = harness.requests[0]
    assert request.url.path == "/graph/v1/paper/search"
    assert request.headers["x-api-key"] == "fake-semantic_scholar_api_key"
    assert request.url.params["query"] == "open access"
    assert request.url.params["limit"] == "100"
    assert request.url.params["year"] == "2015-"
    assert "openAccessPdf" in request.url.params
    assert page.total == 2
    assert page.next_cursor == "2"

    paper, preprint = page.records
    assert [(i.scheme, i.value) for i in paper.ids] == [
        ("s2", PAPER_ID),
        ("doi", "10.7717/peerj.4375"),
        ("pmid", "29456894"),
    ]
    assert paper.work_type == "article"
    assert paper.venue == "PeerJ"
    assert [a.name for a in paper.authors] == ["Heather Piwowar", "Jason Priem"]
    assert paper.oa_locations[0].url == "https://peerj.com/articles/4375.pdf"
    assert paper.oa_locations[0].kind == "pdf"
    assert ("arxiv", "1706.03762") in [(i.scheme, i.value) for i in preprint.ids]
    assert preprint.work_type == "preprint"
    assert preprint.venue is None
    assert preprint.oa_locations == []

    # The next page sends the offset the API returned as the cursor.
    again = harness_for(source)
    again.serve(fixtures_of(source)["search_empty"])
    empty = await again.adapter.search(SearchRequest(query="open access", cursor="2"))
    assert again.requests[0].url.params["offset"] == "2"
    assert empty.next_cursor is None


# @spec SRC-20
async def test_semantic_scholar_get_uses_the_api_prefix_for_each_scheme(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: get asks for DOI:, ARXIV:, PMID: or a bare paper id; a 404 is None."""
    source = _registered()
    expected = {
        Identifier("doi", "10.7717/peerj.4375"): "/graph/v1/paper/DOI:10.7717/peerj.4375",
        Identifier("arxiv", "1706.03762"): "/graph/v1/paper/ARXIV:1706.03762",
        Identifier("pmid", "29456894"): "/graph/v1/paper/PMID:29456894",
        Identifier("s2", PAPER_ID): f"/graph/v1/paper/{PAPER_ID}",
    }
    for ident, path in expected.items():
        harness = harness_for(source)
        harness.serve(fixtures_of(source)["get_ok"])
        record = await harness.adapter.get(ident)
        assert record is not None
        assert record.provenance.upstream_id == PAPER_ID
        assert harness.requests[0].url.path == path

    missing = harness_for(source)
    missing.respond = lambda request: _reply(404, {"error": "Paper not found"})
    assert await missing.adapter.get(Identifier("doi", "10.5555/missing")) is None


# @spec SRC-20
async def test_semantic_scholar_citations_page_both_directions(harness_for: Any) -> None:
    """@spec SRC-20: citing reads /citations, cited reads /references, offset as cursor."""
    source = _registered()
    other = "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567"

    citing = harness_for(source)
    citing.respond = _json({"offset": 0, "next": 2, "data": [{"citingPaper": {"paperId": other}}]})
    page = await citing.adapter.citations(Identifier("s2", PAPER_ID), "citing", None, 2)
    request = citing.requests[0]
    assert request.url.path == f"/graph/v1/paper/{PAPER_ID}/citations"
    assert request.url.params["offset"] == "0"
    assert request.url.params["limit"] == "2"
    assert [(i.scheme, i.value) for i in page.ids] == [("s2", other)]
    assert page.next_cursor == "2"

    cited = harness_for(source)
    # A reference Semantic Scholar could not resolve has a null paperId and is skipped.
    cited.respond = _json(
        {
            "offset": 2,
            "data": [{"citedPaper": {"paperId": other}}, {"citedPaper": {"paperId": None}}],
        }
    )
    page = await cited.adapter.citations(Identifier("doi", "10.7717/peerj.4375"), "cited", "2", 5)
    request = cited.requests[0]
    assert request.url.path == "/graph/v1/paper/DOI:10.7717/peerj.4375/references"
    assert request.url.params["offset"] == "2"
    assert [i.value for i in page.ids] == [other]
    assert page.next_cursor is None

    missing = harness_for(source)
    missing.respond = lambda request: _reply(404, {})
    page = await missing.adapter.citations(Identifier("s2", PAPER_ID), "citing", None, 5)
    assert page.ids == []
