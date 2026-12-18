"""The NIST adapter: NIST publications through Crossref's prefix ``10.6028``, no credential
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 29: "Crossref prefix 10.6028 plus
CSRC pages").

NIST registers a DOI under ``10.6028`` for every Special Publication, Interagency Report,
FIPS and white paper, and that DOI's Crossref record names the PDF on ``nvlpubs.nist.gov``
that the CSRC publication page links to. So ``search`` is a Crossref works query filtered
to the prefix, ``get`` reads ``works/<doi>`` and answers None for a DOI outside the prefix,
and ``fulltext_candidates`` offers the PDF named in the record. The CSRC HTML pages are
not scraped: they add nothing the Crossref record lacks [assumption].
"""

from __future__ import annotations

import functools
import re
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

_HOST = "api.crossref.org"
_WORKS_URL = f"https://{_HOST}/works"
NIST_PREFIX = "10.6028"
_PROBE_DOI = "10.6028/NIST.SP.800-63-3"
_TAG = re.compile(r"<[^>]+>")


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="nist",
        title="NIST publications",
        group="standards",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"doi"}),
        hosts=frozenset({_HOST}),
        auth=None,
        # Crossref's public pool, shared with the crossref source, so below its rate; the
        # contact address goes in ``mailto`` when one is set but is not required
        # [assumption].
        rate=RateSpec(rps=2, burst=4, concurrency=2),
        docs_url="https://csrc.nist.gov/publications",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _issued(parts_obj: Any) -> date | None:
    if not isinstance(parts_obj, dict):
        return None
    parts = parts_obj.get("date-parts")
    if not parts or not parts[0] or parts[0][0] is None:
        return None
    year, *rest = parts[0]
    month = rest[0] if len(rest) > 0 else 1
    day = rest[1] if len(rest) > 1 else 1
    return date(year, month, day)


def _author(entry: Any) -> Author:
    given = entry.get("given")
    family = entry.get("family")
    name = " ".join(part for part in (given, family) if part) or str(entry.get("name") or "")
    return Author(name=name, family=family, orcid=entry.get("ORCID"))


def _title(message: Any) -> str:
    """Crossref splits NIST titles at the colon; the subtitle carries the rest."""
    titles = message.get("title") or []
    if not titles:
        raise ValueError("nist item has no title")
    title = " ".join(str(titles[0]).split())
    subtitle = next(iter(message.get("subtitle") or []), None)
    if subtitle:
        joiner = " " if title.endswith(":") else ": "
        title = f"{title}{joiner}{' '.join(str(subtitle).split())}"
    return title


def _abstract(message: Any) -> str | None:
    raw = message.get("abstract")
    if not raw:
        return None
    return " ".join(_TAG.sub(" ", str(raw)).split()) or None


def _locations(message: Any, source_id: str) -> list[OaLocation]:
    resource = (message.get("resource") or {}).get("primary") or {}
    url = resource.get("URL")
    if not url:
        return []
    first_licence: Any = next(iter(message.get("license") or []), {})
    licence = first_licence.get("URL")
    kind: Literal["pdf", "landing"] = "pdf" if url.lower().endswith(".pdf") else "landing"
    return [OaLocation(url=url, source=source_id, kind=kind, license=licence)]


def _work_record(message: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    ident = Identifier("doi", normalize_doi(message["DOI"]))
    issued = _issued(message.get("issued"))
    return WorkRecord(
        ids=[ident],
        title=_title(message),
        authors=[_author(entry) for entry in message.get("author") or []],
        year=issued.year if issued else None,
        published_at=issued,
        venue=message.get("publisher") or "National Institute of Standards and Technology",
        work_type=message.get("type") or "report",
        abstract=_abstract(message),
        oa_locations=_locations(message, source_id),
        provenance=Provenance(
            source=source_id,
            upstream_id=ident.value,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


def _in_prefix(doi: str) -> bool:
    return doi.lower().startswith(NIST_PREFIX + "/")


class NistAdapter:
    """Translates Crossref's NIST records; it sleeps, retries and reads secrets never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    def _contact(self) -> dict[str, str]:
        return {"mailto": self.ctx.contact_email} if self.ctx.contact_email else {}

    async def _fetch_work(self, doi_value: str) -> Any:
        """``works/<doi>``; ``None`` for a 404."""
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_WORKS_URL}/{quote(doi_value, safe='/')}",
                source=self.spec.id,
                params=self._contact(),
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
        upstream = [f"prefix:{NIST_PREFIX}"]
        if req.filters.year_from is not None:
            upstream.append(f"from-pub-date:{req.filters.year_from}")
        if req.filters.year_to is not None:
            upstream.append(f"until-pub-date:{req.filters.year_to}")
        params = {
            "query": req.query,
            "filter": ",".join(upstream),
            "rows": str(limit),
            "offset": str(offset),
            **self._contact(),
        }
        data: Any = await self.ctx.http.get_json(_WORKS_URL, source=self.spec.id, params=params)
        message = data["message"]
        total = message.get("total-results")
        now = self.ctx.clock.now()
        records = [
            _work_record(item, self.spec.id, now)
            for item in message["items"]
            if _in_prefix(str(item["DOI"]))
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
        message = data["message"]
        if not _in_prefix(str(message["DOI"])):
            # Crossref knows every DOI; this source answers only for NIST's.
            return None
        return _work_record(message, self.spec.id, self.ctx.clock.now())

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
            data = await self._fetch_work(_PROBE_DOI)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        message = data.get("message") if isinstance(data, dict) else None
        shape_ok = (
            isinstance(message, dict)
            and _in_prefix(str(message.get("DOI") or ""))
            and bool(message.get("title"))
        )
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = NistAdapter
