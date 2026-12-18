"""Tests for the DataCite adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 5).

The generic checks run for every registered adapter in ``tests/sources/test_conformance.py``.
This file covers the DataCite mapping: no credential, the DOI as the identifier,
``resourceTypeGeneral`` to the work-type vocabulary, a creator's ORCID, the abstract from
``descriptions`` and page-number cursors.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.datacite import ADAPTER, SPEC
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
async def test_datacite_maps_dois_types_and_creators(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: DataCite needs no credential and maps DOIs, types, ORCIDs and pages."""
    source = _registered()
    assert source.spec.auth is None
    assert source.spec.needs_contact is False
    assert source.spec.hosts == frozenset({"api.datacite.org"})

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="data sharing", limit=2))
    request = harness.requests[0]
    assert request.url.path == "/dois"
    assert request.url.params["query"] == "data sharing"
    assert request.url.params["page[size]"] == "2"
    assert request.url.params["page[number]"] == "1"
    assert "authorization" not in request.headers
    assert page.total == 42
    assert page.next_cursor == "2"

    dataset, software = page.records
    assert [(i.scheme, i.value) for i in dataset.ids] == [("doi", "10.5061/dryad.8515")]
    assert dataset.work_type == "dataset"
    assert dataset.year == 2013
    assert dataset.venue == "Dryad"
    assert dataset.abstract is not None and dataset.abstract.startswith("Data underlying")
    first, second = dataset.authors
    assert (first.family, first.orcid) == ("Piwowar", "https://orcid.org/0000-0003-1613-5981")
    assert second.orcid is None
    assert software.work_type == "code"
    assert software.year == 2021
    assert software.venue == "Zenodo"
    assert software.abstract is None
    assert software.title == "research-tools: a toolkit for reproducible analysis"

    later = harness_for(source)
    later.serve(fixtures_of(source)["search_empty"])
    empty = await later.adapter.search(SearchRequest(query="data sharing", cursor="3"))
    assert later.requests[0].url.params["page[number]"] == "3"
    assert empty.next_cursor is None


# @spec SRC-20
async def test_datacite_get_reads_one_doi_and_a_404_is_none(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: get reads /dois/<doi>; a DOI DataCite does not know is None."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", "10.5061/dryad.8515"))
    assert record is not None
    assert harness.requests[0].url.path == "/dois/10.5061/dryad.8515"
    assert record.provenance.upstream_id == "10.5061/dryad.8515"

    missing = harness_for(source)
    missing.respond = lambda request: _reply(404, {"errors": [{"status": "404"}]})
    assert await missing.adapter.get(Identifier("doi", "10.5555/missing")) is None
