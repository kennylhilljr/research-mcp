"""Tests for the NIST adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 29: "Crossref prefix 10.6028 plus CSRC pages").

The generic conformance checks run in
``tests/sources/test_conformance.py::test_conformance_passes[nist]``. This file covers the
prefix filter on search and get, the title and subtitle join, the JATS-free abstract, the
NIST PDF as a full-text candidate, and ``get`` of a CSRC publication page with its
withdrawn and superseded status (pages trimmed from csrc.nist.gov under ``csrc/``).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.nist import ADAPTER, NIST_PREFIX, SPEC, csrc_page
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_nist_spec() -> None:
    """@spec SRC-20: nist is a free standards source over Crossref and CSRC pages."""
    assert SPEC.id == "nist"
    assert SPEC.group == "standards"
    assert SPEC.auth is None
    assert SPEC.capabilities == {Capability.SEARCH, Capability.GET, Capability.FULLTEXT}
    assert SPEC.hosts == {"api.crossref.org", "csrc.nist.gov"}
    assert SPEC.id_schemes == {"doi", "url"}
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


CSRC = Path(__file__).parent / "csrc"


def _serve_html(harness: Any, name: str) -> None:
    body = (CSRC / name).read_bytes()
    harness.respond = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        stream=httpx.ByteStream(body),
    )


async def test_nist_get_reads_a_csrc_page(harness_for: Any) -> None:
    """@spec SRC-20: get of a CSRC page maps its citation tags, DOI and PDF."""
    harness = harness_for(_registered())
    _serve_html(harness, "sp-800-207.html")
    page = "https://csrc.nist.gov/pubs/sp/800/207/final"
    record = await harness.adapter.get(Identifier("url", page))

    assert str(harness.requests[0].url) == page
    assert record is not None
    assert record.ids == [Identifier("url", page), Identifier("doi", "10.6028/nist.sp.800-207")]
    assert record.title == "Zero Trust Architecture"
    assert record.authors[0].name == "Scott Rose"
    assert record.published_at == date(2020, 8, 11)
    assert record.abstract is not None and record.abstract.startswith("Zero trust")
    assert record.extra["status"] == "final"
    assert record.extra["report_number"] == "NIST Special Publication (SP) 800-207"
    candidates = await harness.adapter.fulltext_candidates(record)
    assert [c.location.url for c in candidates] == [
        "https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-207.pdf"
    ]


async def test_nist_get_reports_a_withdrawn_csrc_page(harness_for: Any) -> None:
    """@spec SRC-20: a withdrawn CSRC publication says so and names its successor."""
    harness = harness_for(_registered())
    _serve_html(harness, "sp-800-63-3.html")
    record = await harness.adapter.get(
        Identifier("url", "https://csrc.nist.gov/pubs/sp/800/63/3/final")
    )

    assert record is not None
    assert record.extra["status"] == "withdrawn"
    assert record.extra["superseded_by"] == ["https://csrc.nist.gov/pubs/sp/800/63/3/upd1/final"]
    assert record.extra["supersedes"] == ["https://csrc.nist.gov/pubs/sp/800/63/2/final"]
    # No DOI tag and no download link on this page.
    assert [ident.scheme for ident in record.ids] == ["url"]
    assert record.oa_locations == []


async def test_nist_get_ignores_a_url_outside_csrc(harness_for: Any) -> None:
    """@spec SRC-20: a url that is not a CSRC publication page is not asked for."""
    harness = harness_for(_registered())
    assert await harness.adapter.get(Identifier("url", "https://example.org/pubs/x")) is None
    assert await harness.adapter.get(Identifier("url", "https://csrc.nist.gov/news")) is None
    assert harness.requests == []
    assert csrc_page(Identifier("url", "https://csrc.nist.gov/pubs/sp/800/207/final/")) == (
        "https://csrc.nist.gov/pubs/sp/800/207/final"
    )


async def test_nist_csrc_page_without_a_title_is_upstream_error(harness_for: Any) -> None:
    """@spec SRC-20: a CSRC page without citation tags is a malformed body, not a crash."""
    harness = harness_for(_registered())
    harness.respond = lambda request: httpx.Response(
        200, headers={"content-type": "text/html"}, stream=httpx.ByteStream(b"<html></html>")
    )
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(Identifier("url", "https://csrc.nist.gov/pubs/sp/800/1/final"))
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR
