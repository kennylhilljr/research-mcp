"""Tests for the ORCID adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 13).

The generic checks (429, 5xx, malformed, oversize, host policy, probe) run for ORCID in
``tests/sources/test_conformance.py::test_conformance_passes[orcid]`` through
``search_authors``, its only capability. This file covers the author mapping and the
lookup by iD.
"""

from __future__ import annotations

from typing import Any

import pytest

from research_mcp.core.ids import Identifier
from research_mcp.core.models import AuthorRecord
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.orcid import ADAPTER, SPEC, bare_orcid
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_orcid_spec() -> None:
    """@spec SRC-20: ORCID is a keyless author source on pub.orcid.org, on by default."""
    assert SPEC.id == "orcid"
    assert SPEC.group == "scholarly"
    assert SPEC.capabilities == frozenset({Capability.AUTHORS})
    assert SPEC.hosts == frozenset({"pub.orcid.org"})
    assert SPEC.auth is None
    assert SPEC.enabled_by_default is True
    assert (SPEC.rate.rps, SPEC.rate.burst, SPEC.rate.daily_quota) == (12, 40, 25_000)


async def test_orcid_search_by_name_maps_people(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: a name search maps each person to an AuthorRecord with the bare iD."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    authors = await harness.adapter.search_authors("  carberry  ", None, 5)

    request = harness.requests[0]
    assert str(request.url).startswith("https://pub.orcid.org/v3.0/expanded-search/?")
    assert dict(request.url.params) == {"q": "carberry", "rows": "5", "start": "0"}
    assert request.headers["accept"] == "application/json"
    assert authors == [
        AuthorRecord(
            name="Josiah Carberry",
            orcid="0000-0002-1825-0097",
            ids=[Identifier("orcid", "0000-0002-1825-0097")],
            affiliations=["Brown University", "Wesleyan University"],
            works_count=None,
            found_in=["orcid"],
        ),
        AuthorRecord(
            name="Jane Q. Researcher",
            orcid="0000-0001-5109-370X",
            ids=[Identifier("orcid", "0000-0001-5109-370X")],
            affiliations=[],
            works_count=None,
            found_in=["orcid"],
        ),
    ]


async def test_orcid_search_by_id(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: an iD, bare or as a URL, is looked up as ``orcid:<iD>``."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    authors = await harness.adapter.search_authors(
        "ignored", "https://orcid.org/0000-0002-1825-0097", 10
    )

    assert harness.requests[0].url.params["q"] == "orcid:0000-0002-1825-0097"
    assert [a.orcid for a in authors] == ["0000-0002-1825-0097"]


async def test_orcid_empty_result(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ORCID's null result list is no authors, not an error."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    assert await harness.adapter.search_authors("nobody", None, 10) == []


@pytest.mark.parametrize(("query", "orcid"), [(None, None), ("  ", None), ("x", "not-an-id")])
async def test_orcid_nothing_to_ask_makes_no_call(
    harness_for: Any, query: str | None, orcid: str | None
) -> None:
    """@spec SRC-20: no query, or an ``orcid`` that is not an iD, finds nobody without a call."""
    harness = harness_for(_registered())
    assert await harness.adapter.search_authors(query, orcid, 10) == []
    assert harness.requests == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0000-0002-1825-0097", "0000-0002-1825-0097"),
        ("orcid:0000-0001-5109-370x", "0000-0001-5109-370X"),
        ("http://orcid.org/0000-0001-5109-370X", "0000-0001-5109-370X"),
        ("0000-0002-1825", None),
        ("orcid:0000-0002-1825-0097 OR *", None),
    ],
)
def test_bare_orcid(raw: str, expected: str | None) -> None:
    """@spec SRC-20: only a well formed iD survives, so no query syntax reaches ORCID."""
    assert bare_orcid(raw) == expected
