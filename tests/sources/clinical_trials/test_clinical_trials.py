"""Tests for the ClinicalTrials.gov adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 23).

Generic conformance runs for this source in
``tests/sources/test_conformance.py::test_conformance_passes[clinical_trials]``. This file
covers what row 23 adds: the v2 API parameters and page token, the mapping of a study to
an ``nct`` identifier with its status, phases and reference PMIDs, partial dates, and
``get`` returning None for a study the API does not know.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.clinical_trials import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


class _Wire(httpx.AsyncByteStream):
    """A body that arrives unread, as from the network, so the HTTP client's byte cap runs."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def _response(status: int, body: Any) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        stream=_Wire(json.dumps(body).encode()),
    )


async def test_clinical_trials_search_mapping(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: A ClinicalTrials.gov study maps to an nct identifier and trial facts."""
    source = _registered()
    assert source.spec.auth is None
    assert source.spec.group == "biomed"
    assert source.spec.hosts == frozenset({"clinicaltrials.gov"})

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="remdesivir", limit=5, cursor="tok1"))

    params = harness.requests[0].url.params
    assert harness.requests[0].url.path == "/api/v2/studies"
    assert params["query.term"] == "remdesivir"
    assert params["pageSize"] == "5"
    assert params["pageToken"] == "tok1"
    assert params["countTotal"] == "true"

    assert page.total == 2
    assert page.next_cursor == "page-2"
    first, second = page.records
    assert [(i.scheme, i.value) for i in first.ids] == [("nct", "NCT04280705")]
    assert first.title == "Adaptive COVID-19 Treatment Trial (ACTT)"
    assert first.work_type == "clinical-trial"
    assert first.published_at is not None and first.published_at.isoformat() == "2020-02-21"
    assert first.year == 2020
    assert first.abstract and "placebo-controlled" in first.abstract
    assert [a.name for a in first.authors] == ["Principal Investigator Name"]
    assert first.extra["overall_status"] == "COMPLETED"
    assert first.extra["phases"] == ["PHASE3"]
    assert first.extra["reference_pmids"] == ["32445440"]
    assert first.provenance.upstream_id == "NCT04280705"

    # A month-only date is the first of the month; the first-posted date wins over the start.
    assert second.published_at is not None and second.published_at.isoformat() == "2010-11-01"
    assert second.extra["start_date"] == "2010-09-01"
    assert second.extra["reference_pmids"] == []


async def test_clinical_trials_get(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ``get`` reads one study by its normalized NCT number."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(
        Identifier("nct", "https://clinicaltrials.gov/study/nct04280705")
    )
    assert record is not None
    assert harness.requests[0].url.path == "/api/v2/studies/NCT04280705"
    assert record.ids == [Identifier("nct", "NCT04280705")]


@pytest.mark.parametrize("status", [400, 404])
async def test_clinical_trials_get_unknown_study_is_none(status: int, harness_for: Any) -> None:
    """@spec SRC-20: A study the API rejects (400) or does not have (404) is not found."""
    harness = harness_for(_registered())
    harness.respond = lambda request: _response(status, {"message": "nope"})
    assert await harness.adapter.get(Identifier("nct", "NCT99999999")) is None
    # 4xx is not retried.
    assert len(harness.requests) == 1


async def test_clinical_trials_get_refuses_odd_values(harness_for: Any) -> None:
    """@spec SRC-20: A value that is neither an NCT number nor a plain token makes no call."""
    harness = harness_for(_registered())
    assert await harness.adapter.get(Identifier("nct", "../../version")) is None
    assert harness.requests == []
