"""Tests for the NIST adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 29: "Crossref prefix 10.6028 plus CSRC pages").

The generic conformance checks run in
``tests/sources/test_conformance.py::test_conformance_passes[nist]``. This file covers the
prefix filter on search and get, the title and subtitle join, the JATS-free abstract and
the NIST PDF as a full-text candidate.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.nist import ADAPTER, NIST_PREFIX, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_nist_spec() -> None:
    """@spec SRC-20: nist is a free standards source over Crossref."""
    assert SPEC.id == "nist"
    assert SPEC.group == "standards"
    assert SPEC.auth is None
    assert SPEC.capabilities == {Capability.SEARCH, Capability.GET, Capability.FULLTEXT}
    assert SPEC.hosts == {"api.crossref.org"}
    assert NIST_PREFIX == "10.6028"


async def test_nist_search_filters_to_the_prefix(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: search asks Crossref for prefix 10.6028 only, with year filters."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    request = SearchRequest(
        query="digital identity guidelines",
        limit=2,
        filters=SearchFilters(year_from=2017, year_to=2024),
    )
    page = await harness.adapter.search(request)

    params = harness.requests[0].url.params
    assert params["filter"] == "prefix:10.6028,from-pub-date:2017,until-pub-date:2024"
    assert params["query"] == "digital identity guidelines"
    assert params["mailto"] == harness.adapter.ctx.contact_email
    assert len(page.records) == 2
    assert page.next_cursor == "2"
    for record in page.records:
        assert record.ids[0].scheme == "doi"
        assert record.ids[0].value.startswith("10.6028/")
        assert record.work_type == "report"
        assert record.abstract is None or "<jats" not in record.abstract
    first = page.records[0]
    assert first.title == "Digital identity guidelines: revision 3"
    assert first.year == 2017
    assert first.oa_locations[0].kind == "pdf"
    assert first.oa_locations[0].url.startswith("https://nvlpubs.nist.gov/")


async def test_nist_get_maps_the_record_and_pdf(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get reads works/<doi> and offers the NIST PDF as full text."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", "10.6028/nist.sp.800-63-3"))

    assert harness.requests[0].url.path == "/works/10.6028/nist.sp.800-63-3"
    assert record is not None
    assert record.ids == [Identifier("doi", "10.6028/nist.sp.800-63-3")]
    assert record.authors
    candidates = await harness.adapter.fulltext_candidates(record)
    assert candidates and candidates[0].location.kind == "pdf"


async def test_nist_get_refuses_a_doi_outside_the_prefix(harness_for: Any) -> None:
    """@spec SRC-20: a Crossref record outside prefix 10.6028 is not a NIST record."""
    harness = harness_for(_registered())
    body = {"status": "ok", "message": {"DOI": "10.1037/0003-066x.59.1.29", "title": ["Other"]}}
    harness.respond = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(json.dumps(body).encode())
    )
    assert await harness.adapter.get(Identifier("doi", "10.1037/0003-066x.59.1.29")) is None


async def test_nist_search_drops_items_outside_the_prefix(harness_for: Any) -> None:
    """@spec SRC-20: search keeps only 10.6028 items even if Crossref returns others."""
    harness = harness_for(_registered())
    items = [
        {"DOI": "10.6028/NIST.IR.8000", "title": ["Kept"]},
        {"DOI": "10.1000/elsewhere", "title": ["Dropped"]},
    ]
    body = {"status": "ok", "message": {"total-results": 2, "items": items}}
    harness.respond = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(json.dumps(body).encode())
    )
    page = await harness.adapter.search(SearchRequest(query="x"))
    assert [record.title for record in page.records] == ["Kept"]
