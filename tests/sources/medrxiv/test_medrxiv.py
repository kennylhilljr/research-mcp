"""Tests for the medRxiv adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20, catalog
row 18).

medRxiv is the bioRxiv adapter with server ``medrxiv`` (``tests/sources/biorxiv`` covers
the shared mapping); the generic checks run in ``test_conformance.py::
test_conformance_passes[medrxiv]``. This file checks what differs: the server in the path,
the venue, the site the PDF comes from, and a published journal DOI.
"""

from __future__ import annotations

from typing import Any

from research_mcp.core.ids import Identifier
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.medrxiv import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource

DOI = "10.1101/2020.02.11.20022186"


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


async def test_medrxiv_get_uses_the_medrxiv_server(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: medRxiv get asks for server medrxiv and links the medRxiv PDF."""
    source = _registered()
    assert (source.spec.id, source.spec.auth) == ("medrxiv", None)
    assert source.spec.capabilities == frozenset({Capability.GET, Capability.FULLTEXT})
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    record = await harness.adapter.get(Identifier("doi", DOI))

    assert harness.requests[0].url.path == f"/details/medrxiv/{DOI}/na/json"
    assert record is not None
    assert record.provenance.source == "medrxiv"
    assert record.venue == "medRxiv"
    assert record.extra["version"] == 5
    assert record.extra["published_doi"] == "10.1371/journal.pone.0230405"
    assert record.oa_locations[0].url == f"https://www.medrxiv.org/content/{DOI}v5.full.pdf"
    assert {location.source for location in record.oa_locations} == {"medrxiv"}
