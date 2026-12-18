"""Tests for the Open Library adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 44).

The generic checks (search_ok, search_empty, get_ok, 429, 5xx, malformed, oversize, host
policy, probe) run in ``tests/sources/test_conformance.py::test_conformance_passes[open_library]``.
This file covers the Open Library mapping on top of that suite.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.open_library import ADAPTER, SPEC, _work_record, lookup_query
from research_mcp.sources.registry import RegisteredSource

NOW = datetime(2026, 1, 1, tzinfo=UTC)
LENDING_FIELDS = ("ia", "ebook_access", "lending_edition_s", "has_fulltext")


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_open_library_spec() -> None:
    """@spec SRC-20: Open Library is a keyless reference source with search and get, at
    the 1 request a second Open Library publishes for any client."""
    assert SPEC.id == "open_library"
    assert SPEC.group == "reference"
    assert SPEC.capabilities == frozenset({Capability.SEARCH, Capability.GET})
    assert SPEC.hosts == frozenset({"openlibrary.org"})
    assert SPEC.auth is None
    assert (SPEC.rate.rps, SPEC.rate.concurrency) == (1, 1)
    assert SPEC.enabled_by_default is True


async def test_open_library_search_maps_works(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: works map to book records with the work page as a url id, author
    names, the first publication year and a cover link; no lending field is requested."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="the lord of the rings", limit=3))

    params = dict(harness.requests[0].url.params)
    assert str(harness.requests[0].url).startswith("https://openlibrary.org/search.json?")
    assert (params["q"], params["limit"], params["offset"]) == ("the lord of the rings", "3", "0")
    assert not set(params["fields"].split(",")) & set(LENDING_FIELDS)
    assert page.total == 1132
    assert page.next_cursor == "3"
    first = page.records[0]
    assert first.ids == [Identifier("url", "https://openlibrary.org/works/OL27448W")]
    assert first.title == "The Lord of the Rings"
    assert [a.name for a in first.authors] == ["J.R.R. Tolkien"]
    assert (first.year, first.work_type) == (1954, "book")
    assert first.provenance.upstream_id == "OL27448W"
    assert first.extra["open_library_authors"] == ["OL26320A"]
    assert first.extra["cover_url"] == "https://covers.openlibrary.org/b/id/14625765-L.jpg"
    assert first.oa_locations == []


async def test_open_library_get_looks_up_the_work(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ``get`` finds a work through the search API in one call."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("url", "https://openlibrary.org/works/OL27448W"))
    assert record is not None
    assert harness.requests[0].url.params["q"] == "key:/works/OL27448W"
    assert harness.requests[0].url.params["limit"] == "1"
    assert record.title == "The Lord of the Rings"


async def test_open_library_get_without_a_match_is_none(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: a lookup that finds nothing is no record, not an error."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    assert await harness.adapter.get(Identifier("url", "OL1W")) is None


@pytest.mark.parametrize(
    ("value", "query"),
    [
        ("https://openlibrary.org/works/OL27448W", "key:/works/OL27448W"),
        ("https://openlibrary.org/works/OL27448W/The_Lord_of_the_Rings", "key:/works/OL27448W"),
        ("https://openlibrary.org/books/OL7353617M", "edition_key:OL7353617M"),
        ("https://openlibrary.org/isbn/9780261102385", "isbn:9780261102385"),
        ("978-0-261-10238-5", "isbn:9780261102385"),
        ("026110238x", "isbn:026110238X"),
        ("OL45804W", "key:/works/OL45804W"),
        ("OL1W OR title:x", "key:/works/OL1WORTITLEX"),
    ],
)
def test_open_library_lookup_query(value: str, query: str) -> None:
    """@spec SRC-20: ``get`` takes a work, edition or ISBN page or id; only letters and
    digits reach the search query."""
    assert lookup_query(Identifier("url", value)) == query


def test_open_library_subtitle_and_missing_fields() -> None:
    """@spec SRC-20: a subtitle joins the title; missing authors, year and cover are empty."""
    doc = {"key": "/works/OL1W", "title": "Main", "subtitle": "Sub"}
    record = _work_record(doc, "open_library", NOW)
    assert record.title == "Main: Sub"
    assert (record.authors, record.year, record.extra["cover_url"]) == ([], None, None)


def test_open_library_rejects_a_non_work_doc() -> None:
    """@spec SRC-20: a doc that is not a work is a malformed body, not a record."""
    with pytest.raises(ValueError):
        _work_record({"key": "/authors/OL1A", "title": "T"}, "open_library", NOW)


async def test_open_library_probe_asks_for_one_work(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the probe is one lookup of a known work."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert (result.ok, result.shape_ok) == (True, True)
    assert [r.url.params["limit"] for r in harness.requests] == ["1"]
