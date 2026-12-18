"""The Europe PMC adapter: JSON over https, no credential (LLD-sources-v3 5.1; PRD-sources-v5
SRC-20, catalog row 21: "port the existing adapter; add PMC OA full text").

Search and get both use the REST ``search`` endpoint with ``resultType=core``, which carries
the abstract, the author list and the full-text links. A record's identifiers are its PMID,
PMCID and DOI where present; a record with none of them (for example a patent or an agency
record) falls back to its Europe PMC landing page as a ``url`` identifier. The open access
locations are the free full-text links Europe PMC lists, plus, for an open access article in
PMC, the PMC full text as rendered PDF and HTML (the "PMC OA full text" of row 21).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import (
    Identifier,
    IdentifierError,
    normalize_doi,
    normalize_pmcid,
    normalize_pmid,
    normalize_url,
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
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "www.ebi.ac.uk"
_SEARCH_URL = f"https://{_HOST}/europepmc/webservices/rest/search"
_SITE = "https://europepmc.org"
# Any common term returns records; the probe checks the shape of the first one.
_PROBE_QUERY = "malaria"
# Europe PMC's availability codes: OA (open access), F (free to read). S (subscription)
# and the rest are not open locations.
_FREE = frozenset({"OA", "F"})
_KIND_ORDER = {"pdf": 0, "html": 1, "landing": 2}


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="europe_pmc",
        title="Europe PMC",
        group="biomed",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"doi", "pmid", "pmcid", "url"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # Europe PMC publishes no fixed per-caller number for its REST API; a conservative
        # rate well under the EBI fair-use guidance [assumption].
        rate=RateSpec(rps=5, burst=5, concurrency=2),
        # The REST search endpoint caps pageSize at 1000; a federated page never needs that.
        max_page_size=100,
        docs_url="https://europepmc.org/RestfulWebService",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _obj(value: Any) -> dict[str, Any]:
    """``value`` as a JSON object, or ``TypeError`` (``translate_errors`` maps it)."""
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _list(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError("expected a JSON array")
    return value


def _maybe(normalize: Callable[[str], str], raw: Any) -> str | None:
    """A secondary identifier, or None when the upstream value does not normalize: one odd
    DOI must not drop the whole record."""
    if not raw:
        return None
    try:
        return normalize(str(raw))
    except IdentifierError:
        return None


def _landing_url(source: str, upstream_id: str) -> str:
    return normalize_url(f"{_SITE}/article/{source}/{upstream_id}")


def _identifiers(doc: dict[str, Any], source: str, upstream_id: str) -> list[Identifier]:
    ids: list[Identifier] = []
    for scheme, field, normalize in (
        ("pmid", "pmid", normalize_pmid),
        ("pmcid", "pmcid", normalize_pmcid),
        ("doi", "doi", normalize_doi),
    ):
        value = _maybe(normalize, doc.get(field))
        if value is not None:
            ids.append(Identifier(scheme, value))
    if not ids:
        ids.append(Identifier("url", _landing_url(source, upstream_id)))
    return ids


def _authors(doc: dict[str, Any]) -> list[Author]:
    listed = _list(_obj(doc.get("authorList") or {}).get("author"))
    if listed:
        authors = []
        for entry in listed:
            entry = _obj(entry)
            name = entry.get("fullName") or entry.get("collectiveName")
            if not name:
                continue
            orcid = None
            author_id = entry.get("authorId")
            if isinstance(author_id, dict) and author_id.get("type") == "ORCID":
                orcid = author_id.get("value")
            authors.append(Author(name=str(name), family=entry.get("lastName"), orcid=orcid))
        return authors
    names = str(doc.get("authorString") or "").removesuffix(".")
    return [Author(name=part.strip()) for part in names.split(",") if part.strip()]


def _oa_locations(doc: dict[str, Any]) -> list[OaLocation]:
    found: list[OaLocation] = []
    seen: set[str] = set()

    def add(url: str, kind: Literal["pdf", "html", "landing"], license: str | None) -> None:
        if url not in seen:
            seen.add(url)
            found.append(OaLocation(url=url, source="europe_pmc", kind=kind, license=license))

    license = doc.get("license")
    pmcid = _maybe(normalize_pmcid, doc.get("pmcid"))
    if pmcid and doc.get("isOpenAccess") == "Y" and doc.get("inEPMC") == "Y":
        # PMC OA full text, served by Europe PMC itself.
        add(f"{_SITE}/articles/{pmcid}?pdf=render", "pdf", license)
        add(f"{_SITE}/article/PMC/{pmcid}", "html", license)
    links = _list(_obj(doc.get("fullTextUrlList") or {}).get("fullTextUrl"))
    for link in links:
        link = _obj(link)
        url = link.get("url")
        if not url or link.get("availabilityCode") not in _FREE:
            continue
        style = str(link.get("documentStyle") or "").lower()
        kind: Literal["pdf", "html", "landing"] = (
            "pdf" if style == "pdf" else "html" if style == "html" else "landing"
        )
        add(str(url), kind, license)
    return sorted(found, key=lambda location: _KIND_ORDER[location.kind])


def _published_at(doc: dict[str, Any]) -> date | None:
    raw = doc.get("firstPublicationDate")
    if not raw:
        return None
    return date.fromisoformat(str(raw))


def _work_type(doc: dict[str, Any]) -> str:
    if doc.get("source") == "PPR":
        return "preprint"
    types = [str(t).lower() for t in _list(_obj(doc.get("pubTypeList") or {}).get("pubType"))]
    if any("review" in t for t in types):
        return "review"
    return "article"


def _work_record(raw: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    doc = _obj(raw)
    upstream_id = str(doc["id"])
    source = str(doc["source"])
    title = doc.get("title")
    if not title:
        raise ValueError("europe pmc record has no title")
    year_raw = doc.get("pubYear")
    journal = _obj(_obj(doc.get("journalInfo") or {}).get("journal") or {})
    return WorkRecord(
        ids=_identifiers(doc, source, upstream_id),
        title=" ".join(str(title).split()),
        authors=_authors(doc),
        year=int(year_raw) if year_raw else None,
        published_at=_published_at(doc),
        venue=journal.get("title"),
        work_type=_work_type(doc),
        abstract=doc.get("abstractText"),
        oa_locations=_oa_locations(doc),
        extra={
            "europe_pmc_source": source,
            "cited_by_count": doc.get("citedByCount"),
            "pub_types": [str(t) for t in _list(_obj(doc.get("pubTypeList") or {}).get("pubType"))],
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=f"{source}/{upstream_id}",
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _quoted(value: str) -> str:
    """A Europe PMC query phrase; a double quote inside it would end the phrase early."""
    return '"' + value.replace('"', " ") + '"'


def _get_query(ident: Identifier) -> str | None:
    """The search query that finds exactly the work ``ident`` names, or None."""
    if ident.scheme == "doi":
        doi = _maybe(normalize_doi, ident.value)
        return None if doi is None else f"DOI:{_quoted(doi)}"
    if ident.scheme == "pmid":
        pmid = _maybe(normalize_pmid, ident.value)
        return None if pmid is None else f"EXT_ID:{pmid} AND SRC:MED"
    if ident.scheme == "pmcid":
        pmcid = _maybe(normalize_pmcid, ident.value)
        return None if pmcid is None else f"PMCID:{pmcid}"
    if ident.scheme == "url":
        # Only a Europe PMC landing page names a record: /article/<SRC>/<id>.
        try:
            url = urlsplit(ident.value)
        except ValueError:
            return None
        parts = [p for p in url.path.split("/") if p]
        if (
            (url.hostname or "").removeprefix("www.") == "europepmc.org"
            and len(parts) == 3
            and parts[0] == "article"
            and re.fullmatch(r"[A-Za-z]{2,4}", parts[1]) is not None
            and re.fullmatch(r"[A-Za-z0-9_]{1,40}", parts[2]) is not None
        ):
            return f"EXT_ID:{parts[2]} AND SRC:{parts[1].upper()}"
    return None


def _year_clause(year_from: int | None, year_to: int | None) -> str | None:
    if year_from is None and year_to is None:
        return None
    low = year_from if year_from is not None else 1000
    high = year_to if year_to is not None else 9999
    return f"PUB_YEAR:[{low} TO {high}]"


class EuropePmcAdapter:
    """Translates the Europe PMC REST search API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _search(self, query: str, page_size: int, cursor: str = "*") -> Any:
        params = {
            "query": query,
            "format": "json",
            "resultType": "core",
            "pageSize": str(page_size),
            "cursorMark": cursor,
        }
        return await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        clauses = [f"({req.query})"]
        years = _year_clause(req.filters.year_from, req.filters.year_to)
        if years is not None:
            clauses.append(years)
        if req.filters.oa_only:
            clauses.append("OPEN_ACCESS:Y")
        query = " AND ".join(clauses) if len(clauses) > 1 else req.query
        cursor = req.cursor or "*"
        data = _obj(await self._search(query, limit, cursor))
        results = _list(_obj(data["resultList"]).get("result"))
        now = self.ctx.clock.now()
        records = [_work_record(item, self.spec.id, now) for item in results]
        total = data.get("hitCount")
        mark = data.get("nextCursorMark")
        # Europe PMC repeats the last mark on the final page, so a short page or an unchanged
        # mark ends the paging.
        next_cursor = str(mark) if mark and mark != cursor and len(results) >= limit else None
        return SearchPage(
            records=records,
            total=int(total) if total is not None else None,
            next_cursor=next_cursor,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        query = _get_query(ident)
        if query is None:
            return None
        data = _obj(await self._search(query, 1))
        results = _list(_obj(data["resultList"]).get("result"))
        if not results:
            return None
        return _work_record(results[0], self.spec.id, self.ctx.clock.now())

    # @spec SRC-20
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        ordered = sorted(work.oa_locations, key=lambda location: _KIND_ORDER[location.kind])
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
            data = await self._search(_PROBE_QUERY, 1)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            first = data["resultList"]["result"][0]
            shape_ok = bool(first.get("id")) and bool(first.get("title"))
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = EuropePmcAdapter
