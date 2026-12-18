"""Federation of the ``web`` group: the fallback chain, strategy ``all`` and site sets.

LLD-sources-v3 5.8 and 5.9, LLD-search-v3 5.4. Every source is a scripted in-memory adapter
registered through ``extra_adapters``; nothing reaches the network.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast

import anyio
import pytest
from mcp import types

from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import (
    FederatedResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.mcp_app.server import Services, build_mcp
from research_mcp.platform.redact import Redactor
from research_mcp.services.federation import FederationService
from research_mcp.services.works import WorksService
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources.base import Capability, SourceContext, SourceSpec
from research_mcp.sources.registry import SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)
KEY = b"k" * 32
WEB = ("vertex_main", "brave_search", "serpapi", "google_pse")
Search = Callable[[SearchRequest], Awaitable[SearchPage]]


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def rec(source: str, key: str) -> WorkRecord:
    return WorkRecord(
        ids=[Identifier("url", f"https://{source}.example/{key}")],
        title=f"Page {key} from {source}",
        work_type="webpage",
        provenance=Provenance(
            source=source, upstream_id=key, adapter_version="1", retrieved_at=NOW
        ),
    )


def spec(id: str, group: str = "web", **overrides: Any) -> SourceSpec:
    values: dict[str, Any] = {
        "id": id,
        "title": f"{id} source",
        "group": group,
        "capabilities": frozenset({Capability.SEARCH}),
        "id_schemes": frozenset({"url"}),
        "hosts": frozenset({f"api.{id.replace('_', '-')}.example"}),
        "auth": None,
        "rate": RateSpec(rps=5.0),
        "enabled_by_default": group != "web",
    }
    values.update(overrides)
    return SourceSpec(**values)


def page(
    source: str, *keys: str, next_cursor: str | None = None, truncated: bool = False
) -> Search:
    async def search(req: SearchRequest) -> SearchPage:
        return SearchPage(
            records=[rec(source, k) for k in keys], next_cursor=next_cursor, truncated=truncated
        )

    return search


def sleeping(seconds: float, source: str) -> Search:
    async def search(req: SearchRequest) -> SearchPage:
        await anyio.sleep(seconds)
        return SearchPage(records=[rec(source, "slow")])

    return search


def slow_empty(seconds: float) -> Search:
    async def search(req: SearchRequest) -> SearchPage:
        await anyio.sleep(seconds)
        return SearchPage(records=[])

    return search


def failing(exc: Exception) -> Search:
    async def search(req: SearchRequest) -> SearchPage:
        raise exc

    return search


class Harness:
    """A registry of scripted sources that records every search request it receives."""

    def __init__(self) -> None:
        self.adapters: list[tuple[SourceSpec, type[Any]]] = []
        self.calls: list[tuple[str, SearchRequest]] = []
        self.calls_today: dict[str, int] = {}

    def add(self, source: SourceSpec, search: Search) -> None:
        calls = self.calls

        class Scripted:
            def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
                self.spec = spec

            async def search(self, req: SearchRequest) -> SearchPage:
                calls.append((self.spec.id, req))
                return await search(req)

        self.adapters.append((source, Scripted))

    def service(self, *, strategy: str = "fallback", **settings: Any) -> FederationService:
        return self.services(strategy=strategy, **settings).federation

    def services(self, *, strategy: str = "fallback", **settings: Any) -> Services:
        added = {source.id for source, _ in self.adapters}
        sources = {id: {"enabled": True, "budget_cap": 100} for id in WEB if id in added}
        sources.update(settings.pop("sources", {}))
        config = OfflineSettings(
            web={
                "strategy": strategy,
                "order": ["vertex_*", "brave_search", "serpapi", "google_pse"],
            },
            sources=sources,
            **settings,
        )
        ctx = SourceContext(
            http=cast(Any, None),
            mcp=None,
            settings=SourceSettings(),
            clock=FakeClock(NOW),
            contact_email=None,
        )
        registry = SourceRegistry(
            config,
            lambda spec: ctx,
            has_credential=lambda name: False,
            calls_today=lambda id: self.calls_today.get(id, 0),
            clock=FakeClock(NOW),
            modules=[],
            extra_adapters=self.adapters,
        )
        return Services(
            settings=config,
            registry=registry,
            federation=FederationService(registry, config, KEY),
            works=WorksService(registry, config),
            redactor=Redactor(),
        )

    def called(self) -> list[str]:
        return [source for source, _ in self.calls]


def states(result: FederatedResult) -> dict[str, str]:
    return {s.source: s.state for s in result.statuses}


def paid(result: FederatedResult) -> list[str]:
    """The web sources whose call returned a page: each is one paid query.

    [assumption] A call that fails upstream (here a 502) returns no results and is not a
    billed query; LLD-sources-v3 5.9 still counts it against the daily cap.
    """
    return [s.source for s in result.statuses if s.source in WEB and s.state in ("ok", "empty")]


def scenario(harness: Harness, brave: Search | None = None, **serpapi: Any) -> None:
    """Vertex is at its daily cap, Brave fails, SerpAPI answers, Programmable Search waits."""
    harness.add(spec("vertex_main"), page("vertex_main", "v1"))
    harness.add(
        spec("brave_search"), brave or failing(HttpError(ErrorCode.UPSTREAM_ERROR, status=502))
    )
    harness.add(spec("serpapi"), page("serpapi", "s1", "s2", **serpapi))
    harness.add(spec("google_pse"), page("google_pse", "g1"))
    harness.calls_today["vertex_main"] = 100


async def test_fallback_chain_one_paid_query_per_page() -> None:
    """@spec SRC-30: under fallback, Vertex exhausted and Brave failing, SerpAPI answers.

    Programmable Search reports ``not_needed``, only SerpAPI spends a paid query on the
    page, and the next page goes to SerpAPI alone.
    """
    harness = Harness()
    scenario(harness, next_cursor="serp-2")
    service = harness.service()
    result = await service.search(SearchRequest(query="oauth"), groups=["web"])
    assert states(result) == {
        "vertex_main": "budget_exhausted",
        "brave_search": "error",
        "serpapi": "ok",
        "google_pse": "not_needed",
    }
    assert harness.called() == ["brave_search", "serpapi"]
    assert paid(result) == ["serpapi"]
    assert [w.found_in for w in result.works] == [["serpapi"], ["serpapi"]]
    assert result.next_cursor is not None

    harness.calls.clear()
    second = await service.search(
        SearchRequest(query="oauth", cursor=result.next_cursor), groups=["web"]
    )
    assert harness.called() == ["serpapi"]
    assert paid(second) == ["serpapi"]
    assert harness.calls[0][1].cursor == "serp-2"
    assert states(second) == {
        "vertex_main": "budget_exhausted",
        "brave_search": "not_needed",
        "serpapi": "ok",
        "google_pse": "not_needed",
    }


async def test_fallback_chain_runs_one_source_at_a_time_in_web_order() -> None:
    """@spec SRC-30: an empty source continues the chain; the first with records ends it."""
    harness = Harness()
    harness.add(spec("google_pse"), page("google_pse", "g1"))
    harness.add(spec("serpapi"), page("serpapi", "s1"))
    harness.add(spec("brave_search"), page("brave_search"))
    harness.add(spec("vertex_main"), failing(HttpError(ErrorCode.UPSTREAM_TIMEOUT)))
    result = await harness.service().search(SearchRequest(query="q"), groups=["web"])
    assert harness.called() == ["vertex_main", "brave_search", "serpapi"]
    assert states(result) == {
        "google_pse": "not_needed",
        "serpapi": "ok",
        "brave_search": "empty",
        "vertex_main": "timeout",
    }


async def test_fallback_chain_applies_to_web_sources_named_by_id() -> None:
    """@spec SRC-30: naming more than one web source by id runs them as a chain too."""
    harness = Harness()
    harness.add(spec("brave_search"), page("brave_search", "b1"))
    harness.add(spec("serpapi"), page("serpapi", "s1"))
    result = await harness.service().search(
        SearchRequest(query="q"), sources=["serpapi", "brave_search"]
    )
    assert harness.called() == ["brave_search"]
    assert states(result) == {"serpapi": "not_needed", "brave_search": "ok"}


async def test_all_strategy_fans_out_to_every_web_source() -> None:
    """@spec SRC-30: under strategy ``all`` every configured web source is called."""
    harness = Harness()
    scenario(harness)
    result = await harness.service(strategy="all").search(SearchRequest(query="q"), groups=["web"])
    assert sorted(harness.called()) == ["brave_search", "google_pse", "serpapi"]
    assert states(result) == {
        "vertex_main": "budget_exhausted",
        "brave_search": "error",
        "serpapi": "ok",
        "google_pse": "ok",
    }
    assert sorted(source for w in result.works for source in w.found_in) == [
        "google_pse",
        "serpapi",
        "serpapi",
    ]


async def test_all_strategy_fans_out_in_parallel() -> None:
    """@spec SRC-30: under ``all`` the web sources run at the same time, not in a chain."""
    harness = Harness()
    for id in WEB:
        harness.add(spec(id), sleeping(0.5, id))
    started = time.monotonic()
    result = await harness.service(strategy="all").search(SearchRequest(query="q"), groups=["web"])
    assert time.monotonic() - started < 1.0
    assert set(states(result).values()) == {"ok"}


async def test_non_web_sources_run_in_parallel_inside_deadline() -> None:
    """@spec SRC-30: non-web sources fan out alongside the chain under one deadline.

    The chain spends 0.4 s on Brave before SerpAPI answers while two scholarly sources run
    at the same time; a source still running at the deadline is a ``timeout``.
    """
    harness = Harness()
    scenario(harness, brave=slow_empty(0.4))
    harness.add(spec("crossref", group="scholarly"), sleeping(0.4, "crossref"))
    harness.add(spec("openalex", group="scholarly"), sleeping(0.4, "openalex"))
    harness.add(spec("stuck", group="scholarly", timeout_s=30.0), sleeping(30.0, "stuck"))
    service = harness.service(federation={"deadline_s": 1.5})
    started = time.monotonic()
    result = await service.search(SearchRequest(query="q"), groups=["web", "scholarly"])
    elapsed = time.monotonic() - started
    assert 1.4 <= elapsed < 2.2
    assert states(result) == {
        "vertex_main": "budget_exhausted",
        "brave_search": "empty",
        "serpapi": "ok",
        "google_pse": "not_needed",
        "crossref": "ok",
        "openalex": "ok",
        "stuck": "timeout",
    }
    assert [s for s in harness.called() if s in WEB] == ["brave_search", "serpapi"]


async def test_chain_shares_the_deadline_and_never_calls_a_late_link() -> None:
    """@spec SRC-30: a chain link not reached before the deadline is a timeout, not called."""
    harness = Harness()
    harness.add(spec("vertex_main", timeout_s=10.0), slow_empty(0.6))
    harness.add(spec("brave_search", timeout_s=10.0), sleeping(5.0, "brave_search"))
    harness.add(spec("serpapi"), page("serpapi", "s1"))
    result = await harness.service(federation={"deadline_s": 1.0}).search(
        SearchRequest(query="q"), sources=["vertex_main", "brave_search", "serpapi"]
    )
    assert harness.called() == ["vertex_main", "brave_search"]
    assert states(result) == {
        "vertex_main": "empty",
        "brave_search": "timeout",
        "serpapi": "timeout",
    }


async def test_site_set_reaches_the_web_adapter_as_domains() -> None:
    """@spec SRC-31: ``site_set`` is resolved once and passed with its domains."""
    harness = Harness()
    harness.add(spec("brave_search"), page("brave_search", "b1", truncated=True))
    service = harness.service(site_sets={"idp": ["keycloak.org", "ory.sh"]})
    result = await service.search(SearchRequest(query="q", site_set="idp"), groups=["web"])
    request = harness.calls[0][1]
    assert request.site_set == "idp"
    assert request.site_domains == ("keycloak.org", "ory.sh")
    assert "site_set_truncated:brave_search" in result.warnings


async def test_unknown_site_set_is_invalid_argument_before_any_call() -> None:
    """@spec SRC-31: an unknown or empty site set fails before any source is called."""
    harness = Harness()
    harness.add(spec("brave_search"), page("brave_search", "b1"))
    service = harness.service(site_sets={"empty": []})
    for name in ("nope", "empty"):
        with pytest.raises(ToolError) as caught:
            await service.search(SearchRequest(query="q", site_set=name), groups=["web"])
        assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert harness.calls == []


async def test_site_set_without_a_web_source_is_reported() -> None:
    """@spec SRC-31: a site set with no web source selected warns instead of vanishing."""
    harness = Harness()
    harness.add(spec("crossref", group="scholarly"), page("crossref", "c1"))
    service = harness.service(site_sets={"idp": ["keycloak.org"]})
    result = await service.search(SearchRequest(query="q", site_set="idp"), groups=["scholarly"])
    assert "filter_not_applied:site_set" in result.warnings


async def call_search(services: Services, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await build_mcp(services).call_tool("search", arguments)
    assert isinstance(result, types.CallToolResult)
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    return cast(dict[str, Any], json.loads(block.text))


async def test_search_tool_site_set_argument_and_truncated_envelope() -> None:
    """@spec SRC-31: the ``search`` tool takes ``site_set``; a dropped domain truncates.

    An unknown set is ``invalid_argument`` and no source is called.
    """
    harness = Harness()
    harness.add(spec("brave_search"), page("brave_search", "b1", truncated=True))
    services = harness.services(site_sets={"idp": ["keycloak.org"]})
    body = await call_search(services, {"query": "q", "groups": ["web"], "site_set": "idp"})
    assert body["truncated"] is True
    assert "site_set_truncated:brave_search" in body["warnings"]
    assert harness.calls[0][1].site_domains == ("keycloak.org",)

    harness.calls.clear()
    failed = await call_search(services, {"query": "q", "groups": ["web"], "site_set": "nope"})
    assert failed["code"] == "invalid_argument"
    assert harness.calls == []


async def test_web_source_left_out_of_web_order_joins_the_end_of_the_chain() -> None:
    """@spec SRC-30: an unlisted web source runs after the listed ones, never in parallel."""
    harness = Harness()
    harness.add(spec("zz_web"), page("zz_web", "z1"))
    harness.add(spec("extra_web"), page("extra_web", "e1"))
    harness.add(spec("brave_search"), page("brave_search"))
    enabled = {"extra_web": {"enabled": True}, "zz_web": {"enabled": True}}
    result = await harness.service(sources=enabled).search(SearchRequest(query="q"), groups=["web"])
    assert harness.called() == ["brave_search", "extra_web"]
    assert states(result) == {"zz_web": "not_needed", "extra_web": "ok", "brave_search": "empty"}
