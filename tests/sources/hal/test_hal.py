"""Tests for the HAL adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 11).

Generic conformance is checked for every registered adapter by
``tests/sources/test_conformance.py::test_conformance_passes[hal]``. This file covers what
SRC-20 adds for HAL: no credential, the Solr request (fields, paging, year filter), the
mapping of a deposit, ``get`` by DOI and by HAL page url, and the full-text candidates.
"""

from __future__ import annotations

from typing import Any

import pytest

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.hal import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


# @spec SRC-20
async def test_hal_maps_a_deposit(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: HAL needs no credential and maps a Solr document to a record."""
    source = _registered()
    assert source.spec.auth is None
    assert source.spec.hosts == frozenset({"api.archives-ouvertes.fr"})

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(
        SearchRequest(query="formative assessment", limit=10, filters=SearchFilters(year_from=2020))
    )
    params = harness.requests[0].url.params
    assert params["q"] == "formative assessment"
    assert (params["wt"], params["start"], params["rows"]) == ("json", "0", "10")
    assert "halId_s" in params["fl"].split(",")
    assert params["fq"] == "producedDateY_i:[2020 TO *]"

    assert page.total == 492
    assert page.next_cursor == "10"
    record = page.records[0]
    assert [(i.scheme, i.value) for i in record.ids] == [
        ("doi", "10.9734/ajess/2024/v50i71459"),
        ("url", "https://hal.science/hal-05119693"),
    ]
    assert [(a.name, a.family) for a in record.authors] == [
        ("Pangeran Paita Yunus", "Yunus"),
        ("Fachri Ramadhan", "Ramadhan"),
    ]
    assert record.year == 2024
    assert record.work_type == "article"
    assert record.venue == "Asian Journal of Education and Social Studies"
    assert record.extra["hal_id"] == "hal-05119693"


@pytest.mark.parametrize(
    "url",
    [
        "https://hal.science/hal-05119693",
        "https://hal.science/hal-05119693v1",
        "https://hal.science/hal-05119693/document",
        "https://inria.hal.science/hal-05119693",
        "https://hal.archives-ouvertes.fr/hal-05119693",
    ],
)
async def test_hal_get_by_page_url(url: str, harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get resolves every form of a HAL page url to its halId."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    assert await harness.adapter.get(Identifier("url", url)) is not None
    assert harness.requests[0].url.params["q"] == 'halId_s:"hal-05119693"'


# @spec SRC-20
async def test_hal_get_by_doi_and_fulltext(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: get looks a DOI up in doiId_s; the main file is the first candidate."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", "10.9734/ajess/2024/v50i71459"))
    assert record is not None
    assert harness.requests[0].url.params["q"] == 'doiId_s:"10.9734/ajess/2024/v50i71459"'

    candidates = await harness.adapter.fulltext_candidates(record)
    assert [(c.priority, c.location.kind, c.location.url) for c in candidates] == [
        (0, "pdf", "https://hal.science/hal-05119693/document"),
        (1, "landing", "https://hal.science/hal-05119693"),
    ]

    # A url that is not a HAL page is not looked up at all.
    elsewhere = harness_for(source)
    assert await elsewhere.adapter.get(Identifier("url", "https://example.net/hal-1")) is None
    assert elsewhere.requests == []
