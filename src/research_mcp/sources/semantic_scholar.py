"""The Semantic Scholar adapter: the Academic Graph API over https, an optional API key
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 4).

Interactive search uses ``/paper/search``, never ``/paper/search/bulk``, which ignores
``limit`` (PRD-sources-v5 catalog row 4). A record carries its Semantic Scholar paper id as
an ``s2`` identifier, plus its DOI, arXiv id and PubMed id when the API reports them.
``citations`` pages through ``/citations`` (works citing this one) and ``/references``
(works this one cites) with an offset cursor.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import (
    Identifier,
    normalize_arxiv,
    normalize_doi,
    normalize_pmid,
    normalize_s2,
)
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

_HOST = "api.semanticscholar.org"
_PAPER_URL = f"https://{_HOST}/graph/v1/paper"
_FIELDS = (
    "paperId,externalIds,title,abstract,year,venue,publicationDate,authors,"
    "openAccessPdf,publicationTypes"
)
_LINK_FIELDS = "paperId,externalIds"
_PROBE_ID = "DOI:10.7717/peerj.4375"

# The API's own prefixes for an identifier in the paper path.
_PATH_PREFIXES = {"doi": "DOI:", "arxiv": "ARXIV:", "pmid": "PMID:"}

# Semantic Scholar's ``publicationTypes`` in the ``search`` tool's work-type vocabulary.
_TYPES = {
    "journalarticle": "article",
    "review": "article",
    "conference": "article",
    "lettersandcomments": "article",
    "editorial": "article",
    "casereport": "article",
    "clinicaltrial": "article",
    "metaanalysis": "article",
    "study": "article",
    "book": "book",
    "booksection": "book-chapter",
    "dataset": "dataset",
}


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="semantic_scholar",
        title="Semantic Scholar",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.CITATIONS}),
        id_schemes=frozenset({"s2", "doi", "arxiv", "pmid"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("SEMANTIC_SCHOLAR_API_KEY",),
            required=False,
            placement="header",
            param="x-api-key",
            origins=(f"https://{_HOST}",),
            signup_url="https://www.semanticscholar.org/product/api#api-key-form",
        ),
        # A key is granted 1 request per second across all endpoints; keyless callers share
        # one public pool, so the same 1 per second applies to both [assumption].
        rate=RateSpec(rps=1, burst=1, concurrency=1),
        max_page_size=100,
        docs_url="https://api.semanticscholar.org/api-docs/graph",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _paper_path(ident: Identifier) -> str:
    """The paper id the API takes: a bare paper id or ``DOI:``, ``ARXIV:``, ``PMID:``."""
    prefix = _PATH_PREFIXES.get(ident.scheme, "")
    return quote(f"{prefix}{ident.value}", safe="/:")


def _idents(data: Any) -> list[Identifier]:
    ids = [Identifier("s2", normalize_s2(data["paperId"]))]
    external = data.get("externalIds") or {}
    if external.get("DOI"):
        ids.append(Identifier("doi", normalize_doi(external["DOI"])))
    if external.get("ArXiv"):
        value, version = normalize_arxiv(external["ArXiv"])
        ids.append(Identifier("arxiv", value, version))
    if external.get("PubMed"):
        ids.append(Identifier("pmid", normalize_pmid(str(external["PubMed"]))))
    return ids


def _work_type(data: Any) -> str:
    types = data.get("publicationTypes") or []
    for kind in types:
        mapped = _TYPES.get(str(kind).lower())
        if mapped:
            return mapped
    if not types and (data.get("externalIds") or {}).get("ArXiv") and not data.get("venue"):
        return "preprint"
    return "article"


def _oa_locations(data: Any) -> list[OaLocation]:
    pdf = data.get("openAccessPdf") or {}
    url = pdf.get("url")
    if not url:
        return []
    return [OaLocation(url=url, source="semantic_scholar", kind="pdf", license=pdf.get("license"))]


def _work_record(data: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    ids = _idents(data)
    title = data.get("title")
    if not title:
        raise ValueError("semantic scholar paper has no title")
    published_at = (
        date.fromisoformat(data["publicationDate"]) if data.get("publicationDate") else None
    )
    return WorkRecord(
        ids=ids,
        title=" ".join(title.split()),
        authors=[Author(name=a.get("name") or "") for a in data.get("authors") or []],
        year=data.get("year"),
        published_at=published_at,
        venue=data.get("venue") or None,
        work_type=_work_type(data),
        abstract=data.get("abstract"),
        oa_locations=_oa_locations(data),
        provenance=Provenance(
            source=source_id,
            upstream_id=ids[0].value,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class SemanticScholarAdapter:
    """Translates the Semantic Scholar Graph API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _fetch_paper(self, ident: Identifier) -> Any:
        """``paper/<id>``; ``None`` for a 404."""
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_PAPER_URL}/{_paper_path(ident)}",
                source=self.spec.id,
                params={"fields": _FIELDS},
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise
        return data

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        offset = int(req.cursor) if req.cursor else 0
        params = {
            "query": req.query,
            "offset": str(offset),
            "limit": str(limit),
            "fields": _FIELDS,
        }
        year_from, year_to = req.filters.year_from, req.filters.year_to
        if year_from is not None or year_to is not None:
            params["year"] = f"{year_from or ''}-{year_to or ''}"
        if req.filters.oa_only:
            params["openAccessPdf"] = ""
        data: Any = await self.ctx.http.get_json(
            f"{_PAPER_URL}/search", source=self.spec.id, params=params
        )
        total = data.get("total")
        records = [
            _work_record(item, self.spec.id, self.ctx.clock.now())
            for item in data.get("data") or []
        ]
        next_offset = data.get("next")
        return SearchPage(
            records=records,
            total=total,
            next_cursor=str(next_offset) if next_offset is not None else None,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._fetch_paper(ident)
        if data is None:
            return None
        return _work_record(data, self.spec.id, self.ctx.clock.now())

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(work.oa_locations)
        ]

    # @spec SRC-20
    @translate_errors
    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        # "citing": the works that cite this one; "cited": the works this one cites.
        endpoint, key = (
            ("citations", "citingPaper") if direction == "citing" else ("references", "citedPaper")
        )
        params = {
            "fields": _LINK_FIELDS,
            "offset": cursor or "0",
            "limit": str(min(limit, self.spec.max_page_size)),
        }
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_PAPER_URL}/{_paper_path(ident)}/{endpoint}",
                source=self.spec.id,
                params=params,
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return CitationPage(ids=[])
            raise
        ids = []
        for entry in data.get("data") or []:
            paper = entry[key]
            # A reference Semantic Scholar could not resolve has a null paperId; skip it.
            if paper.get("paperId"):
                ids.append(Identifier("s2", normalize_s2(paper["paperId"])))
        next_offset = data.get("next")
        return CitationPage(
            ids=ids, next_cursor=str(next_offset) if next_offset is not None else None
        )

    async def search_authors(
        self, query: str | None, orcid: str | None, limit: int
    ) -> Sequence[BaseModel]:
        return []

    async def updates(self, ident: Identifier) -> Sequence[BaseModel]:
        return []

    async def probe(self) -> ProbeResult:
        started = self.ctx.clock.now()
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_PAPER_URL}/{_PROBE_ID}", source=self.spec.id, params={"fields": _FIELDS}
            )
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            shape_ok = bool(data["paperId"]) and bool(data.get("title"))
        except (KeyError, TypeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = SemanticScholarAdapter
