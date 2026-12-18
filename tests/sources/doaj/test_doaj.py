"""Tests for the DOAJ adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 9).

Generic conformance is checked for every registered adapter by
``tests/sources/test_conformance.py::test_conformance_passes[doaj]``. This file covers
what SRC-20 adds for DOAJ: search only and no credential, the published rate, the query as
an escaped path segment, paging, and the mapping of an article.
"""

from __future__ import annotations

from typing import Any

from research_mcp.core.ids import normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.doaj import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


# @spec SRC-20
async def test_doaj_maps_an_article(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: DOAJ searches articles without a credential and maps them to records."""
    source = _registered()
    assert source.spec.auth is None
    assert source.spec.capabilities == frozenset({Capability.SEARCH})
    assert source.spec.hosts == frozenset({"doaj.org"})
    assert (source.spec.rate.rps, source.spec.rate.burst) == (2, 5)

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="ai/llm: tutors?", limit=10))
    url = harness.requests[0].url
    # The query is one escaped path segment, so "/" and "?" cannot change the route.
    assert url.raw_path.startswith(b"/api/search/articles/ai%2Fllm%3A%20tutors%3F?")
    assert (url.params["page"], url.params["pageSize"]) == ("1", "10")

    assert page.total == 4099
    assert page.next_cursor == "2"
    record = page.records[0]
    assert [(i.scheme, i.value) for i in record.ids] == [
        ("doi", "10.2196/88580"),
        ("url", normalize_url("https://doaj.org/article/00112604e8994b1e9ffbb58d521aa4b2")),
    ]
    assert [a.name for a in record.authors] == ["Alice Rueda", "Niloy Roy"]
    assert record.year == 2026
    assert record.venue == "JMIR Medical Education"
    assert record.abstract == "Background: residents must demonstrate consultation skills."
    assert record.extra["doaj_id"] == "00112604e8994b1e9ffbb58d521aa4b2"
    location = record.oa_locations[0]
    assert (location.url, location.kind, location.license) == (
        "https://mededu.jmir.org/2026/1/e88580",
        "landing",
        "CC BY",
    )


# @spec SRC-20
async def test_doaj_pages_by_cursor(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the cursor is the page number, and the last page has no next cursor."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=50, cursor="82"))
    assert harness.requests[0].url.params["page"] == "82"
    assert page.next_cursor is None


# @spec SRC-20
async def test_doaj_stops_paging_at_the_result_window(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: no cursor points past the first 1000 results, which DOAJ refuses."""
    source = _registered()
    assert source.spec.max_page_size == 50
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=50, cursor="19"))
    assert page.next_cursor == "20"
    page = await harness.adapter.search(SearchRequest(query="x", limit=50, cursor="20"))
    assert page.total == 4099
    assert page.next_cursor is None
    # Page 41 of 24 ends at 984; page 42 would end at 1008, which DOAJ refuses.
    page = await harness.adapter.search(SearchRequest(query="x", limit=24, cursor="40"))
    assert page.next_cursor == "41"
    page = await harness.adapter.search(SearchRequest(query="x", limit=24, cursor="41"))
    assert page.next_cursor is None
