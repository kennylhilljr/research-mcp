"""The Wikipedia adapter: the English Wikipedia Action API (``w/api.php``) over https, no
credential (LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 45: "English Wikipedia
search and summaries; full article text through ``fetch`` and ``read``; descriptive user
agent with the owner contact, as Wikimedia asks"). Serves ``search``, ``get`` and
``fulltext``. ``needs_contact`` is set, so the shared HTTP client always sends the owner
contact in its User-Agent and the source is ``unconfigured`` without one (SRC-FR-24).

A record is an article; its identifier is the article page
(``https://en.wikipedia.org/wiki/<Title>``) as a normalized ``url`` identifier and its
upstream id is the page id. ``search`` maps the search snippet to the abstract; ``get``
maps the plain text lead section. ``fulltext_candidates`` offers the article page as html,
which ``fetch`` and ``read`` turn into the full text.
"""

from __future__ import annotations

import functools
import html
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    CitationPage,
    FulltextCandidate,
    JsonValue,
    OaLocation,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "en.wikipedia.org"
_API_URL = f"https://{_HOST}/w/api.php"
_ARTICLE_URL = f"https://{_HOST}/wiki/"
# Wikipedia's text license; every article carries it.
_LICENSE = "CC BY-SA 4.0"
_PROBE_TITLE = "Library of Congress"
_TAG = re.compile(r"<[^>]*>")
# Characters left as they are in an article path; Wikipedia's own links keep these.
_PATH_SAFE = "/:(),'!*;@$&+=-_.~"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="wikipedia",
        title="Wikipedia (English)",
        group="reference",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # Wikimedia allows an unauthenticated client with a compliant User-Agent 200
        # requests a minute, and its robot policy asks an Action API client for one request
        # at a time: 150 a minute leaves room for retries.
        rate=RateSpec(rps=2.5, burst=3, concurrency=1),
        # The search API serves up to 500 results a page; the search tool asks for at most 25.
        max_page_size=50,
        needs_contact=True,
        docs_url="https://www.mediawiki.org/wiki/API:Main_page",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _object(value: Any) -> dict[str, Any]:
    """``value`` as a JSON object; anything else is a malformed body (``TypeError``)."""
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def article_url(title: str) -> str:
    """The normalized article page for a title, spaces written as underscores."""
    return normalize_url(_ARTICLE_URL + quote(title.replace(" ", "_"), safe=_PATH_SAFE))


def title_from(ident: Identifier) -> str:
    """The article title an identifier names: the path after ``/wiki/`` of an article url,
    the last path segment of another url, or the bare value."""
    value = ident.value.strip()
    if "://" not in value:
        return value.replace("_", " ")
    path = urlsplit(value).path
    if path.startswith("/wiki/"):
        path = path.removeprefix("/wiki/")
    else:
        path = path.rstrip("/").rsplit("/", 1)[-1]
    return unquote(path).replace("_", " ")


def _plain(snippet: Any) -> str | None:
    """A search snippet without its highlight markup."""
    text = " ".join(html.unescape(_TAG.sub("", str(snippet or ""))).split())
    return text or None


def _work_record(
    page: Any, abstract: str | None, source_id: str, retrieved_at: datetime
) -> WorkRecord:
    page = _object(page)
    title = str(page["title"]).strip()
    if not title:
        raise ValueError("a Wikipedia page has no title")
    url = article_url(title)
    pageid = int(page["pageid"])
    description = page.get("description")
    edited = page.get("timestamp") or page.get("touched")
    extra: dict[str, JsonValue] = {
        "pageid": pageid,
        "description": str(description) if description else None,
        # When the article last changed; an article has no publication year.
        "last_edited": str(edited) if edited else None,
    }
    return WorkRecord(
        ids=[Identifier("url", url)],
        title=title,
        authors=[],
        year=None,
        venue="Wikipedia",
        work_type="webpage",
        abstract=abstract,
        oa_locations=[OaLocation(url=url, source=source_id, kind="html", license=_LICENSE)],
        extra=extra,
        provenance=Provenance(
            source=source_id,
            upstream_id=str(pageid),
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _query(data: Any) -> dict[str, Any]:
    """The ``query`` part of an Action API answer; an API error is an upstream error.

    The Action API reports its own errors with HTTP 200 and an ``error`` member; its text
    is not passed on.
    """
    data = _object(data)
    if "error" in data:
        raise HttpError(ErrorCode.UPSTREAM_ERROR, detail="api_error")
    return _object(data["query"])


class WikipediaAdapter:
    """Translates the Wikipedia Action API; it sleeps, retries and reads no secret."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _api(self, params: dict[str, str]) -> Any:
        params = {**params, "action": "query", "format": "json", "formatversion": "2"}
        return await self.ctx.http.get_json(_API_URL, source=self.spec.id, params=params)

    async def _page(self, title: str) -> Any:
        return await self._api(
            {
                "prop": "extracts|info|description",
                "exintro": "1",
                "explaintext": "1",
                "titles": title,
                "redirects": "1",
            }
        )

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        offset = int(req.cursor) if req.cursor else 0
        data = await self._api(
            {
                "list": "search",
                "srsearch": req.query,
                "srnamespace": "0",
                "srlimit": str(limit),
                "sroffset": str(offset),
                "srprop": "snippet|timestamp",
                "srinfo": "totalhits",
            }
        )
        query = _query(data)
        now = self.ctx.clock.now()
        records = [
            _work_record(hit, _plain(_object(hit).get("snippet")), self.spec.id, now)
            for hit in query["search"]
        ]
        total = _object(query.get("searchinfo") or {}).get("totalhits")
        follow = _object(_object(data).get("continue") or {}).get("sroffset")
        next_cursor = str(int(follow)) if records and follow is not None else None
        return SearchPage(
            records=records,
            total=int(total) if total is not None else None,
            next_cursor=next_cursor,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        title = title_from(ident)
        if not title:
            return None
        pages = _query(await self._page(title))["pages"]
        if not pages or _object(pages[0]).get("missing") or _object(pages[0]).get("invalid"):
            return None
        page = pages[0]
        extract = " ".join(str(page.get("extract") or "").split()) or None
        return _work_record(page, extract, self.spec.id, self.ctx.clock.now())

    # @spec SRC-20
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(work.oa_locations)
        ]

    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        return CitationPage(ids=[])

    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        return []

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data = await self._page(_PROBE_TITLE)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            page = data["query"]["pages"][0]
            shape_ok = bool(page["pageid"]) and bool(page["title"])
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = WikipediaAdapter
