"""Tests for the Programmable Search adapter (LLD-sources-v3 4, 5.7, 5.8; PRD-sources-v5
SRC-33).

The generic conformance checks also run in
``tests/sources/test_conformance.py::test_conformance_passes[google_pse]`` with default
settings. This file runs them with an engine id set, and covers what Programmable Search
adds: the key in ``x-goog-api-key`` only, ``deprecated(days)`` until the 2027-01-01
shutdown, the engine id from settings, the request parameters and the mapping, and a site
set as one query. Every request goes to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from research_mcp.core.errors import ErrorCode, ToolError
from research_mcp.core.models import SearchRequest
from research_mcp.settings import Settings
from research_mcp.sources import google_pse
from research_mcp.sources.registry import RegisteredSource, SourceRegistry
from research_mcp.testing.clock import FakeClock

MODULE = "research_mcp.sources.google_pse"
ENGINE_ID = "0123456789abcdef0"
# The value the conformance harness's FakeProvider holds for GOOGLE_DEVKNOWLEDGE_API_KEY.
KEY = "fake-google_devknowledge_api_key"


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def registry(clock: FakeClock | None = None, **entry: Any) -> SourceRegistry:
    def no_context(spec: Any) -> Any:
        raise AssertionError("these tests build adapters through the harness")

    extra: dict[str, Any] = {} if clock is None else {"clock": clock}
    return SourceRegistry(
        OfflineSettings(sources={"google_pse": entry} if entry else {}),
        no_context,
        has_credential=lambda name: True,
        has_extra=lambda extra: True,
        modules=[MODULE],
        **extra,
    )


def registered(**entry: Any) -> RegisteredSource:
    source = registry(**entry).get("google_pse")
    assert source is not None
    return source


def load_conformance() -> ModuleType:
    """``tests/sources/test_conformance.py`` as a plain module, so its tests are not collected."""
    path = Path(__file__).parent.parent / "test_conformance.py"
    spec = importlib.util.spec_from_file_location("pse_conformance_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_conformance_passes_with_an_engine_id(
    harness_for: Any, fixtures_of: Any, counting_stream: Any
) -> None:
    """@spec SRC-20: The Programmable Search adapter passes the conformance suite with its
    own seven fixtures and an engine id set."""
    source = registered(engine_id=ENGINE_ID, enabled=True)
    assert set(fixtures_of(source)) == set(load_conformance().FIXTURE_NAMES)
    await load_conformance().run_conformance(source, harness_for, fixtures_of, counting_stream)


def test_pse_reports_deprecated_days() -> None:
    """@spec SRC-33: Programmable Search carries its 2027-01-01 shutdown, so the registry
    reports ``deprecated(days)`` counting down to it, and 0 from that day on."""
    spec = google_pse.SPEC
    assert spec.shutdown_on == date(2027, 1, 1)
    assert spec.deprecated_days(date(2026, 12, 1)) == 31
    assert spec.deprecated_days(date(2027, 1, 1)) == 0
    assert spec.deprecated_days(date(2027, 3, 1)) == 0
    clock = FakeClock(datetime(2026, 12, 1, 12, tzinfo=UTC))
    view = registry(clock).view("google_pse")[0]
    assert view.shutdown_on == date(2027, 1, 1)
    assert view.deprecated_days == 31


async def test_pse_sends_x_goog_api_key(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-33: Programmable Search sends its key in ``x-goog-api-key``, only to the
    googleapis origin, and never in the URL; the key is the one Developer Knowledge uses."""
    spec = google_pse.SPEC
    assert spec.group == "web" and spec.enabled_by_default is False
    assert spec.auth is not None
    assert (spec.auth.placement, spec.auth.param) == ("header", "x-goog-api-key")
    assert spec.auth.secrets == ("GOOGLE_DEVKNOWLEDGE_API_KEY",)
    assert spec.auth.origins == ("https://www.googleapis.com",)
    assert spec.hosts == frozenset({"www.googleapis.com"})

    source = registered(engine_id=ENGINE_ID)
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="single sign on"))
    await harness.adapter.probe()
    assert len(harness.requests) == 2
    for request in harness.requests:
        assert request.url.host == "www.googleapis.com"
        assert request.headers["x-goog-api-key"] == KEY
        assert KEY not in str(request.url)
        assert "key" not in request.url.params


async def test_search_sends_engine_query_num_and_start_and_maps_results(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: ``search`` sends the configured ``cx``, ``q``, ``num`` (at most 10) and
    the cursor's ``start``, and maps items to ``webpage`` records."""
    source = registered(engine_id=ENGINE_ID)
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(
        SearchRequest(query="single sign on", limit=50, cursor="11")
    )
    request = harness.requests[0]
    assert request.url.path == "/customsearch/v1"
    params = request.url.params
    assert (params["cx"], params["q"], params["num"], params["start"]) == (
        ENGINE_ID,
        "single sign on",
        "10",
        "11",
    )
    assert page.next_cursor == "11"
    assert page.total == 1240
    first = page.records[0]
    assert first.work_type == "webpage"
    assert first.title == "Server Administration Guide"
    assert first.ids[0].value == "https://www.keycloak.org/docs/latest/server_admin/index.html"
    assert first.venue == "www.keycloak.org"
    assert first.abstract is not None and first.abstract.startswith("Keycloak is a single")
    assert first.provenance.upstream_id == "kc0aB1cD2eF3"
    # Without a cacheId the URL is the upstream id; without a snippet there is no abstract.
    assert page.records[1].provenance.upstream_id == page.records[1].ids[0].value
    assert page.records[2].abstract is None


async def test_first_page_sends_no_start_and_empty_is_a_page(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: The first page sends no ``start``; a reply without items is empty."""
    source = registered(engine_id=ENGINE_ID)
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    page = await harness.adapter.search(SearchRequest(query="zzqx", limit=3))
    assert "start" not in harness.requests[0].url.params
    assert harness.requests[0].url.params["num"] == "3"
    assert (page.records, page.total, page.next_cursor) == ([], 0, None)


@pytest.mark.parametrize("value", [None, "", "bad engine id", "../x", 42])
async def test_missing_or_invalid_engine_id_is_not_sent(
    harness_for: Any, fixtures_of: Any, value: Any
) -> None:
    """@spec SRC-33: ``sources.google_pse.engine_id`` is sent only when it is a valid id."""
    source = registered(engine_id=value) if value is not None else registered()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="x"))
    assert "cx" not in harness.requests[0].url.params


@pytest.mark.parametrize("cursor", ["0", "100", "abc", "", "\u00b2"])
async def test_invalid_cursor_is_invalid_argument_without_a_call(
    harness_for: Any, cursor: str
) -> None:
    """@spec SRC-33: A cursor outside Google's ``start`` range of 1 to 99 makes no call."""
    harness = harness_for(registered(engine_id=ENGINE_ID))
    with pytest.raises(ToolError) as caught:
        await harness.adapter.search(SearchRequest(query="x", cursor=cursor))
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT
    assert harness.requests == []


async def test_last_results_ask_only_for_what_the_api_serves(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-33: The API refuses ``start + num`` over 100, so from ``start`` 95 it asks
    for 5 and from 99 for 1."""
    source = registered(engine_id=ENGINE_ID)
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    await harness.adapter.search(SearchRequest(query="x", limit=10, cursor="95"))
    await harness.adapter.search(SearchRequest(query="x", limit=10, cursor="99"))
    sent = [(r.url.params["start"], r.url.params["num"]) for r in harness.requests]
    assert sent == [("95", "5"), ("99", "1")]


async def test_site_set_is_one_query_and_reports_dropped_domains(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-31: A site set becomes one ``site:`` query; domains that do not fit are
    dropped and the page is ``truncated``."""
    source = registered(engine_id=ENGINE_ID)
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
    assert len(harness.requests[1].url.params["q"]) <= google_pse.MAX_QUERY_CHARS
    assert page.truncated is True


async def test_probe_spends_one_query_every_24_hours(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-33: Programmable Search has no free probe: one metered query every 24 h."""
    spec = google_pse.SPEC
    assert (spec.probe.cadence_s, spec.probe.cost) == (24 * 3600, "metered")
    source = registered(engine_id=ENGINE_ID)
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    result = await harness.adapter.probe()
    assert (result.ok, result.shape_ok) == (True, True)
    assert harness.requests[0].url.params["num"] == "1"
