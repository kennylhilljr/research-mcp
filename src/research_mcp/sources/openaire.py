"""The OpenAIRE adapter: the OpenAIRE Graph API over https, no credential (LLD-sources-v3
5.1; PRD-sources-v5 SRC-20, catalog row 8: "EU aggregator"). Search and get both use the
``researchProducts`` list endpoint, so ``get_ok`` has the same shape as ``search_ok``: a DOI
goes in the ``pid`` filter and an OpenAIRE landing url's ``id`` goes in the ``id`` filter.
A record carries its DOI, when OpenAIRE has one, and its OpenAIRE Explore landing page as a
``url`` identifier, with the OpenAIRE id kept in ``extra``.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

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

_HOST = "api.openaire.eu"
_SEARCH_URL = f"https://{_HOST}/graph/v2/researchProducts"
_LANDING_HOST = "explore.openaire.eu"
_LANDING_PATH = "/search/result"
_LANDING_URL = f"https://{_LANDING_HOST}{_LANDING_PATH}"
# Page-number paging reaches only the first 10,000 results
# (graph.openaire.eu/docs/apis/graph-api/paging); no cursor points past them.
_MAX_RESULTS = 10_000
# A stable, widely indexed DOI (the formative assessment handbook) [assumption].
_PROBE_DOI = "10.4324/9780203874851"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="openaire",
        title="OpenAIRE Graph",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"doi", "url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # OpenAIRE publishes 60 requests an hour for an unauthenticated caller
        # (graph.openaire.eu/docs/apis/terms): one a minute, no burst.
        rate=RateSpec(rps=1 / 60, burst=1, concurrency=1),
        timeout_s=15.0,
        max_page_size=100,
        docs_url="https://graph.openaire.eu/docs/apis/graph-api/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _filter_for(ident: Identifier) -> dict[str, str] | None:
    """The list-endpoint filter for an identifier: ``pid`` for a DOI, ``id`` from an
    OpenAIRE Explore landing url, and None for any other url, which is not looked up (an
    ``id`` parameter on another site names nothing in OpenAIRE)."""
    if ident.scheme != "url":
        return {"pid": ident.value}
    url = urlsplit(ident.value)
    if url.hostname != _LANDING_HOST or url.path.rstrip("/") != _LANDING_PATH:
        return None
    found = parse_qs(url.query).get("id")
    return {"id": found[0]} if found and found[0] else None


def _landing_identifier(openaire_id: str) -> Identifier:
    return Identifier("url", normalize_url(f"{_LANDING_URL}?id={openaire_id}"))


def _doi(item: Any) -> str | None:
    for pid in item.get("pids") or []:
        if str(pid.get("scheme", "")).lower() == "doi" and pid.get("value"):
            try:
                return normalize_doi(str(pid["value"]))
            except IdentifierError:
                continue
    return None


def _published(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _oa_locations(item: Any, source_id: str) -> list[OaLocation]:
    best = (item.get("bestAccessRight") or {}).get("label")
    if str(best or "").upper() not in {"OPEN", "OPEN SOURCE"}:
        return []
    locations: list[OaLocation] = []
    for instance in item.get("instances") or []:
        access = (instance.get("accessRight") or {}).get("label")
        if str(access or "").upper() not in {"OPEN", "OPEN SOURCE"}:
            continue
        for url in instance.get("urls") or []:
            if str(url).startswith("https://") or str(url).startswith("http://"):
                locations.append(
                    OaLocation(
                        url=str(url),
                        source=source_id,
                        kind="landing",
                        license=instance.get("license"),
                    )
                )
    return locations


def _work_record(item: Any, source_id: str, retrieved_at: Any) -> WorkRecord:
    openaire_id = item["id"]
    if not openaire_id:
        raise ValueError("openaire record has no id")
    title = item.get("mainTitle")
    if not title:
        raise ValueError("openaire record has no title")
    ids = [_landing_identifier(str(openaire_id))]
    doi = _doi(item)
    if doi:
        ids.insert(0, Identifier("doi", doi))
    published = _published(item.get("publicationDate"))
    descriptions = item.get("descriptions") or []
    container = item.get("container") or {}
    return WorkRecord(
        ids=ids,
        title=" ".join(str(title).split()),
        authors=[
            Author(name=str(author["fullName"]), family=author.get("surname"))
            for author in sorted(item.get("authors") or [], key=lambda a: a.get("rank") or 0)
            if author.get("fullName")
        ],
        year=published.year if published else None,
        published_at=published,
        venue=container.get("name") or item.get("publisher"),
        work_type=str(item.get("type") or "publication"),
        abstract=str(descriptions[0]) if descriptions else None,
        oa_locations=_oa_locations(item, source_id),
        extra={"openaire_id": str(openaire_id)},
        provenance=Provenance(
            source=source_id,
            upstream_id=str(openaire_id),
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class OpenaireAdapter:
    """Translates the OpenAIRE Graph API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _products(self, params: dict[str, str]) -> Any:
        return await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        page = int(req.cursor) if req.cursor else 1
        if page < 1:
            raise ValueError("openaire cursor is a page number from 1")
        params = {"search": req.query, "page": str(page), "pageSize": str(limit)}
        filters = req.filters
        if filters.year_from is not None:
            params["fromPublicationDate"] = str(filters.year_from)
        if filters.year_to is not None:
            params["toPublicationDate"] = str(filters.year_to)
        if filters.oa_only:
            params["bestOpenAccessRightLabel"] = "OPEN"
        data = await self._products(params)
        total = data["header"].get("numFound")
        now = self.ctx.clock.now()
        records = [_work_record(item, self.spec.id, now) for item in data["results"] or []]
        # A next page only when it lies wholly inside the window: a page reaching past
        # it is refused, so a few results at the window's end may stay out of reach.
        more = total is not None and page * limit < int(total)
        more = more and (page + 1) * limit <= _MAX_RESULTS
        return SearchPage(
            records=records,
            total=None if total is None else int(total),
            next_cursor=str(page + 1) if more and records else None,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        lookup = _filter_for(ident)
        if lookup is None:
            return None
        data = await self._products({**lookup, "pageSize": "1"})
        results = data["results"] or []
        if not results:
            return None
        return _work_record(results[0], self.spec.id, self.ctx.clock.now())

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
            data = await self._products({"pid": _PROBE_DOI, "pageSize": "1"})
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            results = data["results"]
            shape_ok = (
                bool(results) and bool(results[0].get("id")) and bool(results[0].get("mainTitle"))
            )
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = OpenaireAdapter
