"""The docs-site adapter: owner-configured documentation sites, ``docs_site_<name>``.

LLD-sources-v3 3.3, 5.1 (catalog row 34) and 5.11. An instance kind (2.3): each
``sources.docs_site_<name>`` entry with ``instance_of = "docs_site"`` names the hosts and
path prefixes the instance may fetch, and either a sitemap or seed pages. M1 delivers
``get`` only, with the allowlist and ``robots.txt``; ``search`` over crawled pages and the
crawl jobs land in M2 (SPEC-v5 section 14; owner decision, 2026-10-22).

``get`` takes a ``url`` identifier. A URL on another host is not this instance's and gives
None, so a lookup that reaches every instance asks only the right one. A URL on one of its
hosts that fails the rest of the allowlist (scheme, port, userinfo, path) or that
``robots.txt`` disallows is refused with ``blocked_by_policy`` and never fetched (SRC-23).
"""

from __future__ import annotations

import dataclasses
import functools
from html.parser import HTMLParser
from typing import Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import ProbeResult, Provenance, TextResponse, WorkRecord
from research_mcp.core.specs import ProbeSpec, RateSpec
from research_mcp.settings import SourceSettings
from research_mcp.sources.base import (
    HOST_PATTERN,
    Capability,
    SourceContext,
    SourceSpec,
    translate_errors,
)
from research_mcp.sources.docs_allowlist import DocsSiteAllowlist, normalize_host
from research_mcp.sources.robots import RobotsCache

ADAPTER_VERSION = "1"

_INSTANCE_PREFIX = "docs_site_"
# The kind entry is listed once, unconfigured, until an instance exists, and is never
# called (2.3; SRC-INV-1). It still needs a host, so it gets a reserved name that cannot
# resolve (RFC 2606) [assumption].
_KIND_HOST = "docs-site.invalid"
_MAX_TITLE = 500
_MAX_ABSTRACT = 2000


class DocsSiteInstance(BaseModel):
    """One ``sources.docs_site_<name>`` entry (LLD-sources-v3 3.3)."""

    model_config = ConfigDict(strict=True, extra="forbid", defer_build=True)

    title: str | None = Field(default=None, min_length=1, max_length=120)
    allowed_hosts: list[str] = Field(min_length=1, max_length=20)
    path_prefixes: list[str] = Field(min_length=1, max_length=50)
    sitemap: str | None = None
    seed_urls: list[str] = Field(default_factory=list, max_length=100)
    follow_links: bool = False

    @model_validator(mode="after")
    def _check(self) -> Self:
        hosts = [normalize_host(h) for h in self.allowed_hosts]
        if any(h is None or not HOST_PATTERN.fullmatch(h) for h in hosts):
            raise ValueError("allowed_hosts must be bare host names")
        allowlist = self.allowlist()
        if (self.sitemap is None) == (not self.seed_urls):
            raise ValueError("give either sitemap or seed_urls")
        if any(not allowlist.allows(url) for url in self.seed_urls):
            raise ValueError("every seed URL must pass the allowlist")
        if self.sitemap is not None:
            # A sitemap usually sits at the site root, outside the path prefixes; it must
            # still be https on an allowed host.
            parts = urlsplit(self.sitemap)
            if parts.scheme != "https" or normalize_host(parts.hostname or "") not in (
                allowlist.allowed_hosts
            ):
                raise ValueError("sitemap must be an https URL on an allowed host")
        return self

    def allowlist(self) -> DocsSiteAllowlist:
        return DocsSiteAllowlist(frozenset(self.allowed_hosts), tuple(self.path_prefixes))

    def hosts(self) -> frozenset[str]:
        return self.allowlist().allowed_hosts


INSTANCE_MODEL = DocsSiteInstance


@functools.cache
def _kind_site() -> DocsSiteInstance:
    return DocsSiteInstance(
        allowed_hosts=[_KIND_HOST], path_prefixes=["/"], seed_urls=[f"https://{_KIND_HOST}/"]
    )


@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import (PLAT-3).
    return SourceSpec(
        id="docs_site",
        title="Docs site",
        group="vendor_docs",
        capabilities=frozenset({Capability.GET}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_KIND_HOST}),
        auth=None,
        # Documentation sites publish no API limits; one polite request a second, one at a
        # time, per site [assumption].
        rate=RateSpec(rps=1, burst=1, concurrency=1),
        timeout_s=10.0,
        max_page_size=1,
        max_bytes=5_000_000,
        probe=ProbeSpec(86400, "free", "GET robots.txt and the first seed page"),
        docs_url="https://www.rfc-editor.org/rfc/rfc9309",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def instance_spec(base: SourceSpec, instance_id: str, cfg: BaseModel) -> SourceSpec:
    """The spec of one site: its own id, title and hosts (its ``allowed_hosts``)."""
    if not isinstance(cfg, DocsSiteInstance):
        raise ValueError("docs_site instance settings are not a DocsSiteInstance")
    if not instance_id.startswith(_INSTANCE_PREFIX):
        raise ValueError("a docs_site instance is named docs_site_<name>")
    hosts = cfg.hosts()
    return dataclasses.replace(
        base,
        id=instance_id,
        title=cfg.title or f"Docs site: {min(hosts)}",
        hosts=hosts,
        instance_of=base.id,
    )


def _site(settings: SourceSettings) -> DocsSiteInstance:
    fields = {k: v for k, v in (settings.model_extra or {}).items() if k != "instance_of"}
    if not fields:
        return _kind_site()
    try:
        return DocsSiteInstance.model_validate(fields)
    except ValueError:
        # The registry lists an invalid entry unconfigured and never calls it (5.2 row 5).
        return _kind_site()


class _PageParser(HTMLParser):
    """Collects the ``<title>``, the first ``<h1>`` and the meta description of a page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html = False
        self.title: list[str] = []
        self.h1: list[str] = []
        self.description: str | None = None
        self._in: str | None = None
        self._h1_done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "html":
            self.html = True
        elif tag == "title" and not self.title:
            self._in = "title"
        elif tag == "h1" and not self._h1_done:
            self._in = "h1"
        elif tag == "meta" and self.description is None:
            values = {k.lower(): v for k, v in attrs if v is not None}
            if values.get("name", "").lower() == "description" and values.get("content"):
                self.description = values["content"]

    def handle_endtag(self, tag: str) -> None:
        if tag == self._in:
            if tag == "h1":
                self._h1_done = True
            self._in = None

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype html"):
            self.html = True

    def handle_data(self, data: str) -> None:
        if self._in == "title":
            self.title.append(data)
        elif self._in == "h1":
            self.h1.append(data)


def _clean(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def parse_page(text: str) -> tuple[str, str | None]:
    """The title and the description of an HTML page; ``ValueError`` if it is not one."""
    parser = _PageParser()
    parser.feed(text)
    parser.close()
    title = _clean("".join(parser.title), _MAX_TITLE) or _clean("".join(parser.h1), _MAX_TITLE)
    if not parser.html or not title:
        raise ValueError("not an HTML page with a title")
    description = _clean(parser.description or "", _MAX_ABSTRACT) or None
    return title, description


# @spec SRC-20
class DocsSiteAdapter:
    """Fetches one page of an allowlisted docs site; it never sleeps, retries or writes."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx
        self._site = _site(ctx.settings)
        self._allowlist = self._site.allowlist()
        self._robots = RobotsCache(ctx.http, ctx.clock, spec.id)

    def sample_ident(self) -> Identifier:
        """A URL this instance serves: its first seed page, else its first path prefix.

        The conformance suite calls ``get`` with it instead of its fixed identifier.
        """
        if self._site.seed_urls:
            url = self._site.seed_urls[0]
        else:
            url = f"https://{min(self._allowlist.allowed_hosts)}{self._site.path_prefixes[0]}"
        return Identifier("url", url)

    async def _fetch(self, url: str) -> TextResponse:
        """``url`` after the allowlist and ``robots.txt``, re-checked after any redirect."""
        target = self._allowlist.canonical(url)
        if target is None:
            raise HttpError(ErrorCode.BLOCKED_BY_POLICY, detail="allowlist")
        if not await self._robots.allowed(target):
            raise HttpError(ErrorCode.BLOCKED_BY_POLICY, detail="robots")
        reply = await self.ctx.http.get_text(target, source=self.spec.id)
        if not self._allowlist.allows(reply.url):
            # A redirect left the allowlist: the body is discarded (5.11).
            raise HttpError(ErrorCode.BLOCKED_BY_POLICY, detail="allowlist")
        return reply

    # @spec SRC-23
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        if ident.scheme != "url":
            return None
        host = normalize_host(urlsplit(ident.value).hostname or "")
        if host not in self._allowlist.allowed_hosts:
            return None
        try:
            reply = await self._fetch(ident.value)
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise
        title, description = parse_page(reply.text)
        url = normalize_url(reply.url)
        return WorkRecord(
            ids=[Identifier("url", url)],
            title=title,
            work_type="webpage",
            venue=self.spec.title,
            abstract=description,
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=url,
                adapter_version=ADAPTER_VERSION,
                retrieved_at=self.ctx.clock.now(),
            ),
        )

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            reply = await self._fetch(self.sample_ident().value)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = int((self.ctx.clock.now() - started).total_seconds() * 1000)
        try:
            parse_page(reply.text)
        except ValueError:
            return ProbeResult(ok=True, latency_ms=elapsed, shape_ok=False)
        return ProbeResult(ok=True, latency_ms=elapsed, shape_ok=True)


ADAPTER = DocsSiteAdapter
