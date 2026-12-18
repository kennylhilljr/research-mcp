"""Tests for the Hugging Face papers adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5
SRC-20, catalog row 20).

The generic checks run in ``test_conformance.py::test_conformance_passes[hf_papers]``. This
file covers what row 20 adds: search only, arXiv identifiers, the linked code repository
and the capped response size.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.hf_papers import ADAPTER, SPEC
from research_mcp.sources.registry import RegisteredSource


class _Body(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport (tests/sources/conftest.py)."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def _json_response(status: int, payload: Any) -> Any:
    headers = {"content-type": "application/json"}
    return lambda request: httpx.Response(
        status, headers=headers, stream=_Body(json.dumps(payload).encode())
    )


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def test_hf_papers_is_search_only_with_a_capped_response() -> None:
    """@spec SRC-20: Hugging Face papers is search only, no credential, response capped."""
    assert SPEC.capabilities == frozenset({Capability.SEARCH})
    assert SPEC.auth is None
    assert SPEC.hosts == frozenset({"huggingface.co"})
    assert SPEC.max_bytes <= 1_000_000


async def test_hf_papers_search_maps_arxiv_ids_and_code(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: Hugging Face papers search maps each paper to its arXiv id."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="diffusion transformer", limit=2))

    request = harness.requests[0]
    assert (request.url.host, request.url.path) == ("huggingface.co", "/api/papers/search")
    assert request.url.params["q"] == "diffusion transformer"
    assert request.url.params["limit"] == "2"
    assert page.next_cursor is None
    first, second = page.records
    assert [(i.scheme, i.value) for i in first.ids] == [("arxiv", "2410.15959")]
    assert first.title == "Diffusion Transformer Policy"
    assert first.year == 2024
    assert first.authors[0].name == "Zhi Hou"
    assert first.extra == {"hf_url": "https://huggingface.co/papers/2410.15959", "upvotes": 0}
    assert second.extra["github_repo"] == "https://github.com/alibaba-damo-academy/DyDiT"


async def test_hf_papers_search_skips_hidden_authors_and_extra_results(harness_for: Any) -> None:
    """@spec SRC-20: Hidden authors are dropped and no more than ``limit`` results kept."""
    paper = {
        "id": "2312.00752",
        "title": "Mamba",
        "authors": [{"name": "Shown"}, {"name": "Hidden", "hidden": True}],
    }
    harness = harness_for(_registered())
    harness.respond = _json_response(200, [{"paper": paper}] * 3)
    page = await harness.adapter.search(SearchRequest(query="mamba", limit=1))
    assert len(page.records) == 1
    assert [a.name for a in page.records[0].authors] == ["Shown"]
