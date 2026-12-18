"""Tests for the dblp adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v6 SRC-20, catalog
row 12; LLD-search-v5 5.8 for the author search).

The generic checks (search_ok, search_empty, 429, 5xx, malformed, oversize, host policy,
probe) run for dblp in ``tests/sources/test_conformance.py::test_conformance_passes[dblp]``.
This file covers the dblp mapping on top of that suite.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import AuthorRecord, SearchRequest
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
    """@spec SRC-20: dblp is a keyless scholarly source on its API host, on by default, that
    serves search and authors (catalog row 12)."""
    assert SPEC.id == "dblp"
    assert SPEC.group == "scholarly"
    assert SPEC.capabilities == frozenset({Capability.SEARCH, Capability.AUTHORS})
    assert SPEC.hosts == frozenset({"api.dblp.org"})
    assert SPEC.auth is None
    assert SPEC.enabled_by_default is True


async def test_dblp_search_maps_hits(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: dblp hits map to records with a DOI and a dblp record url."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="resnet", limit=3, cursor="0"))

    request = harness.requests[0]
    assert request.method == "GET"
    assert str(request.url).startswith("https://api.dblp.org/v1/search/publ/api?")
    assert dict(request.url.params) == {
        "q": "resnet",
        "format": "json",
        "h": "3",
        "f": "0",
        "app": f"research-mcp_{__version__}",
    }
    assert page.total == 5
    assert page.next_cursor == "3"

    keys = [record.provenance.upstream_id for record in page.records]
    assert keys == ["conf/codit/FerjaouiCAZ22", "conf/uemcom/VermaQF17", "conf/cvpr/HeZRS16"]
    assert [a.name for a in page.records[1].authors][0] == "Abhishek Verma"
    first = page.records[2]
    assert first.ids == [
        Identifier("doi", "10.1109/cvpr.2016.90"),
        Identifier("url", normalize_url("https://dblp.org/rec/conf/cvpr/HeZRS16")),
    ]
    assert first.title == "Deep Residual Learning for Image Recognition"
    # The homonym suffixes "0005" and "0001" are dblp's, not part of the name; the pids
    # keep the people apart.
    assert [a.name for a in first.authors] == [
        "Kaiming He",
        "Xiangyu Zhang",
        "Shaoqing Ren",
        "Jian Sun",
    ]
    assert first.extra == {
        "dblp_key": "conf/cvpr/HeZRS16",
        "dblp_pids": ["34/7659", "95/3760-5", "147/5182", "68/4942-1"],
    }
    assert (first.year, first.venue, first.work_type) == (2016, "CVPR", "article")
    assert first.provenance.upstream_id == "conf/cvpr/HeZRS16"


def test_dblp_record_without_doi_or_authors_and_with_venue_list() -> None:
    """@spec SRC-20: no DOI leaves the record url; a venue list is joined."""
    info = {"title": "T.", "venue": ["A", "B"], "year": "2001", "key": "conf/x/Y01"}
    record = _work_record({"info": info}, "dblp", datetime(2026, 1, 1, tzinfo=UTC))
    assert record.ids == [Identifier("url", normalize_url("https://dblp.org/rec/conf/x/Y01"))]
    assert (record.venue, record.year, record.authors) == ("A, B", 2001, [])


@pytest.mark.parametrize(
    ("dblp_type", "work_type"),
    [
        ("Journal Articles", "article"),
        ("Conference and Workshop Papers", "article"),
        ("Informal and Other Publications", "preprint"),
        ("Informal Publications", "preprint"),
        ("Editorship", "book"),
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
    """@spec SRC-20: the page that reaches dblp's total has no next cursor; one author maps."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    page = await harness.adapter.search(SearchRequest(query="dblp", limit=10))
    assert page.total == 1
    assert page.next_cursor is None
    # A single author comes as an object, not a list.
    (record,) = page.records
    assert [a.name for a in record.authors] == ["Michael Ley"]
    assert record.extra["dblp_pids"] == ["00/1"]
    assert record.ids[0] == Identifier("doi", "10.1007/3-540-45735-6_1")


async def test_dblp_probe_asks_for_one_hit(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the probe is one search for a single hit."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert result.shape_ok is True
    assert [r.url.params["h"] for r in harness.requests] == ["1"]


async def test_dblp_author_search_maps_people(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: dblp's author search maps people to records with their dblp pid and
    affiliations; the homonym number is not part of the name."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["authors_ok"])

    found = await harness.adapter.search_authors("  Xiangyue Zhang ", None, 3)

    (request,) = harness.requests
    assert request.method == "GET"
    assert str(request.url).startswith("https://api.dblp.org/v1/search/author/api?")
    assert dict(request.url.params) == {
        "q": "Xiangyue Zhang",
        "format": "json",
        "h": "3",
        "f": "0",
        "app": f"research-mcp_{__version__}",
    }
    assert all(isinstance(record, AuthorRecord) for record in found)
    assert [(r.name, r.ids, r.affiliations) for r in found] == [
        ("Xiangyue Zhang", [Identifier("dblp_pid", "250/1932")], []),
        (
            "Xiangyue Zhang",
            [Identifier("dblp_pid", "250/1932-1")],
            ["Northeastern University, Faculty of Robot Science and Engineering, Shenyang, China"],
        ),
        ("Xiangyue Zhang", [Identifier("dblp_pid", "250/1932-2")], ["University of Tokyo, Japan"]),
    ]
    assert {(r.orcid, r.works_count, tuple(r.found_in), r.fuzzy) for r in found} == {
        (None, None, ("dblp",), False)
    }


async def test_dblp_author_search_empty(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: an author search with no hits is an empty list, not an error."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["authors_empty"])
    assert await harness.adapter.search_authors("qqxzzyvvnonexistentterm", None, 10) == []
    assert len(harness.requests) == 1


@pytest.mark.parametrize(
    ("query", "orcid"),
    [(None, None), ("   ", None), (None, "0000-0002-1825-0097"), ("Ada", "0000-0002-1825-0097")],
)
async def test_dblp_author_search_without_a_name_makes_no_call(
    harness_for: Any, fixtures_of: Any, query: str | None, orcid: str | None
) -> None:
    """@spec SRC-20: dblp cannot look a person up by ORCID iD, so a lookup by iD (or no
    name at all) finds nobody and makes no call."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["authors_ok"])
    assert await harness.adapter.search_authors(query, orcid, 10) == []
    assert harness.requests == []


@pytest.mark.parametrize("fixture", ["err_429", "err_5xx"])
async def test_dblp_author_search_errors(harness_for: Any, fixtures_of: Any, fixture: str) -> None:
    """@spec SRC-20: a rate limit or a server error from the author search is the same
    ``HttpError`` the publication search raises."""
    source = _registered()
    harness = harness_for(source)
    harness.serve_error(fixtures_of(source)[fixture])
    with pytest.raises(HttpError) as caught:
        await harness.adapter.search_authors("Kaiming He", None, 10)
    expected = ErrorCode.RATE_LIMITED if fixture == "err_429" else ErrorCode.UPSTREAM_ERROR
    assert caught.value.code is expected


@pytest.mark.parametrize(
    "body",
    [
        {"result": {}},
        {"result": {"hits": {"hit": [{"info": {"author": "A B"}}]}}},
        {"result": {"hits": {"hit": [{"info": {"author": "A B", "url": "https://x.org/1"}}]}}},
        {
            "result": {
                "hits": {"hit": [{"info": {"author": " ", "url": "https://dblp.org/pid/1/2"}}]}
            }
        },
        {"result": {"hits": {"hit": ["not an object"]}}},
    ],
)
async def test_dblp_author_search_malformed(harness_for: Any, body: Any) -> None:
    """@spec SRC-20: a malformed author search body is ``upstream_error``, never a parse
    exception."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(
        SimpleNamespace(content=json.dumps(body).encode(), content_type="application/json")
    )
    with pytest.raises(HttpError) as caught:
        await harness.adapter.search_authors("A B", None, 10)
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR
