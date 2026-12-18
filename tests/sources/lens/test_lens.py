"""Tests for the Lens patent adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 15).

The generic checks (search_ok, search_empty, 429, 5xx, malformed, oversize, host policy,
probe) run for Lens in ``tests/sources/test_conformance.py::test_conformance_passes[lens]``.
This file covers the token, the request body and the patent mapping.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.lens import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_lens_spec() -> None:
    """@spec SRC-20: Lens needs ``LENS_API_TOKEN`` as a bearer token, is off by default and
    its probe is metered."""
    assert SPEC.id == "lens"
    assert SPEC.group == "scholarly"
    assert SPEC.capabilities == frozenset({Capability.SEARCH})
    assert SPEC.hosts == frozenset({"api.lens.org"})
    assert SPEC.auth is not None
    assert SPEC.auth.secrets == ("LENS_API_TOKEN",)
    assert (SPEC.auth.required, SPEC.auth.placement) == (True, "bearer")
    assert SPEC.auth.origins == ("https://api.lens.org",)
    assert SPEC.enabled_by_default is False
    assert SPEC.probe.cost == "metered"


async def test_lens_search_posts_the_query_and_maps_patents(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: a search is one POST with the token; patents map to Lens page urls."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    filters = SearchFilters(year_from=2015, year_to=2020)

    page = await harness.adapter.search(
        SearchRequest(query="lithium battery", filters=filters, limit=2, cursor="4")
    )

    request = harness.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.lens.org/patent/search"
    assert request.headers["authorization"] == "Bearer fake-lens_api_token"
    body = json.loads(request.content)
    assert body["query"] == {
        "bool": {
            "must": [
                {"query_string": {"query": "lithium battery"}},
                {"range": {"year_published": {"gte": 2015, "lte": 2020}}},
            ]
        }
    }
    assert (body["from"], body["size"]) == (4, 2)
    assert "lens_id" in body["include"]
    assert (page.total, page.next_cursor) == (2, None)

    first, second = page.records
    assert first.ids == [
        Identifier("url", normalize_url("https://www.lens.org/lens/patent/016-415-367-427-662"))
    ]
    assert first.title == "Electrode material for a lithium ion battery"
    assert [a.name for a in first.authors] == ["DOE JANE", "ROE RICHARD"]
    assert (first.year, first.published_at) == (2018, date(2018, 6, 19))
    assert first.work_type == "patent"
    assert first.abstract == "An electrode material for a lithium ion battery is described."
    assert first.extra == {
        "lens_id": "016-415-367-427-662",
        "jurisdiction": "US",
        "doc_number": "10000001",
        "kind": "B2",
        "applicants": ["EXAMPLE BATTERY CORP"],
    }
    assert first.provenance.upstream_id == "016-415-367-427-662"

    # No English title: the first one; no year_published: the publication date's year.
    assert second.title == "Verfahren zur Herstellung einer Batterie"
    assert (second.year, second.authors, second.abstract) == (2016, [], None)


async def test_lens_search_without_filters_and_next_cursor(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: no filter is only the query; a page short of the total has a cursor."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="battery", limit=1))

    body = json.loads(harness.requests[0].content)
    assert body["query"] == {"bool": {"must": [{"query_string": {"query": "battery"}}]}}
    assert page.next_cursor == "1"
