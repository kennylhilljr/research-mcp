"""Tests for the OSF Preprints adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 16).

The generic checks (search_ok, search_empty, get_ok, 429, 5xx, malformed, oversize, hosts,
probe) run for OSF in ``tests/sources/test_conformance.py::test_conformance_passes[osf]``.
This file covers what row 16 adds: search through SHARE with the provider filter, ``get``
by preprint DOI or OSF url, the mapping of both upstream shapes, and the download link as
the fulltext candidate.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.osf import ADAPTER, SPEC, guid_of
from research_mcp.sources.registry import RegisteredSource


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


async def test_osf_search_goes_through_share_with_the_provider_filter(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: OSF search asks SHARE for preprints of one provider and maps the cards."""
    source = _registered()
    assert source.spec.auth is None
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(
        SearchRequest(query="memory", limit=2, filters=SearchFilters(provider="SocArXiv"))
    )

    request = harness.requests[0]
    assert (request.url.host, request.url.path) == ("share.osf.io", "/trove/index-card-search")
    assert request.headers["accept"] == "application/json"
    params = request.url.params
    assert params["cardSearchText"] == "memory"
    assert params["cardSearchFilter[resourceType]"] == "Preprint"
    assert params["cardSearchFilter[publisher]"] == "https://osf.io/preprints/socarxiv"
    assert params["page[size]"] == "2"
    assert page.total == 220
    assert page.next_cursor == "WyJPQyIsIDIsIDIyMCwgMl0="

    first, second = page.records
    assert [(i.scheme, i.value) for i in first.ids] == [
        ("doi", "10.31235/osf.io/ajx69"),
        ("url", "https://osf.io/ajx69"),
    ]
    assert first.venue == "SocArXiv"
    assert first.extra == {"provider": "socarxiv"}
    assert first.published_at is not None and first.published_at.isoformat() == "2023-01-07"
    assert [a.name for a in first.authors] == ["Lubna Abdullah Alazzaz", "Fatimah Almutrafi"]
    assert first.oa_locations[0].url == "https://osf.io/download/ajx69/"
    # A card without a DOI keeps only its OSF url.
    assert [i.scheme for i in second.ids] == ["url"]

    # The cursor goes back as SHARE's page[cursor].
    again = harness_for(source)
    again.serve(fixtures_of(source)["search_empty"])
    empty = await again.adapter.search(SearchRequest(query="memory", cursor=page.next_cursor))
    assert again.requests[0].url.params["page[cursor]"] == "WyJPQyIsIDIsIDIyMCwgMl0="
    # The cursor carries the page size; SHARE refuses both together.
    assert "page[size]" not in again.requests[0].url.params
    assert "cardSearchFilter[publisher]" not in again.requests[0].url.params
    assert (empty.records, empty.next_cursor) == ([], None)


async def test_osf_rejects_a_provider_that_is_not_an_id(harness_for: Any) -> None:
    """@spec SRC-20: A provider filter that is not a provider id fails before any request."""
    harness = harness_for(_registered())
    with pytest.raises(ToolError) as caught:
        await harness.adapter.search(
            SearchRequest(query="memory", filters=SearchFilters(provider="psyarxiv&x=1"))
        )
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert harness.requests == []


@pytest.mark.parametrize(
    ("ident", "guid"),
    [
        (Identifier("doi", "10.31234/osf.io/3ar8e_v5"), "3ar8e_v5"),
        (Identifier("url", "https://osf.io/preprints/psyarxiv/3ar8e_v5/"), "3ar8e_v5"),
        (Identifier("url", "https://osf.io/3ar8e"), "3ar8e"),
    ],
)
def test_osf_guid_of_a_doi_or_url(ident: Identifier, guid: str) -> None:
    """@spec SRC-20: The OSF guid is the last path segment of a preprint DOI or OSF url."""
    assert guid_of(ident) == guid


async def test_osf_get_maps_the_preprint_and_its_contributors(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: OSF get reads the OSF API preprint and offers its download link."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    record = await harness.adapter.get(Identifier("doi", "10.31234/osf.io/3ar8e_v5"))

    request = harness.requests[0]
    assert request.url.host == "api.osf.io"
    assert request.url.path == "/v2/preprints/3ar8e_v5/"
    assert request.url.params["embed"] == "bibliographic_contributors"
    assert record is not None
    assert [(i.scheme, i.value) for i in record.ids] == [
        ("doi", "10.31234/osf.io/3ar8e_v5"),
        ("url", "https://osf.io/preprints/psyarxiv/3ar8e_v5"),
    ]
    assert record.venue == "psyarxiv"
    assert record.extra["provider"] == "psyarxiv"
    assert record.extra["version"] == 5
    assert "published_doi" not in record.extra
    assert record.year == 2026
    # Two registered contributors, then the unregistered one by its listed name.
    assert [a.name for a in record.authors][-1] == "A. N. Other"
    assert len(record.authors) == 3
    candidates = await harness.adapter.fulltext_candidates(record)
    assert [(c.location.url, c.location.kind, c.priority) for c in candidates] == [
        ("https://osf.io/download/3ar8e_v5/", "pdf", 0)
    ]


async def test_osf_get_of_an_unknown_preprint_is_none(harness_for: Any) -> None:
    """@spec SRC-20: OSF answers 404 for an unknown guid; get returns None."""
    harness = harness_for(_registered())
    harness.respond = _json_response(404, {"errors": [{"detail": "Not found."}]})
    assert await harness.adapter.get(Identifier("url", "https://osf.io/zzzzz")) is None
