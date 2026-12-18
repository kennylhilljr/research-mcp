"""Tests for the Unpaywall adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 7, SRC-FR-24).

The generic checks run for every registered adapter in ``tests/sources/test_conformance.py``
(through ``fulltext_candidates``, its only declared capability). This file covers what
the catalog row adds: the owner's contact address as ``email`` on every request, and the
open access locations as full-text candidates, best first, without repeats.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import Provenance, WorkRecord
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.registry import RegisteredSource
from research_mcp.sources.unpaywall import ADAPTER, SPEC

DOI = "10.7717/peerj.4375"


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


def _work(*ids: Identifier) -> WorkRecord:
    provenance = Provenance(
        source="crossref", upstream_id="x", adapter_version="1", retrieved_at="2026-10-23T12:00:00Z"
    )
    return WorkRecord(ids=list(ids), title="A work", provenance=provenance)


# @spec SRC-20
async def test_unpaywall_locates_open_access_with_the_contact_email(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: Unpaywall sends the contact email and lists OA locations best first."""
    source = _registered()
    assert source.spec.needs_contact is True
    assert source.spec.auth is None
    # The catalog lists Unpaywall as the open access locator: fulltext only.
    assert source.spec.capabilities == frozenset({Capability.FULLTEXT})

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    candidates = await harness.adapter.fulltext_candidates(
        _work(Identifier("arxiv", "1706.03762"), Identifier("doi", DOI))
    )
    request = harness.requests[0]
    assert request.url.host == "api.unpaywall.org"
    assert request.url.path == f"/v2/{DOI}"
    assert request.url.params["email"] == "conformance@research-mcp.dev"
    # The best location also appears in oa_locations; it is listed once, first.
    assert [(c.priority, c.location.url, c.location.kind) for c in candidates] == [
        (0, "https://peerj.com/articles/4375.pdf", "pdf"),
        (1, "https://europepmc.org/articles/pmc5815332", "landing"),
    ]
    assert candidates[0].location.license == "cc-by"
    assert candidates[0].location.version == "publishedVersion"
    assert {c.location.source for c in candidates} == {"unpaywall"}

    # A work with no DOI is not looked up.
    no_doi = harness_for(source)
    assert await no_doi.adapter.fulltext_candidates(_work(Identifier("arxiv", "1706.03762"))) == []
    assert no_doi.requests == []

    # A DOI Unpaywall does not know has no candidates.
    unknown = harness_for(source)
    unknown.respond = lambda request: _reply(404, {"error": True})
    assert await unknown.adapter.fulltext_candidates(_work(Identifier("doi", "10.5555/x"))) == []


# @spec SRC-20
async def test_unpaywall_get_maps_the_lookup(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get maps the DOI lookup to a record with its OA locations."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", DOI))
    assert record is not None
    assert [(i.scheme, i.value) for i in record.ids] == [("doi", DOI)]
    assert record.venue == "PeerJ"
    assert record.work_type == "article"
    assert [a.name for a in record.authors] == ["Heather Piwowar", "Jason Priem"]
    assert record.authors[0].orcid == "http://orcid.org/0000-0003-1613-5981"
    assert len(record.oa_locations) == 2
    assert record.extra["oa_status"] == "gold"

    other_scheme = harness_for(source)
    assert await other_scheme.adapter.get(Identifier("arxiv", "1706.03762")) is None
    assert other_scheme.requests == []
