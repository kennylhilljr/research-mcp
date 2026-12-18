"""The HAL adapter: the HAL search API (Solr, JSON) over https, no credential
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 11: "French OA archive"). Search
and get both use ``/search/``, so ``get_ok`` has the same shape as ``search_ok``: a DOI is
looked up with ``doiId_s`` and a HAL page url with ``halId_s``. A record carries its DOI,
when HAL has one, and its HAL page (``https://hal.science/<halId>``) as a ``url`` identifier;
a deposited main file is its full-text location.
"""

from __future__ import annotations

import contextlib
import functools
import re
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal
from urllib.parse import urlsplit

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

_HOST = "api.archives-ouvertes.fr"
_SEARCH_URL = f"https://{_HOST}/search/"
_LANDING_URL = "https://hal.science/"
# HAL serves its pages from hal.science, its portals' subdomains and the older host.
_PAGE_HOSTS = ("hal.science", "hal.archives-ouvertes.fr")
_HAL_ID = re.compile(r"^/([a-z][a-z0-9]*-\d+)(?:v\d+)?(?:/|$)")
_FIELDS = ",".join(
    (
        "halId_s",
        "title_s",
        "authFullName_s",
        "authLastName_s",
        "producedDate_s",
        "producedDateY_i",
        "abstract_s",
        "doiId_s",
        "uri_s",
        "docType_s",
        "fileMain_s",
        "journalTitle_s",
        "openAccess_bool",
        "licence_s",
    )
)
_DOC_TYPES = {
    "ART": "article",
    "COMM": "conference-paper",
    "OUV": "book",
    "COUV": "book-chapter",
    "THESE": "thesis",
    "HDR": "thesis",
    "REPORT": "report",
    "UNDEFINED": "preprint",
    "POSTER": "poster",
}
# A published, open HAL deposit [assumption].
_PROBE_HAL_ID = "hal-05119693"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="hal",
        title="HAL",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"doi", "url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # HAL publishes no fixed caller number; a conservative rate [assumption].
        rate=RateSpec(rps=2, burst=5, concurrency=2),
        max_page_size=100,
        docs_url="https://api.archives-ouvertes.fr/docs/search",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _phrase(value: str) -> str:
    """A value as a Solr phrase: quotes and backslashes escaped."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _hal_id_from_url(value: str) -> str | None:
    url = urlsplit(value)
    host = url.hostname or ""
    if not any(host == page or host.endswith("." + page) for page in _PAGE_HOSTS):
        return None
    match = _HAL_ID.match(url.path)
    return match.group(1) if match else None


def _lookup_query(ident: Identifier) -> str | None:
    """The Solr query that finds one deposit, or None for a url that is not a HAL page."""
    if ident.scheme == "url":
        hal_id = _hal_id_from_url(ident.value)
        return None if hal_id is None else f"halId_s:{_phrase(hal_id)}"
    return f"doiId_s:{_phrase(ident.value)}"


def _first(value: Any) -> Any:
    """Solr returns multivalued fields as lists; the first value, or the value itself."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _published(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _authors(doc: Any) -> list[Author]:
    names = doc.get("authFullName_s") or []
    families = doc.get("authLastName_s") or []
    if len(families) != len(names):
        families = [None] * len(names)
    return [
        Author(name=str(name), family=family)
        for name, family in zip(names, families, strict=True)
        if name
    ]


def _oa_locations(doc: Any, landing: str, source_id: str) -> list[OaLocation]:
    licence = doc.get("licence_s")
    locations: list[OaLocation] = []
    main_file = doc.get("fileMain_s")
    if main_file and str(main_file).startswith("https://"):
        locations.append(
            OaLocation(url=str(main_file), source=source_id, kind="pdf", license=licence)
        )
    if doc.get("openAccess_bool") or locations:
        locations.append(OaLocation(url=landing, source=source_id, kind="landing", license=licence))
    return locations


def _work_record(doc: Any, source_id: str, retrieved_at: Any) -> WorkRecord:
    hal_id = str(doc["halId_s"])
    if not hal_id:
        raise ValueError("hal record has no halId")
    title = _first(doc.get("title_s"))
    if not title:
        raise ValueError("hal record has no title")
    landing = normalize_url(_LANDING_URL + hal_id)
    ids = [Identifier("url", landing)]
    doi_raw = doc.get("doiId_s")
    if doi_raw:
        with contextlib.suppress(IdentifierError):
            ids.insert(0, Identifier("doi", normalize_doi(str(doi_raw))))
    published = _published(doc.get("producedDate_s"))
    year = doc.get("producedDateY_i")
    abstract = _first(doc.get("abstract_s"))
    doc_type = str(doc.get("docType_s") or "")
    return WorkRecord(
        ids=ids,
        title=" ".join(str(title).split()),
        authors=_authors(doc),
        year=int(year) if year else (published.year if published else None),
        published_at=published,
        venue=doc.get("journalTitle_s"),
        work_type=_DOC_TYPES.get(doc_type, doc_type.lower() or "other"),
        abstract=" ".join(str(abstract).split()) if abstract else None,
        oa_locations=_oa_locations(doc, landing, source_id),
        extra={"hal_id": hal_id, "doc_type": doc_type or None},
        provenance=Provenance(
            source=source_id,
            upstream_id=hal_id,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class HalAdapter:
    """Translates the HAL search API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _search(self, params: dict[str, str]) -> Any:
        return await self.ctx.http.get_json(
            _SEARCH_URL, source=self.spec.id, params={**params, "wt": "json", "fl": _FIELDS}
        )

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        start = int(req.cursor) if req.cursor else 0
        if start < 0:
            raise ValueError("hal cursor is a record offset from 0")
        params = {"q": req.query, "start": str(start), "rows": str(limit)}
        filters = req.filters
        if filters.year_from is not None or filters.year_to is not None:
            low = "*" if filters.year_from is None else str(filters.year_from)
            high = "*" if filters.year_to is None else str(filters.year_to)
            params["fq"] = f"producedDateY_i:[{low} TO {high}]"
        data = await self._search(params)
        response = data["response"]
        total = response.get("numFound")
        now = self.ctx.clock.now()
        records = [_work_record(doc, self.spec.id, now) for doc in response["docs"]]
        next_start = start + limit
        more = total is not None and next_start < int(total)
        return SearchPage(
            records=records,
            total=None if total is None else int(total),
            next_cursor=str(next_start) if more and records else None,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        query = _lookup_query(ident)
        if query is None:
            return None
        data = await self._search({"q": query, "rows": "1"})
        docs = data["response"]["docs"]
        if not docs:
            return None
        return _work_record(docs[0], self.spec.id, self.ctx.clock.now())

    # @spec SRC-20
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        """The deposited main file first, then the HAL page."""
        ordered = sorted(work.oa_locations, key=lambda loc: loc.kind != "pdf")
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(ordered)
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
            data = await self._search({"q": f"halId_s:{_PROBE_HAL_ID}", "rows": "1"})
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            docs = data["response"]["docs"]
            shape_ok = bool(docs) and bool(docs[0].get("halId_s")) and bool(docs[0].get("title_s"))
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = HalAdapter
