"""The CORE adapter: the CORE API v3 over https with a required API key (LLD-sources-v3
5.1; PRD-sources-v5 SRC-20, catalog row 6; source id ``core``).

The key goes in the ``Authorization: Bearer`` header and only to ``https://api.core.ac.uk``
(SRC-INV-6; SEC-8): the HTTP client attaches it per the spec's origins, so a download link
on another host never carries it. A record carries its CORE work id as a ``core``
identifier and its DOI when CORE reports one; ``downloadUrl`` is its full-text location.
``get`` takes a CORE id through ``works/<id>`` and a DOI through a one-result search.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_core, normalize_doi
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
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "api.core.ac.uk"
# The trailing slash is part of the path: without it CORE answers 301, and the shared HTTP
# client does not follow redirects.
_SEARCH_URL = f"https://{_HOST}/v3/search/works/"
_WORKS_URL = f"https://{_HOST}/v3/works"
_PROBE_DOI = "10.7717/peerj.4375"

# CORE's ``documentType`` in the ``search`` tool's work-type vocabulary.
_TYPES = {"research": "article", "thesis": "thesis", "book": "book", "report": "report"}


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="core",
        title="CORE",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"core", "doi"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("CORE_API_KEY",),
            required=True,
            placement="bearer",
            param="Authorization",
            origins=(f"https://{_HOST}",),
            signup_url="https://core.ac.uk/services/api#form",
        ),
        # CORE meters a registered key in tokens per minute and per day, one token for a
        # single search or lookup; one call every 6 s stays under the free tier's 10 a
        # minute [assumption].
        rate=RateSpec(rps=1 / 6, burst=1, concurrency=1),
        max_page_size=100,
        timeout_s=15.0,
        docs_url="https://api.core.ac.uk/docs/v3",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _published_at(raw: Any) -> date | None:
    if not raw:
        return None
    # CORE sends a timestamp such as "2018-02-13T00:00:00"; the date is the first 10 chars.
    return date.fromisoformat(str(raw)[:10])


def _work_type(data: Any) -> str:
    return _TYPES.get(str(data.get("documentType") or "").lower(), "article")


def _oa_locations(data: Any) -> list[OaLocation]:
    url = data.get("downloadUrl")
    if not url:
        return []
    return [OaLocation(url=url, source="core", kind="pdf")]


def _work_record(data: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    core_id = normalize_core(str(data["id"]))
    ids = [Identifier("core", core_id)]
    if data.get("doi"):
        ids.append(Identifier("doi", normalize_doi(data["doi"])))
    title = data.get("title")
    if not title:
        raise ValueError("core work has no title")
    published_at = _published_at(data.get("publishedDate"))
    year = data.get("yearPublished") or (published_at.year if published_at else None)
    journals = data.get("journals") or []
    venue = next((j.get("title") for j in journals if j.get("title")), None)
    return WorkRecord(
        ids=ids,
        title=" ".join(str(title).split()),
        authors=[Author(name=a.get("name") or "") for a in data.get("authors") or []],
        year=year,
        published_at=published_at,
        venue=venue or data.get("publisher") or None,
        work_type=_work_type(data),
        abstract=data.get("abstract"),
        oa_locations=_oa_locations(data),
        provenance=Provenance(
            source=source_id,
            upstream_id=core_id,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _doi_query(doi_value: str) -> str:
    # json.dumps quotes and escapes the DOI as one phrase for CORE's query language.
    return f"doi:{json.dumps(doi_value)}"


class CoreAdapter:
    """Translates the CORE API v3; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _search(self, q: str, limit: int, offset: int) -> Any:
        params = {"q": q, "limit": str(limit), "offset": str(offset)}
        return await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        offset = int(req.cursor) if req.cursor else 0
        data = await self._search(req.query, limit, offset)
        total = data.get("totalHits")
        records = [
            _work_record(item, self.spec.id, self.ctx.clock.now())
            for item in data.get("results") or []
        ]
        next_offset = offset + limit
        next_cursor = str(next_offset) if total is not None and next_offset < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        if ident.scheme == "core":
            try:
                data: Any = await self.ctx.http.get_json(
                    f"{_WORKS_URL}/{normalize_core(ident.value)}", source=self.spec.id
                )
            except HttpError as exc:
                if exc.code is ErrorCode.NOT_FOUND:
                    return None
                raise
            return _work_record(data, self.spec.id, self.ctx.clock.now())
        found = await self._search(_doi_query(ident.value), 1, 0)
        results = found["results"]
        if not results:
            return None
        return _work_record(results[0], self.spec.id, self.ctx.clock.now())

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(work.oa_locations)
            if location.source == "core"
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
            data: Any = await self._search(_doi_query(_PROBE_DOI), 1, 0)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            first = data["results"][0]
            shape_ok = bool(first["id"]) and bool(first.get("title"))
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = CoreAdapter
