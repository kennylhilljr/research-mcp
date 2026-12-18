"""Tests for the OpenAIRE adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 8).

Generic conformance is checked for every registered adapter by
``tests/sources/test_conformance.py::test_conformance_passes[openaire]``. This file covers
what SRC-20 adds for OpenAIRE: no credential, the published unauthenticated rate, the
mapping of a Graph API research product, the search filters and paging, and ``get``
resolving a DOI through ``pid`` and an OpenAIRE landing url through ``id``.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.openaire import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource

OPENAIRE_ID = "doi_dedup___::ef63a4a82fbdf8a9221a755d69842de0"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


# @spec SRC-20
async def test_openaire_maps_a_research_product(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: OpenAIRE needs no credential and maps a research product to a record."""
    source = _registered()
    assert source.spec.auth is None
    assert source.spec.hosts == frozenset({"api.openaire.eu"})
    # 60 requests an hour for an unauthenticated caller.
    assert source.spec.rate.rps * 3600 <= 60

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(
        SearchRequest(
            query="formative assessment",
            limit=10,
            filters=SearchFilters(year_from=2005, year_to=2012, oa_only=True),
        )
    )
    params = harness.requests[0].url.params
    assert harness.requests[0].url.path == "/graph/v2/researchProducts"
    assert params["search"] == "formative assessment"
    assert (params["page"], params["pageSize"]) == ("1", "10")
    assert (params["fromPublicationDate"], params["toPublicationDate"]) == ("2005", "2012")
    assert params["bestOpenAccessRightLabel"] == "OPEN"

    assert page.total == 33196
    assert page.next_cursor == "2"
    record = page.records[0]
    assert record.title == "Handbook of Formative Assessment"
    assert [(i.scheme, i.value) for i in record.ids] == [
        ("doi", "10.4324/9780203874851"),
        ("url", normalize_url(f"https://explore.openaire.eu/search/result?id={OPENAIRE_ID}")),
    ]
    # Authors come in rank order.
    assert [a.name for a in record.authors] == ["Heidi Andrade", "Gregory J. Cizek"]
    assert record.authors[0].family == "Andrade"
    assert (record.year, record.published_at) == (2010, date(2010, 4, 2))
    assert record.venue == "Routledge"
    assert record.extra["openaire_id"] == OPENAIRE_ID
    # Only the open instance's url is an open access location.
    assert [loc.url for loc in record.oa_locations] == [
        "https://repository.example.edu/handle/123/456"
    ]


# @spec SRC-20
async def test_openaire_get_by_doi_and_landing_url(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get looks a DOI up through pid and a landing url through id."""
    source = _registered()
    fx = fixtures_of(source)

    by_doi = harness_for(source)
    by_doi.serve(fx["get_ok"])
    record = await by_doi.adapter.get(Identifier("doi", "10.4324/9780203874851"))
    assert record is not None
    assert by_doi.requests[0].url.params["pid"] == "10.4324/9780203874851"

    by_url = harness_for(source)
    by_url.serve(fx["get_ok"])
    again = await by_url.adapter.get(record.ids[1])
    assert again is not None
    assert by_url.requests[0].url.params["id"] == OPENAIRE_ID
    assert "pid" not in by_url.requests[0].url.params

    # An id parameter on any other site names nothing in OpenAIRE and is not looked up.
    elsewhere = harness_for(source)
    stray = Identifier("url", f"https://example.net/search/result?id={OPENAIRE_ID}")
    assert await elsewhere.adapter.get(stray) is None
    assert elsewhere.requests == []

    missing = harness_for(source)
    missing.serve(fx["search_empty"])
    assert await missing.adapter.get(Identifier("doi", "10.5555/none")) is None


# @spec SRC-20
async def test_openaire_stops_paging_at_the_result_window(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: no cursor points past the 10,000 results page-number paging reaches."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=100, cursor="99"))
    assert page.next_cursor == "100"
    page = await harness.adapter.search(SearchRequest(query="x", limit=100, cursor="100"))
    assert page.total == 33196
    assert page.next_cursor is None
    # With a limit that does not divide the window, the page that would reach past
    # 10,000 is never offered: page 416 of 24 ends at 9,984, page 417 would end at 10,008.
    page = await harness.adapter.search(SearchRequest(query="x", limit=24, cursor="415"))
    assert page.next_cursor == "416"
    page = await harness.adapter.search(SearchRequest(query="x", limit=24, cursor="416"))
    assert page.next_cursor is None
