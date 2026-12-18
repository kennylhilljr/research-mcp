"""The SSRN adapter: SSRN's records in Crossref, under DOI prefix 10.2139 (LLD-sources-v3
5.1; PRD-sources-v5 SRC-20, catalog row 19: search and get "through Crossref prefix
10.2139; PDFs often need login").

SSRN has no open API of its own, so ``search`` runs a Crossref query limited to the prefix
(``/prefixes/10.2139/works``) and ``get`` reads ``/works/<doi>``, both with the owner's
contact as ``mailto`` when one is set (Crossref's polite pool). ``get`` answers ``None``
for a DOI whose record is not under the prefix, so this source never claims another
publisher's work.
SSRN PDFs often need a login, so the source declares no ``fulltext``; each record keeps
its SSRN abstract id and landing page in ``extra``.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel

from research_mcp.core.errors import ErrorCode, HttpError
from research_mcp.core.ids import Identifier, normalize_doi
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
from research_mcp.core.specs import RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "api.crossref.org"
_PREFIX = "10.2139"
_SEARCH_URL = f"https://{_HOST}/prefixes/{_PREFIX}/works"
_WORKS_URL = f"https://{_HOST}/works"
_LANDING_URL = "https://papers.ssrn.com/sol3/papers.cfm?abstract_id="
# Only the fields the mapping reads, so a page stays small (Crossref items carry references).
_SELECT = "DOI,title,author,issued,posted,abstract,type,group-title"
_PROBE_DOI = "10.2139/ssrn.1153969"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="ssrn",
        title="SSRN",
        group="preprints",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # The catalog lists no credential for SSRN, so a missing contact does not make it
        # unconfigured; ``mailto`` is sent only when the owner set one.
        # Shares Crossref's polite pool with the crossref source, so it takes less of it
        # than that source does [assumption].
        rate=RateSpec(rps=2, burst=2, concurrency=1),
        docs_url="https://api.crossref.org/swagger-ui/index.html",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _date(item: Any) -> date | None:
    """``issued``, else ``posted``: Crossref date-parts with a missing month or day as 1."""
    for key in ("issued", "posted"):
        parts = (item.get(key) or {}).get("date-parts") or [[]]
        if parts[0] and parts[0][0] is not None:
            year, *rest = parts[0]
            return date(
                int(year), int(rest[0]) if rest else 1, int(rest[1]) if len(rest) > 1 else 1
            )
    return None


def _author(entry: Any) -> Author:
    given = entry.get("given")
    family = entry.get("family")
    name = " ".join(part for part in (given, family) if part) or entry.get("name") or ""
    return Author(name=name, family=family, orcid=entry.get("ORCID"))


def _abstract_id(doi: str) -> str | None:
    """``10.2139/ssrn.1153969`` gives ``1153969``."""
    suffix = doi.partition("/")[2]
    number = suffix.removeprefix("ssrn.")
    return number if number != suffix and number.isdigit() else None


def _work_record(item: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    doi = normalize_doi(item["DOI"])
    titles = item.get("title") or []
    if not titles:
        raise ValueError("crossref item has no title")
    issued = _date(item)
    extra: dict[str, Any] = {}
    abstract_id = _abstract_id(doi)
    if abstract_id is not None:
        extra = {"ssrn_id": abstract_id, "ssrn_url": f"{_LANDING_URL}{abstract_id}"}
    return WorkRecord(
        ids=[Identifier("doi", doi)],
        title=" ".join(str(titles[0]).split()),
        authors=[_author(entry) for entry in item.get("author") or []],
        year=issued.year if issued else None,
        published_at=issued,
        venue=item.get("group-title") or "SSRN",
        work_type="preprint",
        abstract=item.get("abstract"),
        extra=extra,
        provenance=Provenance(
            source=source_id,
            upstream_id=doi,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class SsrnAdapter:
    """Translates Crossref's view of SSRN; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    def _params(self, **params: str) -> dict[str, str]:
        if self.ctx.contact_email:
            params["mailto"] = self.ctx.contact_email
        return params

    async def _fetch_work(self, doi: str) -> Any:
        """``works/<doi>``; ``None`` for a 404."""
        try:
            return await self.ctx.http.get_json(
                f"{_WORKS_URL}/{quote(doi, safe='/')}", source=self.spec.id, params=self._params()
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        offset = int(req.cursor) if req.cursor else 0
        params = self._params(query=req.query, rows=str(limit), offset=str(offset), select=_SELECT)
        upstream = []
        if req.filters.year_from is not None:
            upstream.append(f"from-pub-date:{req.filters.year_from}")
        if req.filters.year_to is not None:
            upstream.append(f"until-pub-date:{req.filters.year_to}")
        if upstream:
            params["filter"] = ",".join(upstream)
        data: Any = await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)
        message = data["message"]
        total = message.get("total-results")
        records = [
            _work_record(item, self.spec.id, self.ctx.clock.now())
            for item in message.get("items", [])
        ]
        next_offset = offset + limit
        next_cursor = str(next_offset) if total is not None and next_offset < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._fetch_work(ident.value)
        if data is None:
            return None
        record = _work_record(data["message"], self.spec.id, self.ctx.clock.now())
        if not record.ids[0].value.startswith(f"{_PREFIX}/"):
            return None
        return record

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
            data = await self._fetch_work(_PROBE_DOI)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            message = (data or {})["message"]
            shape_ok = bool(message.get("DOI")) and bool(message.get("title"))
        except (KeyError, TypeError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = SsrnAdapter
