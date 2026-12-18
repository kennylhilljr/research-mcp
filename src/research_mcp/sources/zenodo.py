"""The Zenodo adapter: the Zenodo records API over https, an optional access token
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 10: "datasets, software,
reports"). Search and get both use the ``/api/records`` search endpoint, so ``get_ok`` has
the same shape as ``search_ok``: a DOI is looked up with ``doi:"<doi>"`` and a Zenodo record
url with ``recid:<n>``. A record carries its DOI and its Zenodo record page as a ``url``
identifier; an open record's PDF files are its full-text locations.
"""

from __future__ import annotations

import contextlib
import functools
import html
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
from research_mcp.core.specs import AuthSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "zenodo.org"
_RECORDS_URL = f"https://{_HOST}/api/records"
_RECORD_PATH = re.compile(r"/records?/(\d+)/?$")
_TAG = re.compile(r"<[^>]+>")
# Zenodo answers 400 past the first 10,000 results; no cursor points past them.
_MAX_RESULTS = 10_000
# A published, open Zenodo record with a PDF file [assumption].
_PROBE_RECID = "7867357"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="zenodo",
        title="Zenodo",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"doi", "url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("ZENODO_TOKEN",),
            required=False,
            placement="bearer",
            param="",
            origins=(f"https://{_HOST}",),
            signup_url="https://zenodo.org/account/settings/applications/tokens/new/",
        ),
        # Zenodo publishes 30 requests a minute on its search endpoints, under a global
        # 60 a minute and 2000 an hour for guests (developers.zenodo.org, "Rate limiting").
        rate=RateSpec(rps=0.5, burst=5, concurrency=2),
        timeout_s=10.0,
        # Zenodo answers 400 to an anonymous page larger than 25 records.
        max_page_size=25,
        docs_url="https://developers.zenodo.org/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _phrase(value: str) -> str:
    """A value as an Elasticsearch phrase: quotes and backslashes escaped."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _lookup_query(ident: Identifier) -> str | None:
    """The search query that finds one record, or None when the identifier is not one
    Zenodo can resolve (a url that is not a Zenodo record page)."""
    if ident.scheme == "url":
        url = urlsplit(ident.value)
        match = _RECORD_PATH.search(url.path)
        if url.hostname == _HOST and match:
            return f"recid:{match.group(1)}"
        return None
    # A concept DOI names every version of a record; with sort=mostrecent it finds the
    # newest one, and a version DOI matches only its own version.
    doi = _phrase(ident.value)
    return f"doi:{doi} OR conceptdoi:{doi}"


def _text(value: Any) -> str | None:
    """Zenodo descriptions are HTML: the tags dropped, entities decoded, spaces folded."""
    if not value:
        return None
    return " ".join(html.unescape(_TAG.sub(" ", str(value))).split()) or None


def _published(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _author(creator: Any) -> Author:
    name = str(creator["name"])
    family = name.split(",", 1)[0].strip() if "," in name else None
    return Author(name=name, family=family, orcid=creator.get("orcid") or None)


def _oa_locations(hit: Any, metadata: Any, source_id: str) -> list[OaLocation]:
    if metadata.get("access_right") != "open":
        return []
    license_id = (metadata.get("license") or {}).get("id")
    locations = [
        OaLocation(url=str(file["links"]["self"]), source=source_id, kind="pdf", license=license_id)
        for file in hit.get("files") or []
        if str(file.get("key", "")).lower().endswith(".pdf") and file.get("links", {}).get("self")
    ]
    landing = (hit.get("links") or {}).get("self_html")
    if landing:
        locations.append(
            OaLocation(url=str(landing), source=source_id, kind="landing", license=license_id)
        )
    return locations


def _work_record(hit: Any, source_id: str, retrieved_at: Any) -> WorkRecord:
    recid = str(hit["id"])
    metadata = hit["metadata"]
    title = metadata.get("title")
    if not title:
        raise ValueError("zenodo record has no title")
    landing = (hit.get("links") or {}).get("self_html") or f"https://{_HOST}/records/{recid}"
    ids = [Identifier("url", normalize_url(str(landing)))]
    doi_raw = hit.get("doi") or metadata.get("doi")
    if doi_raw:
        with contextlib.suppress(IdentifierError):
            ids.insert(0, Identifier("doi", normalize_doi(str(doi_raw))))
    published = _published(metadata.get("publication_date"))
    resource = metadata.get("resource_type") or {}
    return WorkRecord(
        ids=ids,
        title=" ".join(str(title).split()),
        authors=[_author(c) for c in metadata.get("creators") or [] if c.get("name")],
        year=published.year if published else None,
        published_at=published,
        venue=(metadata.get("journal") or {}).get("title"),
        work_type=str(resource.get("subtype") or resource.get("type") or "other"),
        abstract=_text(metadata.get("description")),
        oa_locations=_oa_locations(hit, metadata, source_id),
        extra={
            "zenodo_recid": recid,
            "concept_doi": hit.get("conceptdoi"),
            "access_right": metadata.get("access_right"),
            "keywords": [str(k) for k in metadata.get("keywords") or []],
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=recid,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class ZenodoAdapter:
    """Translates the Zenodo records API; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _records(self, params: dict[str, str]) -> Any:
        return await self.ctx.http.get_json(_RECORDS_URL, source=self.spec.id, params=params)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        limit = min(req.limit, self.spec.max_page_size)
        page = int(req.cursor) if req.cursor else 1
        if page < 1:
            raise ValueError("zenodo cursor is a page number from 1")
        data = await self._records({"q": req.query, "page": str(page), "size": str(limit)})
        hits = data["hits"]
        total = hits.get("total")
        now = self.ctx.clock.now()
        records = [_work_record(hit, self.spec.id, now) for hit in hits["hits"]]
        # A next page only when it lies wholly inside the window: a page reaching past
        # it is refused, so a few results at the window's end may stay out of reach.
        more = isinstance(total, int) and page * limit < total
        more = more and (page + 1) * limit <= _MAX_RESULTS
        return SearchPage(
            records=records,
            total=total if isinstance(total, int) else None,
            next_cursor=str(page + 1) if more and records else None,
        )

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        query = _lookup_query(ident)
        if query is None:
            return None
        # Search covers only each record's latest version unless all_versions is set, and a
        # DOI or record url may name an older version.
        data = await self._records(
            {"q": query, "size": "1", "all_versions": "true", "sort": "mostrecent"}
        )
        hits = data["hits"]["hits"]
        if not hits:
            return None
        return _work_record(hits[0], self.spec.id, self.ctx.clock.now())

    # @spec SRC-20
    async def fulltext_candidates(self, work: WorkRecord) -> list[FulltextCandidate]:
        """PDF files first, then the record page, in the order Zenodo lists them."""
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
            data = await self._records({"q": f"recid:{_PROBE_RECID}", "size": "1"})
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            hits = data["hits"]["hits"]
            shape_ok = (
                bool(hits) and bool(hits[0].get("id")) and bool(hits[0]["metadata"].get("title"))
            )
        except (KeyError, TypeError, IndexError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = ZenodoAdapter
