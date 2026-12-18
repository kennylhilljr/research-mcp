"""Tests for the Crossref retractions and corrections adapter (LLD-sources-v3 5.1, 5.3;
PRD-sources-v5 SRC-20, catalog row 37; LLD-search-v3 5.10).

Generic conformance (``search_ok``/``search_empty``/429/5xx/malformed/oversize/host policy/
probe) is already checked for every registered adapter, ``crossref_updates`` included, by
``tests/sources/test_conformance.py::test_conformance_passes[crossref_updates]``. This file
covers what SRC-20 adds on top of that suite: the updates-only capability, the ``mailto``
contact parameter, and mapping Crossref's ``updated-by`` entries to the shared
``UpdateNotice`` model, skipping a kind that is neither a retraction, a correction nor an
expression of concern.

``get_ok.json`` is a real Crossref response for a retracted article (recorded 2026-12-17,
trimmed; public bibliographic metadata, no credential used). Crossref lists an article's
notices, Retraction Watch records included, in ``updated-by``; ``update-to`` sits on the notice
and points back at the article it amends (issue #75).
"""

from __future__ import annotations

import dataclasses
import json
from datetime import date
from typing import Any

from research_mcp.core.ids import Identifier
from research_mcp.core.models import UpdateNotice
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.crossref_updates import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


# @spec SRC-20
async def test_crossref_updates_maps_updated_by_notices(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: crossref_updates maps a retracted article's "updated-by" notices."""
    source = _registered()

    assert source.spec.capabilities == frozenset({Capability.UPDATES})
    assert source.spec.needs_contact is True
    assert source.spec.hosts == frozenset({"api.crossref.org"})

    fx = fixtures_of(source)

    # get_ok.json: a retracted article with a correction and a retraction in "updated-by".
    harness = harness_for(source)
    harness.serve(fx["get_ok"])
    notices = await harness.adapter.updates(Identifier("doi", "10.1016/s0140-6736(97)11096-0"))
    request = harness.requests[0]
    assert request.url.params["mailto"] == "conformance@research-mcp.dev"
    assert [_summary(notice) for notice in notices] == [
        ("correction", "10.1016/s0140-6736(04)15715-2", date(2004, 3, 6)),
        ("retraction", "10.1016/s0140-6736(10)60175-4", date(2010, 2, 6)),
    ]
    for notice in notices:
        assert isinstance(notice, UpdateNotice)
        assert notice.source == "crossref_updates"
        assert notice.related is not None
        assert notice.detail_url == f"https://doi.org/{notice.related.value}"


def _summary(notice: Any) -> tuple[str, str | None, date | None]:
    assert isinstance(notice, UpdateNotice)
    return (notice.kind, notice.related.value if notice.related else None, notice.date)


def _entry(kind: str, doi: str, **extra: Any) -> dict[str, Any]:
    return {"DOI": doi, "type": kind, "updated": {"date-parts": [[2022, 6, 1]]}, **extra}


async def _updates_for(harness_for: Any, fixtures_of: Any, message: dict[str, Any]) -> Any:
    source = _registered()
    body = {"status": "ok", "message-type": "work", "message": {"DOI": "10.1000/x", **message}}
    fixture = dataclasses.replace(fixtures_of(source)["get_ok"], content=json.dumps(body).encode())
    harness = harness_for(source)
    harness.serve(fixture)
    return await harness.adapter.updates(Identifier("doi", "10.1000/x"))


# @spec SRC-20
async def test_crossref_updates_ignores_update_to_on_a_notice(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: a retraction notice's own "update-to" (the article it retracts) is not
    reported as a notice on the notice; only "updated-by" is read (issue #75)."""
    message = {
        "update-to": [_entry("retraction", "10.1000/original", source="retraction-watch")],
        "updated-by": None,
    }
    assert await _updates_for(harness_for, fixtures_of, message) == []


# @spec SRC-20
async def test_crossref_updates_skips_unrecognized_kinds_and_duplicates(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: an unrecognized kind ("new_version") is skipped, and a notice Crossref
    lists twice (publisher and Retraction Watch records) is reported once."""
    message = {
        "updated-by": [
            _entry("retraction", "10.1000/notice", source="publisher"),
            _entry("retraction", "10.1000/notice", source="retraction-watch", **{"record-id": "1"}),
            _entry("new_version", "10.1000/v2"),
            _entry("expression_of_concern", "10.1000/eoc"),
        ]
    }
    notices = await _updates_for(harness_for, fixtures_of, message)
    assert [_summary(notice) for notice in notices] == [
        ("retraction", "10.1000/notice", date(2022, 6, 1)),
        ("expression_of_concern", "10.1000/eoc", date(2022, 6, 1)),
    ]


# @spec SRC-20
async def test_crossref_updates_reads_absent_or_null_updated_by_as_none(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: a work with "updated-by" null or absent has no notices."""
    assert await _updates_for(harness_for, fixtures_of, {"updated-by": None}) == []
    assert await _updates_for(harness_for, fixtures_of, {}) == []
