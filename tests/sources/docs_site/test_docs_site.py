"""Tests for the docs-site adapter (LLD-sources-v3 3.3, 5.11; PRD-sources-v5 SRC-20, SRC-23).

The generic conformance checks run for the six default instances in
``tests/sources/test_conformance.py::test_conformance_passes[docs_site_*]``. This file runs
them for the unconfigured kind entry and an owner-configured instance, and covers what
SRC-23 adds on top: a URL outside the allowlist is never requested, ``robots.txt`` is read
before any page, and a redirect that leaves the allowlist is refused. Every request goes to
an ``httpx.MockTransport`` or a fake ``HttpPort``; nothing reaches the network.
"""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier
from research_mcp.core.models import TextResponse
from research_mcp.settings import Settings, SourceSettings
from research_mcp.sources import docs_site
from research_mcp.sources.base import Capability, SourceContext
from research_mcp.sources.registry import RegisteredSource, SourceRegistry
from research_mcp.testing.clock import FakeClock

NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures"
MODULE = "research_mcp.sources.docs_site"
DEFAULT_INSTANCES = {
    "docs_site_keycloak": "www.keycloak.org",
    "docs_site_ory": "www.ory.sh",
    "docs_site_opa": "www.openpolicyagent.org",
    "docs_site_vault": "developer.hashicorp.com",
    "docs_site_syncope": "syncope.apache.org",
    "docs_site_freeipa": "www.freeipa.org",
}
OWNER_SITE = {
    "instance_of": "docs_site",
    "title": "Owner handbook",
    "allowed_hosts": ["handbook.example.org"],
    "path_prefixes": ["/guide/"],
    "seed_urls": ["https://handbook.example.org/guide/index.html"],
    "follow_links": True,
}
PAGE = (FIXTURES / "get_ok.html").read_text(encoding="utf-8")


class OfflineSettings(Settings):
    """Settings from keyword arguments only: no config file, no environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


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


def configured(instance_id: str = "docs_site_handbook", **overrides: Any) -> RegisteredSource:
    source = registry(**{instance_id: {**OWNER_SITE, **overrides}}).get(instance_id)
    assert source is not None
    return source


def load_conformance() -> ModuleType:
    """``tests/sources/test_conformance.py`` as a plain module, so its tests are not collected."""
    path = Path(__file__).parent.parent / "test_conformance.py"
    spec = importlib.util.spec_from_file_location("docs_site_conformance_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Body(httpx.AsyncByteStream):
    """A body that arrives unread, as from a network transport."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content

    async def aclose(self) -> None:
        return None


def reply(status: int, text: str = "", content_type: str = "text/html") -> httpx.Response:
    return httpx.Response(
        status, headers={"content-type": content_type}, stream=Body(text.encode())
    )


def page(request: httpx.Request, robots: str = "") -> httpx.Response:
    """A site whose ``robots.txt`` is ``robots`` and whose every other path is the page."""
    if request.url.path == "/robots.txt":
        return reply(200, robots, "text/plain")
    return reply(200, PAGE)


# Spec and instances


def test_kind_spec_is_a_get_only_vendor_docs_source() -> None:
    """@spec SRC-20: In M1 the kind declares only ``get`` (no search, no crawl), by URL,
    without a credential."""
    spec = docs_site.SPEC
    assert spec.id == "docs_site"
    assert spec.group == "vendor_docs"
    assert spec.capabilities == frozenset({Capability.GET})
    assert spec.id_schemes == frozenset({"url"})
    assert spec.auth is None
    assert spec.rate.concurrency == 1


def test_default_instances_are_registered_with_their_allowed_hosts() -> None:
    """@spec SRC-20: The six ``defaults.toml`` instances validate and each may call only its
    allowed host; the kind entry is then not listed."""
    reg = registry()
    for instance_id, host in DEFAULT_INSTANCES.items():
        source = reg.get(instance_id)
        assert source is not None, instance_id
        assert source.spec.instance_of == "docs_site"
        assert source.spec.hosts == frozenset({host})
        assert isinstance(source.instance, docs_site.DocsSiteInstance)
        assert reg.view(instance_id)[0].state != "unconfigured"
    assert reg.get("docs_site") is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"allowed_hosts": ["handbook.example.org/guide"]},
        {"allowed_hosts": []},
        {"path_prefixes": ["guide/"]},
        {"path_prefixes": ["/guide/../admin"]},
        {"seed_urls": ["https://handbook.example.org/admin/"]},
        {"seed_urls": ["https://handbook.example.org.evil.example/guide/"]},
        {"seed_urls": [], "sitemap": None},
        {"sitemap": "https://handbook.example.org/sitemap.xml"},
        {"seed_urls": [], "sitemap": "http://handbook.example.org/sitemap.xml"},
        {"seed_urls": [], "sitemap": "https://evil.example/sitemap.xml"},
        {"unknown": 1},
    ],
)
def test_invalid_instance_settings_are_unconfigured(overrides: dict[str, Any]) -> None:
    """An instance whose allowlist, seeds or sitemap fail validation is listed
    ``unconfigured`` and never called (LLD-sources-v3 5.2 row 5)."""
    source = configured(**overrides)
    assert source.instance is None
    view = registry(docs_site_handbook={**OWNER_SITE, **overrides}).view("docs_site_handbook")
    assert view[0].state == "unconfigured"


# Conformance


async def test_conformance_passes_for_a_configured_instance(
    harness_for: Any, fixtures_of: Any, counting_stream: Any
) -> None:
    """@spec SRC-20: An owner-configured ``docs_site_<name>`` instance passes the suite."""
    source = configured()
    assert source.spec.title == "Owner handbook"
    assert source.spec.hosts == frozenset({"handbook.example.org"})
    await load_conformance().run_conformance(source, harness_for, fixtures_of, counting_stream)


async def test_conformance_passes_for_the_unconfigured_kind_entry(
    harness_for: Any, fixtures_of: Any, counting_stream: Any
) -> None:
    """@spec SRC-20: The kind entry, listed when no instance exists, passes on its
    placeholder host."""
    source = RegisteredSource(docs_site.SPEC, docs_site.DocsSiteAdapter, SourceSettings(), None)
    await load_conformance().run_conformance(source, harness_for, fixtures_of, counting_stream)


# SRC-23 through the shared HTTP client


@pytest.mark.parametrize(
    "url",
    [
        "http://handbook.example.org/guide/a",
        "https://handbook.example.org:8443/guide/a",
        "https://handbook.example.org/guide/../admin",
        "https://handbook.example.org/%2e%2e/admin",
        "https://handbook.example.org/guidex/",
        "https://handbook.example.org/admin?next=/guide/",
    ],
)
async def test_url_on_its_host_outside_the_allowlist_is_refused_unfetched(
    url: str, harness_for: Any
) -> None:
    """@spec SRC-23: A URL on the instance's host that fails the scheme, port or path rules
    is refused with ``blocked_by_policy`` and nothing is requested, not even ``robots.txt``."""
    harness = harness_for(configured())
    harness.respond = page
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(Identifier("url", url))
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert caught.value.detail == "allowlist"
    assert harness.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://handbook.example.org.evil.example/guide/",
        "https://evil.example/?next=handbook.example.org/guide/",
        "https://evil.example/handbook.example.org/guide/",
        "https://handbook.example.org@evil.example/guide/",
        "https://example.org/guide/",
    ],
)
async def test_url_on_another_host_is_refused_unfetched(url: str, harness_for: Any) -> None:
    """@spec SRC-23: Substring and userinfo tricks parse to another host, which is outside the
    allowlist: ``blocked_by_policy`` and nothing is requested."""
    harness = harness_for(configured())
    harness.respond = page
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(Identifier("url", url))
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert caught.value.detail == "allowlist"
    assert harness.requests == []


async def test_robots_txt_is_read_before_the_page(harness_for: Any) -> None:
    """@spec SRC-23: ``robots.txt`` is fetched from the instance's host before any page, once."""
    harness = harness_for(configured())
    harness.respond = page
    first = await harness.adapter.get(Identifier("url", "https://handbook.example.org/guide/a"))
    second = await harness.adapter.get(Identifier("url", "https://handbook.example.org/guide/b"))
    assert first is not None and second is not None
    assert [str(r.url) for r in harness.requests] == [
        "https://handbook.example.org/robots.txt",
        "https://handbook.example.org/guide/a",
        "https://handbook.example.org/guide/b",
    ]
    assert first.title == "Server Administration Guide & Reference"
    assert first.work_type == "webpage"
    assert first.ids == [Identifier("url", "https://handbook.example.org/guide/a")]
    assert first.abstract == "How to configure realms, clients and users in the identity server."


async def test_robots_txt_disallow_refuses_the_page(harness_for: Any) -> None:
    """@spec SRC-23: A page ``robots.txt`` disallows for ``research-mcp`` is not fetched."""
    harness = harness_for(configured())
    rules = "User-agent: research-mcp\nDisallow: /guide/private/\n"
    harness.respond = lambda request: page(request, rules)
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(Identifier("url", "https://handbook.example.org/guide/private/x"))
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert caught.value.detail == "robots"
    assert [r.url.path for r in harness.requests] == ["/robots.txt"]
    allowed = await harness.adapter.get(Identifier("url", "https://handbook.example.org/guide/a"))
    assert allowed is not None


async def test_robots_txt_sees_the_normalized_path(harness_for: Any) -> None:
    """@spec SRC-23: Dot segments cannot route around a ``robots.txt`` rule: the path is
    normalized before both the rule check and the request."""
    harness = harness_for(configured())
    rules = "User-agent: *\nDisallow: /guide/private/\n"
    harness.respond = lambda request: page(request, rules)
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(
            Identifier("url", "https://handbook.example.org/guide/x/../private/y")
        )
    assert caught.value.detail == "robots"
    assert [r.url.path for r in harness.requests] == ["/robots.txt"]


async def test_unreachable_robots_txt_blocks_the_site_until_refresh(harness_for: Any) -> None:
    """@spec SRC-23: When ``robots.txt`` gives a 5xx, the call fails without fetching the
    page, and later calls are refused without asking again until the rules expire."""
    harness = harness_for(configured())

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return reply(503)
        return reply(200, PAGE)

    harness.respond = respond
    url = Identifier("url", "https://handbook.example.org/guide/a")
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(url)
    assert caught.value.code is ErrorCode.UPSTREAM_ERROR
    asked = len(harness.requests)
    with pytest.raises(HttpError) as caught:
        await harness.adapter.get(url)
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert caught.value.detail == "robots"
    assert len(harness.requests) == asked
    assert {r.url.path for r in harness.requests} == {"/robots.txt"}


async def test_missing_page_is_none(harness_for: Any) -> None:
    harness = harness_for(configured())

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return reply(404)
        return reply(404, "gone")

    harness.respond = respond
    assert await harness.adapter.get(Identifier("url", "https://handbook.example.org/guide/a")) is (
        None
    )


async def test_other_schemes_are_not_this_source(harness_for: Any) -> None:
    harness = harness_for(configured())
    assert await harness.adapter.get(Identifier("doi", "10.5555/1")) is None
    assert harness.requests == []


# SRC-23: a redirect that leaves the allowlist


class RedirectingHttp:
    """An ``HttpPort`` that answers every page from ``final`` and ``robots.txt`` empty."""

    def __init__(self, final: str) -> None:
        self.final = final
        self.urls: list[str] = []

    async def get_text(self, url: str, **kwargs: Any) -> TextResponse:
        self.urls.append(url)
        if url.endswith("/robots.txt"):
            return TextResponse(url=url, status=200, content_type="text/plain", text="")
        return TextResponse(url=self.final, status=200, content_type="text/html", text=PAGE)


@pytest.mark.parametrize(
    "final",
    [
        "https://handbook.example.org/admin/",
        "https://evil.example/guide/a",
        "http://handbook.example.org/guide/a",
    ],
)
async def test_redirect_outside_the_allowlist_is_refused(final: str) -> None:
    """@spec SRC-23: If the client followed a redirect to a URL outside the allowlist, the
    body is discarded and the call raises ``blocked_by_policy``."""
    source = configured()
    http = RedirectingHttp(final)
    ctx = SourceContext(
        http=http,  # type: ignore[arg-type]
        mcp=None,
        settings=source.settings,
        clock=FakeClock(NOW),
        contact_email=None,
    )
    adapter = docs_site.DocsSiteAdapter(source.spec, ctx)
    with pytest.raises(HttpError) as caught:
        await adapter.get(Identifier("url", "https://handbook.example.org/guide/a"))
    assert caught.value.code is ErrorCode.BLOCKED_BY_POLICY
    assert caught.value.detail == "allowlist"


async def test_redirect_inside_the_allowlist_maps_the_final_url() -> None:
    source = configured()
    http = RedirectingHttp("https://handbook.example.org/guide/b")
    ctx = SourceContext(
        http=http,  # type: ignore[arg-type]
        mcp=None,
        settings=source.settings,
        clock=FakeClock(NOW),
        contact_email=None,
    )
    adapter = docs_site.DocsSiteAdapter(source.spec, ctx)
    record = await adapter.get(Identifier("url", "https://handbook.example.org/guide/a"))
    assert record is not None
    assert record.ids == [Identifier("url", "https://handbook.example.org/guide/b")]


# Page mapping


@pytest.mark.parametrize(
    ("html", "title", "description"),
    [
        ("<!doctype html><title> A  &amp;\n B </title>", "A & B", None),
        ("<html><body><h1>Heading <b>one</b></h1><h1>two</h1></body></html>", "Heading one", None),
        (
            '<html><head><meta name="Description" content=" d "><title>T</title></head></html>',
            "T",
            "d",
        ),
    ],
)
def test_parse_page(html: str, title: str, description: str | None) -> None:
    assert docs_site.parse_page(html) == (title, description)


@pytest.mark.parametrize(
    "text",
    ["", "{}", "<title>no html tag</title>", "<html><body>no title</body></html>"],
)
def test_parse_page_rejects_non_pages(text: str) -> None:
    with pytest.raises(ValueError):
        docs_site.parse_page(text)
