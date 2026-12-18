"""Tests for the SSRN adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 19).

The generic checks run for SSRN in ``test_conformance.py::test_conformance_passes[ssrn]``.
This file covers what row 19 adds: search and get through Crossref limited to prefix
10.2139, the polite-pool contact, the SSRN abstract id, and no fulltext.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.registry import RegisteredSource
from research_mcp.sources.ssrn import ADAPTER, SPEC


class _Body(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport (tests/sources/conftest.py)."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def _json_response(status: int, payload: Any) -> Any:
    headers = {"content-type": "application/json"}
    return lambda request: httpx.Response(
        status, headers=headers, stream=_Body(json.dumps(payload).encode())
    )


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


async def test_ssrn_search_is_crossref_limited_to_its_prefix(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: SSRN search queries Crossref's 10.2139 prefix, with a contact if set."""
    source = _registered()
    assert source.spec.capabilities == frozenset({Capability.SEARCH, Capability.GET})
    # Catalog row 19: no credential, so a missing contact address does not disable it.
    assert (source.spec.auth, source.spec.needs_contact) == (None, False)
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(
        SearchRequest(query="behavioral finance", limit=2, filters=SearchFilters(year_from=2000))
    )

    request = harness.requests[0]
    assert (request.url.host, request.url.path) == ("api.crossref.org", "/prefixes/10.2139/works")
    params = request.url.params
    assert params["query"] == "behavioral finance"
    assert params["rows"] == "2"
    assert params["mailto"] == harness.adapter.ctx.contact_email
    assert params["filter"] == "from-pub-date:2000"
    assert "DOI" in params["select"]
    assert page.total == 10803
    assert page.next_cursor == "2"
    record = page.records[0]
    assert [(i.scheme, i.value) for i in record.ids] == [("doi", "10.2139/ssrn.1153969")]
    assert record.extra == {
        "ssrn_id": "1153969",
        "ssrn_url": "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1153969",
    }
    assert (record.venue, record.year, record.work_type) == ("SSRN", 2008, "preprint")
    assert record.authors[0].family == "Steinbacher"
    assert await harness.adapter.fulltext_candidates(record) == []


async def test_ssrn_get_reads_the_work(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: SSRN get reads Crossref's work for an SSRN DOI."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", "10.2139/ssrn.1153969"))
    assert harness.requests[0].url.path == "/works/10.2139/ssrn.1153969"
    assert record is not None
    assert record.title == "Stochastic Processes in Finance and Behavioral Finance"


async def test_ssrn_get_of_another_publishers_doi_is_none(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: SSRN never claims a work outside prefix 10.2139."""
    source = _registered()
    body = json.loads(fixtures_of(source)["get_ok"].content)
    body["message"]["DOI"] = "10.1037/0003-066x.59.1.29"
    harness = harness_for(source)
    harness.respond = _json_response(200, body)
    assert await harness.adapter.get(Identifier("doi", "10.1037/0003-066x.59.1.29")) is None


async def test_ssrn_get_of_an_unknown_doi_is_none(harness_for: Any) -> None:
    """@spec SRC-20: Crossref answers 404 for an unknown DOI; get returns None."""
    harness = harness_for(_registered())
    harness.respond = _json_response(404, {"message": "Resource not found."})
    assert await harness.adapter.get(Identifier("doi", "10.2139/ssrn.0")) is None


async def test_ssrn_sends_no_mailto_without_a_contact(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Without a contact address SSRN still searches, with no ``mailto``."""
    source = _registered()
    harness = harness_for(source)
    harness.adapter = ADAPTER(SPEC, replace(harness.adapter.ctx, contact_email=None))
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="behavioral finance"))
    assert page.records
    assert "mailto" not in harness.requests[0].url.params
