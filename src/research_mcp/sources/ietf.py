"""The IETF adapter: JSON over https, no credential (LLD-sources-v3 5.1; PRD-sources-v5
SRC-20, catalog row 28: "Datatracker and RFC Editor; status and obsoletes").

``search`` reads the Datatracker document API restricted to RFCs; ``get`` reads the RFC
Editor's per-RFC JSON, which carries the publication status and the obsoletes, obsoleted
by, updates and updated by lists. Every record has an ``rfc`` identifier and the RFC's DOI
(``10.17487/RFC<n>``), and its full text is the RFC Editor's HTML and PDF renderings, so
``fulltext_candidates`` needs no request of its own.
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
from research_mcp.core.ids import Identifier, normalize_doi, normalize_rfc
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    JsonValue,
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

_DATATRACKER = "datatracker.ietf.org"
_RFC_EDITOR = "www.rfc-editor.org"
_SEARCH_URL = f"https://{_DATATRACKER}/api/v1/doc/document/"
_RFC_URL = f"https://{_RFC_EDITOR}/rfc"
_PROBE_RFC = "9110"
_RFC_QUERY = re.compile(r"rfc\s*([0-9]{1,5})", re.IGNORECASE)
_PUB_DATE = re.compile(r"(?:([A-Za-z]+)\s+)?([0-9]{4})")
_MONTHS = {
    name: number
    for number, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}
# Datatracker ``std_level`` slugs, in the RFC Editor's wording for the same status.
_STD_LEVELS = {
    "std": "INTERNET STANDARD",
    "ds": "DRAFT STANDARD",
    "ps": "PROPOSED STANDARD",
    "bcp": "BEST CURRENT PRACTICE",
    "inf": "INFORMATIONAL",
    "exp": "EXPERIMENTAL",
    "hist": "HISTORIC",
    "unkn": "UNKNOWN",
}


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="ietf",
        title="IETF RFCs (Datatracker and RFC Editor)",
        group="standards",
        capabilities=frozenset({Capability.SEARCH, Capability.GET, Capability.FULLTEXT}),
        id_schemes=frozenset({"rfc"}),
        hosts=frozenset({_DATATRACKER, _RFC_EDITOR}),
        auth=None,
        # Neither the Datatracker nor the RFC Editor publishes a caller limit; a
        # conservative rate [assumption].
        rate=RateSpec(rps=2, burst=4, concurrency=2),
        max_page_size=100,
        docs_url="https://datatracker.ietf.org/api/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _ids(number: str) -> list[Identifier]:
    return [
        Identifier("rfc", number),
        Identifier("doi", normalize_doi(f"10.17487/RFC{number}")),
    ]


def _locations(number: str) -> list[OaLocation]:
    return [
        OaLocation(url=f"{_RFC_URL}/rfc{number}.html", source="ietf", kind="html"),
        OaLocation(url=f"{_RFC_URL}/rfc{number}.pdf", source="ietf", kind="pdf"),
    ]


def _slug(uri: Any) -> str | None:
    """The last path segment of a Datatracker resource URI, for example ``ps``."""
    if not isinstance(uri, str) or not uri.strip("/"):
        return None
    return uri.rstrip("/").rsplit("/", 1)[-1]


def _published(text: Any) -> tuple[int | None, date | None]:
    """The RFC Editor's ``pub_date`` (``June 2022``) as a year and the month's first day."""
    found = _PUB_DATE.fullmatch(str(text).strip()) if text else None
    if found is None:
        return None, None
    year = int(found.group(2))
    month = _MONTHS.get((found.group(1) or "").lower())
    return year, date(year, month, 1) if month else None


def _relations(doc: Any, key: str) -> list[JsonValue]:
    return [str(item) for item in doc.get(key) or []]


def _provenance(number: str, source_id: str, retrieved_at: datetime) -> Provenance:
    return Provenance(
        source=source_id,
        upstream_id=f"RFC{number}",
        adapter_version=ADAPTER_VERSION,
        retrieved_at=retrieved_at,
    )


def _search_record(obj: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    """A Datatracker document object (``type=rfc``) as a work."""
    raw_number = obj.get("rfc_number") or str(obj["name"]).lower().removeprefix("rfc")
    number = normalize_rfc(str(raw_number))
    title = obj.get("title")
    if not title:
        raise ValueError("datatracker document has no title")
    level = _slug(obj.get("std_level"))
    return WorkRecord(
        ids=_ids(number),
        title=" ".join(str(title).split()),
        work_type="report",
        venue="RFC",
        abstract=obj.get("abstract") or None,
        oa_locations=_locations(number),
        extra={
            "rfc_number": int(number),
            "status": _STD_LEVELS.get(level, level.upper()) if level else None,
            "pages": obj.get("pages"),
        },
        provenance=_provenance(number, source_id, retrieved_at),
    )


def _get_record(doc: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    """An RFC Editor ``rfc<n>.json`` document as a work, with status and relations."""
    number = normalize_rfc(str(doc["doc_id"]))
    title = doc.get("title")
    if not title:
        raise ValueError("rfc editor document has no title")
    year, published = _published(doc.get("pub_date"))
    return WorkRecord(
        ids=_ids(number),
        title=" ".join(str(title).split()),
        authors=[Author(name=str(name)) for name in doc.get("authors") or []],
        year=year,
        published_at=published,
        work_type="report",
        venue="RFC",
        abstract=doc.get("abstract") or None,
        oa_locations=_locations(number),
        extra={
            "rfc_number": int(number),
            "status": doc.get("status") or doc.get("pub_status"),
            "obsoletes": _relations(doc, "obsoletes"),
            "obsoleted_by": _relations(doc, "obsoleted_by"),
            "updates": _relations(doc, "updates"),
            "updated_by": _relations(doc, "updated_by"),
        },
        provenance=_provenance(number, source_id, retrieved_at),
    )


class IetfAdapter:
    """Translates the Datatracker and RFC Editor APIs; it sleeps, retries and reads secrets
    never."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _fetch_rfc(self, number: str) -> Any:
        """``rfc<n>.json`` from the RFC Editor; ``None`` for a 404."""
        try:
            data: Any = await self.ctx.http.get_json(
                f"{_RFC_URL}/rfc{quote(number, safe='')}.json", source=self.spec.id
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
        params = {"format": "json", "type": "rfc", "limit": str(limit), "offset": str(offset)}
        by_number = _RFC_QUERY.fullmatch(req.query.strip())
        if by_number:
            # "RFC 9110" names one document; a title search would miss it.
            params["name"] = f"rfc{int(by_number.group(1))}"
        else:
            # The Datatracker matches the whole query as one phrase of the title
            # [assumption: it offers no ranked full-text search over its API].
            params["title__icontains"] = req.query
        data: Any = await self.ctx.http.get_json(_SEARCH_URL, source=self.spec.id, params=params)
        objects = data["objects"]
        total = data["meta"].get("total_count")
        now = self.ctx.clock.now()
        records = [_search_record(obj, self.spec.id, now) for obj in objects]
        next_offset = offset + limit
        next_cursor = str(next_offset) if total is not None and next_offset < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    # @spec SRC-20
    @translate_errors
    async def get(self, ident: Identifier) -> WorkRecord | None:
        data = await self._fetch_rfc(ident.value)
        if data is None:
            return None
        return _get_record(data, self.spec.id, self.ctx.clock.now())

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
            data = await self._fetch_rfc(_PROBE_RFC)
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        shape_ok = isinstance(data, dict) and bool(data.get("doc_id")) and bool(data.get("title"))
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=shape_ok
        )


ADAPTER = IetfAdapter
