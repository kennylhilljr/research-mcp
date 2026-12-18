"""Tests for the IETF adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 28).

The generic conformance checks run for every registered adapter in
``tests/sources/test_conformance.py::test_conformance_passes[ietf]``. This file covers what
the catalog row adds: Datatracker search restricted to RFCs, RFC Editor ``get`` with the
publication status and the obsoletes and updates relations, the ``rfc`` and DOI
identifiers, and the RFC Editor renderings as full-text candidates.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.ietf import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_ietf_spec() -> None:
    """@spec SRC-20: ietf is a free standards source with search, get and fulltext."""
    assert SPEC.id == "ietf"
    assert SPEC.group == "standards"
    assert SPEC.auth is None
    assert SPEC.capabilities == {Capability.SEARCH, Capability.GET, Capability.FULLTEXT}
    assert SPEC.hosts == {"datatracker.ietf.org", "www.rfc-editor.org"}
    assert SPEC.id_schemes == {"rfc"}


async def test_ietf_search_maps_datatracker_rfcs(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: search reads the Datatracker, restricted to RFCs, one title phrase."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="oauth 2.0", limit=2))

    request = harness.requests[0]
    assert request.url.host == "datatracker.ietf.org"
    assert request.url.params["type"] == "rfc"
    assert request.url.params["title__icontains"] == "oauth 2.0"
    assert request.url.params["limit"] == "2"
    assert page.total is not None and page.total > 2
    assert page.next_cursor == "2"
    assert len(page.records) == 2
    first = page.records[0]
    number = str(first.extra["rfc_number"])
    assert first.ids[0] == Identifier("rfc", number)
    assert first.ids[1] == Identifier("doi", f"10.17487/rfc{number}")
    assert first.extra["status"]
    assert first.work_type == "report"
    assert first.provenance.upstream_id == f"RFC{number}"


async def test_ietf_search_by_rfc_number_names_the_document(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: a query that is an RFC number asks for that document by name."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    await harness.adapter.search(SearchRequest(query="RFC 6749"))
    params = harness.requests[0].url.params
    assert params["name"] == "rfc6749"
    assert "title__icontains" not in params


async def test_ietf_get_maps_status_and_relations(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get reads the RFC Editor record with status, obsoletes and updates."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("rfc", "9110"))

    assert str(harness.requests[0].url) == "https://www.rfc-editor.org/rfc/rfc9110.json"
    assert record is not None
    assert record.title == "HTTP Semantics"
    assert record.ids == [Identifier("rfc", "9110"), Identifier("doi", "10.17487/rfc9110")]
    assert [author.name for author in record.authors][0] == "R. Fielding, Ed."
    assert record.year == 2022
    assert record.published_at == date(2022, 6, 1)
    assert record.extra["status"] == "INTERNET STANDARD"
    assert "RFC7231" in record.extra["obsoletes"]
    assert record.extra["updates"] == ["RFC3864"]
    assert record.extra["obsoleted_by"] == []

    candidates = await harness.adapter.fulltext_candidates(record)
    assert [(c.location.kind, c.location.url) for c in candidates] == [
        ("html", "https://www.rfc-editor.org/rfc/rfc9110.html"),
        ("pdf", "https://www.rfc-editor.org/rfc/rfc9110.pdf"),
    ]


async def test_ietf_get_unknown_rfc_is_none(harness_for: Any) -> None:
    """@spec SRC-20: an RFC the RFC Editor does not know is None, not an error."""
    harness = harness_for(_registered())
    harness.respond = lambda request: httpx.Response(404, stream=httpx.ByteStream(b""))
    assert await harness.adapter.get(Identifier("rfc", "99999")) is None
