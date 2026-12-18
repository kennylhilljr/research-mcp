"""Tests for the Wikipedia adapter (LLD-sources-v3 5.1, 5.3; PRD-sources-v5 SRC-20,
catalog row 45).

The generic checks (search_ok, search_empty, get_ok, 429, 5xx, malformed, oversize, host
policy, probe) run in ``tests/sources/test_conformance.py::test_conformance_passes[wikipedia]``.
This file covers the Wikipedia mapping on top of that suite.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import SearchRequest
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import Capability
from research_mcp.sources.registry import RegisteredSource
from research_mcp.sources.wikipedia import ADAPTER, SPEC, article_url, title_from


class _Body(httpx.AsyncByteStream):
    """An unread body, as from the network, so the client's byte cap reads it."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content


def _registered() -> RegisteredSource:
    return RegisteredSource(
        spec=SPEC, adapter_cls=ADAPTER, settings=SourceSettings(), instance=None
    )


def _serve_json(harness: Any, data: Any) -> None:
    body = json.dumps(data).encode()
    harness.respond = lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=_Body(body)
    )


def test_wikipedia_spec() -> None:
    """@spec SRC-20: Wikipedia is a keyless reference source with search, get and fulltext;
    it needs the owner contact for its User-Agent and keeps to Wikimedia's robot policy."""
    assert SPEC.id == "wikipedia"
    assert SPEC.group == "reference"
    assert SPEC.capabilities == frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT})
    assert SPEC.hosts == frozenset({"en.wikipedia.org"})
    assert SPEC.auth is None
    assert SPEC.needs_contact is True
    # Wikimedia: 200 requests a minute for a client with a User-Agent, one at a time.
    assert SPEC.rate.rps * 60 <= 200
    assert SPEC.rate.concurrency == 1


async def test_wikipedia_sends_the_contact_user_agent(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: every Wikipedia request carries a User-Agent with the owner contact."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="library", limit=3))
    agent = harness.requests[0].headers["user-agent"]
    assert agent.startswith("research-mcp/")
    assert "mailto:conformance@research-mcp.dev" in agent


async def test_wikipedia_search_maps_hits(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: search hits map to article records with the article page as a url id
    and the snippet, without its markup, as the abstract."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])

    page = await harness.adapter.search(SearchRequest(query="library of congress", limit=3))

    params = dict(harness.requests[0].url.params)
    assert str(harness.requests[0].url).startswith("https://en.wikipedia.org/w/api.php?")
    assert params["action"] == "query"
    assert params["list"] == "search"
    assert (params["srsearch"], params["srlimit"], params["sroffset"]) == (
        "library of congress",
        "3",
        "0",
    )
    assert params["srnamespace"] == "0"
    assert page.total == 97733
    assert page.next_cursor == "3"
    first = page.records[0]
    assert first.ids == [Identifier("url", "https://en.wikipedia.org/wiki/Library_of_Congress")]
    assert first.title == "Library of Congress"
    assert first.provenance.upstream_id == "18944081"
    assert first.abstract is not None
    assert first.abstract.startswith("The Library of Congress (LOC) is a research library")
    assert "<span" not in first.abstract
    assert first.work_type == "webpage"
    assert first.extra["last_edited"] == "2026-12-17T19:36:13Z"


async def test_wikipedia_search_last_page_has_no_cursor(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: without a ``continue`` member there is no next cursor."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    page = await harness.adapter.search(SearchRequest(query="x", limit=3, cursor="20"))
    assert harness.requests[0].url.params["sroffset"] == "20"
    assert (page.records, page.total, page.next_cursor) == ([], 0, None)


async def test_wikipedia_get_maps_the_lead_and_fulltext(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ``get`` maps the plain lead section; the fulltext candidate is the
    article page as html under Wikipedia's license, for ``fetch`` and ``read``."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])

    ident = Identifier("url", "https://en.wikipedia.org/wiki/Library_of_Congress")
    record = await harness.adapter.get(ident)

    assert record is not None
    params = dict(harness.requests[0].url.params)
    assert params["titles"] == "Library of Congress"
    assert params["redirects"] == "1"
    assert record.title == "Library of Congress"
    assert record.abstract is not None
    assert record.abstract.startswith("The Library of Congress (LOC) is a research library")
    candidates = await harness.adapter.fulltext_candidates(record)
    assert [(c.location.url, c.location.kind, c.location.license) for c in candidates] == [
        ("https://en.wikipedia.org/wiki/Library_of_Congress", "html", "CC BY-SA 4.0")
    ]


async def test_wikipedia_get_missing_page_is_none(harness_for: Any) -> None:
    """@spec SRC-20: a missing page is no record, not an error."""
    harness = harness_for(_registered())
    _serve_json(harness, {"query": {"pages": [{"ns": 0, "title": "Nope", "missing": True}]}})
    assert await harness.adapter.get(Identifier("url", "Nope")) is None


async def test_wikipedia_api_error_is_upstream_error(harness_for: Any) -> None:
    """@spec SRC-20: an Action API error, sent with HTTP 200, is ``upstream_error`` and its
    text is not passed on."""
    harness = harness_for(_registered())
    _serve_json(harness, {"error": {"code": "internal_api_error", "info": "secret detail"}})
    with pytest.raises(HttpError) as caught:
        await harness.adapter.search(SearchRequest(query="x", limit=3))
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR
    assert "secret detail" not in str(caught.value.detail)


@pytest.mark.parametrize(
    ("value", "title"),
    [
        ("https://en.wikipedia.org/wiki/Library_of_Congress", "Library of Congress"),
        ("https://en.wikipedia.org/wiki/Caf%C3%A9", "Café"),
        ("https://en.wikipedia.org/wiki/AC/DC", "AC/DC"),
        ("Library_of_Congress", "Library of Congress"),
        ("https://elsewhere.invalid/x/Some_Page", "Some Page"),
    ],
)
def test_wikipedia_title_from_identifier(value: str, title: str) -> None:
    """@spec SRC-20: ``get`` takes an article url or a bare title."""
    assert title_from(Identifier("url", value)) == title


@pytest.mark.parametrize(
    ("title", "url"),
    [
        ("Library of Congress", "https://en.wikipedia.org/wiki/Library_of_Congress"),
        ("Café", "https://en.wikipedia.org/wiki/Caf%C3%A9"),
        ("Who?", "https://en.wikipedia.org/wiki/Who%3F"),
        ("AC/DC", "https://en.wikipedia.org/wiki/AC/DC"),
    ],
)
def test_wikipedia_article_url(title: str, url: str) -> None:
    """@spec SRC-20: an article url is the title with underscores, escaped where a url
    needs it, and reads back to the same title."""
    assert article_url(title) == url
    assert title_from(Identifier("url", url)) == title


async def test_wikipedia_probe_reads_one_page(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: the probe is one page read."""
    source = _registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert (result.ok, result.shape_ok) == (True, True)
    assert [r.url.params["titles"] for r in harness.requests] == ["Library of Congress"]
