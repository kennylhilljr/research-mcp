"""Tests for the NASA ADS adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 14).

The generic checks (search_ok, search_empty, get_ok, 429, 5xx, malformed, oversize, host
policy, probe) run for ADS in
``tests/sources/test_conformance.py::test_conformance_passes[ads]``. This file covers the
token, the identifier mapping, ``get`` by each identifier and ``citations``.
"""

from __future__ import annotations

from typing import Any

import pytest

from research_mcp.core.ids import Identifier, normalize_url, parse_any
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.ads import ADAPTER, SPEC
from research_mcp.sources.base import Capability
from research_mcp.sources.registry import RegisteredSource

DOI = "10.1103/physrevlett.116.061102"
PLANCK_URL = normalize_url("https://ui.adsabs.harvard.edu/abs/2020A%26A...641A...6P")


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_ads_spec() -> None:
    """@spec SRC-20: ADS needs ``ADS_API_TOKEN`` as a bearer token and is off by default."""
    assert SPEC.id == "ads"
    assert SPEC.group == "scholarly"
    assert SPEC.capabilities == frozenset({Capability.SEARCH, Capability.GET, Capability.CITATIONS})
    assert SPEC.hosts == frozenset({"api.adsabs.harvard.edu"})
    assert SPEC.auth is not None
    assert SPEC.auth.secrets == ("ADS_API_TOKEN",)
    assert (SPEC.auth.required, SPEC.auth.placement) == (True, "bearer")
    assert SPEC.auth.origins == ("https://api.adsabs.harvard.edu",)
    assert SPEC.enabled_by_default is False
    assert SPEC.rate.daily_quota == 5_000


async def test_ads_search_maps_docs_and_sends_the_token(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ADS docs map to DOI, arXiv and abstract-page ids; the token is a bearer."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="black holes", limit=10))

    request = harness.requests[0]
    assert str(request.url).startswith("https://api.adsabs.harvard.edu/v1/search/query?")
    assert request.url.params["q"] == "(black holes)"
    assert (request.url.params["start"], request.url.params["rows"]) == ("0", "10")
    assert "bibcode" in request.url.params["fl"].split(",")
    assert request.headers["authorization"] == "Bearer fake-ads_api_token"
    assert (page.total, page.next_cursor) == (2, None)

    gw, planck = page.records
    assert gw.ids == [
        Identifier("doi", DOI),
        Identifier("arxiv", "1602.03837"),
        Identifier("url", normalize_url("https://ui.adsabs.harvard.edu/abs/2016PhRvL.116f1102A")),
    ]
    assert [(a.name, a.family) for a in gw.authors] == [
        ("B. P. Abbott", "Abbott"),
        ("R. Abbott", "Abbott"),
        ("LIGO Scientific Collaboration", None),
    ]
    assert (gw.year, gw.venue, gw.work_type) == (2016, "Physical Review Letters", "article")
    assert gw.abstract is not None and gw.abstract.startswith("On September 14, 2015")
    assert gw.extra == {"bibcode": "2016PhRvL.116f1102A"}

    # A bibcode with "&" stays one path segment and survives a second normalization.
    assert planck.ids == [Identifier("arxiv", "1807.06209", 4), Identifier("url", PLANCK_URL)]
    again = parse_any(f"url:{PLANCK_URL}")
    assert again.value == PLANCK_URL
    assert planck.provenance.upstream_id == "2020A&A...641A...6P"


async def test_ads_search_applies_year_and_open_access_filters(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: the year range and open access filters become ADS query terms."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    filters = SearchFilters(year_from=2015, oa_only=True)

    page = await harness.adapter.search(SearchRequest(query="lensing", filters=filters))

    assert page.records == []
    assert harness.requests[0].url.params["q"] == ("(lensing) year:[2015 TO *] property:openaccess")


@pytest.mark.parametrize(
    ("ident", "query"),
    [
        (Identifier("doi", DOI), f'doi:"{DOI}"'),
        (Identifier("arxiv", "1602.03837"), 'identifier:"arXiv:1602.03837"'),
        (Identifier("url", PLANCK_URL), 'bibcode:"2020A&A...641A...6P"'),
        (Identifier("doi", 'x"y'), 'doi:"x\\"y"'),
    ],
)
async def test_ads_get_by_identifier(
    harness_for: Any, fixtures_of: Any, ident: Identifier, query: str
) -> None:
    """@spec SRC-20: ``get`` looks a DOI, an arXiv id or an abstract-page url up as a phrase."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    record = await harness.adapter.get(ident)

    assert record is not None and record.extra["bibcode"] == "2016PhRvL.116f1102A"
    assert harness.requests[0].url.params["q"] == query
    assert harness.requests[0].url.params["rows"] == "1"


@pytest.mark.parametrize(
    "ident",
    [
        Identifier("url", "https://example.org/abs/2016PhRvL.116f1102A"),
        Identifier("url", "https://ui.adsabs.harvard.edu/search"),
        Identifier("pmid", "123"),
    ],
)
async def test_ads_get_unknown_identifier_makes_no_call(
    harness_for: Any, ident: Identifier
) -> None:
    """@spec SRC-20: an identifier ADS cannot look up is no record, without a call."""
    harness = harness_for(_registered())
    assert await harness.adapter.get(ident) is None
    assert harness.requests == []


async def test_ads_get_nothing_found(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: an empty answer to ``get`` is no record."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    assert await harness.adapter.get(Identifier("doi", DOI)) is None


@pytest.mark.parametrize(
    ("direction", "operator"), [("citing", "citations"), ("cited", "references")]
)
async def test_ads_citations(
    harness_for: Any, fixtures_of: Any, direction: Any, operator: str
) -> None:
    """@spec SRC-20: ``citing`` asks ADS ``citations()``, ``cited`` asks ``references()``."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.citations(Identifier("doi", DOI), direction, "4", 2)

    params = harness.requests[0].url.params
    assert params["q"] == f'{operator}(doi:"{DOI}")'
    assert (params["start"], params["rows"]) == ("4", "2")
    assert page.ids == [Identifier("doi", DOI), Identifier("arxiv", "1807.06209", 4)]
    assert len(page.records) == 2
    # numFound is 2, so a page starting at 4 is past the end.
    assert page.next_cursor is None


async def test_ads_citations_next_cursor(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: a full page short of numFound carries the next start as its cursor."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.citations(Identifier("doi", DOI), "citing", None, 1)
    assert page.next_cursor == "1"
