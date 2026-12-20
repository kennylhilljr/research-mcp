"""Tests for the Crossref adapter (LLD-sources-v2 5.1, 5.3; PRD-sources-v5 SRC-11).

Generic conformance (``search_ok``/``search_empty``/429/5xx/malformed/oversize/host policy/
probe) is already checked for every registered adapter, Crossref included, by
``tests/sources/test_conformance.py::test_conformance_passes[crossref]``. This file covers
what SRC-11 adds on top of that suite: the ``mailto`` contact parameter, DOI and issued-date
mapping, and the declared ``updates`` capability over ``updated-by``.

Crossref lists a work's notices in ``updated-by``; ``update-to`` sits on the notice and points
back at the work it amends, so only ``updated-by`` may produce notices (issue #99). The
recorded response reused below is ``tests/sources/crossref_updates/fixtures/get_ok.json``, a
real Crossref response for a retracted article (recorded 2026-12-17 for issue #75, trimmed;
public bibliographic metadata, no credential used).
"""

from __future__ import annotations

import dataclasses
import json
from datetime import date
from pathlib import Path
from typing import Any

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchFilters, SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.crossref import ADAPTER, SPEC, CrossrefUpdate
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


# @spec SRC-11
async def test_crossref_mailto_doi_date_mapping_and_updates_capability(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-11: Crossref sends mailto, maps DOIs and issued dates, and declares updates."""
    source = _registered()

    # Declares the updates capability, needs a contact address, and calls only Crossref.
    assert Capability.UPDATES in source.spec.capabilities
    assert source.spec.needs_contact is True
    assert source.spec.hosts == frozenset({"api.crossref.org"})

    fx = fixtures_of(source)

    # search_ok.json carries DOI "10.1037/0003-066X.59.1.29" and issued date 2020-05-01.
    search_harness = harness_for(source)
    search_harness.serve(fx["search_ok"])
    page = await search_harness.adapter.search(SearchRequest(query="attention", limit=1))
    search_request = search_harness.requests[0]
    assert search_request.url.host == "api.crossref.org"
    assert search_request.url.params["mailto"] == "conformance@research-mcp.dev"
    assert len(page.records) == 1
    record = page.records[0]
    ident = record.ids[0]
    assert (ident.scheme, ident.value) == ("doi", "10.1037/0003-066x.59.1.29")
    assert record.published_at is not None
    assert (record.published_at.year, record.published_at.month, record.published_at.day) == (
        2020,
        5,
        1,
    )
    assert record.year == 2020

    # get_ok.json maps the same DOI and date independently of search(), and sends mailto too.
    get_harness = harness_for(source)
    get_harness.serve(fx["get_ok"])
    got = await get_harness.adapter.get(Identifier("doi", "10.1037/0003-066x.59.1.29"))
    assert got is not None
    assert got.ids[0].value == "10.1037/0003-066x.59.1.29"
    assert got.published_at is not None and got.published_at.year == 2020
    get_request = get_harness.requests[0]
    assert get_request.url.params["mailto"] == "conformance@research-mcp.dev"

    # get_ok.json also carries an updated-by entry: updates() maps it to a CrossrefUpdate.
    updates_harness = harness_for(source)
    updates_harness.serve(fx["get_ok"])
    notices = await updates_harness.adapter.updates(Identifier("doi", "10.1037/0003-066x.59.1.29"))
    assert len(notices) == 1
    notice = notices[0]
    assert isinstance(notice, CrossrefUpdate)
    assert notice.kind == "correction"
    assert notice.related is not None and notice.related.value == "10.1037/0003-066x.59.1.30"
    assert notice.date is not None and notice.date.year == 2021
    assert notice.source == "crossref"


# @spec SRC-11
async def test_crossref_sends_year_filters_upstream(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-11: Crossref maps a year range onto from-pub-date and until-pub-date."""
    source = _registered()
    fx = fixtures_of(source)
    harness = harness_for(source)
    harness.serve(fx["search_ok"])
    filters = SearchFilters(year_from=2019, year_to=2021)
    await harness.adapter.search(SearchRequest(query="attention", limit=1, filters=filters))
    params = harness.requests[0].url.params
    assert params["filter"] == "from-pub-date:2019,until-pub-date:2021"

    plain = harness_for(source)
    plain.serve(fx["search_ok"])
    await plain.adapter.search(SearchRequest(query="attention", limit=1))
    assert "filter" not in plain.requests[0].url.params


_RECORDED = Path(__file__).parent.parent / "crossref_updates" / "fixtures" / "get_ok.json"


def _summary(notice: Any) -> tuple[str, str | None, date | None, str]:
    assert isinstance(notice, CrossrefUpdate)
    return (
        notice.kind,
        notice.related.value if notice.related else None,
        notice.date,
        notice.source,
    )


def _entry(kind: str, doi: str) -> dict[str, Any]:
    return {"DOI": doi, "type": kind, "updated": {"date-parts": [[2022, 6, 1]]}}


async def _updates_for(harness_for: Any, fixtures_of: Any, body: dict[str, Any]) -> Any:
    source = _registered()
    fixture = dataclasses.replace(fixtures_of(source)["get_ok"], content=json.dumps(body).encode())
    harness = harness_for(source)
    harness.serve(fixture)
    return await harness.adapter.updates(Identifier("doi", "10.1000/x"))


def _work(**fields: Any) -> dict[str, Any]:
    return {"status": "ok", "message-type": "work", "message": {"DOI": "10.1000/x", **fields}}


# @spec SRC-11
async def test_crossref_updates_reads_recorded_updated_by_notices(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-11: on a real retracted article ("update-to": null), updates() reports the
    correction and retraction Crossref lists in "updated-by" (issue #99)."""
    body = json.loads(_RECORDED.read_text())
    notices = await _updates_for(harness_for, fixtures_of, body)
    assert [_summary(notice) for notice in notices] == [
        ("correction", "10.1016/s0140-6736(04)15715-2", date(2004, 3, 6), "crossref"),
        ("retraction", "10.1016/s0140-6736(10)60175-4", date(2010, 2, 6), "crossref"),
    ]


# @spec SRC-11
async def test_crossref_updates_absent_null_or_empty_updated_by_is_no_notices(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-11: a work whose "updated-by" is absent, null or empty has no notices."""
    assert await _updates_for(harness_for, fixtures_of, _work()) == []
    assert await _updates_for(harness_for, fixtures_of, _work(**{"updated-by": None})) == []
    assert await _updates_for(harness_for, fixtures_of, _work(**{"updated-by": []})) == []


# @spec SRC-11
async def test_crossref_updates_ignores_update_to(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-11: "update-to" (the work a notice amends) never produces a notice; with
    both fields present only "updated-by" is reported (issue #99)."""
    update_to = [_entry("retraction", "10.1000/original")]
    alone = _work(**{"update-to": update_to})
    assert await _updates_for(harness_for, fixtures_of, alone) == []

    both = _work(**{"update-to": update_to, "updated-by": [_entry("correction", "10.1000/fix")]})
    notices = await _updates_for(harness_for, fixtures_of, both)
    assert [_summary(notice) for notice in notices] == [
        ("correction", "10.1000/fix", date(2022, 6, 1), "crossref"),
    ]
