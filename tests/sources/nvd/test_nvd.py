"""Tests for the NVD adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 30: "CVE API 2.0", ``NVD_API_KEY`` optional).

The generic conformance checks run in
``tests/sources/test_conformance.py::test_conformance_passes[nvd]``. This file covers the
optional key in the ``apiKey`` header, the keyless rate, the CVE id as a ``url``
identifier on the NVD detail page and its round trip through ``get``, and the CVSS and
weakness fields.
"""

from __future__ import annotations

from typing import Any

import httpx

from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.nvd import ADAPTER, SPEC, cve_from_ident
from research_mcp.sources.registry import RegisteredSource

DETAIL = normalize_url("https://nvd.nist.gov/vuln/detail/CVE-2021-44228")


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_nvd_spec_has_an_optional_header_key_and_the_keyless_rate() -> None:
    """@spec SRC-20: NVD_API_KEY is optional, sent as apiKey, only to the API host."""
    assert SPEC.group == "standards"
    assert SPEC.capabilities == {Capability.SEARCH, Capability.GET}
    assert SPEC.hosts == {"services.nvd.nist.gov"}
    auth = SPEC.auth
    assert auth is not None
    assert auth.secrets == ("NVD_API_KEY",)
    assert auth.required is False
    assert (auth.placement, auth.param) == ("header", "apiKey")
    assert auth.origins == ("https://services.nvd.nist.gov",)
    # 5 requests per rolling 30 seconds without a key (NVD's published limit).
    assert SPEC.rate.rps * 30 <= 5
    assert SPEC.rate.burst == 1


async def test_nvd_search_maps_cves(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: keyword search maps each CVE to its NVD detail url with CVSS fields."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="log4j jndi", limit=2))

    request = harness.requests[0]
    assert request.url.params["keywordSearch"] == "log4j jndi"
    assert request.url.params["resultsPerPage"] == "2"
    assert request.headers.get("apiKey") == "fake-nvd_api_key"
    assert page.total is not None and page.next_cursor == "2"
    for record in page.records:
        cve_id = record.extra["cve_id"]
        assert record.title == cve_id
        assert record.ids == [
            Identifier("url", normalize_url(f"https://nvd.nist.gov/vuln/detail/{cve_id}"))
        ]
        assert record.abstract
        assert record.work_type == "vulnerability"


async def test_nvd_search_by_cve_id(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: a query that is a CVE id asks for that CVE, not a keyword match."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    await harness.adapter.search(SearchRequest(query="cve-2021-44228"))
    params = harness.requests[0].url.params
    assert params["cveId"] == "CVE-2021-44228"
    assert "keywordSearch" not in params


async def test_nvd_get_round_trips_the_detail_url(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get reads the CVE id back out of the detail url search produced."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("url", DETAIL))

    assert harness.requests[0].url.params["cveId"] == "CVE-2021-44228"
    assert record is not None
    assert record.ids == [Identifier("url", DETAIL)]
    assert record.year == 2021
    assert record.extra["cvss_score"] == 10.0
    assert record.extra["cvss_severity"] == "CRITICAL"
    assert "CWE-917" in record.extra["weaknesses"]


def test_nvd_cve_from_ident() -> None:
    """@spec SRC-20: a bare CVE id and a detail url give the same CVE id."""
    assert cve_from_ident(Identifier("url", "cve-2021-44228")) == "CVE-2021-44228"
    assert cve_from_ident(Identifier("url", DETAIL)) == "CVE-2021-44228"


async def test_nvd_get_unknown_cve_is_none(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: an unknown CVE (404, or an empty list) is None, not an error."""
    source = _registered()
    missing = harness_for(source)
    missing.respond = lambda request: httpx.Response(404, stream=httpx.ByteStream(b""))
    assert await missing.adapter.get(Identifier("url", "CVE-1999-99999")) is None
    empty = harness_for(source)
    empty.serve(fixtures_of(source)["search_empty"])
    assert await empty.adapter.get(Identifier("url", "CVE-1999-99999")) is None
