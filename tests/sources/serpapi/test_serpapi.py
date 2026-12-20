"""Tests for the SerpAPI adapter (LLD-sources-v3 4, 5.7, 5.8; PRD-sources-v5 SRC-33).

The generic conformance checks also run in
``tests/sources/test_conformance.py::test_conformance_passes[serpapi]``. This file covers what
SerpAPI adds: the ``api_key`` query parameter, which reaches the upstream and nothing else
(logs, errors, call records, results), the Google engine parameters and the mapping, a
site set as one query, and the free ``account.json`` probe. Every request goes to an
``httpx.MockTransport``; the key is the harness's fake value.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

from research_mcp.core.envelope import ToolResult
from research_mcp.core.errors import ErrorCode, HttpError, ToolError
from research_mcp.core.models import SearchPage, SearchRequest
from research_mcp.mcp_app.server import tool_boundary
from research_mcp.platform.logging import QUIET_LOGGERS
from research_mcp.platform.redact import Redactor
from research_mcp.platform.secrets import Secret, SecretRef
from research_mcp.settings import Settings
from research_mcp.sources import serpapi
from research_mcp.sources.registry import RegisteredSource, SourceRegistry

MODULE = "research_mcp.sources.serpapi"
FIXTURES = Path(__file__).parent / "fixtures"
# The value the conformance harness's FakeProvider holds for SERPAPI_API_KEY.
KEY = "fake-serpapi_api_key"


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
    ).get("serpapi")
    assert source is not None
    return source


def load_conformance() -> ModuleType:
    """``tests/sources/test_conformance.py`` as a plain module, so its tests are not collected."""
    path = Path(__file__).parent.parent / "test_conformance.py"
    spec = importlib.util.spec_from_file_location("serpapi_conformance_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def reply(status: int, body: Any, headers: dict[str, str] | None = None) -> Any:
    content = json.dumps(body).encode()
    all_headers = {"content-type": "application/json", **(headers or {})}
    return lambda request: httpx.Response(status, headers=all_headers, stream=Body(content))


def forms(value: str) -> set[str]:
    """The value as it can appear in text: literal, percent-encoded or escaped."""
    return {
        value,
        urllib.parse.quote(value, safe=""),
        urllib.parse.quote_plus(value),
        json.dumps(value)[1:-1],
        repr(value)[1:-1],
    }


async def test_conformance_passes(harness_for: Any, fixtures_of: Any, counting_stream: Any) -> None:
    """@spec SRC-20: The SerpAPI adapter passes the conformance suite with its own seven
    fixtures."""
    source = registered()
    assert set(fixtures_of(source)) == set(load_conformance().FIXTURE_NAMES)
    await load_conformance().run_conformance(source, harness_for, fixtures_of, counting_stream)


async def test_serpapi_key_never_in_logs_errors_call_records_or_tool_results(
    harness_for: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """@spec SRC-33: The SerpAPI ``api_key`` goes to serpapi.com in the query string and
    appears in no log record, error, call record or result, on success and on failure."""
    spec = serpapi.SPEC
    assert spec.auth is not None
    assert (spec.auth.placement, spec.auth.param) == ("query", "api_key")
    assert spec.auth.secrets == ("SERPAPI_API_KEY",)
    assert spec.auth.origins == ("https://serpapi.com",)
    # The daemon quiets httpx, whose INFO line holds the full URL (SEC-14); this test
    # keeps that level and captures everything of research-mcp's own down to DEBUG.
    assert "httpx" in QUIET_LOGGERS
    caplog.set_level(logging.DEBUG, logger="research_mcp")
    caplog.set_level(logging.WARNING, logger="httpx")
    caplog.set_level(logging.WARNING, logger="httpcore")

    harness = harness_for(registered())
    outputs: list[str] = []

    harness.respond = reply(200, json.loads(fixture("search_ok")))
    page = await harness.adapter.search(SearchRequest(query="single sign on"))
    assert page.records
    outputs.append(page.model_dump_json())

    # account.json repeats the key; the probe result keeps only the searches left.
    harness.respond = reply(200, {"api_key": KEY, "account_email": "x", "total_searches_left": 7})
    probe = await harness.adapter.probe()
    assert probe.quota_remaining == "7"
    outputs.append(probe.model_dump_json())

    # An error reply that echoes the key, as an upstream might, and the failure statuses.
    for respond in (
        reply(200, {"error": f"Invalid API key {KEY}"}),
        reply(401, {"error": f"Invalid API key {KEY}"}),
        reply(503, {"error": "unavailable"}),
        reply(429, {"error": "slow down"}, {"Retry-After": "1"}),
    ):
        harness.respond = respond
        with pytest.raises(HttpError) as caught:
            await harness.adapter.search(SearchRequest(query="single sign on"))
        outputs += [str(caught.value), repr(caught.value), repr(vars(caught.value))]
        probe = await harness.adapter.probe()
        outputs.append(probe.model_dump_json())

    # The key did reach the upstream, in the query string only, and only serpapi.com.
    assert harness.requests
    for request in harness.requests:
        assert request.url.host == "serpapi.com"
        assert request.url.params["api_key"] == KEY
        assert KEY not in str(request.headers)

    records = harness.sink.records
    assert records, "the calls must have been recorded"
    outputs += [record.model_dump_json() for record in records]
    assert caplog.records, "the failures must have been logged"
    outputs += [record.getMessage() for record in caplog.records]
    outputs += [repr(vars(record)) for record in caplog.records]
    text = "\n".join(outputs)
    for form in forms(KEY):
        assert form not in text, form


async def test_serpapi_key_echoed_by_the_upstream_is_redacted_in_tool_results(
    harness_for: Any,
) -> None:
    """@spec SRC-33: A SerpAPI reply that echoes the ``api_key`` in a title or snippet
    reaches the client through ``tool_boundary`` with the key redacted, and an error
    result carries only its code."""
    redactor = Redactor()
    redactor.register(Secret(SecretRef.parse("keychain:research-mcp/SERPAPI_API_KEY"), KEY))
    services: Any = SimpleNamespace(settings=OfflineSettings(), redactor=redactor)
    harness = harness_for(registered())

    @tool_boundary(services)
    async def search(query: str) -> ToolResult[SearchPage]:
        page = await harness.adapter.search(SearchRequest(query=query))
        return ToolResult[SearchPage](data=page, next_cursor=page.next_cursor)

    echoed = json.loads(fixture("search_ok"))
    echoed["organic_results"][0]["title"] = f"Leaked {KEY} title"
    echoed["organic_results"][0]["snippet"] = f"api_key={KEY}"
    harness.respond = reply(200, echoed)
    result = await search("single sign on")
    assert result.is_error is not True
    assert "Leaked" in result.model_dump_json(), "the echoed title must reach the result"

    harness.respond = reply(401, {"error": f"Invalid API key {KEY}"})
    failed = await search("single sign on")
    assert failed.is_error is True

    text = result.model_dump_json() + failed.model_dump_json()
    for form in forms(KEY):
        assert form not in text, form


async def test_search_sends_engine_query_num_and_start_and_maps_results(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: ``search`` asks the Google engine for ``q``, ``num`` (at most 10) and the
    cursor's ``start``, and maps organic results to ``webpage`` records."""
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(
        SearchRequest(query="single sign on", limit=50, cursor="10")
    )
    request = harness.requests[0]
    assert request.url.path == "/search.json"
    params = request.url.params
    assert (params["engine"], params["q"], params["num"], params["start"]) == (
        "google",
        "single sign on",
        "10",
        "10",
    )
    # The next cursor is the start of SerpAPI's own next link, not start + num.
    assert page.next_cursor == "10"
    assert page.total == 1240000
    first = page.records[0]
    assert first.work_type == "webpage"
    assert first.title == "Server Administration Guide"
    assert first.ids[0].value == "https://www.keycloak.org/docs/latest/server_admin/index.html"
    assert first.abstract is not None and first.abstract.startswith("Keycloak is a single")
    assert first.venue == "Keycloak"
    assert page.records[1].venue == "https://www.ory.sh > docs > kratos"
    assert page.records[2].abstract is None


@pytest.mark.parametrize(
    ("pagination", "cursor"),
    [
        ({"next": "https://serpapi.com/search.json?engine=google&q=x&start=17"}, "17"),
        ({"next": "https://serpapi.com/search.json?engine=google&q=x"}, None),
        ({"current": 3}, None),
        (None, None),
    ],
)
async def test_next_cursor_follows_serpapi_next_link(
    harness_for: Any, pagination: Any, cursor: str | None
) -> None:
    """@spec SRC-33: The next cursor is the ``start`` of ``serpapi_pagination.next``, which
    SerpAPI sets from the results it really returned; without one there is no next page."""
    body = json.loads(fixture("search_ok"))
    body.pop("serpapi_pagination")
    if pagination is not None:
        body["serpapi_pagination"] = pagination
    harness = harness_for(registered())
    harness.respond = reply(200, body)
    page = await harness.adapter.search(SearchRequest(query="x"))
    assert page.next_cursor == cursor


async def test_first_page_sends_no_start(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-33: Without a cursor no ``start`` is sent."""
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="x", limit=4))
    assert "start" not in harness.requests[0].url.params
    assert harness.requests[0].url.params["num"] == "4"


async def test_no_results_is_an_empty_page_and_other_errors_hide_upstream_text(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: SerpAPI's "no results" reply is an empty page; any other ``error`` reply
    is ``upstream_error`` without the upstream's message."""
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    page = await harness.adapter.search(SearchRequest(query="zzqx"))
    assert (page.records, page.total, page.next_cursor) == ([], 0, None)

    harness.respond = reply(200, {"error": "Something private went wrong"})
    with pytest.raises(HttpError) as caught:
        await harness.adapter.search(SearchRequest(query="zzqx"))
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR
    assert "private" not in f"{caught.value!s} {vars(caught.value)!r}"


@pytest.mark.parametrize("cursor", ["next", "-1", "", "\u00b2"])
async def test_invalid_cursor_is_invalid_argument_without_a_call(
    harness_for: Any, cursor: str
) -> None:
    """@spec SRC-33: A cursor that is not a result offset makes no call."""
    harness = harness_for(registered())
    with pytest.raises(ToolError) as caught:
        await harness.adapter.search(SearchRequest(query="x", cursor=cursor))
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert harness.requests == []


async def test_site_set_is_one_query_and_reports_dropped_domains(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-31: A site set becomes one ``site:`` query; domains that do not fit are
    dropped and the page is ``truncated``."""
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(
        SearchRequest(query="realm", site_set="two", site_domains=("keycloak.org", "ory.sh"))
    )
    assert harness.requests[0].url.params["q"] == "(realm) (site:keycloak.org OR site:ory.sh)"
    assert page.truncated is False

    domains = tuple(f"docs-site-number-{n:03d}.example.org" for n in range(120))
    page = await harness.adapter.search(
        SearchRequest(query="realm", site_set="many", site_domains=domains)
    )
    assert len(harness.requests) == 2
    query = harness.requests[1].url.params["q"]
    assert len(query) <= serpapi.MAX_QUERY_CHARS
    assert page.truncated is True


async def test_probe_reads_account_json_for_free(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-33: ``probe`` GETs ``account.json`` every 6 h, which costs no search, and
    reports the searches left."""
    spec = serpapi.SPEC
    assert (spec.probe.cadence_s, spec.probe.cost) == (6 * 3600, "free")
    source = registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert (result.ok, result.shape_ok, result.quota_remaining) == (True, True, "4120")
    assert harness.requests[0].url.path == "/account.json"
