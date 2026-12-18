"""Tests for the Zenodo adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 10).

Generic conformance is checked for every registered adapter by
``tests/sources/test_conformance.py::test_conformance_passes[zenodo]``. This file covers
what SRC-20 adds for Zenodo: the optional ``ZENODO_TOKEN`` sent only to zenodo.org, the
published search rate, the mapping of a record, ``get`` by DOI and by record url, and the
full-text candidates of an open record.
"""

from __future__ import annotations

from typing import Any

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.registry import RegisteredSource
from research_mcp.sources.zenodo import ADAPTER, SPEC

PDF = "https://zenodo.org/api/records/7867357/files/article.pdf/content"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


# @spec SRC-20
async def test_zenodo_optional_token_and_record_mapping(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Zenodo's token is optional and bearer to zenodo.org; records map."""
    source = _registered()
    auth = source.spec.auth
    assert auth is not None
    assert (auth.secrets, auth.required, auth.placement) == (("ZENODO_TOKEN",), False, "bearer")
    assert auth.origins == ("https://zenodo.org",)
    assert source.spec.capabilities == frozenset(
        {Capability.SEARCH, Capability.GET, Capability.FULLTEXT}
    )
    # 30 requests a minute on the search endpoints.
    assert source.spec.rate.rps * 60 <= 30

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="formative assessment", limit=50))
    request = harness.requests[0]
    assert request.url.params["q"] == "formative assessment"
    # The page size is capped at the spec's maximum.
    assert request.url.params["size"] == str(source.spec.max_page_size)
    # The harness's fake ZENODO_TOKEN rides as a bearer token, attached by the HTTP layer.
    assert request.headers["authorization"] == "Bearer fake-zenodo_token"

    assert page.total == 230632
    assert page.next_cursor == "2"
    record = page.records[0]
    assert [(i.scheme, i.value) for i in record.ids] == [
        ("doi", "10.5281/zenodo.7867357"),
        ("url", "https://zenodo.org/records/7867357"),
    ]
    assert record.authors[0].family == "Osumah"
    assert record.authors[1].orcid == "0000-0002-1825-0097"
    assert record.year == 2023
    assert record.work_type == "article"
    # HTML is stripped and entities decoded.
    assert record.abstract == (
        "This study assessed knowledge of formative assessment practices & outcomes."
    )
    assert record.extra["zenodo_recid"] == "7867357"


# @spec SRC-20
async def test_zenodo_get_and_fulltext(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get finds a DOI or a record url; an open record's PDF comes first."""
    source = _registered()
    fx = fixtures_of(source)

    by_doi = harness_for(source)
    by_doi.serve(fx["get_ok"])
    record = await by_doi.adapter.get(Identifier("doi", "10.5281/zenodo.7867357"))
    assert record is not None
    params = by_doi.requests[0].url.params
    # A version DOI or a concept DOI; a concept DOI finds the newest version.
    assert params["q"] == 'doi:"10.5281/zenodo.7867357" OR conceptdoi:"10.5281/zenodo.7867357"'
    assert params["sort"] == "mostrecent"
    # An older version's DOI is found too, not only the latest version's.
    assert params["all_versions"] == "true"
    assert record.extra["concept_doi"] == "10.5281/zenodo.7867356"

    by_url = harness_for(source)
    by_url.serve(fx["get_ok"])
    assert await by_url.adapter.get(Identifier("url", "https://zenodo.org/records/7867357"))
    assert by_url.requests[0].url.params["q"] == "recid:7867357"

    # A url that is not a Zenodo record page is not looked up at all.
    elsewhere = harness_for(source)
    assert await elsewhere.adapter.get(Identifier("url", "https://example.net/records/1")) is None
    assert elsewhere.requests == []

    candidates = await by_doi.adapter.fulltext_candidates(record)
    assert [(c.priority, c.location.kind, c.location.url) for c in candidates] == [
        (0, "pdf", PDF),
        (1, "landing", "https://zenodo.org/records/7867357"),
    ]
    assert candidates[0].location.license == "cc-by-4.0"


# @spec SRC-20
async def test_zenodo_closed_record_has_no_fulltext(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: a record whose access right is not open offers no full-text location."""
    source = _registered()
    harness = harness_for(source)
    fixture = fixtures_of(source)["get_ok"]
    closed = type(fixture)(
        fixture.name,
        fixture.file_name,
        fixture.content.replace(b'"access_right": "open"', b'"access_right": "closed"'),
    )
    harness.serve(closed)
    record = await harness.adapter.get(Identifier("doi", "10.5281/zenodo.7867357"))
    assert record is not None
    assert record.oa_locations == []
    assert await harness.adapter.fulltext_candidates(record) == []


# @spec SRC-20
async def test_zenodo_stops_paging_at_the_result_window(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: no cursor points past the first 10,000 results, which Zenodo refuses."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=25, cursor="399"))
    assert page.next_cursor == "400"
    page = await harness.adapter.search(SearchRequest(query="x", limit=25, cursor="400"))
    assert page.total == 230632
    assert page.next_cursor is None
    # Page 416 of 24 ends at 9,984; page 417 would end at 10,008, which Zenodo refuses.
    page = await harness.adapter.search(SearchRequest(query="x", limit=24, cursor="415"))
    assert page.next_cursor == "416"
    page = await harness.adapter.search(SearchRequest(query="x", limit=24, cursor="416"))
    assert page.next_cursor is None
