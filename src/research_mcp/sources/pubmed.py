"""The PubMed adapter: NCBI E-utilities, JSON over https, an optional API key (LLD-sources-v3
5.1; PRD-sources-v5 SRC-20, catalog row 22: "E-utilities", ``NCBI_API_KEY`` optional).

``search`` is two calls: ``esearch`` for one page of PMIDs, then ``esummary`` for their
summaries. ``get`` by PMID is one ``esummary`` call; ``get`` by DOI first resolves the DOI
with ``esearch``. ``esummary`` carries no abstract, so ``WorkRecord.abstract`` stays empty.

E-utilities accept the key only as the ``api_key`` query parameter, so the spec uses query
placement (LLD-sources-v3 4: only where the API offers nothing else); the HTTP client never
logs the URL and the redactor masks the parameter (SEC-9). Without a key the source still
works at NCBI's lower keyless rate, so the credential is optional. NCBI also asks for a
``tool`` name and a contact ``email``; the configured owner contact is sent when set.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import (
    Identifier,
    IdentifierError,
    normalize_doi,
    normalize_pmcid,
    normalize_pmid,
)
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    ProbeResult,
    Provenance,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "eutils.ncbi.nlm.nih.gov"
_BASE = f"https://{_HOST}/entrez/eutils"
_ESEARCH_URL = f"{_BASE}/esearch.fcgi"
_ESUMMARY_URL = f"{_BASE}/esummary.fcgi"
# NCBI asks every E-utilities caller to name its tool and give a contact address.
_TOOL = "research-mcp"
_PROBE_PMID = "31452104"
_SORT_DATE = re.compile(r"([0-9]{4})/([0-9]{2})/([0-9]{2})")


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="pubmed",
        title="PubMed",
        group="biomed",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"pmid", "doi"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("NCBI_API_KEY",),
            required=False,
            placement="query",
            param="api_key",
            origins=(f"https://{_HOST}",),
            signup_url="https://account.ncbi.nlm.nih.gov/settings/",
        ),
        # NCBI publishes 3 requests per second without a key and 10 with one; the spec
        # holds the keyless figure so the source stays inside the limit either way.
        rate=RateSpec(rps=3, burst=3, concurrency=2),
        # esearch allows up to 10 000 ids per call; esummary is comfortable well below that.
        max_page_size=200,
        docs_url="https://www.ncbi.nlm.nih.gov/books/NBK25501/",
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
    """A normalized identifier, or None when the value does not normalize."""
    if not raw:
        return None
    try:
        return normalize(str(raw))
    except IdentifierError:
        return None


def _identifiers(pmid: str, summary: dict[str, Any]) -> list[Identifier]:
    ids = [Identifier("pmid", pmid)]
    for entry in _list(summary.get("articleids")):
        entry = _obj(entry)
        kind = entry.get("idtype")
        if kind == "doi":
            doi = _maybe(normalize_doi, entry.get("value"))
            if doi is not None:
                ids.append(Identifier("doi", doi))
        elif kind == "pmc":
            pmcid = _maybe(normalize_pmcid, entry.get("value"))
            if pmcid is not None:
                ids.append(Identifier("pmcid", pmcid))
    return ids


def _published_at(summary: dict[str, Any]) -> date | None:
    """From ``sortpubdate`` (``YYYY/MM/DD HH:MM``); ``pubdate`` is free text like "2019 Jan"."""
    match = _SORT_DATE.match(str(summary.get("sortpubdate") or ""))
    if match is None:
        return None
    return date(int(match[1]), int(match[2]), int(match[3]))


def _work_type(pubtypes: list[str]) -> str:
    lowered = [t.lower() for t in pubtypes]
    if "preprint" in lowered:
        return "preprint"
    if any("review" in t for t in lowered):
        return "review"
    return "article"


def _work_record(pmid: str, raw: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    summary = _obj(raw)
    if "error" in summary:
        raise ValueError("pubmed summary is an error")
    title = summary.get("title")
    if not title:
        raise ValueError("pubmed summary has no title")
    published_at = _published_at(summary)
    pubtypes = [str(t) for t in _list(summary.get("pubtype"))]
    authors = [
        Author(name=str(_obj(entry)["name"]))
        for entry in _list(summary.get("authors"))
        if _obj(entry).get("name") and _obj(entry).get("authtype", "Author") == "Author"
    ]
    return WorkRecord(
        ids=_identifiers(pmid, summary),
        title=" ".join(str(title).split()),
        authors=authors,
        year=published_at.year if published_at else None,
        published_at=published_at,
        venue=summary.get("fulljournalname") or summary.get("source"),
        work_type=_work_type(pubtypes),
        extra={"pub_types": list(pubtypes)},
        provenance=Provenance(
            source=source_id,
            upstream_id=pmid,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _pmids(data: Any) -> tuple[list[str], int | None]:
    """The page of PMIDs and the total hit count from an ``esearch`` body."""
    result = _obj(_obj(data)["esearchresult"])
    pmids = [normalize_pmid(str(item)) for item in _list(result.get("idlist"))]
    count = result.get("count")
    return pmids, int(count) if count is not None else None


def _date_params(year_from: int | None, year_to: int | None) -> dict[str, str]:
    if year_from is None and year_to is None:
        return {}
    return {
        "datetype": "pdat",
        "mindate": str(year_from if year_from is not None else 1000),
        "maxdate": str(year_to if year_to is not None else 3000),
    }


class PubMedAdapter:
    """Translates NCBI E-utilities for PubMed; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    def _common(self) -> dict[str, str]:
        """The parameters of every call: NCBI asks callers for ``tool`` and ``email``, so the
        configured owner contact goes along when there is one (SRC-FR-24). It is optional:
        without it the source still works, so the spec does not set ``needs_contact``."""
        common = {"db": "pubmed", "retmode": "json", "tool": _TOOL}
        if self.ctx.contact_email:
            common["email"] = self.ctx.contact_email
        return common

    async def _esearch(self, params: dict[str, str]) -> Any:
        query = {**self._common(), **params}
        return await self.ctx.http.get_json(_ESEARCH_URL, source=self.spec.id, params=query)

    async def _esummary(self, pmids: Sequence[str]) -> Any:
        query = {**self._common(), "id": ",".join(pmids)}
        return await self.ctx.http.get_json(_ESUMMARY_URL, source=self.spec.id, params=query)

    async def _records(self, pmids: Sequence[str]) -> list[WorkRecord]:
        """The summaries of ``pmids``, in the order given; a PMID NCBI omits is skipped."""
        result = _obj(_obj(await self._esummary(pmids))["result"])
        now = self.ctx.clock.now()
        return [
            _work_record(pmid, result[pmid], self.spec.id, now)
            for pmid in pmids
            if pmid in result and "error" not in _obj(result[pmid])
        ]

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        start = int(req.cursor) if req.cursor else 0
        if start < 0:
            raise ValueError("negative cursor")
        params = {
            "term": req.query,
            "retstart": str(start),
            "retmax": str(limit),
            "sort": "relevance",
            **_date_params(req.filters.year_from, req.filters.year_to),
        }
        pmids, total = _pmids(await self._esearch(params))
        records = await self._records(pmids) if pmids else []
        next_start = start + limit
        next_cursor = str(next_start) if total is not None and next_start < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        if ident.scheme == "doi":
            doi = _maybe(normalize_doi, ident.value)
            if doi is None:
                return None
            pmids, _ = _pmids(await self._esearch({"term": f'"{doi}"[doi]', "retmax": "1"}))
        else:
            pmid = _maybe(normalize_pmid, ident.value)
            pmids = [pmid] if pmid is not None else []
        if not pmids:
            return None
        records = await self._records(pmids[:1])
        return records[0] if records else None

    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        return []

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
            data = await self._esummary([_PROBE_PMID])
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            result = data["result"]
            uid = result["uids"][0]
            shape_ok = bool(result[uid].get("title"))
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = PubMedAdapter
