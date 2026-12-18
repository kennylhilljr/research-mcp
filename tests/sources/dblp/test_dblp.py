"""Tests for the dblp adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 12).

The generic checks (search_ok, search_empty, 429, 5xx, malformed, oversize, host policy,
probe) run for dblp in ``tests/sources/test_conformance.py::test_conformance_passes[dblp]``.
This file covers the dblp mapping on top of that suite.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.dblp import ADAPTER, SPEC, _work_record
from research_mcp.sources.registry import RegisteredSource
from research_mcp.version import __version__


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_dblp_spec() -> None:
    """@spec SRC-20: dblp is a keyless scholarly search source on its API host, on by default."""
    assert SPEC.id == "dblp"
    assert SPEC.group == "scholarly"
    assert SPEC.capabilities == frozenset({Capability.SEARCH})
    assert SPEC.hosts == frozenset({"api.dblp.org"})
    assert SPEC.auth is None
    assert SPEC.enabled_by_default is True


async def test_dblp_search_maps_hits(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: dblp hits map to records with a DOI and a dblp record url."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="dblp", limit=10, cursor="20"))

    request = harness.requests[0]
    assert request.method == "GET"
    assert str(request.url).startswith("https://api.dblp.org/v1/search/publ/api?")
    assert dict(request.url.params) == {
        "q": "dblp",
        "format": "json",
        "h": "10",
        "f": "20",
        "app": f"research-mcp_{__version__}",
    }
    assert page.total == 37
    assert page.next_cursor == "30"

    first, second = page.records
    assert first.ids == [
        Identifier("doi", "10.14778/1687553.1687577"),
        Identifier("url", normalize_url("https://dblp.org/rec/conf/vldb/Ley09")),
    ]
    assert first.title == "DBLP - Some Lessons Learned"
    # The homonym suffix "0001" is dblp's, not part of the name; the pid keeps it apart.
    assert [a.name for a in first.authors] == ["Michael Ley", "Wei Wang"]
    assert first.extra == {
        "dblp_key": "conf/vldb/Ley09",
        "dblp_pids": ["l/MichaelLey", "00/1234-1"],
    }
    assert (first.year, first.venue, first.work_type) == (2009, "VLDB", "article")
    assert first.provenance.upstream_id == "conf/vldb/Ley09"

    # One author is an object, not a list; a venue can be a list; no DOI leaves the url.
    assert [a.name for a in second.authors] == ["Michael Ley"]
    assert second.venue == "SPIRE, Workshop"
    assert second.ids == [Identifier("url", normalize_url("https://dblp.org/rec/conf/spire/Ley02"))]


@pytest.mark.parametrize(
    ("dblp_type", "work_type"),
    [
        ("Journal Articles", "article"),
        ("Conference and Workshop Papers", "article"),
        ("Informal and Other Publications", "preprint"),
        ("Books and Theses", "book"),
        ("Parts in Books or Collections", "book-chapter"),
        ("Data and Artifacts", "dataset"),
        ("Something New", "article"),
    ],
)
def test_dblp_types_map_to_search_work_types(dblp_type: str, work_type: str) -> None:
    """@spec SRC-20: dblp's publication types map onto the search tool's work types."""
    info = {"title": "T.", "type": dblp_type, "key": "conf/x/Y20"}
    record = _work_record({"info": info}, "dblp", datetime(2026, 1, 1, tzinfo=UTC))
    assert record.work_type == work_type
    assert record.authors == []
    assert record.ids == [Identifier("url", normalize_url("https://dblp.org/rec/conf/x/Y20"))]


async def test_dblp_last_page_has_no_cursor(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the page that reaches dblp's total has no next cursor."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    page = await harness.adapter.search(SearchRequest(query="dblp", limit=10))
    assert page.total == 1
    assert page.next_cursor is None


async def test_dblp_probe_asks_for_one_hit(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the probe is one search for a single hit."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert result.shape_ok is True
    assert [r.url.params["h"] for r in harness.requests] == ["1"]
