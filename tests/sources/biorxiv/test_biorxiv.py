"""Tests for the bioRxiv adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 17).

The generic checks run for bioRxiv in ``test_conformance.py::test_conformance_passes
[biorxiv]``; bioRxiv declares no ``search``, so they run on ``get``. This file covers what
row 17 adds: get and fulltext only, the latest posted version, the author list format and
the PDF and landing page on the bioRxiv site.
"""

from __future__ import annotations

from typing import Any

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.biorxiv import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource

DOI = "10.1101/2020.03.02.972935"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_biorxiv_declares_get_and_fulltext_only() -> None:
    """@spec SRC-20: bioRxiv is get and fulltext, no credential; discovery goes elsewhere."""
    assert SPEC.capabilities == frozenset({Capability.GET, Capability.FULLTEXT})
    assert SPEC.auth is None
    assert SPEC.hosts == frozenset({"api.biorxiv.org"})


async def test_biorxiv_get_maps_the_latest_version(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: bioRxiv get maps the latest posted version and its PDF."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    record = await harness.adapter.get(Identifier("doi", DOI))

    assert harness.requests[0].url.path == f"/details/biorxiv/{DOI}/na/json"
    assert record is not None
    assert [(i.scheme, i.value) for i in record.ids] == [("doi", DOI)]
    assert record.venue == "bioRxiv"
    assert record.work_type == "preprint"
    assert record.extra["version"] == 2
    assert record.published_at is not None and record.published_at.isoformat() == "2020-03-07"
    assert "published_doi" not in record.extra  # "NA" upstream
    assert (record.authors[0].name, record.authors[0].family) == ("J. Harcourt", "Harcourt")
    candidates = await harness.adapter.fulltext_candidates(record)
    assert [(c.location.url, c.location.kind) for c in candidates] == [
        (f"https://www.biorxiv.org/content/{DOI}v2.full.pdf", "pdf"),
        (f"https://www.biorxiv.org/content/{DOI}v2", "landing"),
    ]
    assert candidates[0].location.license == "cc0"


async def test_biorxiv_get_of_an_unknown_doi_is_none(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: "no posts found" is not an error; get returns None."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    assert await harness.adapter.get(Identifier("doi", "10.1101/0000.00.00.000000")) is None


async def test_biorxiv_search_makes_no_request(harness_for: Any) -> None:
    """@spec SRC-20: bioRxiv has no search capability, so search is empty and calls nothing."""
    harness = harness_for(_registered())
    page = await harness.adapter.search(SearchRequest(query="sars-cov-2"))
    assert (page.records, harness.requests) == ([], [])
