"""Tests for the DSpace adapter (LLD-sources-v3 2.3, 3.3, 5.12; PRD-sources-v5 SRC-20, SRC-21).

The generic conformance checks run for every configured instance in
``tests/sources/test_conformance.py::test_conformance_passes[dspace_*]``: the four default
instances come from ``defaults.toml``, which every ``Settings`` merges as its lowest layer.
This file runs the same checks for each instance on its own and covers what SRC-21 adds:
four sources built from configuration by one module, each recording the DSpace version
its REST root reports, plus the search, get and full-text mapping of 5.12.

``get_ok.json`` carries the DOI the conformance suite asks for (``10.5555/conformance.1``)
so the suite's ``get`` finds a matching item; the other values are trimmed from a DSpace
7.6 reply with the identifiers changed. ``root.json`` and ``bundles_ok.json`` are extra
fixtures for this file only.
"""

from __future__ import annotations

import importlib.util
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import anyio
import httpx
import pytest

from research_mcp.core.ids import Identifier
from research_mcp.core.models import Provenance, SearchRequest, WorkRecord
from research_mcp.settings import Settings
from research_mcp.sources import dspace
from research_mcp.sources.registry import RegisteredSource, SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures"
MODULE = "research_mcp.sources.dspace"
DEFAULT_INSTANCES = {
    "dspace_mit": "dspace.mit.edu",
    "dspace_harvard": "dash.harvard.edu",
    "dspace_cornell": "ecommons.cornell.edu",
    "dspace_penn": "repository.upenn.edu",
}
# A different reported version per instance, so a mix-up between instances shows.
VERSIONS = {
    "dspace_mit": "DSpace 8.1",
    "dspace_harvard": "DSpace 7.6.2",
    "dspace_cornell": "DSpace 8.0",
    "dspace_penn": "DSpace 7.6",
}
SEVEN = {
    "search_ok",
    "search_empty",
    "get_ok",
    "err_429",
    "err_5xx",
    "malformed",
    "oversize.marker",
}


class OfflineSettings(Settings):
    """Settings from keyword arguments and ``defaults.toml`` only: no config file, no env."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def body(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def registry(**sources: Any) -> SourceRegistry:
    def no_context(spec: Any) -> Any:
        raise AssertionError("these tests build adapters themselves")

    return SourceRegistry(
        OfflineSettings(sources=sources),
        no_context,
        has_credential=lambda name: True,
        has_extra=lambda extra: True,
        clock=FakeClock(NOW),
        modules=[MODULE],
    )


def instance(name: str = "dspace_penn", **sources: Any) -> RegisteredSource:
    source = registry(**sources).get(name)
    assert source is not None
    return source


class Body(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport, so the byte cap applies."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def respond_by_path(routes: dict[str, bytes]) -> Callable[[httpx.Request], httpx.Response]:
    """Serve a fixture by the request path's last segments; anything else is a 404."""

    def respond(request: httpx.Request) -> httpx.Response:
        for suffix, content in routes.items():
            if request.url.path.endswith(suffix):
                return httpx.Response(
                    200, headers={"content-type": "application/json"}, stream=Body(content)
                )
        return httpx.Response(404, headers={"content-type": "application/json"}, stream=Body(b"{}"))

    return respond


def root_with(version: str | None) -> bytes:
    data = json.loads(body("root"))
    if version is None:
        del data["dspaceVersion"]
    else:
        data["dspaceVersion"] = version
    return json.dumps(data).encode()


def load_conformance() -> ModuleType:
    """``tests/sources/test_conformance.py`` as a plain module, so its tests are not collected."""
    path = Path(__file__).parent.parent / "test_conformance.py"
    spec = importlib.util.spec_from_file_location("dspace_conformance_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", sorted(DEFAULT_INSTANCES))
async def test_conformance_passes_for_each_default_instance(
    name: str, harness_for: Any, fixtures_of: Any, counting_stream: Any
) -> None:
    """@spec SRC-20: Each of the four DSpace instances passes the conformance suite with
    the fixtures the instances share (``tests/sources/dspace/fixtures``)."""
    source = instance(name)
    assert source.spec.instance_of == "dspace"
    assert source.spec.hosts == frozenset({DEFAULT_INSTANCES[name]})
    assert set(fixtures_of(source)) >= SEVEN
    await load_conformance().run_conformance(source, harness_for, fixtures_of, counting_stream)


async def test_four_instances_record_api_version_and_dspace_version(harness_for: Any) -> None:
    """@spec SRC-21: The registry builds four DSpace sources from configuration with one
    adapter module; each probe reports its repository's version as ``api_version`` and each
    record carries the same value in ``extra["dspace_version"]``."""
    reg = registry()
    built = [s for s in reg.all() if s.spec.instance_of == "dspace"]
    assert {s.spec.id for s in built} == set(DEFAULT_INSTANCES)
    # One module serves all four; the kind itself is instance-only and not listed.
    assert {s.adapter_cls for s in built} == {dspace.ADAPTER}
    assert reg.get("dspace") is None
    for source in built:
        assert source.spec.hosts == frozenset({DEFAULT_INSTANCES[source.spec.id]})
        assert source.spec.group == "repositories"
        assert source.spec.id_schemes == frozenset({"handle", "doi"})
        assert source.instance is not None
        assert reg.view(source.spec.id)[0].state == "ok"

    for source in built:
        version = VERSIONS[source.spec.id]
        harness = harness_for(source)
        harness.respond = respond_by_path(
            {"/server/api": root_with(version), "/discover/search/objects": body("search_ok")}
        )
        probe = await harness.adapter.probe()
        assert (probe.ok, probe.shape_ok, probe.api_version) == (True, True, version)
        page = await harness.adapter.search(SearchRequest(query="social security"))
        assert page.records
        assert {r.extra["dspace_version"] for r in page.records} == {version}
        assert {r.provenance.source for r in page.records} == {source.spec.id}
        hosts = {request.url.host for request in harness.requests}
        assert hosts == {DEFAULT_INSTANCES[source.spec.id]}


async def test_records_carry_the_version_without_a_probe_and_ask_the_root_once(
    harness_for: Any,
) -> None:
    """@spec SRC-21: Before any probe the adapter asks the REST root once, after the search
    succeeded, and every later record carries the version it learned."""
    source = instance()
    harness = harness_for(source)
    harness.respond = respond_by_path(
        {"/server/api": root_with("DSpace 7.6"), "/discover/search/objects": body("search_ok")}
    )
    for _ in range(2):
        page = await harness.adapter.search(SearchRequest(query="social security"))
        assert {r.extra["dspace_version"] for r in page.records} == {"DSpace 7.6"}
    paths = [request.url.path for request in harness.requests]
    assert paths == [
        "/server/api/discover/search/objects",
        "/server/api",
        "/server/api/discover/search/objects",
    ]


async def test_concurrent_first_searches_share_one_root_request(harness_for: Any) -> None:
    """@spec SRC-21: Two first searches in flight at once both wait for the one root
    request, so neither returns records without the version."""
    source = instance()
    harness = harness_for(source)
    harness.respond = respond_by_path(
        {"/server/api": root_with("DSpace 7.6"), "/discover/search/objects": body("search_ok")}
    )
    versions: list[set[Any]] = []

    async def one() -> None:
        page = await harness.adapter.search(SearchRequest(query="social security"))
        versions.append({r.extra["dspace_version"] for r in page.records})

    async with anyio.create_task_group() as tg:
        tg.start_soon(one)
        tg.start_soon(one)
    assert versions == [{"DSpace 7.6"}, {"DSpace 7.6"}]
    roots = [r for r in harness.requests if r.url.path == "/server/api"]
    assert len(roots) == 1


async def test_a_cancelled_root_lookup_is_asked_again(
    harness_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec SRC-21: A root lookup cut off by cancellation (a call deadline) does not count
    as asked, so the next search asks again and its records carry the version."""
    source = instance()
    harness = harness_for(source)
    harness.respond = respond_by_path(
        {"/server/api": root_with("DSpace 7.6"), "/discover/search/objects": body("search_ok")}
    )
    adapter: Any = harness.adapter
    real = adapter._root_version
    calls = 0

    async def cancelled_once() -> str | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise anyio.get_cancelled_exc_class()()
        result: str | None = await real()
        return result

    monkeypatch.setattr(adapter, "_root_version", cancelled_once)
    with pytest.raises(anyio.get_cancelled_exc_class()):
        await adapter.search(SearchRequest(query="social security"))
    page = await adapter.search(SearchRequest(query="social security"))
    assert {r.extra["dspace_version"] for r in page.records} == {"DSpace 7.6"}
    assert calls == 2


async def test_a_failing_root_leaves_the_version_unset_and_the_search_intact(
    harness_for: Any,
) -> None:
    """@spec SRC-21: A root that fails or reports no version does not fail the search; the
    records say ``None`` and a later probe that sees a version fills it in."""
    source = instance()
    harness = harness_for(source)
    harness.respond = respond_by_path({"/discover/search/objects": body("search_ok")})
    page = await harness.adapter.search(SearchRequest(query="social security"))
    assert page.records and {r.extra["dspace_version"] for r in page.records} == {None}

    harness.respond = respond_by_path({"/server/api": root_with(None)})
    probe = await harness.adapter.probe()
    assert (probe.shape_ok, probe.api_version) == (True, None)

    harness.respond = respond_by_path(
        {"/server/api": root_with("DSpace 8.1"), "/discover/search/objects": body("search_ok")}
    )
    assert (await harness.adapter.probe()).api_version == "DSpace 8.1"
    page = await harness.adapter.search(SearchRequest(query="social security"))
    assert {r.extra["dspace_version"] for r in page.records} == {"DSpace 8.1"}


async def test_search_sends_query_page_and_size_and_maps_items(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: ``search`` asks ``discover/search/objects`` for items, pages by the
    upstream page number, and maps handle, DOI, authors, date, venue and type; a ``Person``
    entity is not a work and is left out."""
    source = instance()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    page = await harness.adapter.search(SearchRequest(query="social security", limit=500))
    request = harness.requests[0]
    assert request.url.host == "repository.upenn.edu"
    assert request.url.path == "/server/api/discover/search/objects"
    assert dict(request.url.params) == {
        "query": "social security",
        "dsoType": "ITEM",
        "page": "0",
        "size": str(source.spec.max_page_size),
    }
    assert (page.total, page.next_cursor) == (1626, "1")
    assert len(page.records) == 2

    first, second = page.records
    assert [(i.scheme, i.value) for i in first.ids] == [("handle", "20.500.14332/43842")]
    assert first.title.startswith("The Equivalence of the Social Security")
    assert [(a.name, a.family) for a in first.authors] == [("Kent Smetters", "Smetters")]
    assert (first.year, str(first.published_at)) == (2001, "2001-07-01")
    assert first.venue == "Pension Research Council Working Papers"
    assert first.work_type == "Working Paper"
    assert first.abstract is not None and first.abstract.startswith("This paper proves")
    assert first.extra["dspace_uuid"] == "3baaa87a-d4dc-4175-b7eb-84ee679391fa"
    assert first.provenance.upstream_id == "3baaa87a-d4dc-4175-b7eb-84ee679391fa"
    assert first.provenance.adapter_version == dspace.ADAPTER_VERSION

    assert [(i.scheme, i.value) for i in second.ids] == [
        ("handle", "20.500.14332/38959"),
        ("doi", "10.1234/example.2019.81"),
    ]
    assert second.title == "The Evolution of Business: Cultivating Flourishing for Organizations"
    assert (second.year, second.published_at) == (2019, None)
    assert [a.name for a in second.authors] == ["Ana Rivera", "Wei Chen"]

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    await harness.adapter.search(SearchRequest(query="social security", limit=3, cursor="7"))
    params = harness.requests[0].url.params
    assert (params["page"], params["size"]) == ("7", "3")


async def test_last_page_has_no_cursor(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: An empty or last page has no ``next_cursor``."""
    source = instance()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    page = await harness.adapter.search(SearchRequest(query="zzzz no such words"))
    assert (page.records, page.total, page.next_cursor) == ([], 0, None)


async def test_get_by_handle_queries_the_handle_and_keeps_only_a_matching_item(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: ``get`` finds a handle with a quoted ``handle:`` query and returns the
    item only when it carries that handle."""
    source = instance()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    record = await harness.adapter.get(Identifier("handle", "20.500.14332/38959"))
    assert isinstance(record, WorkRecord)
    assert record.extra["dspace_uuid"] == "9c0e7f4a-1b2d-4e5f-8a6b-7c8d9e0f1a2b"
    params = harness.requests[0].url.params
    assert (params["query"], params["size"]) == ('handle:"20.500.14332/38959"', "1")

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    assert await harness.adapter.get(Identifier("handle", "1721.1/999")) is None


async def test_get_by_doi_needs_the_doi_on_the_item(harness_for: Any, fixtures_of: Any) -> None:
    """@spec SRC-20: ``get`` finds a DOI with a phrase query and never returns a hit that
    does not carry it, since a full-text match may only cite it."""
    source = instance()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    record = await harness.adapter.get(Identifier("doi", "10.5555/CONFORMANCE.1"))
    assert record is not None
    assert ("doi", "10.5555/conformance.1") in [(i.scheme, i.value) for i in record.ids]
    assert ("handle", "1721.1/123456") in [(i.scheme, i.value) for i in record.ids]
    assert record.venue == "Journal of Network Security"
    params = harness.requests[0].url.params
    assert (params["query"], params["size"]) == ('"10.5555/conformance.1"', "20")

    harness = harness_for(source)
    harness.serve(fixtures_of(source)["get_ok"])
    assert await harness.adapter.get(Identifier("doi", "10.5555/other")) is None
    # A scheme the spec does not list is not looked up at all.
    harness = harness_for(source)
    assert await harness.adapter.get(Identifier("pmid", "123")) is None
    assert harness.requests == []


def test_solr_phrase_escapes_quotes_and_backslashes() -> None:
    """@spec SRC-20: A handle or DOI cannot close the quoted phrase it is sent in."""
    assert dspace._quoted('10.1/a"b\\c') == '"10.1/a\\"b\\\\c"'


async def test_fulltext_lists_original_pdf_then_html_on_the_repository_host(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: ``fulltext_candidates`` reads the item's bundles with their bitstreams
    and lists the ``ORIGINAL`` PDF and HTML files on the instance's own host, PDFs first."""
    source = instance()
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_ok"])
    work = (await harness.adapter.search(SearchRequest(query="social security"))).records[0]

    harness = harness_for(source)
    bundles = body("bundles_ok").replace(b"dspace.invalid", b"repository.upenn.edu")
    harness.respond = respond_by_path({"/bundles": bundles})
    candidates = await harness.adapter.fulltext_candidates(work)
    request = harness.requests[0]
    assert request.url.path == (
        "/server/api/core/items/3baaa87a-d4dc-4175-b7eb-84ee679391fa/bundles"
    )
    assert dict(request.url.params) == {
        "embed": "bitstreams/format",
        "size": "100",
        "embed.size": "bitstreams=100",
    }
    assert [(c.priority, c.location.kind, c.location.url) for c in candidates] == [
        (
            0,
            "pdf",
            "https://repository.upenn.edu/server/api/core/bitstreams/"
            "48832b11-524b-4c17-9ddf-41bc3953f482/content",
        ),
        (
            1,
            "html",
            "https://repository.upenn.edu/server/api/core/bitstreams/"
            "66666666-7777-4888-9999-aaaaaaaaaaaa/content",
        ),
    ]
    assert {c.location.source for c in candidates} == {"dspace_penn"}


async def test_fulltext_for_a_foreign_record_resolves_its_handle_first(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-20: A record from another source is matched by its handle; without a
    handle there is nothing to ask for."""
    source = instance()
    foreign = WorkRecord(
        ids=[Identifier("handle", "20.500.14332/43842")],
        title="x",
        provenance=Provenance(
            source="openalex", upstream_id="W1", adapter_version="1", retrieved_at=NOW
        ),
    )
    harness = harness_for(source)
    bundles = body("bundles_ok").replace(b"dspace.invalid", b"repository.upenn.edu")
    harness.respond = respond_by_path(
        {
            "/server/api": root_with("DSpace 7.6"),
            "/discover/search/objects": body("search_ok"),
            "/bundles": bundles,
        }
    )
    candidates = await harness.adapter.fulltext_candidates(foreign)
    assert [c.location.kind for c in candidates] == ["pdf", "html"]
    assert harness.requests[-1].url.path.endswith(
        "/core/items/3baaa87a-d4dc-4175-b7eb-84ee679391fa/bundles"
    )

    harness = harness_for(source)
    no_handle = foreign.model_copy(update={"ids": [Identifier("doi", "10.1/x")]})
    assert await harness.adapter.fulltext_candidates(no_handle) == []
    assert harness.requests == []


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "No URL"},
        {"base_url": "https://repo.example.org/server/api"},  # no title
        {"base_url": "http://repo.example.org/server/api", "title": "Plain http"},
        {"base_url": "https://user:pw@repo.example.org/server/api", "title": "Credentials"},
        {"base_url": "https://repo.example.org/server/api?x=1", "title": "Query"},
        {"base_url": "https://repo.example.org/server/api#top", "title": "Fragment"},
        {"base_url": "https://repo.example.org:notaport/server/api", "title": "Bad port"},
        {"base_url": "https:///server/api", "title": "No host"},
        {"base_url": "https://repo.example.org/server/api", "title": "x", "token": "nope"},
        {"base_url": "https://repo.example.org/server/api", "title": ""},
    ],
)
def test_invalid_instance_settings_leave_only_that_instance_unconfigured(
    fields: dict[str, Any],
) -> None:
    """@spec SRC-21: ``base_url`` is https with a host and no credentials, query or
    fragment, and ``title`` is required; a bad entry is listed ``unconfigured`` with a fix
    and the other instances still build."""
    reg = registry(dspace_bad={"instance_of": "dspace", **fields})
    bad = reg.view("dspace_bad")[0]
    assert bad.state == "unconfigured"
    assert bad.fix_hint is not None and "sources.dspace_bad" in bad.fix_hint
    for name in DEFAULT_INSTANCES:
        assert reg.view(name)[0].state == "ok"


def test_a_fifth_repository_is_configuration_only() -> None:
    """@spec SRC-21: Another repository is one more settings entry, and an owner entry
    replaces a default one by id."""
    reg = registry(
        dspace_extra={
            "instance_of": "dspace",
            "base_url": "https://repo.example.org/server/api/",
            "title": "Extra repository",
        },
        dspace_penn={
            "instance_of": "dspace",
            "base_url": "https://scholarship.example.edu/server/api",
            "title": "Penn, moved",
        },
    )
    extra = reg.get("dspace_extra")
    assert extra is not None and extra.spec.hosts == frozenset({"repo.example.org"})
    assert extra.spec.title == "Extra repository"
    penn = reg.get("dspace_penn")
    assert penn is not None and penn.spec.hosts == frozenset({"scholarship.example.edu"})
    assert len([s for s in reg.all() if s.spec.instance_of == "dspace"]) == 5


async def test_a_port_and_an_upper_case_host_are_accepted_and_normalized(
    harness_for: Any, fixtures_of: Any
) -> None:
    """@spec SRC-21: Any https base URL without credentials, query or fragment is valid; the
    host is lowercased for the host policy and a port is kept for the requests."""
    reg = registry(
        dspace_port={
            "instance_of": "dspace",
            "base_url": "HTTPS://Repo.Example.ORG:8443/server/api/",
            "title": "Port and case",
        }
    )
    source = reg.get("dspace_port")
    assert source is not None and reg.view("dspace_port")[0].state == "ok"
    assert source.spec.hosts == frozenset({"repo.example.org"})
    assert isinstance(source.instance, dspace.DSpaceInstance)
    assert source.instance.base_url == "https://repo.example.org:8443/server/api"
    harness = harness_for(source)
    harness.serve(fixtures_of(source)["search_empty"])
    await harness.adapter.search(SearchRequest(query="x"))
    url = harness.requests[0].url
    assert (url.host, url.port, url.path) == (
        "repo.example.org",
        8443,
        "/server/api/discover/search/objects",
    )


def test_kind_without_instances_is_listed_once_unconfigured() -> None:
    """@spec SRC-21: With every DSpace entry removed, the kind is listed once, unconfigured,
    with the fix that adds an instance (LLD-sources-v3 2.3)."""

    def no_context(spec: Any) -> Any:
        raise AssertionError("never built")

    settings = OfflineSettings()
    settings.sources = {k: v for k, v in settings.sources.items() if not k.startswith("dspace_")}
    reg = SourceRegistry(
        settings,
        no_context,
        has_credential=lambda name: True,
        modules=[MODULE],
    )
    assert [s.spec.id for s in reg.all()] == ["dspace"]
    view = reg.view("dspace")[0]
    assert view.state == "unconfigured"
    assert view.fix_hint == 'Add or complete `sources.<name>` (`instance_of = "dspace"`)'


def test_instance_spec_rejects_a_foreign_settings_model() -> None:
    """@spec SRC-21: ``instance_spec`` only accepts the kind's own ``INSTANCE_MODEL``."""
    with pytest.raises(ValueError, match="DSpaceInstance"):
        dspace.instance_spec(dspace.SPEC, "dspace_x", OfflineSettings())
