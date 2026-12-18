"""Tests for the CORE adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 6; source id ``core``, module ``core_ac``).

The generic checks run for every registered adapter in ``tests/sources/test_conformance.py``.
This file covers what the catalog row adds: the required key as a bearer token sent only to
CORE's origin (SRC-INV-6), the CORE id and DOI mapping, ``get`` by CORE id and by DOI, and
the ``downloadUrl`` as the full-text candidate.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.core_ac import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def _reply(status: int, payload: Any) -> httpx.Response:
    """A JSON response whose body arrives unread, as from the network."""
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        stream=httpx.ByteStream(json.dumps(payload).encode()),
    )


# @spec SRC-20
async def test_core_sends_its_key_only_to_core_and_maps_works(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: CORE's required key is a bearer token for api.core.ac.uk only."""
    source = _registered()
    assert source.spec.id == "core"
    assert source.spec.capabilities == frozenset(
        {Capability.SEARCH, Capability.GET, Capability.FULLTEXT}
    )
    auth = source.spec.auth
    assert auth is not None
    assert (auth.required, auth.placement, auth.secrets) == (True, "bearer", ("CORE_API_KEY",))
    assert auth.origins == ("https://api.core.ac.uk",)
    assert source.spec.hosts == frozenset({"api.core.ac.uk"})

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="open access", limit=1))
    request = harness.requests[0]
    assert request.url.host == "api.core.ac.uk"
    assert request.url.path == "/v3/search/works/"
    assert request.headers["authorization"] == "Bearer fake-core_api_key"
    assert request.url.params["q"] == "open access"
    assert page.next_cursor == "1"

    work, thesis = page.records
    assert [(i.scheme, i.value) for i in work.ids] == [
        ("core", "153458420"),
        ("doi", "10.7717/peerj.4375"),
    ]
    assert work.venue == "PeerJ"
    assert work.work_type == "article"
    assert str(work.published_at) == "2018-02-13"
    assert [(loc.url, loc.kind, loc.source) for loc in work.oa_locations] == [
        ("https://core.ac.uk/download/pdf/153458420.pdf", "pdf", "core")
    ]
    assert [(i.scheme, i.value) for i in thesis.ids] == [("core", "82000001")]
    assert thesis.work_type == "thesis"
    assert thesis.year == 2015
    assert thesis.oa_locations == []

    candidates = await harness.adapter.fulltext_candidates(work)
    assert [(c.priority, c.location.url) for c in candidates] == [
        (0, "https://core.ac.uk/download/pdf/153458420.pdf")
    ]


# @spec SRC-20
async def test_core_get_by_core_id_and_by_doi(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get reads works/<id> for a CORE id and searches doi:"..." for a DOI."""
    source = _registered()
    work = json.loads(fixtures_of(source)["get_ok"].content)["results"][0]

    by_id = harness_for(source)
    by_id.respond = lambda request: _reply(200, work)
    record = await by_id.adapter.get(Identifier("core", "153458420"))
    assert record is not None
    assert by_id.requests[0].url.path == "/v3/works/153458420"

    by_doi = harness_for(source)
    by_doi.serve(fixtures_of(source)["get_ok"])
    record = await by_doi.adapter.get(Identifier("doi", "10.7717/peerj.4375"))
    assert record is not None
    request = by_doi.requests[0]
    assert request.url.path == "/v3/search/works/"
    assert request.url.params["q"] == 'doi:"10.7717/peerj.4375"'
    assert request.url.params["limit"] == "1"

    none_found = harness_for(source)
    none_found.serve(fixtures_of(source)["search_empty"])
    assert await none_found.adapter.get(Identifier("doi", "10.5555/missing")) is None

    missing = harness_for(source)
    missing.respond = lambda request: _reply(404, {"message": "Not found"})
    assert await missing.adapter.get(Identifier("core", "1")) is None
