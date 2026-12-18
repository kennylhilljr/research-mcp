"""Tests for the PubMed adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 22).

Generic conformance runs for this source in
``tests/sources/test_conformance.py::test_conformance_passes[pubmed]``; the harness there
serves one body for every request, so the ``search_ok`` and ``get_ok`` fixtures carry the
``esearch`` and ``esummary`` payloads side by side. The tests here answer each E-utilities
endpoint with its own body and cover what row 22 adds: the optional ``NCBI_API_KEY`` sent
only to NCBI as ``api_key``, the two-step search, ``get`` by PMID and by DOI, and the
mapping of article ids and dates.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.pubmed import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


class _Wire(httpx.AsyncByteStream):
    """A body that arrives unread, as from the network, so the HTTP client's byte cap runs."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def _response(status: int, body: Any) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        stream=_Wire(json.dumps(body).encode()),
    )


def _payloads(fixture: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``esearch`` and ``esummary`` bodies a combined fixture holds."""
    data = json.loads(fixture.content)
    return {"esearchresult": data["esearchresult"]}, {"result": data["result"]}


def _route(harness: Any, esearch: dict[str, Any], esummary: dict[str, Any]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        body = esearch if request.url.path.endswith("/esearch.fcgi") else esummary
        return _response(200, body)

    harness.respond = respond


def test_pubmed_spec_optional_ncbi_key() -> None:
    """@spec SRC-20: PubMed's key is the optional NCBI_API_KEY, attached only for NCBI."""
    auth = SPEC.auth
    assert auth is not None
    assert auth.secrets == ("NCBI_API_KEY",)
    assert auth.required is False
    assert (auth.placement, auth.param) == ("query", "api_key")
    assert auth.origins == ("https://eutils.ncbi.nlm.nih.gov",)
    assert SPEC.hosts == frozenset({"eutils.ncbi.nlm.nih.gov"})
    assert SPEC.group == "biomed"
    # NCBI's published keyless limit is 3 requests per second.
    assert SPEC.rate.rps <= 3


async def test_pubmed_search_is_esearch_then_esummary(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Search pages PMIDs with esearch and maps their esummary records."""
    source = _registered()
    harness = harness_for(source)
    _route(harness, *_payloads(fixtures_of(source)["search_ok"]))
    request = SearchRequest(
        query="remdesivir", limit=2, filters=SearchFilters(year_from=2019, year_to=2021)
    )
    page = await harness.adapter.search(request)

    esearch, esummary = harness.requests
    assert esearch.url.path == "/entrez/eutils/esearch.fcgi"
    assert esearch.url.params["db"] == "pubmed"
    assert esearch.url.params["term"] == "remdesivir"
    assert esearch.url.params["retmax"] == "2"
    assert esearch.url.params["retstart"] == "0"
    assert (esearch.url.params["mindate"], esearch.url.params["maxdate"]) == ("2019", "2021")
    assert esearch.url.params["datetype"] == "pdat"
    assert esummary.url.path == "/entrez/eutils/esummary.fcgi"
    assert esummary.url.params["id"] == "32445440,31452104"
    # The harness's FakeProvider holds a key, so both calls carry it as api_key.
    assert esearch.url.params["api_key"] == "fake-ncbi_api_key"
    assert esummary.url.params["api_key"] == "fake-ncbi_api_key"
    # NCBI asks for a tool name and a contact address on every call (SRC-FR-24).
    for call in (esearch, esummary):
        assert call.url.params["tool"] == "research-mcp"
        assert call.url.params["email"] == harness.adapter.ctx.contact_email

    assert page.total == 2
    assert page.next_cursor is None
    first, second = page.records
    assert [(i.scheme, i.value) for i in first.ids] == [
        ("pmid", "32445440"),
        ("doi", "10.1056/nejmoa2007764"),
        ("pmcid", "PMC7262788"),
    ]
    assert first.title == "Remdesivir for the Treatment of Covid-19 - Final Report."
    assert first.year == 2020
    assert first.published_at is not None and first.published_at.isoformat() == "2020-11-05"
    assert first.venue == "The New England journal of medicine"
    # A collective name is not a person author.
    assert [a.name for a in first.authors] == ["Beigel JH"]
    assert first.provenance.upstream_id == "32445440"
    assert [(i.scheme, i.value) for i in second.ids][0] == ("pmid", "31452104")


async def test_pubmed_search_next_cursor_and_empty(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: A further page gives a retstart cursor; no hit skips esummary."""
    source = _registered()
    harness = harness_for(source)
    esearch, esummary = _payloads(fixtures_of(source)["search_ok"])
    esearch["esearchresult"]["count"] = "50"
    _route(harness, esearch, esummary)
    page = await harness.adapter.search(SearchRequest(query="x", limit=2, cursor="4"))
    assert harness.requests[0].url.params["retstart"] == "4"
    assert page.next_cursor == "6"

    empty = harness_for(source)
    empty.serve(fixtures_of(source)["search_empty"])
    page = await empty.adapter.search(SearchRequest(query="zzqqxx"))
    assert page.records == [] and page.total == 0
    assert len(empty.requests) == 1


async def test_pubmed_get_by_pmid_and_by_doi(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ``get`` reads a PMID with esummary and resolves a DOI with esearch."""
    source = _registered()
    esearch, esummary = _payloads(fixtures_of(source)["get_ok"])

    by_pmid = harness_for(source)
    _route(by_pmid, esearch, esummary)
    record = await by_pmid.adapter.get(
        Identifier("pmid", "https://pubmed.ncbi.nlm.nih.gov/32445440/")
    )
    assert record is not None and record.provenance.upstream_id == "32445440"
    assert [r.url.path.rsplit("/", 1)[-1] for r in by_pmid.requests] == ["esummary.fcgi"]
    assert by_pmid.requests[0].url.params["id"] == "32445440"

    by_doi = harness_for(source)
    _route(by_doi, esearch, esummary)
    record = await by_doi.adapter.get(Identifier("doi", "10.1056/NEJMoa2007764"))
    assert record is not None
    first, second = by_doi.requests
    assert first.url.params["term"] == '"10.1056/nejmoa2007764"[doi]'
    assert second.url.params["id"] == "32445440"


async def test_pubmed_get_missing_is_none(harness_for: Any) -> None:
    """@spec SRC-20: An unknown PMID (an esummary error entry) or a bad value is not found."""
    source = _registered()
    harness = harness_for(source)
    missing = {"result": {"uids": ["999999999"], "999999999": {"uid": "999999999", "error": "x"}}}
    _route(harness, {"esearchresult": {"count": "0", "idlist": []}}, missing)
    assert await harness.adapter.get(Identifier("pmid", "999999999")) is None

    bad = harness_for(source)
    assert await bad.adapter.get(Identifier("pmid", "not-a-pmid")) is None
    assert bad.requests == []


async def test_pubmed_without_contact_sends_no_email(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: With no contact address configured, PubMed still works and sends none."""
    source = _registered()
    harness = harness_for(source)
    harness.adapter = ADAPTER(SPEC, dataclasses.replace(harness.adapter.ctx, contact_email=None))
    _route(harness, *_payloads(fixtures_of(source)["get_ok"]))
    record = await harness.adapter.get(Identifier("pmid", "32445440"))
    assert record is not None
    assert "email" not in harness.requests[0].url.params
    assert harness.requests[0].url.params["tool"] == "research-mcp"
