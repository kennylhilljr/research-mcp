"""The DOAJ adapter: the Directory of Open Access Journals search API over https, no
credential (LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 9: "OA journals").
Serves ``Capability.SEARCH`` only, over ``/api/search/articles/<query>``, which DOAJ keeps
pointed at its current API version. A record carries its DOI, when the article has one,
and its DOAJ article page as a ``url`` identifier, with the DOAJ id kept in ``extra``.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import Identifier, IdentifierError, normalize_doi, normalize_url
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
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

_HOST = "doaj.org"
_SEARCH_URL = f"https://{_HOST}/api/search/articles/"
_LANDING_URL = f"https://{_HOST}/article/"
# DOAJ answers 400 past the first 1000 results (live API, "You cannot access results
# beyond 1000 records via this API"); no cursor points past them.
_MAX_RESULTS = 1000
# Any broad query returns articles; the probe only checks the response shape [assumption].
_PROBE_QUERY = "open access"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="doaj",
        title="DOAJ",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH}),
        id_schemes=frozenset({"doi", "url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # DOAJ publishes two requests a second on every route, with up to five queued
        # (doaj.org/api/docs, "API FAQs").
        rate=RateSpec(rps=2, burst=5, concurrency=2),
        # DOAJ returns at most 50 articles a page, whatever pageSize asks for.
        max_page_size=50,
        docs_url="https://doaj.org/api/docs",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _search_url(query: str) -> str:
    # The query is a path segment: every reserved character, "/" included, is escaped.
    return _SEARCH_URL + quote(query, safe="")


def _doi(bibjson: Any) -> str | None:
    for ident in bibjson.get("identifier") or []:
        if str(ident.get("type", "")).lower() == "doi" and ident.get("id"):
            try:
                return normalize_doi(str(ident["id"]))
            except IdentifierError:
                continue
    return None


def _year(value: Any) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _oa_locations(bibjson: Any, source_id: str, license_type: str | None) -> list[OaLocation]:
    locations: list[OaLocation] = []
    for link in bibjson.get("link") or []:
        url = str(link.get("url") or "")
        if str(link.get("type", "")).lower() != "fulltext" or not url.startswith("http"):
            continue
        kind: Literal["pdf", "landing"] = (
            "pdf" if str(link.get("content_type", "")).upper() == "PDF" else "landing"
        )
        locations.append(OaLocation(url=url, source=source_id, kind=kind, license=license_type))
    return locations


def _work_record(item: Any, source_id: str, retrieved_at: Any) -> WorkRecord:
    doaj_id = item["id"]
    if not doaj_id:
        raise ValueError("doaj record has no id")
    bibjson = item["bibjson"]
    title = bibjson.get("title")
    if not title:
        raise ValueError("doaj record has no title")
    ids = [Identifier("url", normalize_url(_LANDING_URL + quote(str(doaj_id), safe="")))]
    doi = _doi(bibjson)
    if doi:
        ids.insert(0, Identifier("doi", doi))
    journal = bibjson.get("journal") or {}
    licenses = journal.get("license") or []
    license_type = licenses[0].get("type") if licenses else None
    abstract = bibjson.get("abstract")
    return WorkRecord(
        ids=ids,
        title=" ".join(str(title).split()),
        authors=[
            Author(name=str(author["name"]))
            for author in bibjson.get("author") or []
            if author.get("name")
        ],
        year=_year(bibjson.get("year")),
        venue=journal.get("title"),
        work_type="article",
        abstract=" ".join(str(abstract).split()) if abstract else None,
        oa_locations=_oa_locations(bibjson, source_id, license_type),
        extra={
            "doaj_id": str(doaj_id),
            "keywords": [str(k) for k in bibjson.get("keywords") or []],
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=str(doaj_id),
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class DoajAdapter:
    """Translates the DOAJ article search; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _articles(self, query: str, page: int, limit: int) -> Any:
        return await self.ctx.http.get_json(
            _search_url(query),
            source=self.spec.id,
            params={"page": str(page), "pageSize": str(limit)},
        )

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        page = int(req.cursor) if req.cursor else 1
        if page < 1:
            raise ValueError("doaj cursor is a page number from 1")
        data = await self._articles(req.query, page, limit)
        total = data["total"]
        now = self.ctx.clock.now()
        records = [_work_record(item, self.spec.id, now) for item in data["results"]]
        # A next page only when it lies wholly inside the window: a page reaching past
        # it is refused, so a few results at the window's end may stay out of reach.
        more = total is not None and page * limit < int(total)
        more = more and (page + 1) * limit <= _MAX_RESULTS
        return SearchPage(
            records=records,
            total=None if total is None else int(total),
            next_cursor=str(page + 1) if more and records else None,
        )

    async def get(self, ident: Identifier) -> WorkRecord | None:
        return None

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
            data = await self._articles(_PROBE_QUERY, 1, 1)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            results = data["results"]
            shape_ok = (
                bool(results)
                and bool(results[0].get("id"))
                and bool(results[0]["bibjson"].get("title"))
            )
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = DoajAdapter
