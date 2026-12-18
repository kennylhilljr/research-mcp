"""Tests for the Europe PMC adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 21).

Generic conformance (the eight checks with the seven fixtures) runs for this source in
``tests/sources/test_conformance.py::test_conformance_passes[europe_pmc]``. This file covers
what row 21 adds: the PMID, PMCID and DOI mapping with a landing-page fallback, the PMC open
access full text as candidates, cursor paging, filters pushed into the query, and ``get`` by
each identifier scheme the spec declares.
"""

from __future__ import annotations

from typing import Any

import pytest

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.europe_pmc import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


async def test_europe_pmc_spec_and_search_mapping(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Europe PMC maps a core search result to PMID, PMCID and DOI identifiers."""
    source = _registered()
    assert source.spec.auth is None
    assert source.spec.group == "biomed"
    assert source.spec.hosts == frozenset({"www.ebi.ac.uk"})
    assert Capability.FULLTEXT in source.spec.capabilities

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="remdesivir", limit=2))

    request = harness.requests[0]
    assert request.url.path == "/europepmc/webservices/rest/search"
    assert request.url.params["query"] == "remdesivir"
    assert request.url.params["resultType"] == "core"
    assert request.url.params["cursorMark"] == "*"
    assert request.url.params["pageSize"] == "2"

    assert page.total == 2
    assert page.next_cursor == "AoIIQGSkWig0MTQ0NjQ4MA=="
    first, second = page.records
    assert [(i.scheme, i.value) for i in first.ids] == [
        ("pmid", "32445440"),
        ("pmcid", "PMC7262788"),
        ("doi", "10.1056/nejmoa2007764"),
    ]
    assert first.year == 2020
    assert first.published_at is not None and first.published_at.isoformat() == "2020-05-22"
    assert first.venue == "The New England journal of medicine"
    assert first.abstract and first.abstract.startswith("Although several")
    assert [a.name for a in first.authors] == [
        "Beigel JH",
        "Tomashek KM",
        "ACTT-1 Study Group Members",
    ]
    assert first.authors[0].orcid == "0000-0002-1825-0097"
    assert first.provenance.upstream_id == "MED/32445440"

    # A record with no PMID, PMCID or DOI falls back to its landing page.
    assert [(i.scheme, i.value) for i in second.ids] == [
        ("url", "https://europepmc.org/article/PPR/PPR123456")
    ]
    assert second.work_type == "preprint"
    assert [a.name for a in second.authors] == ["Doe J", "Roe R"]


async def test_europe_pmc_open_access_full_text(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: An open access PMC article offers its PMC full text, PDF first."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", "10.1056/NEJMoa2007764"))
    assert record is not None

    locations = [(loc.kind, loc.url) for loc in record.oa_locations]
    assert locations == [
        ("pdf", "https://europepmc.org/articles/PMC7262788?pdf=render"),
        ("html", "https://europepmc.org/article/PMC/PMC7262788"),
        ("html", "https://europepmc.org/articles/PMC7262788"),
    ]
    # The subscription DOI link is not an open location.
    assert all("doi.org" not in url for _, url in locations)
    assert {loc.license for loc in record.oa_locations} == {"cc by"}

    candidates = await harness.adapter.fulltext_candidates(record)
    assert [c.priority for c in candidates] == [0, 1, 2]
    assert candidates[0].location.kind == "pdf"


@pytest.mark.parametrize(
    ("ident", "query"),
    [
        (Identifier("doi", "https://doi.org/10.1056/NEJMoa2007764"), 'DOI:"10.1056/nejmoa2007764"'),
        (Identifier("pmid", "32445440"), "EXT_ID:32445440 AND SRC:MED"),
        (Identifier("pmcid", "pmc7262788"), "PMCID:PMC7262788"),
        (
            Identifier("url", "https://europepmc.org/article/MED/32445440"),
            "EXT_ID:32445440 AND SRC:MED",
        ),
    ],
)
async def test_europe_pmc_get_by_each_scheme(
    ident: Identifier, query: str, harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: ``get`` builds the exact Europe PMC query for each declared scheme."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(ident)
    assert record is not None
    assert harness.requests[0].url.params["query"] == query
    assert harness.requests[0].url.params["pageSize"] == "1"


@pytest.mark.parametrize(
    "ident",
    [
        Identifier("url", "https://example.org/article/MED/1"),
        Identifier("url", "https://europepmc.org/search?query=x"),
        Identifier("pmid", "not-a-number"),
        Identifier("arxiv", "2401.00001"),
    ],
)
async def test_europe_pmc_get_unknown_identifier_makes_no_call(
    ident: Identifier, harness_for: Any
) -> None:
    """@spec SRC-20: An identifier Europe PMC cannot look up is not found, with no call."""
    harness = harness_for(_registered())
    assert await harness.adapter.get(ident) is None
    assert harness.requests == []


async def test_europe_pmc_get_empty_result_is_none(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: A lookup with no hit is not found."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    assert await harness.adapter.get(Identifier("pmid", "1")) is None


async def test_europe_pmc_filters_and_last_page(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Year and open access filters go into the query; a short page ends paging."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    request = SearchRequest(
        query="malaria vaccine",
        limit=10,
        cursor="AoIabc",
        filters=SearchFilters(year_from=2019, oa_only=True),
    )
    page = await harness.adapter.search(request)
    params = harness.requests[0].url.params
    assert params["query"] == "(malaria vaccine) AND PUB_YEAR:[2019 TO 9999] AND OPEN_ACCESS:Y"
    assert params["cursorMark"] == "AoIabc"
    # Two records for a page of ten: the last page, whatever mark Europe PMC sent.
    assert page.next_cursor is None
