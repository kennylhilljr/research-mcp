"""Tests for the Library of Congress adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5
SRC-20, catalog row 43).

The generic checks (search_ok, search_empty, get_ok, 429, 5xx, malformed, oversize, host
policy, probe) run for LoC in ``tests/sources/test_conformance.py::test_conformance_passes[loc]``.
This file covers the LoC mapping on top of that suite.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.loc import ADAPTER, SPEC, _item_id, _work_record
from research_mcp.sources.registry import RegisteredSource

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Body(httpx.AsyncByteStream):
    """An unread body, as from the network, so the client's byte cap reads it."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{}"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_loc_spec() -> None:
    """@spec SRC-20: LoC is a keyless reference source with search, get and fulltext,
    held under its published 20 requests a minute."""
    assert SPEC.id == "loc"
    assert SPEC.group == "reference"
    assert SPEC.capabilities == frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT})
    assert SPEC.hosts == frozenset({"www.loc.gov", "tile.loc.gov", "lccn.loc.gov"})
    assert SPEC.auth is None
    assert SPEC.rate.rps * 60 <= 20
    assert SPEC.rate.concurrency == 1
    assert SPEC.enabled_by_default is True


async def test_loc_search_maps_results(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: LoC results map to records with their loc.gov page as a url id."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="wright brothers flyer", limit=3))

    request = harness.requests[0]
    assert str(request.url).startswith("https://www.loc.gov/search/?")
    assert dict(request.url.params) == {
        "q": "wright brothers flyer",
        "fo": "json",
        "c": "3",
        "sp": "1",
        "at": "results,pagination",
    }
    assert page.total == 179105
    assert page.next_cursor == "2"
    photo, papers, _ = page.records
    assert photo.ids == [Identifier("url", "https://www.loc.gov/item/2011632160")]
    assert photo.title == "Wright Brothers plane in the Air and Space Museum in Washington, D.C."
    assert [a.name for a in photo.authors] == ["highsmith, carol m."]
    assert (photo.year, photo.work_type) == (1980, "photo, print, drawing")
    assert photo.extra["lccn"] == "2011632160"
    assert photo.provenance.upstream_id == "http://www.loc.gov/item/2011632160/"
    # A protocol relative lccn.loc.gov permalink becomes an https url id.
    assert papers.ids == [Identifier("url", "https://lccn.loc.gov/mm78046706")]
    assert papers.year is None
    assert papers.oa_locations[-1].kind == "landing"
    locations = [loc.url for record in page.records for loc in record.oa_locations]
    assert {urlsplit(url).hostname for url in locations} <= SPEC.hosts


async def test_loc_search_follows_the_page_cursor(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the cursor is LoC's page number; an empty page has no next cursor."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=5, cursor="4"))
    assert harness.requests[0].url.params["sp"] == "4"
    assert (page.records, page.total, page.next_cursor) == ([], 0, None)


async def test_loc_get_maps_item_and_pdf(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ``get`` reads ``item/<id>/?fo=json``; the item's PDF comes first in
    the fulltext candidates, then the item page."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    ident = Identifier("url", "https://www.loc.gov/item/12017492")
    record = await harness.adapter.get(ident)

    assert record is not None
    assert str(harness.requests[0].url) == "https://www.loc.gov/item/12017492/?fo=json"
    assert record.title == "Building and flying an aeroplane ..."
    assert [a.name for a in record.authors] == [
        "American School of Correspondence.",
        "Hayward, Charles B. [from old catalog]",
    ]
    assert (record.year, record.work_type) == (1912, "book")
    assert record.ids == [Identifier("url", "https://www.loc.gov/item/12017492")]
    candidates = await harness.adapter.fulltext_candidates(record)
    assert [(c.location.kind, c.priority) for c in candidates] == [("pdf", 0), ("landing", 1)]
    assert candidates[0].location.url.endswith("buildingflyingae00amer.pdf")
    # Every location a fetch would follow is inside the source's host policy.
    assert {urlsplit(c.location.url).hostname for c in candidates} <= SPEC.hosts


async def test_loc_get_missing_item_is_none(harness_for: Any) -> None:
    """@spec SRC-20: a 404 for an item is no record, not an error."""
    harness = harness_for(_registered())
    harness.respond = lambda request: httpx.Response(
        404, headers={"content-type": "application/json"}, stream=_Body()
    )
    assert await harness.adapter.get(Identifier("url", "https://www.loc.gov/item/0")) is None


@pytest.mark.parametrize(
    ("value", "item"),
    [
        ("https://www.loc.gov/item/12017492", "12017492"),
        ("https://www.loc.gov/item/12017492/", "12017492"),
        ("https://lccn.loc.gov/mm78046706", "mm78046706"),
        ("2011632160", "2011632160"),
    ],
)
def test_loc_item_id_from_identifier(value: str, item: str) -> None:
    """@spec SRC-20: ``get`` takes an item page, an lccn permalink or a bare item id."""
    assert _item_id(Identifier("url", value)) == item


@pytest.mark.parametrize(
    ("formats", "work_type"),
    [(["book"], "book"), (["newspaper"], "article"), (["map"], "map"), ([], "book")],
)
def test_loc_formats_map_to_work_types(formats: list[str], work_type: str) -> None:
    """@spec SRC-20: LoC formats map onto the search tool's work types where one fits."""
    doc = {
        "id": "http://www.loc.gov/item/1/",
        "title": "T",
        "original_format": formats,
        "date": "[between 1980 and 2006]",
    }
    record = _work_record(doc, None, "loc", NOW)
    assert record.work_type == work_type
    assert record.year == 1980
    assert record.ids == [Identifier("url", normalize_url("https://www.loc.gov/item/1/"))]


async def test_loc_probe_reads_one_item(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the probe is one item read."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert (result.ok, result.shape_ok) == (True, True)
    assert [r.url.path for r in harness.requests] == ["/item/12017492/"]
