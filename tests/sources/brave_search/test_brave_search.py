"""Tests for the Brave Search adapter (LLD-sources-v3 5.7, 5.8; PRD-sources-v5 SRC-33).

The generic conformance checks also run in
``tests/sources/test_conformance.py::test_conformance_passes[brave_search]``. This file covers
what Brave adds: the key in ``X-Subscription-Token`` only, the request parameters and the
mapping, and site sets split into at most three batches of at most 380 characters whose
results are merged. Every request goes to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import importlib.util
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.models import SearchRequest
from research_mcp.settings import Settings
from research_mcp.sources import brave_search
from research_mcp.sources.registry import RegisteredSource, SourceRegistry
from research_mcp.sources.sitequery import site_batches

MODULE = "research_mcp.sources.brave_search"
FIXTURES = Path(__file__).parent / "fixtures"
# v1's docs domains (site set ``v1_docs``), long enough to need more than one batch.
V1_DOCS = (
    "keycloak.org",
    "ory.sh",
    "supertokens.com",
    "authelia.com",
    "goauthentik.io",
    "zitadel.com",
    "logto.io",
    "casdoor.org",
    "authgear.com",
    "kanidm.github.io",
    "freeipa.org",
    "syncope.apache.org",
    "openpolicyagent.org",
    "cerbos.dev",
    "authzed.com",
    "casbin.org",
    "permify.co",
    "topaz.sh",
    "warrant.dev",
    "pomerium.com",
    "developer.hashicorp.com",
    "infisical.com",
    "webauthn.guide",
    "jwt.io",
    "datatracker.ietf.org",
    "zanzibar.academy",
)


class Body(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport, so the byte cap applies."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def registered() -> RegisteredSource:
    def no_context(spec: Any) -> Any:
        raise AssertionError("these tests build adapters through the harness")

    source = SourceRegistry(
        OfflineSettings(),
        no_context,
        has_credential=lambda name: True,
        has_extra=lambda extra: True,
        modules=[MODULE],
    ).get("brave_search")
    assert source is not None
    return source


def load_conformance() -> ModuleType:
    """``tests/sources/test_conformance.py`` as a plain module, so its tests are not collected."""
    path = Path(__file__).parent.parent / "test_conformance.py"
    spec = importlib.util.spec_from_file_location("brave_conformance_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def serve_json(harness: Any, body: bytes) -> None:
    harness.respond = lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Body(body)
    )


async def test_conformance_passes(harness_for: Any, fixtures_of: Any, counting_stream: Any) -> None:
    """@spec SRC-20: The Brave Search adapter passes the conformance suite with its own seven
    fixtures."""
    source = registered()
    assert set(fixtures_of(source)) == set(load_conformance().FIXTURE_NAMES)
    await load_conformance().run_conformance(source, harness_for, fixtures_of, counting_stream)


async def test_brave_headers(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-33: Brave sends its key in ``X-Subscription-Token``, only to the Brave
    origin, and never in the URL."""
    spec = brave_search.SPEC
    assert spec.group == "web" and spec.enabled_by_default is False
    assert spec.auth is not None
    assert (spec.auth.placement, spec.auth.param) == ("header", "X-Subscription-Token")
    assert spec.auth.secrets == ("BRAVE_SEARCH_API_KEY",)
    assert spec.auth.origins == ("https://api.search.brave.com",)
    assert spec.hosts == frozenset({"api.search.brave.com"})

    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="single sign on"))
    await harness.adapter.probe()
    key = "fake-brave_search_api_key"
    assert len(harness.requests) == 2
    for request in harness.requests:
        assert request.url.host == "api.search.brave.com"
        assert request.headers["x-subscription-token"] == key
        assert request.headers["accept"] == "application/json"
        assert key not in str(request.url)
        assert "authorization" not in request.headers


async def test_search_sends_query_count_and_offset_and_maps_results(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: ``search`` sends ``q``, ``count`` (at most 20) and the cursor's
    ``offset``, and maps results to ``webpage`` records with plain-text snippets."""
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="single sign on", limit=50, cursor="2"))
    params = harness.requests[0].url.params
    assert (params["q"], params["count"], params["offset"]) == ("single sign on", "20", "2")
    assert harness.requests[0].url.path == "/res/v1/web/search"
    assert page.next_cursor == "3"
    assert page.truncated is False
    first = page.records[0]
    assert first.work_type == "webpage"
    assert first.title == "Server Administration Guide"
    assert [(i.scheme, i.value) for i in first.ids] == [
        ("url", "https://www.keycloak.org/docs/latest/server_admin/index.html")
    ]
    assert first.abstract == (
        "Keycloak is a single sign on solution for web apps & RESTful web services."
    )
    assert first.venue == "Keycloak"
    assert first.provenance.upstream_id == first.ids[0].value
    # A result without a description or profile has no abstract and no venue.
    assert (page.records[2].abstract, page.records[2].venue) == (None, None)


async def test_first_page_sends_no_offset_and_last_page_has_no_cursor(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: The first page sends no ``offset``; offset 9 is Brave's last page."""
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="x", limit=3))
    assert "offset" not in harness.requests[0].url.params
    assert harness.requests[0].url.params["count"] == "3"
    page = await harness.adapter.search(SearchRequest(query="x", cursor="9"))
    assert page.next_cursor is None


@pytest.mark.parametrize("cursor", ["-1", "10", "abc", "", "\u00b2"])
async def test_invalid_cursor_is_invalid_argument_without_a_call(
    harness_for: Any, cursor: str
) -> None:
    """@spec SRC-33: A cursor that is not an offset from 0 to 9 makes no call."""
    harness = harness_for(registered())
    with pytest.raises(ToolError) as caught:
        await harness.adapter.search(SearchRequest(query="x", cursor=cursor))
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert harness.requests == []


async def test_site_set_runs_batches_of_at_most_380_characters_and_merges(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-31: A site set is split into at most three ``site:`` queries of at most 380
    characters, each a separate call, and the results are merged without duplicates."""
    source = registered()
    harness = harness_for(source)
    batches: list[dict[str, Any]] = [
        {"type": "search", "web": {"results": [{"url": f"https://a{n}.example.org/1"}]}}
        for n in (1, 2, 3)
    ]
    batches[1]["web"]["results"].append({"url": "https://a1.example.org/1"})  # a duplicate
    answers = iter(json.dumps(body).encode() for body in batches)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "application/json"}, stream=Body(next(answers))
        )

    harness.respond = respond
    page = await harness.adapter.search(
        SearchRequest(query="keycloak realm", site_set="v1_docs", site_domains=V1_DOCS)
    )
    queries = [request.url.params["q"] for request in harness.requests]
    expected = site_batches("keycloak realm", V1_DOCS, 380, 3)
    assert queries == expected.queries
    assert 2 <= len(queries) <= 3
    assert all(len(q) <= 380 and q.startswith("(keycloak realm) (site:") for q in queries)
    # The domain the query names is packed first (v1's ranking).
    assert queries[0].startswith("(keycloak realm) (site:keycloak.org OR")
    assert page.truncated is expected.truncated
    # Each batch asks for an equal share of the page, so paging by offset skips nothing.
    share = str(10 // len(queries))
    assert [request.url.params["count"] for request in harness.requests] == [share] * len(queries)
    assert [r.ids[0].value for r in page.records] == [
        "https://a1.example.org/1",
        "https://a2.example.org/1",
        "https://a3.example.org/1",
    ][: len(queries)]


async def test_limit_below_the_batch_count_never_passes_the_limit(harness_for: Any) -> None:
    """@spec SRC-31: With a limit of 1 and a site set that needs several batches, one batch
    runs, the page holds at most one record and it is ``truncated``."""
    harness = harness_for(registered())
    body = {"type": "search", "web": {"results": [{"url": "https://www.keycloak.org/a"}]}}
    serve_json(harness, json.dumps(body).encode())
    page = await harness.adapter.search(
        SearchRequest(query="keycloak realm", limit=1, site_set="v1_docs", site_domains=V1_DOCS)
    )
    assert len(site_batches("keycloak realm", V1_DOCS, 380, 3).queries) > 1
    assert len(harness.requests) == 1
    assert harness.requests[0].url.params["count"] == "1"
    assert len(page.records) == 1
    assert page.truncated is True


async def test_site_set_beyond_three_batches_is_truncated(harness_for: Any) -> None:
    """@spec SRC-31: Domains left after three batches are dropped and the page says so."""
    harness = harness_for(registered())
    serve_json(harness, fixture("search_empty"))
    domains = tuple(f"docs-site-number-{n:03d}.example.org" for n in range(60))
    page = await harness.adapter.search(
        SearchRequest(query="x", site_set="many", site_domains=domains)
    )
    assert len(harness.requests) == 3
    assert page.truncated is True
    assert page.records == []


async def test_probe_spends_one_query_every_24_hours(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-33: Brave has no free probe: one metered query of one result every 24 h."""
    spec = brave_search.SPEC
    assert (spec.probe.cadence_s, spec.probe.cost) == (24 * 3600, "metered")
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert (result.ok, result.shape_ok) == (True, True)
    assert harness.requests[0].url.params["count"] == "1"
