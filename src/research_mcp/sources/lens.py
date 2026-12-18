"""The Lens adapter: the patent search API as JSON over https with a bearer token
(LLD-sources-v3 5.1; PRD-sources-v5 SRC-20, catalog row 15: ``LENS_API_TOKEN``, "patents;
disabled by default"). Serves only ``Capability.SEARCH``, over ``POST /patent/search``. A
record's identifier is its Lens patent page (``https://www.lens.org/lens/patent/<lens_id>``)
as a normalized ``url`` identifier, with ``work_type="patent"``; the Lens id, the
jurisdiction, the document number and kind and the applicants are kept in ``extra``.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel

from research_mcp.core.errors import HttpError
from research_mcp.core.ids import Identifier, normalize_url
from research_mcp.core.models import (
    Author,
    CitationPage,
    FulltextCandidate,
    JsonValue,
    ProbeResult,
    Provenance,
    SearchFilters,
    SearchPage,
    SearchRequest,
    WorkRecord,
)
from research_mcp.core.specs import AuthSpec, ProbeSpec, RateSpec
from research_mcp.sources.base import Capability, SourceContext, SourceSpec, translate_errors

ADAPTER_VERSION = "1"

_HOST = "api.lens.org"
_SEARCH_URL = f"https://{_HOST}/patent/search"
_PATENT_URL = "https://www.lens.org/lens/patent/"
_INCLUDE = [
    "lens_id",
    "jurisdiction",
    "doc_number",
    "kind",
    "date_published",
    "year_published",
    "biblio.invention_title",
    "biblio.parties.inventors",
    "biblio.parties.applicants",
    "abstract",
]
_PROBE_QUERY = "lithium battery"


# @spec SRC-20
@functools.cache
def _spec() -> SourceSpec:
    # Built on first use, not at import: validating a SourceSpec at import time would read
    # the environment (pydantic's plugin switch), and importing research_mcp does no work
    # (PLAT-3; the same reason SourceSpec.probe uses a default_factory in sources/base.py).
    return SourceSpec(
        id="lens",
        title="The Lens (patents)",
        group="scholarly",
        capabilities=frozenset({Capability.SEARCH}),
        id_schemes=frozenset({"url"}),
        hosts=frozenset({_HOST}),
        auth=AuthSpec(
            secrets=("LENS_API_TOKEN",),
            required=True,
            placement="bearer",
            param="",
            origins=(f"https://{_HOST}",),
            signup_url="https://www.lens.org/lens/user/subscriptions",
        ),
        # Lens sets per minute and per month limits by access plan and publishes no fixed
        # number; 30 requests a minute, one at a time, stays under the trial plan
        # [assumption].
        rate=RateSpec(rps=0.5, burst=2, concurrency=1),
        max_page_size=50,
        # Every call, the probe included, counts against the plan's monthly records.
        probe=ProbeSpec(86_400, "metered", "one patent search, one record"),
        enabled_by_default=False,
        docs_url="https://docs.api.lens.org/",
    )


def __getattr__(name: str) -> SourceSpec:
    if name == "SPEC":
        return _spec()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _body(query: str, filters: SearchFilters, start: int, size: int) -> dict[str, JsonValue]:
    must: list[JsonValue] = [{"query_string": {"query": query}}]
    if filters.year_from is not None or filters.year_to is not None:
        bounds: dict[str, JsonValue] = {}
        if filters.year_from is not None:
            bounds["gte"] = filters.year_from
        if filters.year_to is not None:
            bounds["lte"] = filters.year_to
        must.append({"range": {"year_published": bounds}})
    return {
        "query": {"bool": {"must": must}},
        "from": start,
        "size": size,
        "include": list[JsonValue](_INCLUDE),
    }


def _object(value: Any) -> dict[str, Any]:
    """``value`` as a JSON object; anything else is a malformed body (``TypeError``)."""
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def _text(entries: Any) -> str | None:
    """The English text of a Lens multilingual field, else its first text."""
    if not entries:
        return None
    if not isinstance(entries, list):
        raise TypeError("expected a list of texts")
    texts = [_object(entry) for entry in entries]
    chosen = next((e for e in texts if e.get("lang") == "en"), texts[0])
    text = " ".join(str(chosen["text"]).split())
    return text or None


def _names(parties: Any) -> list[str]:
    names = []
    for party in parties or []:
        value = _object(_object(party).get("extracted_name") or {}).get("value")
        if value:
            names.append(" ".join(str(value).split()))
    return names


def _work_record(raw: Any, source_id: str, retrieved_at: datetime) -> WorkRecord:
    patent = _object(raw)
    lens_id = str(patent["lens_id"])
    biblio = _object(patent.get("biblio") or {})
    title = _text(biblio.get("invention_title"))
    if not title:
        raise ValueError("lens patent has no title")
    parties = _object(biblio.get("parties") or {})
    published = patent.get("date_published")
    published_at = date.fromisoformat(str(published)) if published else None
    year = patent.get("year_published") or (published_at.year if published_at else None)
    return WorkRecord(
        ids=[Identifier("url", normalize_url(_PATENT_URL + lens_id))],
        title=title,
        authors=[Author(name=name) for name in _names(parties.get("inventors"))],
        year=int(year) if year else None,
        published_at=published_at,
        work_type="patent",
        abstract=_text(patent.get("abstract")),
        extra={
            "lens_id": lens_id,
            "jurisdiction": patent.get("jurisdiction"),
            "doc_number": patent.get("doc_number"),
            "kind": patent.get("kind"),
            "applicants": list[JsonValue](_names(parties.get("applicants"))),
        },
        provenance=Provenance(
            source=source_id,
            upstream_id=lens_id,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=retrieved_at,
        ),
    )


class LensAdapter:
    """Translates the Lens patent search API; it sleeps, retries and reads no secret (the
    HTTP client attaches the token)."""

    def __init__(self, spec: SourceSpec, ctx: SourceContext) -> None:
        self.spec = spec
        self.ctx = ctx

    async def _search(self, body: dict[str, JsonValue]) -> Any:
        return await self.ctx.http.post_json(_SEARCH_URL, source=self.spec.id, json=body)

    # @spec SRC-20
    @translate_errors
    async def search(self, req: SearchRequest) -> SearchPage:
        size = max(1, min(req.limit, self.spec.max_page_size))
        start = int(req.cursor) if req.cursor else 0
        data = await self._search(_body(req.query, req.filters, start, size))
        total = int(data["total"])
        now = self.ctx.clock.now()
        records = [_work_record(patent, self.spec.id, now) for patent in data["data"] or []]
        next_start = start + size
        next_cursor = str(next_start) if records and next_start < total else None
        return SearchPage(records=records, total=total, next_cursor=next_cursor)

    async def get(self, ident: Identifier) -> WorkRecord | None:
        return None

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
            data = await self._search(_body(_PROBE_QUERY, SearchFilters(), 0, 1))
        except HttpError as exc:
            return ProbeResult(ok=False, latency_ms=0, shape_ok=False, detail_code=exc.code.value)
        elapsed = self.ctx.clock.now() - started
        try:
            patent = data["data"][0]
            shape_ok = bool(patent["lens_id"]) and bool(patent["biblio"]["invention_title"])
        except (KeyError, TypeError, IndexError):
            shape_ok = False
        return ProbeResult(
            ok=True, latency_ms=int(elapsed.total_seconds() * 1000), shape_ok=bool(shape_ok)
        )


ADAPTER = LensAdapter
