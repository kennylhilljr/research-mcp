"""The bioRxiv adapter: JSON over https, no credential (LLD-sources-v3 5.1; PRD-sources-v5
SRC-20, catalog row 17: get and fulltext, "discovery through Europe PMC and Crossref").

The bioRxiv API (``api.biorxiv.org``) serves bioRxiv and medRxiv from one ``details``
endpoint keyed by server name and DOI, so ``RxivAdapter`` here is shared: ``medrxiv.py``
subclasses it with its own server name and site. The API lists one entry per posted
version; the record is the latest version, and its PDF and landing page on the server's
site become the fulltext candidates. The source declares no ``search``: discovery goes
through Europe PMC and Crossref, as the catalog says.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, ClassVar, Literal
from urllib.parse import quote

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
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

API_HOST = "api.biorxiv.org"
_DETAILS_URL = f"https://{API_HOST}/details"


def rxiv_spec(source_id: str, title: str, docs_url: str) -> SourceSpec:
    """The spec bioRxiv and medRxiv share: same API host, same limits."""
    return SourceSpec(
        id=source_id,
        title=title,
        group="preprints",
        capabilities=frozenset({Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({API_HOST}),
        auth=None,
        # The API publishes no caller limit and answers slowly; one request a second, one
        # at a time, and a longer timeout [assumption].
        rate=RateSpec(rps=1, burst=2, concurrency=1),
        timeout_s=15.0,
        docs_url=docs_url,
    )


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return rxiv_spec("biorxiv", "bioRxiv", "https://api.biorxiv.org")


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _author(entry: str) -> Author:
    """``"Harcourt, J."`` becomes ``Author(name="J. Harcourt", family="Harcourt")``."""
    family, _, given = (part.strip() for part in entry.partition(","))
    name = f"{given} {family}" if given else family
    return Author(name=name, family=family or None)


def _latest(collection: Any) -> Any:
    """The entry with the highest ``version``; the API lists every posted version."""
    if not isinstance(collection, list):
        raise TypeError("rxiv collection is not a list")
    if not collection:
        return None
    return max(collection, key=lambda entry: int(entry["version"]))


class RxivAdapter:
    """Translates the bioRxiv ``details`` API; it sleeps, retries and reads secrets never."""

    SERVER: ClassVar[str] = "biorxiv"
    VENUE: ClassVar[str] = "bioRxiv"
    SITE: ClassVar[str] = "www.biorxiv.org"
    PROBE_DOI: ClassVar[str] = "10.1101/2020.03.02.972935"

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _details(self, doi: str) -> Any:
        url = f"{_DETAILS_URL}/{self.SERVER}/{quote(doi, safe='/')}/na/json"
        return await self.ctx.http.get_json(url, source=self.spec.id)

    def _locations(self, doi: str, version: int, license_code: str | None) -> list[OaLocation]:
        page = f"https://{self.SITE}/content/{doi}v{version}"
        return [
            OaLocation(
                url=f"{page}.full.pdf", source=self.spec.id, kind="pdf", license=license_code
            ),
            OaLocation(url=page, source=self.spec.id, kind="landing", license=license_code),
        ]

    def _work_record(self, entry: Any, retrieved_at: datetime) -> WorkRecord:
        doi = normalize_doi(entry["doi"])
        title = entry.get("title")
        if not title:
            raise ValueError("rxiv entry has no title")
        version = int(entry["version"])
        posted = date.fromisoformat(entry["date"]) if entry.get("date") else None
        published = entry.get("published")
        extra: dict[str, Any] = {
            "version": version,
            "category": entry.get("category"),
            "server": self.SERVER,
        }
        if published and published != "NA":
            extra["published_doi"] = normalize_doi(published)
        return WorkRecord(
            ids=[Identifier("doi", doi)],
            title=" ".join(str(title).split()),
            authors=[
                _author(name) for name in str(entry.get("authors") or "").split(";") if name.strip()
            ],
            year=posted.year if posted else None,
            published_at=posted,
            venue=self.VENUE,
            work_type="preprint",
            abstract=entry.get("abstract") or None,
            oa_locations=self._locations(doi, version, entry.get("license") or None),
            extra=extra,
            provenance=Provenance(
                source=self.spec.id,
                upstream_id=doi,
                adapter_version=ADAPTER_VERSION,
                retrieved_at=retrieved_at,
            ),
        )

    async def search(self, req: SearchRequest) -> SearchPage:
        # Not a declared capability; discovery goes through Europe PMC and Crossref.
        return SearchPage(records=[])

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._details(ident.value)
        entry = _latest(data["collection"])
        if entry is None:
            return None
        return self._work_record(entry, self.ctx.clock.now())

    # @spec SRC-20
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
            data = await self._details(self.PROBE_DOI)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            entry = _latest(data["collection"])
            shape_ok = entry is not None and bool(entry.get("doi")) and bool(entry.get("title"))
        except (KeyError, TypeError, ValueError, AttributeError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = RxivAdapter
