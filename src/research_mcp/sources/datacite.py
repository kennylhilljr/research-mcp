"""The DataCite adapter: the DataCite REST API (JSON:API) over https, no credential
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 5).

DataCite registers DOIs for datasets, software, preprints and other research outputs, so
a record's identifier is always its DOI. ``resourceTypeGeneral`` maps to the ``search``
tool's work-type vocabulary; a creator's ORCID name identifier becomes the author's ORCID.
Search pages by page number, which the cursor carries.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import datetime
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

_HOST = "api.datacite.org"
_DOIS_URL = f"https://{_HOST}/dois"
_PROBE_DOI = "10.5061/dryad.8515"

# DataCite's ``resourceTypeGeneral`` in the ``search`` tool's work-type vocabulary.
_TYPES = {
    "journalarticle": "article",
    "conferencepaper": "article",
    "datapaper": "article",
    "preprint": "preprint",
    "dataset": "dataset",
    "software": "code",
    "computationalnotebook": "code",
    "book": "book",
    "bookchapter": "book-chapter",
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
        id="datacite",
        title="DataCite",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # DataCite allows 500 requests per 5 minutes per IP to an unidentified caller and
        # 1000 to one whose user agent carries an email (3000 needs DataCite credentials,
        # which this source does not use). 1.5 per second stays under the unidentified
        # tier, since contact.email may be unset [assumption].
        rate=RateSpec(rps=1.5, burst=3, concurrency=2),
        max_page_size=100,
        docs_url="https://support.datacite.org/docs/api",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _orcid(creator: Any) -> str | None:
    for entry in creator.get("nameIdentifiers") or []:
        if str(entry.get("nameIdentifierScheme") or "").upper() == "ORCID":
            value = entry.get("nameIdentifier")
            if value:
                return str(value)
    return None


def _author(creator: Any) -> Author:
    given = creator.get("givenName")
    family = creator.get("familyName")
    name = creator.get("name") or " ".join(part for part in (given, family) if part)
    return Author(name=name, family=family, orcid=_orcid(creator))


def _abstract(attributes: Any) -> str | None:
    for entry in attributes.get("descriptions") or []:
        if entry.get("descriptionType") == "Abstract" and entry.get("description"):
            return str(entry["description"])
    return None


def _work_type(attributes: Any) -> str:
    general = str((attributes.get("types") or {}).get("resourceTypeGeneral") or "")
    return _TYPES.get(general.lower(), general.lower() or "dataset")


def _work_record(item: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    attributes = item["attributes"]
    doi = normalize_doi(attributes.get("doi") or item["id"])
    titles = attributes.get("titles") or []
    title = next((t["title"] for t in titles if t.get("title")), None)
    if not title:
        raise ValueError("datacite record has no title")
    year = attributes.get("publicationYear")
    publisher = attributes.get("publisher")
    # The 2024 API returns the publisher as an object when asked; the default is a string.
    venue = publisher.get("name") if isinstance(publisher, dict) else publisher
    return WorkRecord(
        ids=[Identifier("doi", doi)],
        title=" ".join(str(title).split()),
        authors=[_author(creator) for creator in attributes.get("creators") or []],
        year=int(year) if year else None,
        venue=venue or None,
        work_type=_work_type(attributes),
        abstract=_abstract(attributes),
        extra={"landing_url": attributes.get("url")},
        provenance=Provenance(
            source=source_id,
            upstream_id=doi,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class DataCiteAdapter:
    """Translates the DataCite REST API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _fetch_doi(self, doi_value: str) -> Any:
        """``dois/<doi>``; ``None`` for a 404."""
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_DOIS_URL}/{quote(doi_value, safe='/')}", source=self.spec.id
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
        page = int(req.cursor) if req.cursor else 1
        params = {"query": req.query, "page[size]": str(limit), "page[number]": str(page)}
        data: Any = await self.ctx.http.get_json(_DOIS_URL, source=self.spec.id, params=params)
        total = (data.get("meta") or {}).get("total")
        records = [_work_record(item, self.spec.id, self.ctx.clock.now()) for item in data["data"]]
        has_next = bool((data.get("links") or {}).get("next"))
        return SearchPage(
            records=records, total=total, next_cursor=str(page + 1) if has_next else None
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._fetch_doi(ident.value)
        if data is None:
            return None
        return _work_record(data["data"], self.spec.id, self.ctx.clock.now())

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
            data = await self._fetch_doi(_PROBE_DOI)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            attributes = (data or {})["data"]["attributes"]
            shape_ok = bool(attributes.get("doi")) and bool(attributes.get("titles"))
        except (KeyError, TypeError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = DataCiteAdapter
