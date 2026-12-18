"""The NASA ADS adapter: the search API as JSON over https with a bearer token
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 14: ``ADS_API_TOKEN``, "disabled by
default"). Serves ``search``, ``get`` and ``citations``. A record's identifiers are its DOI
and arXiv id when ADS lists them and always its ADS abstract page
(``https://ui.adsabs.harvard.edu/abs/<bibcode>``) as a normalized ``url`` identifier; the
bibcode is kept in ``extra``. ``get`` and ``citations`` take a DOI, an arXiv id or that url.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import (
    Identifier,
    IdentifierError,
    normalize_arxiv,
    normalize_doi,
    normalize_url,
)
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    ProbeResult,
    Provenance,
    SearchFilters,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "api.adsabs.harvard.edu"
_SEARCH_URL = f"https://{_HOST}/v1/search/query"
_ABS_HOST = "ui.adsabs.harvard.edu"
_ABS_URL = f"https://{_ABS_HOST}/abs/"
_FIELDS = "bibcode,title,author,year,pub,doi,abstract,doctype,identifier"
# The GW150914 detection paper: a stable, heavily cited record [assumption].
_PROBE_BIBCODE = "2016PhRvL.116f1102A"
# ADS document types, mapped onto the search tool's ``work_type`` values
# (``mcp_app/tools_discovery.py``); anything else is an article [assumption].
_TYPES = {
    "eprint": "preprint",
    "book": "book",
    "inbook": "book-chapter",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "techreport": "report",
    "software": "code",
    "catalog": "dataset",
}


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="ads",
        title="NASA Astrophysics Data System",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.CITATIONS}),
        id_schemes=frozenset({"doi", "arxiv", "url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("ADS_API_TOKEN",),
            required=True,
            placement="bearer",
            param="",
            origins=(f"https://{_HOST}",),
            signup_url="https://ui.adsabs.harvard.edu/user/settings/token",
        ),
        # ADS publishes 5,000 search queries a day per token and no per second number;
        # a conservative rate [assumption].
        rate=RateSpec(rps=2, burst=5, concurrency=2, daily_quota=5_000),
        # The API serves at most 2000 rows a page; the search tool asks for at most 25.
        max_page_size=100,
        enabled_by_default=False,
        docs_url="https://ui.adsabs.harvard.edu/help/api/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _quoted(value: str) -> str:
    """A Solr phrase: the value in double quotes, its quotes and backslashes escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _abs_identifier(bibcode: str) -> Identifier:
    # A bibcode may hold "&" (2020A&A...), so it is percent-encoded into the path.
    return Identifier("url", normalize_url(_ABS_URL + quote(bibcode, safe=".")))


def _bibcode_from_url(url: str) -> str | None:
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if parts.hostname != _ABS_HOST or len(segments) < 2 or segments[0] != "abs":
        return None
    return unquote(segments[1])


def _ident_query(ident: Identifier) -> str | None:
    """The ADS query that finds ``ident``, or None for an identifier ADS cannot look up."""
    if ident.scheme == "doi":
        return f"doi:{_quoted(ident.value)}"
    if ident.scheme == "arxiv":
        return f"identifier:{_quoted('arXiv:' + ident.value)}"
    if ident.scheme == "url":
        bibcode = _bibcode_from_url(ident.value)
        return None if bibcode is None else f"bibcode:{_quoted(bibcode)}"
    return None


def _filter_terms(filters: SearchFilters) -> list[str]:
    terms: list[str] = []
    if filters.year_from is not None or filters.year_to is not None:
        low = filters.year_from if filters.year_from is not None else "*"
        high = filters.year_to if filters.year_to is not None else "*"
        terms.append(f"year:[{low} TO {high}]")
    if filters.oa_only:
        terms.append("property:openaccess")
    return terms


def _author(raw: Any) -> Author:
    """ADS writes "Family, Given"; the record keeps "Given Family" and the family name."""
    text = " ".join(str(raw).split())
    family, comma, given = text.partition(", ")
    if not comma:
        return Author(name=text)
    return Author(name=f"{given} {family}", family=family)


def _identifiers(doc: dict[str, Any], bibcode: str) -> list[Identifier]:
    ids: list[Identifier] = []
    for doi in doc.get("doi") or []:
        ids.append(Identifier("doi", normalize_doi(str(doi))))
        break
    for raw in doc.get("identifier") or []:
        text = str(raw)
        if text.lower().startswith("arxiv:"):
            try:
                value, version = normalize_arxiv(text)
            except IdentifierError:
                continue
            ids.append(Identifier("arxiv", value, version))
            break
    ids.append(_abs_identifier(bibcode))
    return ids


def _work_record(doc: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    if not isinstance(doc, dict):
        raise TypeError("ads doc is not an object")
    bibcode = str(doc["bibcode"])
    titles = doc.get("title") or []
    title = " ".join(str(titles[0]).split()) if titles else ""
    if not title:
        raise ValueError("ads doc has no title")
    year = doc.get("year")
    return WorkRecord(
        ids=_identifiers(doc, bibcode),
        title=title,
        authors=[_author(name) for name in doc.get("author") or []],
        year=int(year) if year else None,
        venue=doc.get("pub"),
        work_type=_TYPES.get(str(doc.get("doctype")), "article"),
        abstract=doc.get("abstract"),
        extra={"bibcode": bibcode},
        provenance=Provenance(
            source=source_id,
            upstream_id=bibcode,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class AdsAdapter:
    """Translates the ADS search API; it sleeps, retries and reads no secret (the HTTP
    client attaches the token)."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _query(self, query: str, start: int, rows: int) -> Any:
        params = {"q": query, "fl": _FIELDS, "start": str(start), "rows": str(rows)}
        return await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)

    async def _page(self, query: str, cursor: str | None, limit: int) -> tuple[Any, int, int]:
        """The ``response`` object, its start and its row count, for a paged query."""
        rows = max(1, min(limit, self.spec.max_page_size))
        start = int(cursor) if cursor else 0
        data = await self._query(query, start, rows)
        return data["response"], start, rows

    def _records(self, response: Any) -> list[WorkRecord]:
        now = self.ctx.clock.now()
        return [_work_record(doc, self.spec.id, now) for doc in response["docs"]]

    @staticmethod
    def _next(response: Any, start: int, rows: int, count: int) -> str | None:
        total = int(response["numFound"])
        return str(start + rows) if count and start + rows < total else None

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        query = " ".join([f"({req.query})", *_filter_terms(req.filters)])
        response, start, rows = await self._page(query, req.cursor, req.limit)
        records = self._records(response)
        return SearchPage(
            records=records,
            total=int(response["numFound"]),
            next_cursor=self._next(response, start, rows, len(records)),
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        query = _ident_query(ident)
        if query is None:
            return None
        response, _, _ = await self._page(query, None, 1)
        records = self._records(response)
        return records[0] if records else None

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return []

    # @spec SRC-20
    @translate_errors
    async def citations(
        self,
        ident: Identifier,
        direction: Literal["citing", "cited"],
        cursor: str | None,
        limit: int,
    ) -> CitationPage:
        """``citing``: the works that cite ``ident`` (ADS ``citations()``); ``cited``: the
        works ``ident`` cites (ADS ``references()``)."""
        target = _ident_query(ident)
        if target is None:
            return CitationPage(ids=[])
        operator = "citations" if direction == "citing" else "references"
        response, start, rows = await self._page(f"{operator}({target})", cursor, limit)
        records = self._records(response)
        return CitationPage(
            ids=[record.ids[0] for record in records],
            records=records,
            next_cursor=self._next(response, start, rows, len(records)),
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
            data = await self._query(f"bibcode:{_quoted(_PROBE_BIBCODE)}", 0, 1)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            doc = data["response"]["docs"][0]
            shape_ok = bool(doc["bibcode"]) and bool(doc["title"])
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = AdsAdapter
