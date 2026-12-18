"""The Unpaywall adapter: the open access locator, the Unpaywall REST API v2 over https
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 7).

Unpaywall answers one question: where is a DOI's free full text. It needs the owner's
contact address as the ``email`` parameter on every request (SRC-FR-24; ``needs_contact``),
so with no address set the registry reports it ``unconfigured`` and never calls it.
``fulltext_candidates`` looks a work's DOI up and lists its open access locations, best
first. It declares ``fulltext`` only, as the catalog lists it; ``get`` maps the same
lookup to a ``WorkRecord`` but is not a declared capability, so the registry never routes a
``get`` here.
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

_HOST = "api.unpaywall.org"
_DOI_URL = f"https://{_HOST}/v2"
_PROBE_DOI = "10.7717/peerj.4375"

# Unpaywall's ``genre`` (Crossref's type names) in the ``search`` tool's vocabulary.
_TYPES = {
    "journal-article": "article",
    "proceedings-article": "article",
    "posted-content": "preprint",
    "book": "book",
    "monograph": "book",
    "book-chapter": "book-chapter",
    "dataset": "dataset",
    "dissertation": "thesis",
    "report": "report",
}


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="unpaywall",
        title="Unpaywall",
        group="scholarly",
        capabilities=frozenset({Capability.FULLTEXT}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({_HOST}),
        auth=None,
        needs_contact=True,
        # Unpaywall asks callers to stay under 100,000 calls a day and publishes no per
        # second limit; a conservative rate [assumption].
        rate=RateSpec(rps=5, burst=5, concurrency=2, daily_quota=100_000),
        docs_url="https://unpaywall.org/products/api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _location(entry: Any) -> OaLocation | None:
    pdf = entry.get("url_for_pdf")
    landing = entry.get("url_for_landing_page")
    url = pdf or landing or entry.get("url")
    kind: Literal["pdf", "landing"] = "pdf" if pdf else "landing"
    if not url:
        return None
    return OaLocation(
        url=url,
        source="unpaywall",
        kind=kind,
        license=entry.get("license"),
        version=entry.get("version"),
    )


def _oa_locations(data: Any) -> list[OaLocation]:
    """Every location, the best one first, without repeating a URL.

    Unpaywall always sends ``oa_locations`` (empty for a closed work), so a body without
    it is malformed.
    """
    entries = list(data["oa_locations"] or [])
    best = data.get("best_oa_location")
    if best:
        entries.insert(0, best)
    seen: set[str] = set()
    locations = []
    for entry in entries:
        location = _location(entry)
        if location is not None and location.url not in seen:
            seen.add(location.url)
            locations.append(location)
    return locations


def _author(entry: Any) -> Author:
    given = entry.get("given")
    family = entry.get("family")
    name = entry.get("raw_author_name") or " ".join(p for p in (given, family) if p)
    return Author(name=name, family=family, orcid=entry.get("ORCID"))


def _work_record(data: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    doi = normalize_doi(data["doi"])
    title = data.get("title")
    if not title:
        raise ValueError("unpaywall record has no title")
    published_at = (
        date.fromisoformat(data["published_date"]) if data.get("published_date") else None
    )
    genre = str(data.get("genre") or "")
    return WorkRecord(
        ids=[Identifier("doi", doi)],
        title=" ".join(str(title).split()),
        authors=[_author(entry) for entry in data.get("z_authors") or []],
        year=data.get("year"),
        published_at=published_at,
        venue=data.get("journal_name"),
        work_type=_TYPES.get(genre, genre or "article"),
        oa_locations=_oa_locations(data),
        extra={"is_oa": data.get("is_oa"), "oa_status": data.get("oa_status")},
        provenance=Provenance(
            source=source_id,
            upstream_id=doi,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class UnpaywallAdapter:
    """Translates the Unpaywall API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _lookup(self, doi_value: str) -> Any:
        """``v2/<doi>?email=<contact>``; ``None`` for a 404 (a DOI Unpaywall does not know)."""
        params = {"email": self.ctx.contact_email} if self.ctx.contact_email else {}
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_DOI_URL}/{quote(doi_value, safe='/')}", source=self.spec.id, params=params
            )
        except HttpError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return None
            raise
        return data

    async def search(self, req: SearchRequest) -> SearchPage:
        return SearchPage(records=[])

    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        if ident.scheme != "doi":
            return None
        data = await self._lookup(ident.value)
        if data is None:
            return None
        return _work_record(data, self.spec.id, self.ctx.clock.now())

    # @spec SRC-20
    @translate_errors
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        doi = next((ident.value for ident in work.ids if ident.scheme == "doi"), None)
        if doi is None:
            return []
        data = await self._lookup(doi)
        if data is None:
            return []
        # A body without its DOI is not an Unpaywall record (translate_errors: malformed).
        normalize_doi(data["doi"])
        return [
            FulltextCandidate(location=location, priority=index)
            for index, location in enumerate(_oa_locations(data))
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
            data = await self._lookup(_PROBE_DOI)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            shape_ok = bool((data or {})["doi"]) and "oa_locations" in (data or {})
        except (KeyError, TypeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = UnpaywallAdapter
